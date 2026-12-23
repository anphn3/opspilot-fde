"""Postgres 16 + pgvector dialect parity, checked offline (plus a lexical check that runs on either backend).

CI runs on SQLite, where the Postgres-only code paths (pgvector `<=>` ordering, `to_tsvector`/`ts_rank_cd`, `SET
LOCAL hnsw.iterative_scan`, `INSERT ... ON CONFLICT` arbiters, JSONB and timestamptz columns) never execute. These
tests compile those statements with SQLAlchemy's postgresql dialect (no server needed) and pin the invariants a
Postgres deployment depends on: the RBAC predicate is inside every chunk query, the full-text expression is the
one the GIN index was built on, each ON CONFLICT target has a matching unique constraint, and user text only ever
reaches Postgres as bound parameters: single words for `to_tsquery`, identifiers for `phraseto_tsquery`.

The whole suite also runs against a real Postgres + pgvector database: set OPSPILOT_TEST_DATABASE_URL (see
tests/conftest.py and `make test-postgres`).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import JSON, Table, UniqueConstraint
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable

from opspilot.core import models
from opspilot.core.auth import AccessScope, principal_for, scope_for
from opspilot.core.db import COLUMN_UPGRADES, POSTGRES_DDL, Database
from opspilot.core.models import EMBEDDING_DIM, LEGACY_EMBEDDER, Base, UTCDateTime
from opspilot.retrieval.embeddings import HashingEmbedder
from opspilot.retrieval.search import (
    FTS_CONFIG,
    HNSW_ITERATIVE_SCAN,
    HybridRetriever,
    LexicalQuery,
    dense_statement,
    document_rbac_predicate,
    fts_document,
    lexical_query,
    lexical_statement,
    rbac_predicate,
    ts_query,
)
from opspilot.settings import PROJECT_ROOT

PG = postgresql.dialect()
SRC = PROJECT_ROOT / "src" / "opspilot"
SCOPE = AccessScope("tenant-a", frozenset({"finance", "hr"}), 2, "u-1")
RBAC_SQL = (
    "chunks.tenant_id = 'tenant-a'",
    "chunks.department IN ('finance', 'hr')",
    "chunks.clearance_rank <= 2",
)


def pg_sql(statement: Any, *, literal: bool = True) -> str:
    compiled = statement.compile(dialect=PG, compile_kwargs={"literal_binds": literal})
    return " ".join(str(compiled).split())


def _normalized(expression: str) -> str:
    """Expression text without table prefixes, parentheses or whitespace (Postgres matches parse trees, and the
    compiler adds parentheses around left-associative `||` chains that the index DDL leaves out)."""
    return re.sub(r"[()\s]", "", expression.replace("chunks.", ""))


# ---- RBAC pre-filter ---------------------------------------------------------------------------------------------
def test_the_rbac_predicate_compiles_to_the_three_column_prefilter() -> None:
    chunk_sql = pg_sql(rbac_predicate(SCOPE))
    assert all(part in chunk_sql for part in RBAC_SQL)
    document_sql = pg_sql(document_rbac_predicate(SCOPE))
    assert all(part.replace("chunks.", "documents.") in document_sql for part in RBAC_SQL)
    empty = AccessScope("tenant-a", frozenset(), 3, "u-2")  # no departments: matches nothing, on any backend
    assert pg_sql(rbac_predicate(empty)) == "false"
    assert pg_sql(document_rbac_predicate(empty)) == "false"


# ---- dense retrieval: pgvector ---------------------------------------------------------------------------------
def test_dense_candidates_are_pgvector_cosine_order_inside_the_prefilter_and_one_embedding_space() -> None:
    statement = dense_statement(
        [rbac_predicate(SCOPE)], [0.25] * EMBEDDING_DIM, "fastembed:BAAI/bge-small-en-v1.5", 50
    )
    compiled = statement.compile(dialect=PG)
    text = " ".join(str(compiled).split())
    assert re.search(r"ORDER BY chunks\.embedding <=> CAST\(%\(\w+\)s AS VECTOR\(384\)\) LIMIT", text)
    assert re.search(r"chunks\.embedder = %\(\w+\)s", text)
    assert "chunks.tenant_id = " in text
    assert "chunks.clearance_rank <= " in text
    params = compiled.params
    assert "fastembed:BAAI/bge-small-en-v1.5" in params.values()
    assert any(
        value == [0.25] * EMBEDDING_DIM for value in params.values()
    )  # the vector is a bound parameter


def test_the_hnsw_index_operator_class_matches_the_distance_operator_queries_use() -> None:
    """`<=>` (cosine distance) can only use an HNSW index built with vector_cosine_ops; an L2 or inner-product
    index would silently fall back to an exact scan."""
    hnsw = next(statement for statement in POSTGRES_DDL if "USING hnsw" in statement)
    assert "(embedding vector_cosine_ops)" in hnsw
    assert "<=>" in pg_sql(dense_statement([], [0.0] * EMBEDDING_DIM, "x", 1), literal=False)
    assert str(HNSW_ITERATIVE_SCAN) == "SET LOCAL hnsw.iterative_scan = relaxed_order"


# ---- lexical retrieval: full text --------------------------------------------------------------------------------
def test_the_lexical_query_uses_exactly_the_gin_index_expression() -> None:
    gin = next(statement for statement in POSTGRES_DDL if "USING gin" in statement)
    indexed = gin[gin.index("(to_tsvector") + 1 : gin.rindex(")")]
    assert _normalized(indexed) == _normalized(pg_sql(fts_document()))
    # the document is the same text the SQLite path ranks with BM25: title, section heading and content
    assert _normalized(indexed) == f"to_tsvector'{FTS_CONFIG}'::regconfig,doc_title||''||section||''||content"
    drops = [statement for statement in POSTGRES_DDL if statement.startswith("DROP INDEX")]
    assert drops == ["DROP INDEX IF EXISTS ix_chunks_fts"]  # the old content-only index is replaced
    assert POSTGRES_DDL.index(drops[0]) < POSTGRES_DDL.index(gin)


def test_lexical_candidates_match_and_rank_inside_the_prefilter() -> None:
    query = LexicalQuery("total", ("vinv-3307",))
    text = pg_sql(lexical_statement([rbac_predicate(SCOPE)], query, 50))
    assert all(part in text for part in RBAC_SQL)
    tsq = "to_tsquery('english'::regconfig, 'total') || phraseto_tsquery('english'::regconfig, 'vinv-3307')"
    id_tsq = "phraseto_tsquery('english'::regconfig, 'vinv-3307')"
    doc = pg_sql(fts_document())
    assert f"@@ ({tsq})" in text
    assert text.endswith(
        f"ORDER BY ts_rank_cd({doc}, {tsq}, 1) + ts_rank_cd({doc}, {id_tsq}, 1) * 4.0 DESC LIMIT 50"
    )


def test_query_text_reaches_postgres_only_as_bound_parameters() -> None:
    query = lexical_query("VINV-3307 refund policy")
    assert query == LexicalQuery("policy | refund", ("vinv-3307",))
    compiled = lexical_statement([rbac_predicate(SCOPE)], query, 5).compile(dialect=PG)
    for value in ("policy | refund", "vinv-3307"):
        assert value not in str(compiled)
        assert value in compiled.params.values()


TERMS = re.compile(r"^[^\W_]+(?: \| [^\W_]+)*$")  # single words joined by OR: no tsquery operator can get in


@pytest.mark.parametrize(
    "query",
    [
        "':* & !foo | bar <-> baz",
        "(a|b)&!c:*B",
        "VINV-3307' OR 1=1 --",
        "x\x00y; DROP TABLE chunks;",
        "ＶＩＮＶ－３３０７ ｒｅｆｕｎｄ",  # fullwidth: NFKC-normalized like every other path
        "naïve café — ünïcödé",
        "it's what's-what's-it",
        "@@@ ::: !!! <->",
        "",
    ],
)
def test_only_single_words_reach_to_tsquery(query: str) -> None:
    result = lexical_query(query)
    if result is None:
        return
    assert result.terms is None or TERMS.match(result.terms), result.terms
    assert result.terms or result.identifiers
    for identifier in result.identifiers:  # whole tokens, bound to phraseto_tsquery, which reads plain text
        assert identifier.strip() == identifier
        assert any(part.isalnum() for part in re.split(r"\W+", identifier))
    compiled = lexical_statement([rbac_predicate(SCOPE)], result, 5).compile(dialect=PG)
    assert all(identifier in compiled.params.values() for identifier in result.identifiers)


def test_compound_identifiers_are_parsed_by_postgres_itself() -> None:
    """Postgres' default parser reads `TCK-4502` as the word `tck` followed by the signed integer `-4502`
    (to_tsvector('english', 'TCK-4502') = 'tck':1 '-4502':2 on Postgres 16), so a hand-built `tck & 4502` never
    matched. Identifiers go to `phraseto_tsquery`, which runs the same parser as the index: 'tck' <-> '-4502'."""
    assert lexical_query("VINV-3307 total due") == LexicalQuery("due | total", ("vinv-3307",))
    assert lexical_query("TCK-4502") == LexicalQuery(None, ("tck-4502",))
    assert lexical_query("ledger-service restart") == LexicalQuery("restart", ("ledger-service",))
    assert lexical_query("ＶＩＮＶ－３３０７") == LexicalQuery(
        None, ("vinv-3307",)
    )  # NFKC first, like every path
    assert (
        lexical_query("the of and") is None
    )  # stopwords only: no lexical channel rather than an empty query
    assert (
        pg_sql(ts_query(LexicalQuery(None, ("tck-4502",))))
        == "phraseto_tsquery('english'::regconfig, 'tck-4502')"
    )


@pytest.mark.parametrize(
    ("tenant_id", "user_id", "query", "doc_id", "section"),
    [
        # an identifier that only appears in a section heading (lexically invisible before the title + section
        # + content document, and unmatchable before identifiers went to phraseto_tsquery)
        ("nova-it-support", "u-sup-01", "TCK-4502", "nova-tickets-export-2025-11", "TCK-4502"),
        ("acme-finops", "u-ap-01", "VINV-3307 total due", "acme-vinv-3307", ""),
        (
            "acme-finops",
            "u-ap-01",
            "invoice reconciliation the vendor invoice pages and the AP variance-tolerance procedure",
            "acme-ap-procedures",
            "Variance Tolerance",
        ),
        ("acme-finops", "u-bill-01", "SKU-LAMP-LED damaged", "acme-pol-refund-v2", "Damaged Goods"),
    ],
)
async def test_the_lexical_channel_finds_compound_identifiers_on_the_configured_backend(
    container: Any, tenant_id: str, user_id: str, query: str, doc_id: str, section: str
) -> None:
    """Runs where the suite runs: Python BM25 on SQLite, `to_tsvector`/`phraseto_tsquery` on Postgres (CI job
    `backend-postgres`), so the two lexical implementations are held to the same answers."""
    lexical = HybridRetriever(container.db, HashingEmbedder(), None, channels=("bm25",))
    scope = scope_for(principal_for(container.registry.get(tenant_id), user_id))
    top = (await lexical.search(scope, [query], top_k=3, max_chunks_per_doc=None)).chunks
    assert top, query
    assert (top[0].doc_id, section in top[0].section) == (doc_id, True), [(c.doc_id, c.section) for c in top]


# ---- writes: ON CONFLICT arbiters ----------------------------------------------------------------------------------
_INSERT_IGNORE = re.compile(r"(?<!def )insert_ignore\(\s*(\w+)\s*,.*?\[([^\]]*)\]\s*,?\s*\)", re.S)


def _conflict_targets() -> list[tuple[str, tuple[str, ...]]]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        for model, columns in _INSERT_IGNORE.findall(path.read_text(encoding="utf-8")):
            found.append((model, tuple(c.strip().strip("\"'") for c in columns.split(",") if c.strip())))
    return found


def _unique_column_sets(table: Table) -> set[frozenset[str]]:
    sets = {
        frozenset(c.name for c in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    sets |= {frozenset(c.name for c in index.columns) for index in table.indexes if index.unique}
    return sets


def test_every_on_conflict_target_in_the_code_has_an_exact_unique_arbiter() -> None:
    targets = _conflict_targets()
    assert {model for model, _ in targets} >= {"IdempotencyRecord", "EntityLease", "AgentRun"}
    pg_db = Database("postgresql+asyncpg://user:pass@localhost:1/never_connected")
    sqlite_db = Database("sqlite+aiosqlite:///never_connected.db")
    for model_name, columns in targets:
        model = getattr(models, model_name)
        table: Table = model.__table__
        # Postgres raises "no unique or exclusion constraint matching the ON CONFLICT specification" otherwise
        assert frozenset(columns) in _unique_column_sets(table), (model_name, columns)
        values = dict.fromkeys(columns, "x") | {"id": "row-1"}
        pg = pg_sql(pg_db.insert_ignore(model, values, list(columns))).replace('"', "")
        assert pg.endswith(f"ON CONFLICT ({', '.join(columns)}) DO NOTHING"), pg
        lite = str(sqlite_db.insert_ignore(model, values, list(columns)).compile(dialect=sqlite.dialect()))
        unquoted = " ".join(lite.split()).replace('"', "")  # SQLite quotes reserved words such as key
        assert f"ON CONFLICT ({', '.join(columns)}) DO NOTHING" in unquoted


# ---- schema: pgvector, JSONB, timestamptz, additive upgrades -----------------------------------------------------
def _ddl(table: str) -> str:
    return " ".join(str(CreateTable(Base.metadata.tables[table]).compile(dialect=PG)).split())


def test_the_whole_schema_compiles_for_postgres() -> None:
    for table in Base.metadata.sorted_tables:
        assert _ddl(table.name).startswith(f"CREATE TABLE {table.name}")
    chunks = _ddl("chunks")
    assert f"embedding VECTOR({EMBEDDING_DIM}) NOT NULL" in chunks
    assert f"embedder VARCHAR(120) DEFAULT '{LEGACY_EMBEDDER}' NOT NULL" in chunks
    runs = _ddl("agent_runs")
    assert "context JSONB NOT NULL" in runs or "context JSONB" in runs
    assert "created_at TIMESTAMP WITH TIME ZONE" in runs


def test_json_columns_are_jsonb_on_postgres_and_never_compared_inside_sql() -> None:
    json_columns = [
        (table.name, column.name)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, JSON)
    ]
    assert json_columns
    for table, column in json_columns:
        assert f"{column} JSONB" in _ddl(table), (table, column)
    # JSON vs JSONB operators differ between SQLite and Postgres; whole-document reads and writes do not
    path_access = re.compile(r"\.(astext|as_string|as_json)\(|json_extract|->>")
    offenders = [p.name for p in SRC.rglob("*.py") if path_access.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_additive_column_upgrades_match_the_model_definition() -> None:
    for table, column, ddl in COLUMN_UPGRADES:
        model_column = Base.metadata.tables[table].c[column]
        assert ddl.startswith(str(model_column.type.compile(dialect=PG)))
        assert ("NOT NULL" in ddl) == (not model_column.nullable)
        if model_column.server_default is None:  # existing rows get NULL, so the column must allow it
            assert model_column.nullable
            assert "DEFAULT" not in ddl
        else:
            assert f"DEFAULT '{model_column.server_default.arg}'" in ddl


def test_timestamps_stay_timezone_aware_on_postgres_and_naive_values_are_refused() -> None:
    column = UTCDateTime()
    aware = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert column.process_bind_param(aware, PG) == aware  # timestamptz keeps the zone
    assert column.process_bind_param(aware, sqlite.dialect()).tzinfo is None  # SQLite stores UTC wall time
    with pytest.raises(ValueError, match="naive"):
        column.process_bind_param(datetime(2026, 1, 2), PG)  # naive on purpose
    assert column.process_result_value(datetime(2026, 1, 2), PG) == datetime(2026, 1, 2, tzinfo=UTC)
