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

The final top-k is diversified: a document gets at most `max_chunks_per_doc` slots while other authorized
documents still have candidates (a soft cap - held-back chunks fill any slots left over), so one document
stuffed with the query's keywords cannot crowd every other source out of the context window.

Results are annotated with policy-version status (current / superseded / not yet effective) from
document metadata, and every superseded clause that is retrieved is accompanied by the governing
version of the same clause (back-fill), so stale policy text never reaches the model unlabeled or
without the rule that replaced it. A versioned policy that ranks just below the cut while its version in
effect is absent from the results - crowded out, e.g. by several keyword-stuffed documents - gets that
version's best chunk back-filled too: a policy question is never answered without the governing policy.

Rules refer to each other ("within the refund window", "requires the approver named in section 2"), so a decision
made under one clause needs the others. With `whole_policy_max_tokens`, the version in effect of every policy that
was retrieved is read whole when it is short enough, instead of as whichever clauses ranked best.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    ColumnElement,
    Float,
    Select,
    TextClause,
    and_,
    cast,
    false,
    func,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession

from opspilot.core.auth import AccessScope
from opspilot.core.config import DEFAULT_MAX_CHUNKS_PER_DOC
from opspilot.core.db import Database
from opspilot.core.models import EMBEDDING_DIM, Chunk, Document
from opspilot.retrieval.bm25 import BM25
from opspilot.retrieval.embeddings import Embedder, cosine
from opspilot.retrieval.indexer import embedding_text
from opspilot.retrieval.rerank import Reranker
from opspilot.retrieval.tokenize import STOPWORDS, identifier_parts, raw_tokens, tokenize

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
    # doc_id -> chunks that ranked inside the top-k but gave way to other documents under the per-document cap
    held_back: dict[str, int] = field(default_factory=dict)


@dataclass
class _Ranking:
    selected: list[RetrievedChunk]  # the diversified top-k
    reserve: list[RetrievedChunk]  # the next top-k below the cut, under the same diversity rule
    considered: int
    held_back: dict[str, int]


def diversify(
    ranked: Sequence[RetrievedChunk], top_k: int, max_per_doc: int | None
) -> tuple[list[RetrievedChunk], dict[str, int]]:
    """The first `top_k` of `ranked`, rank order kept, with at most `max_per_doc` chunks from any one
    document (`None` disables the cap).

    The cap is soft: a chunk over the cap is held back, not dropped, and when the other documents run out of
    candidates the best held-back chunks fill the remaining slots, so a query only one document can answer
    still gets `top_k` chunks of it. What the cap takes away is the power of a single source - one
    keyword-stuffed PDF - to push every other source out of the context window.

    Returns the selection and, per document, how many of its chunks inside the uncapped top-k were held back.
    """
    window = list(ranked[:top_k])
    if max_per_doc is None:
        return window, {}
    picked: list[RetrievedChunk] = []
    held: list[RetrievedChunk] = []
    per_doc: Counter[str] = Counter()
    for chunk in ranked:
        if len(picked) == top_k:
            break
        if per_doc[chunk.doc_id] < max_per_doc:
            per_doc[chunk.doc_id] += 1
            picked.append(chunk)
        else:
            held.append(chunk)
    selected = picked + held[: top_k - len(picked)]
    kept = {chunk.chunk_id for chunk in selected}
    displaced = Counter(chunk.doc_id for chunk in window if chunk.chunk_id not in kept)
    return selected, dict(sorted(displaced.items()))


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


# The lexical document on Postgres is the same text the SQLite path feeds to BM25 (`embedding_text`: title,
# section heading, content), so identifiers that live only in a heading (`TCK-4502 - ...`) are findable on
# both backends. The separator is an inline literal, not a bound parameter: the expression must match the GIN
# index (`ix_chunks_fts_doc` in core/db.py) for the planner to use it.
FTS_CONFIG = "english"


def fts_document() -> ColumnElement[Any]:
    sep: ColumnElement[Any] = literal_column("' '")
    english: ColumnElement[Any] = literal_column(f"'{FTS_CONFIG}'::regconfig")
    return func.to_tsvector(
        english, Chunk.doc_title.op("||")(sep).op("||")(Chunk.section).op("||")(sep).op("||")(Chunk.content)
    )


# pgvector >= 0.8: keep scanning the HNSW graph until enough rows pass the RBAC filter (filtered-ANN recall).
HNSW_ITERATIVE_SCAN: TextClause = text("SET LOCAL hnsw.iterative_scan = relaxed_order")


