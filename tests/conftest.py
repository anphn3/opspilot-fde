"""Test fixtures.

Every test gets its own database pre-loaded with the generated corpus (both tenants):

* SQLite (default, offline): the corpus is ingested once per session into a template file that is
  copied for each test, so tests are isolated and fast.
* Postgres + pgvector: set OPSPILOT_TEST_DATABASE_URL to a *disposable* database
  (e.g. postgresql+asyncpg://opspilot:opspilot@localhost:5432/opspilot_test). Its tables are rebuilt
  once per session; run, approval, idempotency, vault and audit tables are truncated before each test,
  and the indexed corpus is fingerprinted: when a test ingested, replaced, re-embedded or relabelled
  documents, they are removed or re-ingested from the manifests (ids are deterministic) before the next
  test, so every test sees exactly the corpus it would see on SQLite.

Containers are built through the production composition root with test-only knobs injected (no
backoff sleeps, short connector timeouts, optional clock / fault hooks / LLM provider / payload observer).
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, text

from evals.generate_datasets import load_cases
from evals.harness import ensure_generated_data
from opspilot.core.db import Database
from opspilot.core.models import Base, Chunk, Document, TenantRecord
from opspilot.retrieval.indexer import IngestionReport
from opspilot.services import Container, build_container
from opspilot.settings import Settings
from opspilot.tools.connectors import ConnectorTuning
from tests.support import PayloadRecorder

TEST_DATABASE_ENV = "OPSPILOT_TEST_DATABASE_URL"
MUTABLE_TABLES = (
    "agent_steps",
    "approvals",
    "audit_events",
    "idempotency_records",
    "entity_leases",
    "pii_vault",
    "agent_runs",
)
# No backoff sleeps; connector timeouts at 20% of the YAML budgets (fault-injection tests hang far longer).
TEST_TUNING = ConnectorTuning(backoff_scale=0.0, timeout_scale=0.2, seed=7)

ContainerFactory = Callable[..., Awaitable[Container]]


def run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on a private event loop in a worker thread: session-level setup must not touch the
    per-test event loops that pytest-asyncio manages."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# Every column a test can change through ingestion or a direct UPDATE: tenants, documents, chunks.
CorpusFingerprint = tuple[tuple[tuple[Any, ...], ...], ...]


@dataclass(frozen=True)
class Corpus:
    database_url: str
    sqlite_template: Path | None
    reports: dict[str, IngestionReport]
    fingerprint: CorpusFingerprint = ()  # Postgres: the corpus as loaded, to detect and undo test changes

    @property
    def is_postgres(self) -> bool:
        return self.sqlite_template is None


async def _fingerprint(db: Database) -> CorpusFingerprint:
    async with db.read_session() as session:
        tenants = await session.execute(
            select(TenantRecord.id, TenantRecord.config_hash).order_by(TenantRecord.id)
        )
        documents = await session.execute(
            select(
                Document.id,
                Document.tenant_id,
                Document.doc_id,
                Document.sha256,
                Document.status,
                Document.title,
                Document.doc_type,
                Document.department,
                Document.clearance_rank,
                Document.effective_date,
                Document.policy_family,
                Document.version_label,
            ).order_by(Document.id)
        )
        chunks = await session.execute(
            select(
                Chunk.id,
                Chunk.document_pk,
                Chunk.content_hash,
                Chunk.department,
                Chunk.clearance_rank,
                Chunk.embedder,
            ).order_by(Chunk.id)
        )
        return tuple(tuple(tuple(row) for row in result.all()) for result in (tenants, documents, chunks))


async def _ingest_corpus(settings: Settings) -> dict[str, IngestionReport]:
    container = build_container(settings, tuning=TEST_TUNING)
    await container.startup()
    try:
        reports: dict[str, IngestionReport] = {}
        for tenant in container.registry.all():
            manifest = settings.pdf_dir / tenant.tenant_id / "manifest.json"
            reports[tenant.tenant_id] = await container.indexer.ingest_manifest(manifest)
        if not await container.db.checkpoint():
            raise RuntimeError("could not flush the SQLite WAL of the corpus template")
    finally:
        await container.aclose()
    return reports


async def _load_corpus(settings: Settings, *, rebuild: bool) -> dict[str, IngestionReport]:
    if rebuild:  # disposable Postgres test database: start from an empty schema
        db = Database(settings.database_url)
        try:
            await db.init_schema()
            async with db.engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        finally:
            await db.dispose()
    return await _ingest_corpus(settings)


async def _postgres_corpus(settings: Settings) -> tuple[dict[str, IngestionReport], CorpusFingerprint]:
    reports = await _load_corpus(settings, rebuild=True)
    db = Database(settings.database_url)
    try:
        return reports, await _fingerprint(db)
    finally:
        await db.dispose()


async def _restore_corpus(settings: Settings, expected: CorpusFingerprint) -> None:
    """Postgres tests share one database: undo whatever the previous test did to the indexed corpus."""
    db = Database(settings.database_url)
    try:
        if await _fingerprint(db) == expected:
            return
        tenant_ids = [row[0] for row in expected[0]]
        document_ids = [row[0] for row in expected[1]]
        async with db.engine.begin() as conn:  # rows that tests added (chunks first: no reliance on cascades)
            await conn.execute(delete(Chunk).where(Chunk.document_pk.not_in(document_ids)))
            await conn.execute(delete(Document).where(Document.id.not_in(document_ids)))
            await conn.execute(delete(TenantRecord).where(TenantRecord.id.not_in(tenant_ids)))
    finally:
        await db.dispose()
    await _ingest_corpus(
        settings
    )  # changed / re-embedded documents: re-indexed from the unchanged source PDFs
    db = Database(settings.database_url)
    try:
        if await _fingerprint(db) != expected:
            raise RuntimeError("the shared Postgres test corpus could not be restored to its loaded state")
    finally:
        await db.dispose()


@pytest.fixture(scope="session")
def base_settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    """Deterministic settings regardless of the developer's environment or .env file."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        opspilot_env="test",
        llm_provider="mock",
        mock_llm_behavior="faithful",
        mock_llm_sleep_scale=0.0,
        connector_transport="inprocess",
        mount_mock_enterprise=True,
        enable_dev_auth=True,
        recovery_sweep_interval_s=0.0,
        reports_dir=tmp_path_factory.mktemp("reports"),
    )
    ensure_generated_data(settings)
    return settings


