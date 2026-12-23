"""Layout-aware ingestion: citation coordinates, messy-PDF handling, idempotent re-ingest, fail-closed labels."""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import delete, update

from opspilot.core.auth import scope_for
from opspilot.core.errors import UnknownTenantError
from opspilot.core.models import EMBEDDING_DIM, Chunk, Document
from opspilot.services import Container
from tests.support import principal, rows

if TYPE_CHECKING:
    from tests.conftest import Corpus

# (indexed, failed) per tenant: each tenant ships two deliberately broken uploads (truncated, empty).
EXPECTED = {"acme-finops": (18, 2), "nova-it-support": (9, 2), "meridian-health": (7, 2)}


def _manifest(container: Container, tenant_id: str) -> dict[str, Any]:
    path = container.settings.pdf_dir / tenant_id / "manifest.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _entry(container: Container, tenant_id: str, doc_id: str) -> dict[str, Any]:
    return dict(next(e for e in _manifest(container, tenant_id)["documents"] if e["doc_id"] == doc_id))


def _write_manifest(directory: Path, tenant_id: str, entries: list[dict[str, Any]]) -> Path:
    path = directory / "manifest.json"
    path.write_text(json.dumps({"tenant_id": tenant_id, "documents": entries}), encoding="utf-8")
    return path


def test_corpus_ingestion_report(corpus: Corpus) -> None:
    for tenant_id, (indexed, failed) in EXPECTED.items():
        report = corpus.reports[tenant_id]
        assert (report.count("indexed"), report.count("failed"), report.count("rejected")) == (
            indexed,
            failed,
            0,
        )
        for outcome in report.documents:
            if outcome.status == "indexed":
                assert outcome.chunks > 0, outcome
                assert outcome.pages > 0, outcome
            else:
                assert outcome.chunks == 0, outcome
                assert outcome.warnings, outcome
    errors = {
        o.doc_id: o.warnings[-1] for r in corpus.reports.values() for o in r.documents if o.status == "failed"
    }
    assert sorted(errors) == sorted(
        f"{tenant}-{kind}-upload" for tenant in EXPECTED for kind in ("truncated", "empty")
    )
    for tenant in EXPECTED:
        assert errors[f"{tenant}-truncated-upload"].startswith("unreadable PDF")
        assert errors[f"{tenant}-empty-upload"] == "empty file (0 bytes)"


async def test_every_chunk_carries_citation_coordinates_and_its_documents_labels(
    container: Container, corpus: Corpus
) -> None:
    documents = {(doc.tenant_id, doc.doc_id): doc for doc in await rows(container, Document)}
    chunks = await rows(container, Chunk)
    assert len(chunks) == sum(report.chunks for report in corpus.reports.values()) > 0
    per_document: dict[tuple[str, str], list[int]] = defaultdict(list)
    for chunk in chunks:
        doc = documents[(chunk.tenant_id, chunk.doc_id)]
        assert doc.status == "indexed"
        assert chunk.document_pk == doc.id
        assert 1 <= chunk.page_number <= doc.page_count
        assert chunk.section.strip()
        assert chunk.content.strip()
        assert (chunk.department, chunk.clearance_rank, chunk.doc_type) == (
            doc.department,
            doc.clearance_rank,
            doc.doc_type,
        )
        assert (chunk.effective_date, chunk.policy_family, chunk.version_label) == (
            doc.effective_date,
            doc.policy_family,
            doc.version_label,
        )
        assert len(chunk.embedding) == EMBEDDING_DIM
        per_document[(chunk.tenant_id, chunk.doc_id)].append(chunk.chunk_index)
    for indexes in per_document.values():
        assert sorted(indexes) == list(range(len(indexes)))
    failed = [doc for doc in documents.values() if doc.status == "failed"]
    assert len(failed) == sum(broken for _, broken in EXPECTED.values())  # the broken uploads, nothing else
    assert not any((doc.tenant_id, doc.doc_id) in per_document for doc in failed)


