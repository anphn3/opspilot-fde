"""Permission-aware hybrid search: BM25 + dense vectors fused with Reciprocal Rank Fusion.

RBAC is a SQL predicate, never a post-filter: every statement that can return chunk rows carries
`tenant_id = :tenant AND department IN (:departments) AND clearance_rank <= :clearance`
(see `rbac_predicate`). Two execution backends share that predicate:

* Postgres + pgvector: HNSW cosine search and `ts_rank_cd` full-text search run in the database,
  each limited to the authorized rows (`hnsw.iterative_scan` keeps filtered ANN recall high).
* SQLite (offline/CI): authorized candidates are loaded with the same predicate and ranked in
  Python (Okapi BM25 + cosine). Identical fusion, reranking and version handling.

Dense scoring only ever compares vectors from the active embedder (`Chunk.embedder`), so an index caught
mid-migration between embedders degrades to lexical recall for the stale rows instead of mixing vector spaces.
Query embedding and reranking (which may run neural models) execute in a worker thread, off the event loop.

Results are annotated with policy-version status (current / superseded / not yet effective) from
document metadata, and every superseded clause that is retrieved is accompanied by the governing
version of the same clause (back-fill), so stale policy text never reaches the model unlabeled or
without the rule that replaced it.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import ColumnElement, Float, and_, cast, false, func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from opspilot.core.auth import AccessScope
from opspilot.core.db import Database
from opspilot.core.models import EMBEDDING_DIM, Chunk, Document
from opspilot.retrieval.bm25 import BM25
from opspilot.retrieval.embeddings import Embedder, cosine
from opspilot.retrieval.indexer import embedding_text
from opspilot.retrieval.rerank import Reranker
from opspilot.retrieval.tokenize import STOPWORDS, raw_tokens, tokenize

RRF_K = 60
CHANNELS = frozenset({"bm25", "dense"})
MAX_PINNED_CHUNKS = 16
MAX_BACKFILL_PER_CLAUSE = 2
_PIN_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{2,63}$")
_SECTION_NUMBERING = re.compile(
    r"^\s*(?:(?:section|clause|article)\s+)?(?:\d+(?:\.\d+)*[.)]?|[ivxlc]+[.)])\s+", re.I
)


def section_key(section: str) -> str:
    """Clause identity across policy versions: the heading without its numbering ('3. Refund Windows'
    and '4) Refund windows' are the same clause), case- and whitespace-insensitive."""
    return " ".join(_SECTION_NUMBERING.sub("", section or "").casefold().split())


def rbac_predicate(scope: AccessScope) -> ColumnElement[bool]:
    """The authorization filter for chunk rows. An empty department set matches nothing."""
    if not scope.departments:
        return false()
    return and_(
        Chunk.tenant_id == scope.tenant_id,
        Chunk.department.in_(sorted(scope.departments)),
        Chunk.clearance_rank <= scope.max_clearance,
    )


def document_rbac_predicate(scope: AccessScope) -> ColumnElement[bool]:
    if not scope.departments:
        return false()
    return and_(
        Document.tenant_id == scope.tenant_id,
        Document.department.in_(sorted(scope.departments)),
        Document.clearance_rank <= scope.max_clearance,
    )


@dataclass
class RetrievedChunk:
    chunk_id: str
    doc_id: str
    doc_title: str
    doc_type: str
    department: str
    clearance_rank: int
    page_number: int
    section: str
    content: str
    effective_date: date | None
    policy_family: str | None
    version_label: str | None
    rrf_score: float = 0.0
    rerank_score: float | None = None
    ranks: dict[str, int] = field(default_factory=dict)
    version_status: str = "unversioned"  # current | superseded | not_yet_effective | unversioned
    superseded_by: str | None = None
    pinned_by: str | None = None  # identifier that pinned this chunk (exact document / section match)

    @property
    def text_for_ranking(self) -> str:
        return embedding_text(self.doc_title, self.section, self.content)

    def trace(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "page": self.page_number,
            "section": self.section,
            "rrf": round(self.rrf_score, 5),
            "rerank": None if self.rerank_score is None else round(self.rerank_score, 4),
            "version_status": self.version_status,
            "pinned_by": self.pinned_by,
        }


@dataclass
class SearchResult:
    chunks: list[RetrievedChunk]
    queries: list[str]
    backend: str
    candidates_considered: int
    latency_ms: float
    version_notes: list[str] = field(default_factory=list)
    policy_conflict: bool = False
    superseded_retrieved: int = 0


def _to_retrieved(row: Chunk) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=row.id,
        doc_id=row.doc_id,
        doc_title=row.doc_title,
        doc_type=row.doc_type,
        department=row.department,
        clearance_rank=row.clearance_rank,
        page_number=row.page_number,
        section=row.section,
        content=row.content,
        effective_date=row.effective_date,
        policy_family=row.policy_family,
        version_label=row.version_label,
    )


def tsquery_for(query: str) -> str | None:
    """OR-query of plain alphanumeric terms (safe to pass to `to_tsquery`; Postgres stems them)."""
    terms = sorted({t for t in raw_tokens(query) if t.isalnum() and t not in STOPWORDS})
    return " | ".join(terms) if terms else None


class HybridRetriever:
    def __init__(
        self,
        db: Database,
        embedder: Embedder,
        reranker: Reranker | None = None,
        *,
        rrf_k: int = RRF_K,
        candidate_pool: int = 50,
        channels: Collection[str] = CHANNELS,
    ) -> None:
        """`channels` selects the ranked lists fused by RRF: both (hybrid, the default), or only `bm25` /
        only `dense` (ablations for the retrieval benchmark)."""
        selected = frozenset(channels)
        if not selected or not selected <= CHANNELS:
            raise ValueError(
                f"channels must be a non-empty subset of {sorted(CHANNELS)}, got {sorted(selected)}"
            )
        self._db = db
        self._embedder = embedder
        self._reranker = reranker
        self._rrf_k = rrf_k
        self._pool = candidate_pool
        self._channels = selected
        self._token_cache: dict[tuple[str, str], list[str]] = {}

    @property
    def embedder(self) -> Embedder:
        return self._embedder

    @property
    def reranker(self) -> Reranker | None:
        return self._reranker

    @property
    def channels(self) -> frozenset[str]:
        return self._channels

    async def _query_vectors(self, queries: Sequence[str]) -> list[list[float]]:
        if "dense" not in self._channels:
            return []
        embed = self._embedder.embed_query
        return await asyncio.to_thread(lambda: [embed(query) for query in queries])

    @property
    def backend(self) -> str:
        return "postgres-pgvector" if self._db.is_postgres else "sqlite-python"

    async def search(
        self,
        scope: AccessScope,
        queries: Sequence[str],
        *,
        top_k: int,
        doc_types: Sequence[str] | None = None,
        as_of: date | None = None,
        pin_identifiers: Sequence[str] = (),
        backfill_versions: bool = True,
    ) -> SearchResult:
        """Hybrid search inside `scope`. `pin_identifiers` (exact record ids such as an invoice number
        or service name taken from the plan) additionally pull in every authorized chunk whose document
        title or section heading names that identifier - reconciliation needs the whole invoice, not the
        top-k fragments of it."""
        started = time.perf_counter()
        cleaned = [q.strip() for q in queries if q and q.strip()]
        if not cleaned or not scope.departments:
            return SearchResult([], cleaned, self.backend, 0, 0.0)
        # Embedded before the session opens: no transaction stays open across model inference.
        vectors = await self._query_vectors(cleaned)
        async with self._db.read_session() as session:
            ranked, considered = await self._ranked(session, scope, cleaned, vectors, top_k, doc_types, None)
            pinned = await self._pinned(session, scope, pin_identifiers, doc_types)
            pinned_ids = {chunk.chunk_id for chunk in pinned}
            chunks = pinned + [chunk for chunk in ranked if chunk.chunk_id not in pinned_ids]
            notes, conflict, current = await self._annotate_versions(session, scope, chunks, as_of)
            if backfill_versions:
                chunks = await self._backfill_current_versions(
                    session, scope, cleaned, vectors, chunks, current, notes
                )
        superseded = sum(1 for chunk in chunks if chunk.version_status == "superseded")
        return SearchResult(
            chunks=chunks,
            queries=cleaned,
            backend=self.backend,
            candidates_considered=considered,
            latency_ms=(time.perf_counter() - started) * 1000,
            version_notes=notes,
            policy_conflict=conflict,
            superseded_retrieved=superseded,
        )

    async def fetch_chunks(self, scope: AccessScope, chunk_ids: Sequence[str]) -> list[RetrievedChunk]:
        """Reload chunks by id *with the RBAC predicate* (used when resuming a checkpointed run)."""
        if not chunk_ids or not scope.departments:
            return []
        async with self._db.read_session() as session:
            rows = (
                (
                    await session.execute(
                        select(Chunk).where(rbac_predicate(scope), Chunk.id.in_(list(chunk_ids)))
                    )
                )
                .scalars()
                .all()
            )
        by_id = {row.id: _to_retrieved(row) for row in rows}
        return [by_id[chunk_id] for chunk_id in chunk_ids if chunk_id in by_id]

    async def _pinned(
        self,
        session: AsyncSession,
        scope: AccessScope,
        identifiers: Sequence[str],
        doc_types: Sequence[str] | None,
    ) -> list[RetrievedChunk]:
        safe = sorted({ident.strip() for ident in identifiers if ident and _PIN_SAFE.match(ident.strip())})
        if not safe:
            return []
        filters: list[ColumnElement[bool]] = [rbac_predicate(scope)]
        if doc_types:
            filters.append(Chunk.doc_type.in_(list(doc_types)))
        pinned: list[RetrievedChunk] = []
        seen: set[str] = set()
        for ident in safe:
            pattern = f"%{ident.lower()}%"  # _PIN_SAFE excludes LIKE wildcards (% and _)
            rows = (
                (
                    await session.execute(
                        select(Chunk)
                        .where(
                            *filters,
                            (func.lower(Chunk.doc_title).like(pattern))
                            | (func.lower(Chunk.section).like(pattern)),
                        )
                        .order_by(Chunk.doc_id, Chunk.chunk_index)
                        .limit(MAX_PINNED_CHUNKS)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                if row.id in seen or len(pinned) >= MAX_PINNED_CHUNKS:
                    continue
                seen.add(row.id)
                item = _to_retrieved(row)
                item.pinned_by = ident
                pinned.append(item)
        return pinned

    # ---- ranking ------------------------------------------------------------------------------------
    async def _ranked(
        self,
        session: AsyncSession,
        scope: AccessScope,
        queries: Sequence[str],
        vectors: Sequence[list[float]],
        top_k: int,
        doc_types: Sequence[str] | None,
        doc_ids: Sequence[str] | None,
    ) -> tuple[list[RetrievedChunk], int]:
        filters: list[ColumnElement[bool]] = [rbac_predicate(scope)]
        if doc_types:
            filters.append(Chunk.doc_type.in_(list(doc_types)))
        if doc_ids:
            filters.append(Chunk.doc_id.in_(list(doc_ids)))
        if self._db.is_postgres:
            ranked_lists, considered = await self._postgres_rank_lists(session, filters, queries, vectors)
        else:
            ranked_lists, considered, rows = await self._python_rank_lists(session, filters, queries, vectors)
        fused: dict[str, float] = defaultdict(float)
        ranks: dict[str, dict[str, int]] = defaultdict(dict)
        for list_name, ordered_ids in ranked_lists.items():
            for position, chunk_id in enumerate(ordered_ids[: self._pool], start=1):
                fused[chunk_id] += 1.0 / (self._rrf_k + position)
                ranks[chunk_id].setdefault(list_name, position)
        if not fused:
            return [], considered
        pool_ids = sorted(fused, key=lambda cid: -fused[cid])[: self._pool]
        if self._db.is_postgres:
            loaded = (
                (await session.execute(select(Chunk).where(*filters, Chunk.id.in_(pool_ids)))).scalars().all()
            )
            row_map = {row.id: row for row in loaded}
        else:
            row_map = {row.id: row for row in rows if row.id in fused}
        candidates: list[RetrievedChunk] = []
        for chunk_id in pool_ids:
            row = row_map.get(chunk_id)
            if row is None:  # defense in depth: never surface a row the scoped reload did not return
                continue
            item = _to_retrieved(row)
            item.rrf_score = fused[chunk_id]
            item.ranks = ranks[chunk_id]
            candidates.append(item)
        if self._reranker is not None and candidates:
            candidates = await asyncio.to_thread(self._reranker.rerank, " ".join(queries), candidates)
        return candidates[:top_k], considered

    def _tokens(self, row: Chunk) -> list[str]:
        key = (row.id, row.content_hash)
        cached = self._token_cache.get(key)
        if cached is None:
            if len(self._token_cache) > 100_000:
                self._token_cache.clear()
            cached = tokenize(embedding_text(row.doc_title, row.section, row.content))
            self._token_cache[key] = cached
        return cached

    async def _python_rank_lists(
        self,
        session: AsyncSession,
        filters: list[ColumnElement[bool]],
        queries: Sequence[str],
        vectors: Sequence[list[float]],
    ) -> tuple[dict[str, list[str]], int, list[Chunk]]:
        rows = list((await session.execute(select(Chunk).where(*filters))).scalars().all())
        if not rows:
            return {}, 0, []
        lists: dict[str, list[str]] = {}
        if "bm25" in self._channels:
            bm25 = BM25([self._tokens(row) for row in rows])
            for index, query in enumerate(queries):
                lexical = bm25.scores(tokenize(query))
                ordered = sorted(range(len(rows)), key=lambda i: -lexical[i])
                lists[f"bm25:{index}"] = [rows[i].id for i in ordered if lexical[i] > 0]
        space = [row for row in rows if row.embedder == self._embedder.name]
        for index, query_vector in enumerate(vectors):
            dense = [cosine(query_vector, row.embedding) for row in space]
            ordered = sorted(range(len(space)), key=lambda i: -dense[i])
            lists[f"dense:{index}"] = [space[i].id for i in ordered if dense[i] > 0]
        return lists, len(rows), rows

    async def _postgres_rank_lists(
        self,
        session: AsyncSession,
        filters: list[ColumnElement[bool]],
        queries: Sequence[str],
        vectors: Sequence[list[float]],
    ) -> tuple[dict[str, list[str]], int]:
        await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
        considered = int(
            (await session.execute(select(func.count()).select_from(Chunk).where(*filters))).scalar_one()
        )
        english: ColumnElement[Any] = literal_column("'english'::regconfig")
        document = func.to_tsvector(english, Chunk.content)
        lists: dict[str, list[str]] = {}
        for index, query_vector in enumerate(vectors):
            distance = Chunk.embedding.op("<=>", return_type=Float)(cast(query_vector, Vector(EMBEDDING_DIM)))
            dense_rows = await session.execute(
                select(Chunk.id)
                .where(*filters, Chunk.embedder == self._embedder.name)
                .order_by(distance)
                .limit(self._pool)
            )
            lists[f"dense:{index}"] = [row[0] for row in dense_rows]
        for index, query in enumerate(queries):
            tsq = tsquery_for(query) if "bm25" in self._channels else None
            if tsq:
                ts_query = func.to_tsquery(english, tsq)
                lexical_rows = await session.execute(
                    select(Chunk.id)
                    .where(*filters, document.op("@@")(ts_query))
                    .order_by(func.ts_rank_cd(document, ts_query).desc())
                    .limit(self._pool)
                )
                lists[f"bm25:{index}"] = [row[0] for row in lexical_rows]
        return lists, considered

    # ---- policy versions ------------------------------------------------------------------------------
    async def _annotate_versions(
        self, session: AsyncSession, scope: AccessScope, chunks: list[RetrievedChunk], as_of: date | None
    ) -> tuple[list[str], bool, dict[str, str]]:
        """Label each versioned chunk; returns (notes, unresolved_conflict, current doc per family)."""
        families = sorted({chunk.policy_family for chunk in chunks if chunk.policy_family})
        if not families:
            return [], False, {}
        rows = (
            await session.execute(
                select(
                    Document.doc_id, Document.policy_family, Document.effective_date, Document.version_label
                ).where(
                    document_rbac_predicate(scope),
                    Document.status == "indexed",
                    Document.policy_family.in_(families),
                )
            )
        ).all()
        notes: list[str] = []
        conflict = False
        current_by_family: dict[str, str] = {}
        for family in families:
            versions = [row for row in rows if row.policy_family == family]
            effective = [
                v
                for v in versions
                if v.effective_date is not None and (as_of is None or v.effective_date <= as_of)
            ]
            latest = max((v.effective_date for v in effective), default=None)
            current_rows = [v for v in effective if v.effective_date == latest]
            ambiguous = len(versions) > 1 and (
                len(current_rows) != 1 or any(v.effective_date is None for v in versions)
            )
            current = current_rows[0].doc_id if len(current_rows) == 1 else None
            if current is not None:
                current_by_family[family] = current
            retrieved_versions = {chunk.doc_id for chunk in chunks if chunk.policy_family == family}
            if ambiguous and len(retrieved_versions) > 1:
                conflict = True
                notes.append(
                    f"{family}: {len(retrieved_versions)} versions retrieved and effective dates do not resolve precedence"
                )
            for chunk in chunks:
                if chunk.policy_family != family:
                    continue
                if chunk.effective_date is not None and as_of is not None and chunk.effective_date > as_of:
                    chunk.version_status = "not_yet_effective"
                elif current is not None and chunk.doc_id == current:
                    chunk.version_status = "current"
                elif current is not None:
                    chunk.version_status = "superseded"
                    chunk.superseded_by = current
            if current is not None and len(retrieved_versions) > 1:
                notes.append(
                    f"{family}: {current} is the version in effect as of {as_of}; older versions marked superseded"
                )
        return notes, conflict, current_by_family

    async def _backfill_current_versions(
        self,
        session: AsyncSession,
        scope: AccessScope,
        queries: Sequence[str],
        vectors: Sequence[list[float]],
        chunks: list[RetrievedChunk],
        current_by_family: dict[str, str],
        notes: list[str],
    ) -> list[RetrievedChunk]:
        """Superseded text never travels alone: for every superseded chunk, add the governing
        version's chunk for the *same clause* (matched on the section heading without its numbering),
        so the model always sees the rule that actually applies next to the one it replaced."""
        present_clauses = {(chunk.doc_id, section_key(chunk.section)) for chunk in chunks}
        wanted: dict[str, set[str]] = defaultdict(set)
        for chunk in chunks:
            if chunk.version_status != "superseded":
                continue
            current = current_by_family.get(chunk.policy_family or "")
            key = section_key(chunk.section)
            if current is not None and key and (current, key) not in present_clauses:
                wanted[current].add(key)
        if not wanted:
            return chunks
        rows = (
            (
                await session.execute(
                    select(Chunk)
                    .where(rbac_predicate(scope), Chunk.doc_id.in_(sorted(wanted)))
                    .order_by(Chunk.doc_id, Chunk.chunk_index)
                )
            )
            .scalars()
            .all()
        )
        known = {chunk.chunk_id for chunk in chunks}
        added: list[RetrievedChunk] = []
        per_clause: dict[tuple[str, str], int] = defaultdict(int)
        for row in rows:
            clause = (row.doc_id, section_key(row.section))
            if (
                clause[1] not in wanted[row.doc_id]
                or row.id in known
                or per_clause[clause] >= MAX_BACKFILL_PER_CLAUSE
            ):
                continue
            per_clause[clause] += 1
            item = _to_retrieved(row)
            item.version_status = "current"
            added.append(item)
        unmatched = sorted(doc_id for doc_id in wanted if not any(item.doc_id == doc_id for item in added))
        present_docs = {chunk.doc_id for chunk in chunks}
        missing_docs = [doc_id for doc_id in unmatched if doc_id not in present_docs]
        if missing_docs:  # no clause-level counterpart (e.g. restructured policy): best-ranked chunks instead
            extra, _ = await self._ranked(session, scope, queries, vectors, 2, None, missing_docs)
            for item in extra:
                if item.chunk_id not in known:
                    item.version_status = "current"
                    added.append(item)
        if added:
            clauses = sorted({f"{item.doc_id}:{item.section}" for item in added})
            notes.append(f"back-filled governing clause(s) {', '.join(clauses)} alongside superseded text")
        return chunks + added
