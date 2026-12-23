"""Async database access for two deployment modes behind one interface.

* Postgres + pgvector (production / docker compose): HNSW cosine index, GIN full-text index.
* Async SQLite (offline tests / CI): WAL journal + `BEGIN IMMEDIATE` so concurrent writers serialize
  instead of failing with snapshot conflicts; retrieval ranking falls back to Python BM25 + cosine.

Rule for callers: keep transactions short and never hold one open across an LLM or HTTP call.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast

from sqlalchemy import CursorResult, Insert, Result, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from opspilot.core.models import LEGACY_EMBEDDER, Base

logger = logging.getLogger(__name__)

READ_ONLY_OPTION = "opspilot_read_only"

POSTGRES_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops)",
    # Full-text index over the lexical document of `retrieval.search.fts_document()` (title, section, content;
    # the expression must stay identical for the planner to use it). Replaces the content-only `ix_chunks_fts`.
    "DROP INDEX IF EXISTS ix_chunks_fts",
    "CREATE INDEX IF NOT EXISTS ix_chunks_fts_doc ON chunks USING gin "
    "(to_tsvector('english'::regconfig, doc_title || ' ' || section || ' ' || content))",
)

# Additive columns for databases created by an older schema (`create_all` never alters an existing table).
# (table, column, column DDL); existing rows take the DEFAULT, which describes how they were produced.
COLUMN_UPGRADES: tuple[tuple[str, str, str], ...] = (
    ("chunks", "embedder", f"VARCHAR(120) NOT NULL DEFAULT '{LEGACY_EMBEDDER}'"),
    ("agent_runs", "total_cache_read_tokens", "INTEGER NOT NULL DEFAULT '0'"),
    ("agent_runs", "total_cache_creation_tokens", "INTEGER NOT NULL DEFAULT '0'"),
    ("agent_steps", "cache_read_tokens", "INTEGER NOT NULL DEFAULT '0'"),
    ("agent_steps", "cache_creation_tokens", "INTEGER NOT NULL DEFAULT '0'"),
    ("agent_steps", "seal", "VARCHAR(64)"),
    ("agent_runs", "last_seal", "VARCHAR(64)"),
)


class Database:
    def __init__(self, url: str, *, echo: bool = False) -> None:
        self.url = url
        parsed = make_url(url)
        self.backend = parsed.get_backend_name()
        kwargs: dict[str, Any] = {"echo": echo, "future": True}
        if self.backend == "sqlite":
            kwargs["connect_args"] = {"timeout": 60}
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 40
            kwargs["pool_timeout"] = 60
        else:
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 20
            kwargs["pool_pre_ping"] = True
        self.engine: AsyncEngine = create_async_engine(url, **kwargs)
        if self.backend == "sqlite":
            _install_sqlite_hooks(self.engine)
        elif self.backend == "postgresql":
            _install_postgres_hooks(self.engine)
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)

    @property
    def is_postgres(self) -> bool:
        return self.backend == "postgresql"

    @property
    def is_sqlite(self) -> bool:
        return self.backend == "sqlite"

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A session with an open transaction that commits on success and rolls back on error."""
        async with self.sessionmaker() as session, session.begin():
            yield session

    @asynccontextmanager
    async def read_session(self) -> AsyncIterator[AsyncSession]:
        """Read-only unit of work. Loaded objects stay readable after exit (closed, not expired);
        on SQLite it opens a deferred transaction so readers never queue behind the writer lock."""
        async with self.sessionmaker() as session:
            await session.connection(execution_options={READ_ONLY_OPTION: True})
            yield session

    async def init_schema(self) -> None:
        if self.is_postgres:
            async with self.engine.begin() as conn:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            # Connections opened before the extension existed lack the vector codec.
            await self.engine.dispose()
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for table, column, ddl in COLUMN_UPGRADES:
                if self.is_postgres:
                    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}"))
                else:
                    columns = {row[1] for row in await conn.execute(text(f"PRAGMA table_info({table})"))}
                    if column not in columns:
                        await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            if self.is_postgres:
                for statement in POSTGRES_DDL:
                    await conn.execute(text(statement))

    def insert_ignore(
        self, model: type[Base], values: dict[str, Any], conflict_columns: Sequence[str]
    ) -> Insert:
        """`INSERT ... ON CONFLICT DO NOTHING` for either backend (rowcount tells whether it inserted)."""
        if self.is_postgres:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            return (
                pg_insert(model)
                .values(**values)
                .on_conflict_do_nothing(index_elements=list(conflict_columns))
            )
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return (
            sqlite_insert(model)
            .values(**values)
            .on_conflict_do_nothing(index_elements=list(conflict_columns))
        )

    async def checkpoint(self) -> bool:
        """Flush the SQLite WAL into the main file (so the .db file alone is a complete copy).

        A checkpoint cannot run inside a transaction, and every SQLAlchemy-level execute starts one
        (the `begin` hook issues BEGIN IMMEDIATE), so the PRAGMA goes straight to the driver connection,
        which runs in autocommit mode. Returns False when readers kept the WAL from being fully flushed."""
        if not self.is_sqlite:
            return True
        async with self.engine.connect() as conn:
            raw = await conn.get_raw_connection()
            driver = raw.driver_connection
            if driver is None:  # pragma: no cover - only after the pool invalidated the connection
                raise RuntimeError("SQLite connection is not available for a WAL checkpoint")
            cursor = await driver.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            busy, _, _ = await cursor.fetchone()
            await cursor.close()
        return not busy

    async def dispose(self) -> None:
        await self.engine.dispose()


def _install_sqlite_hooks(engine: AsyncEngine) -> None:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        # Take over transaction control from the driver so we can issue BEGIN IMMEDIATE ourselves.
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=60000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    @event.listens_for(sync_engine, "begin")
    def _on_begin(conn: Any) -> None:
        # Writers acquire the write lock up front: concurrent writers queue on busy_timeout instead
        # of hitting SQLITE_BUSY_SNAPSHOT mid-transaction (which busy_timeout cannot resolve).
        # Read-only sessions take a plain deferred snapshot (WAL readers never block writers).
        if conn.get_execution_options().get(READ_ONLY_OPTION):
            conn.exec_driver_sql("BEGIN")
        else:
            conn.exec_driver_sql("BEGIN IMMEDIATE")


def _install_postgres_hooks(engine: AsyncEngine) -> None:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        # pgvector's SQLAlchemy type sends/receives the text form '[1,2,3]'; teach asyncpg to pass it
        # through as text. Skipped silently until `CREATE EXTENSION vector` has run.
        async def _register(conn: Any) -> None:
            exists = await conn.fetchval("SELECT 1 FROM pg_type WHERE typname = 'vector'")
            if exists:
                await conn.set_type_codec("vector", encoder=str, decoder=str, schema="public", format="text")

        try:
            dbapi_connection.run_async(_register)
        except Exception:  # pragma: no cover - depends on server state
            logger.warning("could not register pgvector text codec", exc_info=True)


def sqlite_url_for(path: str) -> str:
    return f"sqlite+aiosqlite:///{path}"


def rowcount(result: Result[Any]) -> int:
    """Rows matched by an INSERT/UPDATE/DELETE (the compare-and-swap primitive). DML statements
    executed through a session return a CursorResult at runtime; the static type is the generic Result."""
    return cast(CursorResult[Any], result).rowcount