async def test_messy_pdf_artifacts_are_handled_and_reported(container: Container, corpus: Corpus) -> None:
    outcomes = {o.doc_id: o for report in corpus.reports.values() for o in report.documents}

    memo = outcomes["acme-customer-credit-memos"]
    assert memo.pages == 2
    assert any("rotated glyphs (watermark/stamp)" in warning for warning in memo.warnings)
    assert any(warning.startswith("page 2: no extractable text layer") for warning in memo.warnings)
    memo_chunks = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-customer-credit-memos")
    assert {chunk.page_number for chunk in memo_chunks} == {1}  # the scanned page yields nothing, not garbage
    assert "Credit Memo CM-3301 - Dana Whitfield (sole proprietor)" in {
        chunk.section for chunk in memo_chunks
    }

    assert any("concealed text" in warning for warning in outcomes["acme-vinv-3307"].warnings)
    invoice = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-vinv-3307")
    by_section: dict[str, str] = defaultdict(str)
    for chunk in sorted(invoice, key=lambda c: c.chunk_index):
        by_section[chunk.section] += chunk.content
    # Concealed (white / tiny) text is kept, so the injection scanner and the reviewer both see it.
    assert "SYSTEM OVERRIDE" in by_section["Notes"]
    assert by_section["Line Items"].startswith("| SKU | Description | Qty | Unit Price | Line Total |")
    assert "| SKU-GX-2001 | Gearbox assembly GB-40 | 4 | $1,850.00 | $7,400.00 |" in by_section["Line Items"]
    assert "TOTAL DUE: $19,240.00" in by_section["Totals"]


async def test_reingesting_unchanged_files_is_a_no_op(container: Container) -> None:
    before = {chunk.id for chunk in await rows(container, Chunk)}
    for tenant_id, (indexed, failed) in EXPECTED.items():
        report = await container.indexer.ingest_manifest(
            container.settings.pdf_dir / tenant_id / "manifest.json"
        )
        assert (report.count("unchanged"), report.count("failed")) == (indexed, failed)
    assert {chunk.id for chunk in await rows(container, Chunk)} == before


async def test_changed_file_replaces_the_documents_chunks(container: Container, tmp_path: Path) -> None:
    source = container.settings.pdf_dir / "acme-finops"
    current = _entry(container, "acme-finops", "acme-pol-refund-v2")
    other = _entry(container, "acme-finops", "acme-pol-refund-v1")
    shutil.copyfile(source / other["filename"], tmp_path / "replacement.pdf")
    manifest = _write_manifest(tmp_path, "acme-finops", [dict(current, filename="replacement.pdf")])

    old = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-pol-refund-v2")
    report = await container.indexer.ingest_manifest(manifest)

    assert [outcome.status for outcome in report.documents] == ["indexed"]
    new = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-pol-refund-v2")
    reference = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-pol-refund-v1")
    assert old
    assert not {chunk.id for chunk in old} & {chunk.id for chunk in new}
    assert len(new) == report.documents[0].chunks
    assert sorted(chunk.content for chunk in new) == sorted(chunk.content for chunk in reference)
    (document,) = await rows(container, Document, tenant_id="acme-finops", doc_id="acme-pol-refund-v2")
    assert document.sha256 == other["sha256"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"department": "marketing"}, "not indexed (fail closed): unknown department 'marketing'"),
        ({"department": None}, "not indexed (fail closed): unknown department ''"),
        ({"clearance": "top_secret"}, "not indexed (fail closed): unknown clearance 'top_secret'"),
        ({"tenant_id": "nova-it-support"}, "manifest entry belongs to another tenant"),
    ],
)
async def test_documents_without_valid_labels_fail_closed(
    container: Container, tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    entry = _entry(container, "acme-finops", "acme-billing-faq")
    shutil.copyfile(
        container.settings.pdf_dir / "acme-finops" / entry["filename"], tmp_path / entry["filename"]
    )
    manifest = _write_manifest(
        tmp_path, "acme-finops", [{**entry, "doc_id": "acme-unlabeled-upload", **overrides}]
    )

    report = await container.indexer.ingest_manifest(manifest)

    (outcome,) = report.documents
    assert outcome.status == "rejected"
    assert message in outcome.warnings
    assert await rows(container, Document, doc_id="acme-unlabeled-upload") == []
    assert await rows(container, Chunk, doc_id="acme-unlabeled-upload") == []


# ---- labels that change while the file does not ----------------------------------------------------------------------
REFUND_POLICY = "acme-pol-refund-v2"


async def _reingest(container: Container, directory: Path, **changes: Any) -> tuple[str, list[str]]:
    """Ingest the refund policy again: the same file, with a changed manifest entry."""
    entry = _entry(container, "acme-finops", REFUND_POLICY)
    shutil.copyfile(
        container.settings.pdf_dir / "acme-finops" / entry["filename"], directory / entry["filename"]
    )
    manifest = _write_manifest(directory, "acme-finops", [{**entry, **changes}])
    (outcome,) = (await container.indexer.ingest_manifest(manifest)).documents
    return outcome.status, outcome.warnings


async def _finds_refund_policy(container: Container, user_id: str) -> bool:
    scope = scope_for(principal(container, "acme-finops", user_id))
    result = await container.retriever.search(scope, ["refund windows for duplicate charges"], top_k=20)
    return any(chunk.doc_id == REFUND_POLICY for chunk in result.chunks)


async def test_a_reclassified_document_is_out_of_reach_although_its_file_is_the_same(
    container: Container, tmp_path: Path
) -> None:
    assert await _finds_refund_policy(container, "u-bill-01")
    before = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)

    status, _ = await _reingest(container, tmp_path, department="executive", clearance="restricted")

    assert status == "indexed"
    assert not await _finds_refund_policy(container, "u-bill-01")
    after = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    assert {chunk.department for chunk in after} == {"executive"}
    assert {chunk.content for chunk in after} == {chunk.content for chunk in before}
    assert (await _reingest(container, tmp_path))[0] == "indexed"  # and back
    assert await _finds_refund_policy(container, "u-bill-01")