@pytest.fixture(scope="session")
def corpus(base_settings: Settings, tmp_path_factory: pytest.TempPathFactory) -> Corpus:
    postgres_url = os.environ.get(TEST_DATABASE_ENV)
    if postgres_url:
        reports, fingerprint = run_sync(
            _postgres_corpus(base_settings.model_copy(update={"database_url": postgres_url}))
        )
        return Corpus(postgres_url, None, reports, fingerprint)
    template = tmp_path_factory.mktemp("corpus") / "template.db"
    url = f"sqlite+aiosqlite:///{template.as_posix()}"
    reports = run_sync(_load_corpus(base_settings.model_copy(update={"database_url": url}), rebuild=False))
    return Corpus(url, template, reports)


@pytest.fixture
async def database_url(corpus: Corpus, base_settings: Settings, tmp_path: Path) -> str:
    if corpus.is_postgres:
        db = Database(corpus.database_url)
        try:
            async with db.engine.begin() as conn:
                await conn.execute(text(f"TRUNCATE {', '.join(MUTABLE_TABLES)} CASCADE"))
        finally:
            await db.dispose()
        await _restore_corpus(
            base_settings.model_copy(update={"database_url": corpus.database_url}), corpus.fingerprint
        )
        return corpus.database_url
    assert corpus.sqlite_template is not None
    target = tmp_path / "opspilot.db"
    await asyncio.to_thread(shutil.copyfile, corpus.sqlite_template, target)
    return f"sqlite+aiosqlite:///{target.as_posix()}"


@pytest.fixture
async def make_container(base_settings: Settings, database_url: str) -> AsyncIterator[ContainerFactory]:
    """Build containers on the test database. A second container over the same database (optionally sharing
    the first one's mock systems of record) simulates a restarted worker process."""
    created: list[Container] = []

    async def factory(*, settings_overrides: dict[str, Any] | None = None, **kwargs: Any) -> Container:
        settings = base_settings.model_copy(
            update={"database_url": database_url, **(settings_overrides or {})}
        )
        kwargs.setdefault("tuning", TEST_TUNING)
        built = build_container(settings, **kwargs)
        await built.startup()
        created.append(built)
        return built

    yield factory
    for built in reversed(created):
        await built.aclose()


@pytest.fixture
async def container(make_container: ContainerFactory) -> Container:
    return await make_container()


@pytest.fixture
def recorder() -> PayloadRecorder:
    return PayloadRecorder()


@pytest.fixture(scope="session")
def cases() -> dict[str, dict[str, Any]]:
    return {case["case_id"]: case for case in load_cases()}
