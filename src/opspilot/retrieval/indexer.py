"""Index a tenant's document manifest into `documents` + `chunks` (idempotent, fail-closed on RBAC labels).

* Re-ingesting is a no-op only while the file, everything the manifest says about it and the labels of its stored
  chunks are the same and the chunks come from the active embedder. Otherwise the document is replaced in one
  transaction: a reclassified document is out of reach at once, although its file did not change.
* A document whose department or clearance is not declared in the tenant's YAML is *not* indexed:
  an unlabeled document would otherwise be invisible to RBAC review, so it fails closed. The same goes for the
  version that was indexed before: whatever an entry is rejected for, nothing stays searchable under its id.
* `"withdrawn": true` takes a document out (its file may be gone). Leaving it out of a manifest does not, because
  a manifest may describe only the documents that are new.
* Unreadable files are recorded with status `failed` and their warnings, and the batch continues.
* Manifests are untrusted input too: a malformed entry is rejected on its own (the batch continues), a
  file path must stay inside the manifest's directory (no `..` or absolute paths into another tenant's
  corpus), and files above the size or page limit are refused before they are parsed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from opspilot.core.config import TenantConfig, TenantRegistry
from opspilot.core.db import Database, rowcount
from opspilot.core.jsonutil import deterministic_uuid
from opspilot.core.models import Chunk, Document, TenantRecord
from opspilot.retrieval.embeddings import Embedder
from opspilot.retrieval.ingestion import DEFAULT_MAX_PAGES, ExtractionResult, extract_pdf

DEFAULT_MAX_FILE_BYTES = 50 * 1024 * 1024
_DOC_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_LENGTH = {"filename": 500, "doc_type": 40, "policy_family": 120, "version": 40}


class DocumentOutcome(BaseModel):
    doc_id: str
    status: str  # indexed | unchanged | failed | rejected | withdrawn
    chunks: int = 0
    pages: int = 0
    warnings: list[str] = Field(default_factory=list)


class IngestionReport(BaseModel):
    tenant_id: str
    documents: list[DocumentOutcome] = Field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for doc in self.documents if doc.status == status)

    @property
    def chunks(self) -> int:
        return sum(doc.chunks for doc in self.documents)


def embedding_text(title: str, section: str, content: str) -> str:
    """What gets embedded / lexically indexed: content plus its title and section context."""
    return f"{title}\n{section}\n{content}"


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    return date.fromisoformat(str(value))


def contained_path(base_dir: Path, filename: str) -> Path | None:
    """`filename` resolved inside `base_dir`, or None if it is absolute or escapes it (`..`, symlinks)."""
    candidate = Path(filename)
    if not filename or candidate.is_absolute() or candidate.drive or candidate.root:
        return None
    root = base_dir.resolve()
    resolved = (root / candidate).resolve()
    return resolved if resolved.is_relative_to(root) and resolved != root else None


class DocumentIndexer:
    def __init__(
        self,
        db: Database,
        embedder: Embedder,
        registry: TenantRegistry,
        *,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._db = db
        self._embedder = embedder
        self._registry = registry
        self.max_file_bytes = max_file_bytes
        self.max_pages = max_pages

    async def register_tenant(self, tenant: TenantConfig) -> None:
        async with self._db.session() as session:
            record = await session.get(TenantRecord, tenant.tenant_id)
            if record is None:
                session.add(
                    TenantRecord(
                        id=tenant.tenant_id,
                        display_name=tenant.display_name,
                        config_version=tenant.config_version,
                        config_hash=tenant.config_hash,
                    )
                )
            else:
                record.display_name = tenant.display_name
                record.config_version = tenant.config_version
                record.config_hash = tenant.config_hash

    async def ingest_manifest(self, manifest_path: Path) -> IngestionReport:
        manifest = json.loads(await asyncio.to_thread(manifest_path.read_text, encoding="utf-8"))
        tenant = self._registry.get(str(manifest["tenant_id"]))
        await self.register_tenant(tenant)
        report = IngestionReport(tenant_id=tenant.tenant_id)
        entries = manifest.get("documents")
        for index, entry in enumerate(entries if isinstance(entries, list) else []):
            doc_id = _doc_id(entry)
            if doc_id is None:
                outcome = DocumentOutcome(
                    doc_id=f"entry-{index}",
                    status="rejected",
                    warnings=[f"malformed manifest entry: {_malformed(entry)}"],
                )
            else:
                outcome = await self._ingest_entry(tenant, manifest_path.parent, doc_id, entry)
                if outcome.status in ("rejected", "withdrawn") and await self._remove(tenant, doc_id):
                    outcome.warnings.append("the version indexed before was removed")
            report.documents.append(outcome)
        return report

    async def _remove(self, tenant: TenantConfig, doc_id: str) -> bool:
        document_pk = deterministic_uuid("document", tenant.tenant_id, doc_id)
        async with self._db.session() as session:
            await session.execute(delete(Chunk).where(Chunk.document_pk == document_pk))
            removed = await session.execute(delete(Document).where(Document.id == document_pk))
        return rowcount(removed) > 0

    async def _ingest_entry(
        self, tenant: TenantConfig, base_dir: Path, doc_id: str, entry: dict[str, Any]
    ) -> DocumentOutcome:
        if str(entry.get("tenant_id", tenant.tenant_id)) != tenant.tenant_id:
            return DocumentOutcome(
                doc_id=doc_id, status="rejected", warnings=["manifest entry belongs to another tenant"]
            )
        if entry.get("withdrawn") is True:
            return DocumentOutcome(doc_id=doc_id, status="withdrawn")
        problem = _malformed(entry)
        if problem is not None:
            return DocumentOutcome(
                doc_id=doc_id, status="rejected", warnings=[f"malformed manifest entry: {problem}"]
            )
        department = str(entry.get("department") or "")
        clearance = str(entry.get("clearance") or "")
        problems = []
        if department not in tenant.rbac.departments:
            problems.append(f"unknown department {department!r}")
        try:
            clearance_rank = tenant.clearance_rank(clearance)
        except KeyError:
            problems.append(f"unknown clearance {clearance!r}")
            clearance_rank = -1
        if problems:
            return DocumentOutcome(
                doc_id=doc_id,
                status="rejected",
                warnings=[f"not indexed (fail closed): {p}" for p in problems],
            )

        path = contained_path(base_dir, str(entry["filename"]))
        if path is None:
            return DocumentOutcome(
                doc_id=doc_id,
                status="rejected",
                warnings=["not indexed: the file path points outside the manifest directory"],
            )
        size = path.stat().st_size if path.is_file() else 0
        oversized = size > self.max_file_bytes
        if oversized:  # refused unread: never hash, parse or embed an arbitrarily large upload
            sha = hashlib.sha256(f"oversized:{size}".encode()).hexdigest()
        else:
            raw = await asyncio.to_thread(path.read_bytes) if path.is_file() else b""
            sha = hashlib.sha256(raw).hexdigest()
        document_pk = deterministic_uuid("document", tenant.tenant_id, doc_id)
        title = str(entry.get("title") or doc_id)[:300]
        labels: dict[str, Any] = {  # carried by the document and by each of its chunks
            "doc_type": _text(entry, "doc_type") or "document",
            "department": department,
            "clearance_rank": clearance_rank,
            "effective_date": _parse_date(entry.get("effective_date")),
            "policy_family": _text(entry, "policy_family"),
            "version_label": _text(entry, "version"),
        }
        async with self._db.read_session() as session:
            existing = (
                await session.execute(
                    select(Document).where(Document.tenant_id == tenant.tenant_id, Document.doc_id == doc_id)
                )
            ).scalar_one_or_none()
            on_chunk = (
                Chunk.embedder,
                Chunk.tenant_id,
                Chunk.doc_title,
                *(getattr(Chunk, n) for n in labels),
            )
            stored = await session.execute(  # the access filter reads the chunk's label, not the document's
                select(*on_chunk).where(Chunk.document_pk == document_pk).distinct()
            )
            chunk_labels = {tuple(row) for row in stored}
        described = {"title": title, **labels}
        changes = [
            f"{name}: {getattr(existing, name)} -> {value}"
            for name, value in described.items()
            if existing is not None and getattr(existing, name) != value
        ]
        if (
            existing is not None
            and existing.sha256 == sha
            and existing.status == "indexed"
            and not changes
            and chunk_labels == {(self._embedder.name, tenant.tenant_id, title, *labels.values())}
        ):
            return DocumentOutcome(
                doc_id=doc_id, status="unchanged", pages=existing.page_count, warnings=existing.warnings
            )

        if oversized:
            extraction = ExtractionResult(
                page_count=0, error=f"file too large: {size} bytes (limit {self.max_file_bytes})"
            )
        else:
            extraction = await asyncio.to_thread(extract_pdf, path, max_pages=self.max_pages)
        texts = [embedding_text(title, chunk.section, chunk.content) for chunk in extraction.chunks]
        vectors = await asyncio.to_thread(self._embedder.embed, texts) if texts else []
        warnings = list(extraction.warnings) + ([extraction.error] if extraction.error else [])
        status = "indexed" if extraction.ok else "failed"

        async with self._db.session() as session:
            await session.execute(delete(Chunk).where(Chunk.document_pk == document_pk))
            await session.execute(delete(Document).where(Document.id == document_pk))
            session.add(
                Document(
                    id=document_pk,
                    tenant_id=tenant.tenant_id,
                    doc_id=doc_id,
                    title=title,
                    source_path=str(entry["filename"]),
                    sha256=sha,
                    page_count=extraction.page_count,
                    status=status,
                    warnings=warnings,
                    **labels,
                )
            )
            await session.flush()
            for draft, vector in zip(extraction.chunks if extraction.ok else [], vectors, strict=False):
                session.add(
                    Chunk(
                        id=deterministic_uuid("chunk", tenant.tenant_id, doc_id, sha, str(draft.chunk_index)),
                        tenant_id=tenant.tenant_id,
                        document_pk=document_pk,
                        doc_id=doc_id,
                        doc_title=title,
                        page_number=draft.page_number,
                        section=draft.section[:300],
                        chunk_index=draft.chunk_index,
                        content=draft.content,
                        content_hash=hashlib.sha256(draft.content.encode()).hexdigest(),
                        token_count=max(1, len(draft.content) // 4),
                        embedding=vector,
                        embedder=self._embedder.name,
                        **labels,
                    )
                )
        notes = [f"changed in the manifest: {'; '.join(changes)}"] if changes else []
        if any(embedder != self._embedder.name for embedder, *_ in chunk_labels):
            notes.append(f"re-embedded with {self._embedder.name} (was indexed with another embedder)")
        return DocumentOutcome(
            doc_id=doc_id,
            status=status,
            chunks=len(extraction.chunks) if extraction.ok else 0,
            pages=extraction.page_count,
            warnings=warnings + notes,
        )


def _doc_id(entry: Any) -> str | None:
    doc_id = entry.get("doc_id") if isinstance(entry, dict) else None
    return doc_id if isinstance(doc_id, str) and _DOC_ID.match(doc_id) else None


def _text(entry: dict[str, Any], name: str) -> str | None:
    value = entry.get(name)
    return None if value in (None, "") else str(value)


def _malformed(entry: Any) -> str | None:
    """Why a manifest entry cannot be processed at all, or None."""
    if not isinstance(entry, dict):
        return "expected an object"
    if _doc_id(entry) is None:
        return "doc_id is required (letters, digits, '.', '_' or '-', at most 128 characters)"
    filename = entry.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        return "filename is required"
    # What Postgres would refuse to store: without these checks one such entry ends the whole batch.
    for name, limit in _MAX_LENGTH.items():
        if len(str(entry.get(name) or "")) > limit:
            return f"{name} is longer than {limit} characters"
    if any("\x00" in value for value in entry.values() if isinstance(value, str)):
        return "text with a NUL character"
    try:
        _parse_date(entry.get("effective_date"))
    except ValueError:
        return f"invalid effective_date {entry.get('effective_date')!r}"
    return None