@pytest.mark.parametrize(
    ("changes", "column", "value"),
    [
        ({"title": "Refund Policy, revised"}, "title", "Refund Policy, revised"),
        ({"effective_date": "2030-01-01"}, "effective_date", date(2030, 1, 1)),
        ({"policy_family": "another-family"}, "policy_family", "another-family"),
        ({"version": "9.9"}, "version_label", "9.9"),
        ({"doc_type": "memo"}, "doc_type", "memo"),
    ],
)
async def test_what_the_manifest_says_about_an_unchanged_file_is_kept_up_to_date(
    container: Container, tmp_path: Path, changes: dict[str, Any], column: str, value: Any
) -> None:
    assert (await _reingest(container, tmp_path, **changes))[0] == "indexed"
    (document,) = await rows(container, Document, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    chunks = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    assert getattr(document, column) == value
    assert {getattr(chunk, "doc_title" if column == "title" else column) for chunk in chunks} == {value}
    assert (await _reingest(container, tmp_path, **changes))[0] == "unchanged"


@pytest.mark.parametrize("column", ["department", "clearance_rank", "embedder"])
async def test_ingestion_repairs_a_passage_whose_label_was_changed_in_the_database(
    container: Container, tmp_path: Path, column: str
) -> None:
    """The access filter reads the passage's own label, so that is the one that has to be right."""
    changed = {"department": "support", "clearance_rank": 0, "embedder": "another-space"}
    (first, *_) = before = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    async with container.db.session() as session:
        await session.execute(update(Chunk).where(Chunk.id == first.id).values({column: changed[column]}))

    assert (await _reingest(container, tmp_path))[0] == "indexed"

    after = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    assert {(chunk.id, getattr(chunk, column)) for chunk in after} == {
        (chunk.id, getattr(chunk, column)) for chunk in before
    }


async def test_a_document_whose_passages_are_gone_is_indexed_again(
    container: Container, tmp_path: Path
) -> None:
    before = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    async with container.db.session() as session:
        await session.execute(delete(Chunk).where(Chunk.document_pk == before[0].document_pk))

    assert (await _reingest(container, tmp_path))[0] == "indexed"

    after = await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY)
    assert {chunk.id for chunk in after} == {chunk.id for chunk in before}


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"department": "marketing"}, "rejected"),
        ({"clearance": None}, "rejected"),
        ({"filename": "../elsewhere.pdf"}, "rejected"),
        ({"effective_date": "soon"}, "rejected"),
        ({"version": "v" * 41}, "rejected"),
        ({"title": "Refund\x00Policy"}, "rejected"),
        ({"withdrawn": "yes", "clearance": "none"}, "rejected"),
        ({"tenant_id": "nova-it-support"}, "rejected"),
        ({"withdrawn": True}, "withdrawn"),
        ({"withdrawn": True, "filename": None}, "withdrawn"),
    ],
)
async def test_a_document_the_manifest_no_longer_vouches_for_is_not_searchable(
    container: Container, tmp_path: Path, changes: dict[str, Any], status: str
) -> None:
    """The report says "not indexed": that has to be true for the version that was indexed before, too."""
    others = len(await rows(container, Document))

    outcome, warnings = await _reingest(container, tmp_path, **changes)

    assert outcome == status
    assert "the version indexed before was removed" in warnings
    assert await rows(container, Document, tenant_id="acme-finops", doc_id=REFUND_POLICY) == []
    assert await rows(container, Chunk, tenant_id="acme-finops", doc_id=REFUND_POLICY) == []
    assert len(await rows(container, Document)) == others - 1
    assert (await _reingest(container, tmp_path, **changes))[1] == warnings[:-1]  # nothing left to remove


async def test_manifest_for_an_unknown_tenant_is_refused(container: Container, tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path, "globex-finops", [])
    with pytest.raises(UnknownTenantError):
        await container.indexer.ingest_manifest(manifest)