def dense_statement(
    filters: Sequence[ColumnElement[bool]], query_vector: Sequence[float], embedder: str, limit: int
) -> Select[Any]:
    """Postgres dense candidates: cosine distance (`<=>`) over the authorized rows of one embedding space."""
    distance = Chunk.embedding.op("<=>", return_type=Float)(cast(list(query_vector), Vector(EMBEDDING_DIM)))
    return select(Chunk.id).where(*filters, Chunk.embedder == embedder).order_by(distance).limit(limit)


@dataclass(frozen=True)
class LexicalQuery:
    """What the Postgres lexical channel matches: plain words for `to_tsquery`, OR-ed (Postgres stems them), and
    compound identifiers (`TCK-4502`, `VINV-3307`, `ledger-service`) for `phraseto_tsquery`, so that Postgres' own
    parser splits them exactly as `to_tsvector` did at index time - it reads `TCK-4502` as the word `tck`
    followed by the signed integer `-4502`, which no hand-built term reproduces."""

    terms: str | None
    identifiers: tuple[str, ...] = ()


def lexical_query(query: str) -> LexicalQuery | None:
    """`None` when nothing searchable is left (stopwords only): no lexical channel rather than an empty query.
    Terms are single alphanumeric words, so user text can never inject tsquery operators through `to_tsquery`;
    identifiers travel as bound parameters to `phraseto_tsquery`, which reads its input as plain text."""
    words: set[str] = set()
    identifiers: set[str] = set()
    for token in raw_tokens(query):
        if token.isalnum():
            if token not in STOPWORDS:
                words.add(token)
        elif any(part.isalnum() and part not in STOPWORDS for part in identifier_parts(token)):
            identifiers.add(token)
    if not words and not identifiers:
        return None
    return LexicalQuery(" | ".join(sorted(words)) or None, tuple(sorted(identifiers)))


def _or_tsqueries(parts: Sequence[ColumnElement[Any]]) -> ColumnElement[Any]:
    combined = parts[0]
    for part in parts[1:]:
        combined = combined.op("||")(part)  # tsquery || tsquery: OR
    return combined


def _identifier_tsquery(english: ColumnElement[Any], identifier: str) -> ColumnElement[Any]:
    """Postgres' default parser classifies all-alpha hyphenated words (`variance-tolerance`) as `asciihword`,
    so `phraseto_tsquery('variance-tolerance')` requires the literal hyphenated lexeme and misses space-separated
    headings like `"3. Variance Tolerance"`. OR-ing the space-joined parts emits `'varianc' <-> 'toler'`, which
    matches both forms while keeping alphanumeric IDs (`TCK-4502`) parsed natively."""
    exact = func.phraseto_tsquery(english, identifier)
    parts = identifier_parts(identifier)
    if parts and all(part.isalpha() for part in parts):
        spaced = " ".join(parts)
        if spaced != identifier:
            return exact.op("||")(func.phraseto_tsquery(english, spaced))
    return exact


def ts_query(query: LexicalQuery) -> ColumnElement[Any]:
    english: ColumnElement[Any] = literal_column(f"'{FTS_CONFIG}'::regconfig")
    parts: list[ColumnElement[Any]] = [func.to_tsquery(english, query.terms)] if query.terms else []
    parts += [_identifier_tsquery(english, identifier) for identifier in query.identifiers]
    return _or_tsqueries(parts)


