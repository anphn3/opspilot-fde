"""Create the schema, register every tenant from YAML and ingest its generated document corpus.

    python -m scripts.generate_messy_data   # PDFs + fixtures + manifests
    python -m scripts.seed                  # schema + tenants + ingestion (idempotent: unchanged PDFs are skipped)

Switching EMBEDDER_PROVIDER? Re-run the seed: documents embedded by another embedder are re-embedded even when
their PDF is unchanged, and the run fails if any chunk from another embedder is left (the API would refuse it).

Onboarding a tenant is data only: drop a YAML file in configs/tenants/ and a manifest + PDFs in
data/generated_pdfs/<tenant>/ - no code changes.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from opspilot.retrieval.indexer import IngestionReport
from opspilot.retrieval.spaces import EmbedderMismatchError
from opspilot.services import build_container
from opspilot.settings import get_settings


async def seed(
    tenants: Sequence[str] | None = None, pdf_root: Path | None = None
) -> tuple[list[IngestionReport], str | None]:
    """Returns the ingestion reports and, if the index still mixes embedders afterwards, why."""
    container = build_container()
    try:
        await container.startup()
        print(f"[seed] embedder: {container.retriever.embedder.name}")
        root = pdf_root or container.settings.pdf_dir
        reports: list[IngestionReport] = []
        for tenant in container.registry.all():
            if tenants and tenant.tenant_id not in tenants:
                continue
            await container.indexer.register_tenant(tenant)
            manifest = root / tenant.tenant_id / "manifest.json"
            if not manifest.is_file():
                print(
                    f"[seed] {tenant.tenant_id}: registered (no manifest at {manifest}; run generate_messy_data)"
                )
                continue
            reports.append(await container.indexer.ingest_manifest(manifest))
        if not await container.db.checkpoint():
            print(
                "[seed] note: SQLite WAL not fully checkpointed (another reader is open); data is committed"
            )
        try:
            await container.verify_embedding_space()
        except EmbedderMismatchError as exc:
            return reports, exc.message
        return reports, None
    finally:
        await container.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed OpsPilot tenants and documents")
    parser.add_argument(
        "--tenant", action="append", dest="tenants", help="tenant id (repeatable; default: all)"
    )
    parser.add_argument(
        "--pdf-root", type=Path, default=None, help="directory holding <tenant>/manifest.json"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    print(f"[seed] database: {settings.database_url}")
    reports, mismatch = asyncio.run(seed(args.tenants, args.pdf_root))
    exit_code = 0
    if mismatch:
        print(f"[seed] ERROR: {mismatch}", file=sys.stderr)
        exit_code = 1
    for report in reports:
        by_status: dict[str, int] = {}
        for outcome in report.documents:
            by_status[outcome.status] = by_status.get(outcome.status, 0) + 1
        chunks = sum(outcome.chunks for outcome in report.documents)
        reembedded = sum(1 for o in report.documents if any(w.startswith("re-embedded") for w in o.warnings))
        if reembedded:
            by_status["re-embedded"] = reembedded
        summary = ", ".join(f"{count} {status}" for status, count in sorted(by_status.items()))
        print(f"[seed] {report.tenant_id}: {summary}; {chunks} chunks written this run")
        for outcome in report.documents:
            if outcome.status in {"failed", "rejected"}:
                print(f"         - {outcome.doc_id}: {outcome.status} ({'; '.join(outcome.warnings)[:160]})")
        if not any(o.status in {"indexed", "unchanged", "withdrawn"} for o in report.documents):
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
