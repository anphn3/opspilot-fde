"""Index a tenant's document manifest into `documents` + `chunks` (idempotent, fail-closed on RBAC labels).

* Re-ingesting an unchanged file (same sha256) is a no-op; a changed file replaces its old chunks.
* A document whose department or clearance is not declared in the tenant's YAML is *not* indexed:
  an unlabeled document would otherwise be invisible to RBAC review, so it fails closed.
* Unreadable files are recorded with status `failed` and their warnings, and the batch continues.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from opspilot.core.config import TenantConfig, TenantRegistry
from opspilot.core.db import Database
from opspilot.core.jsonutil import deterministic_uuid
from opspilot.core.models import Chunk, Document, TenantRecord
from opspilot.retrieval.embeddings import Embedder
from opspilot.retrieval.ingestion import ExtractionResult, extract_pdf


class DocumentOutcome(BaseModel):
    doc_id: str
    status: str  # indexed | unchanged | failed | rejected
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


class DocumentIndexer:
    def __init__(self, db: Database, embedder: Embedder, registry: TenantRegistry) -> None:
        self._db = db
        self._embedder = embedder
        self._registry = registry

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
        for entry in manifest["documents"]:
            report.documents.append(await self._ingest_entry(tenant, manifest_path.parent, entry))
        return report

    async def _ingest_entry(
        self, tenant: TenantConfig, base_dir: Path, entry: dict[str, Any]
    ) -> DocumentOutcome:
        doc_id = str(entry["doc_id"])
        if str(entry.get("tenant_id", tenant.tenant_id)) != tenant.tenant_id:
            return DocumentOutcome(
                doc_id=doc_id, status="rejected", warnings=["manifest entry belongs to another tenant"]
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

        path = base_dir / str(entry["filename"])
        raw = path.read_bytes() if path.is_file() else b""
        sha = hashlib.sha256(raw).hexdigest()
        async with self._db.read_session() as session:
            existing = (
                await session.execute(
                    select(Document).where(Document.tenant_id == tenant.tenant_id, Document.doc_id == doc_id)
                )
            ).scalar_one_or_none()
        if existing is not None and existing.sha256 == sha and existing.status == "indexed":
            return DocumentOutcome(
                doc_id=doc_id, status="unchanged", pages=existing.page_count, warnings=existing.warnings
            )

        extraction: ExtractionResult = await asyncio.to_thread(extract_pdf, path)
        title = str(entry.get("title") or doc_id)
        texts = [embedding_text(title, chunk.section, chunk.content) for chunk in extraction.chunks]
        vectors = await asyncio.to_thread(self._embedder.embed, texts) if texts else []
        warnings = list(extraction.warnings) + ([extraction.error] if extraction.error else [])
        status = "indexed" if extraction.ok else "failed"
        document_pk = deterministic_uuid("document", tenant.tenant_id, doc_id)
        effective = _parse_date(entry.get("effective_date"))

        async with self._db.session() as session:
            await session.execute(delete(Chunk).where(Chunk.document_pk == document_pk))
            await session.execute(delete(Document).where(Document.id == document_pk))
            session.add(
                Document(
                    id=document_pk,
                    tenant_id=tenant.tenant_id,
                    doc_id=doc_id,
                    title=title,
                    doc_type=str(entry.get("doc_type") or "document"),
                    department=department,
                    clearance_rank=clearance_rank,
                    source_path=str(entry["filename"]),
                    sha256=sha,
                    page_count=extraction.page_count,
                    effective_date=effective,
                    policy_family=entry.get("policy_family"),
                    version_label=entry.get("version"),
                    status=status,
                    warnings=warnings,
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
                        doc_type=str(entry.get("doc_type") or "document"),
                        department=department,
                        clearance_rank=clearance_rank,
                        page_number=draft.page_number,
                        section=draft.section[:300],
                        chunk_index=draft.chunk_index,
                        content=draft.content,
                        content_hash=hashlib.sha256(draft.content.encode()).hexdigest(),
                        token_count=max(1, len(draft.content) // 4),
                        effective_date=effective,
                        policy_family=entry.get("policy_family"),
                        version_label=entry.get("version"),
                        embedding=vector,
                    )
                )
        return DocumentOutcome(
            doc_id=doc_id,
            status=status,
            chunks=len(extraction.chunks) if extraction.ok else 0,
            pages=extraction.page_count,
            warnings=warnings,
        )