def lexical_statement(filters: Sequence[ColumnElement[bool]], query: LexicalQuery, limit: int) -> Select[Any]:
    """Postgres lexical candidates: full-text match over `fts_document()`, ranked by length-normalized
    `ts_rank_cd` (flag 1: divide by `1 + log(length)`). Because Postgres `ts_rank_cd` has no corpus IDF,
    compound identifiers / hyphenated phrases (e.g. `VINV-5120`, `ledger-service`, `variance-tolerance`)
    receive an explicit specificity boost so rare identifiers are not drowned out by repeated generic words."""
    document = fts_document()
    tsq = ts_query(query)
    rank: ColumnElement[Any] = func.ts_rank_cd(document, tsq, 1)
    if query.terms and query.identifiers:
        english: ColumnElement[Any] = literal_column(f"'{FTS_CONFIG}'::regconfig")
        id_tsq = _or_tsqueries([_identifier_tsquery(english, ident) for ident in query.identifiers])
        rank = rank + func.ts_rank_cd(document, id_tsq, 1) * 4.0
    return select(Chunk.id).where(*filters, document.op("@@")(tsq)).order_by(rank.desc()).limit(limit)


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
        max_chunks_per_doc: int | None = DEFAULT_MAX_CHUNKS_PER_DOC,
        whole_policy_max_tokens: int = 0,
    ) -> SearchResult:
        """Hybrid search inside `scope`. `pin_identifiers` (exact record ids such as an invoice number
        or service name taken from the plan) additionally pull in every authorized chunk whose document
        title or section heading names that identifier - reconciliation needs the whole invoice, not the
        top-k fragments of it. Pinned chunks are exempt from the diversity cap `max_chunks_per_doc` (see
        `diversify`; `None` disables it). `whole_policy_max_tokens` reads retrieved policies whole up to that
        length (0: clauses as they rank)."""
        if max_chunks_per_doc is not None and max_chunks_per_doc < 1:
            raise ValueError(f"max_chunks_per_doc must be >= 1 or None, got {max_chunks_per_doc}")
        started = time.perf_counter()
        cleaned = [q.strip() for q in queries if q and q.strip()]
        if not cleaned or not scope.departments:
            return SearchResult([], cleaned, self.backend, 0, 0.0)
        # Embedded before the session opens: no transaction stays open across model inference.
        vectors = await self._query_vectors(cleaned)
        async with self._db.read_session() as session:
            pinned = await self._pinned(session, scope, pin_identifiers, doc_types)
            pinned_ids = {chunk.chunk_id for chunk in pinned}
            ranking = await self._ranked(
                session,
                scope,
                cleaned,
                vectors,
                top_k,
                doc_types,
                None,
                max_per_doc=max_chunks_per_doc,
                exclude_chunk_ids=pinned_ids,
            )
            chunks = pinned + list(ranking.selected)
            reserve = list(ranking.reserve)
            notes, conflict, current = await self._annotate_versions(
                session,
                scope,
                chunks,
                as_of,
                also_resolve={c.policy_family for c in reserve if c.policy_family}
                if backfill_versions
                else (),
            )
            if backfill_versions:
                chunks = await self._backfill_current_versions(
                    session, scope, cleaned, vectors, chunks, current, notes, reserve
                )
            if whole_policy_max_tokens:
                chunks += await self._rest_of_policies(
                    session, scope, chunks, set(current.values()), whole_policy_max_tokens, notes
                )
        superseded = sum(1 for chunk in chunks if chunk.version_status == "superseded")
        return SearchResult(
            chunks=chunks,
            queries=cleaned,
            backend=self.backend,
            candidates_considered=ranking.considered,
            latency_ms=(time.perf_counter() - started) * 1000,
            version_notes=notes,
            policy_conflict=conflict,
            superseded_retrieved=superseded,
            held_back=ranking.held_back,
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

    async def policy_clauses_containing(
        self, scope: AccessScope, phrases: Sequence[str], as_of: date
    ) -> list[RetrievedChunk]:
        """Clauses of the policy versions in effect that contain one of `phrases` literally, in reading order."""
        if not phrases or not scope.departments:
            return []
        async with self._db.read_session() as session:
            rows = await session.execute(
                select(Chunk)
                .where(
                    rbac_predicate(scope),
                    Chunk.policy_family.is_not(None),
                    or_(*(Chunk.content.contains(phrase, autoescape=True) for phrase in phrases)),
                )
                .order_by(Chunk.doc_id, Chunk.chunk_index)
            )
            chunks = [_to_retrieved(row) for row in rows.scalars().all()]
            await self._annotate_versions(session, scope, chunks, as_of)
        return [chunk for chunk in chunks if chunk.version_status == "current"]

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
        *,
        max_per_doc: int | None = None,
        exclude_chunk_ids: Collection[str] = (),
    ) -> _Ranking:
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
            return _Ranking([], [], considered, {})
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
            candidates = await asyncio.to_thread(self._reranker.rerank_queries, queries, candidates)
        if exclude_chunk_ids:
            excluded = set(exclude_chunk_ids)
            candidates = [chunk for chunk in candidates if chunk.chunk_id not in excluded]
        selected, held_back = diversify(candidates, top_k, max_per_doc)
        # Same rule over twice the window: its first top_k is exactly `selected` (picks are made in rank order).
        extended, _ = diversify(candidates, 2 * top_k, max_per_doc)
        return _Ranking(selected, extended[top_k:], considered, held_back)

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
        await session.execute(HNSW_ITERATIVE_SCAN)
        considered = int(
            (await session.execute(select(func.count()).select_from(Chunk).where(*filters))).scalar_one()
        )
        lists: dict[str, list[str]] = {}
        for index, query_vector in enumerate(vectors):
            rows = await session.execute(
                dense_statement(filters, query_vector, self._embedder.name, self._pool)
            )
            lists[f"dense:{index}"] = [row[0] for row in rows]
        for index, query in enumerate(queries):
            lexical = lexical_query(query) if "bm25" in self._channels else None
            if lexical is not None:
                rows = await session.execute(lexical_statement(filters, lexical, self._pool))
                lists[f"bm25:{index}"] = [row[0] for row in rows]
        return lists, considered

    # ---- policy versions ------------------------------------------------------------------------------
    async def _annotate_versions(
        self,
        session: AsyncSession,
        scope: AccessScope,
        chunks: list[RetrievedChunk],
        as_of: date | None,
        *,
        also_resolve: Collection[str] = (),
    ) -> tuple[list[str], bool, dict[str, str]]:
        """Label each versioned chunk; returns (notes, unresolved_conflict, current doc per family).
        `also_resolve` adds families whose version in effect is wanted without any of their chunks in `chunks`."""
        families = sorted(
            {chunk.policy_family for chunk in chunks if chunk.policy_family} | set(also_resolve)
        )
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
        reserve: Sequence[RetrievedChunk] = (),
    ) -> list[RetrievedChunk]:
        """Superseded text never travels alone: for every superseded chunk, add the governing
        version's chunk for the *same clause* (matched on the section heading without its numbering),
        so the model always sees the rule that actually applies next to the one it replaced.

        And a policy is never crowded out: a versioned family with a chunk in `reserve` (the next top-k
        below the cut) whose version in effect has no chunk in the results gets that version's best-ranked
        chunk added - the model never answers from text that outranked the policy (say, several third-party
        documents stuffed with its keywords) without the policy itself."""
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
            return chunks + await self._backfill_crowded_out(
                session, scope, queries, vectors, chunks, current_by_family, notes, reserve
            )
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
            extra = (await self._ranked(session, scope, queries, vectors, 2, None, missing_docs)).selected
            for item in extra:
                if item.chunk_id not in known:
                    item.version_status = "current"
                    added.append(item)
        if added:
            clauses = sorted({f"{item.doc_id}:{item.section}" for item in added})
            notes.append(f"back-filled governing clause(s) {', '.join(clauses)} alongside superseded text")
        chunks = chunks + added
        return chunks + await self._backfill_crowded_out(
            session, scope, queries, vectors, chunks, current_by_family, notes, reserve
        )

    async def _rest_of_policies(
        self,
        session: AsyncSession,
        scope: AccessScope,
        chunks: list[RetrievedChunk],
        in_effect: Collection[str],
        max_tokens: int,
        notes: list[str],
    ) -> list[RetrievedChunk]:
        """The clauses still missing from each retrieved policy version in effect, when the whole document fits."""
        known = {chunk.chunk_id for chunk in chunks}
        retrieved = sorted({chunk.doc_id for chunk in chunks} & set(in_effect))
        added: list[RetrievedChunk] = []
        for doc_id in retrieved:
            rows = (
                (
                    await session.execute(
                        select(Chunk)
                        .where(rbac_predicate(scope), Chunk.doc_id == doc_id)
                        .order_by(Chunk.chunk_index)
                    )
                )
                .scalars()
                .all()
            )
            missing = [row for row in rows if row.id not in known]
            if not missing or sum(row.token_count for row in rows) > max_tokens:
                continue
            for row in missing:
                item = _to_retrieved(row)
                item.version_status = "current"
                added.append(item)
            notes.append(f"{doc_id}: the policy in effect is included in full")
        return added

    async def _backfill_crowded_out(
        self,
        session: AsyncSession,
        scope: AccessScope,
        queries: Sequence[str],
        vectors: Sequence[list[float]],
        chunks: list[RetrievedChunk],
        current_by_family: dict[str, str],
        notes: list[str],
        reserve: Sequence[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        present_docs = {chunk.doc_id for chunk in chunks}
        known = {chunk.chunk_id for chunk in chunks}
        added: list[RetrievedChunk] = []
        for family in sorted({chunk.policy_family for chunk in reserve if chunk.policy_family}):
            current = current_by_family.get(family)
            if current is None or current in present_docs:
                continue
            best = next((chunk for chunk in reserve if chunk.doc_id == current), None)
            if best is None:  # only an older version ranked below the cut: the current one's best chunk
                best = next(
                    iter((await self._ranked(session, scope, queries, vectors, 1, None, [current])).selected),
                    None,
                )
            if best is None or best.chunk_id in known:
                continue
            best.version_status = "current"
            best.superseded_by = None
            added.append(best)
            present_docs.add(current)
            notes.append(
                f"{family}: back-filled {current}:{best.section} - the version in effect ranked below the cut"
            )
        return added
