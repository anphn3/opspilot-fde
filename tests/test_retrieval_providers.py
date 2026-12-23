"""Retrieval providers: the two-env-var factory, the neural adapters against stub models and against the installed
fastembed API (no weights are downloaded by default), embedding-space bookkeeping (mismatch detection, re-embedding,
legacy schema upgrade), and the semantic retrieval dataset and its committed benchmark report.

Tests marked `neural` run the real ONNX models (~150 MB download on first use). They are deselected by default
and run with `pytest -m neural` (locally, or in the opt-in `neural-retrieval` GitHub workflow)."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fastembed
import pytest
from fastembed.rerank.cross_encoder import TextCrossEncoder
from sqlalchemy import text, update

from evals import eval_retrieval
from evals.metrics import mcnemar_exact
from opspilot.api.app import create_app
from opspilot.core.auth import AccessScope, principal_for, scope_for
from opspilot.core.db import Database
from opspilot.core.errors import ConfigError
from opspilot.core.models import EMBEDDING_DIM, LEGACY_EMBEDDER, Chunk
from opspilot.retrieval.embeddings import BGE_QUERY_INSTRUCTION, FastEmbedEmbedder, HashingEmbedder, cosine
from opspilot.retrieval.factory import build_embedder, build_reranker
from opspilot.retrieval.indexer import DocumentIndexer
from opspilot.retrieval.rerank import CrossEncoderReranker, KeywordCoverageReranker
from opspilot.retrieval.search import HybridRetriever
from opspilot.retrieval.spaces import EmbedderMismatchError, assert_single_space, embedding_spaces
from opspilot.settings import PROJECT_ROOT, Settings

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

BGE = "BAAI/bge-small-en-v1.5"
MINILM = "Xenova/ms-marco-MiniLM-L-6-v2"
REPORT = PROJECT_ROOT / "evals" / "reports" / "retrieval_benchmark.json"


class StubTextEmbedding:
    """fastembed.TextEmbedding's interface: `embed(documents, batch_size)` yields one vector per document."""

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self.dim = dim
        self.calls: list[tuple[list[str], int]] = []

    def embed(self, documents: Iterable[str], batch_size: int = 256, **_: Any) -> list[list[float]]:
        docs = list(documents)
        self.calls.append((docs, batch_size))
        # deterministic and deliberately not unit-length: the adapter must normalize
        return [[float((len(doc) + i) % 7 + 1) for i in range(self.dim)] for doc in docs]


class StubCrossEncoder:
    """fastembed.TextCrossEncoder's interface: `rerank(query, documents)` returns one score per document."""

    def __init__(self, score: Any) -> None:
        self.score = score
        self.calls: list[tuple[str, list[str]]] = []

    def rerank(self, query: str, documents: Iterable[str], batch_size: int = 64, **_: Any) -> list[float]:
        docs = list(documents)
        self.calls.append((query, docs))
        return [float(self.score(query, doc)) for doc in docs]


@dataclass
class Candidate:
    label: str
    rrf_score: float
    rerank_score: float | None = None

    @property
    def text_for_ranking(self) -> str:
        return self.label


class RenamedEmbedder(HashingEmbedder):
    """Hashing vectors under another name: stands in for 'a different embedding model' in space bookkeeping."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    @property
    def name(self) -> str:
        return self._name


def _settings(**env: Any) -> Settings:
    return Settings(_env_file=None, **env)  # type: ignore[call-arg]


def _scope(container: Any, tenant_id: str, user_id: str) -> AccessScope:
    return scope_for(principal_for(container.registry.get(tenant_id), user_id))


# ---- the provider switch ---------------------------------------------------------------------------------------
def test_defaults_are_offline_and_deterministic() -> None:
    settings = _settings()
    assert (settings.embedder_provider, settings.reranker_provider) == ("hashing", "keyword")
    embedder, reranker = build_embedder(settings), build_reranker(settings)
    assert isinstance(embedder, HashingEmbedder)
    assert embedder.name == LEGACY_EMBEDDER == "hashing-v1-384"  # chunks from before the column are hashing
    assert isinstance(reranker, KeywordCoverageReranker)


def test_two_environment_variables_switch_retrieval_to_neural_without_downloading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("EMBEDDER_PROVIDER", "fastembed")
    monkeypatch.setenv("RERANKER_PROVIDER", "cross_encoder")
    monkeypatch.setenv("MODEL_CACHE_DIR", str(tmp_path))
    settings = _settings()
    embedder, reranker = build_embedder(settings), build_reranker(settings)
    assert isinstance(embedder, FastEmbedEmbedder)
    assert (embedder.name, embedder.dim) == (f"fastembed:{BGE}", EMBEDDING_DIM)
    assert isinstance(reranker, CrossEncoderReranker)
    assert reranker.name == f"cross-encoder:{MINILM}"
    assert list(tmp_path.iterdir()) == []  # models load lazily, on first use: building them fetched nothing

    monkeypatch.setenv("RERANKER_PROVIDER", "none")
    assert build_reranker(_settings()) is None


async def test_the_container_wires_the_configured_providers_into_search_and_indexing(
    make_container: ContainerFactory, tmp_path: Path
) -> None:
    cache = tmp_path / "models"
    await asyncio.to_thread(cache.mkdir)
    container = await make_container(
        settings_overrides={
            "embedder_provider": "fastembed",
            "reranker_provider": "cross_encoder",
            "model_cache_dir": cache,
        }
    )
    assert container.retriever.embedder.name == f"fastembed:{BGE}"
    assert container.retriever.reranker is not None
    assert container.retriever.reranker.name == f"cross-encoder:{MINILM}"
    assert await asyncio.to_thread(lambda: list(cache.iterdir())) == []


# ---- FastEmbedEmbedder -------------------------------------------------------------------------------------------
def test_fastembed_embedder_normalizes_batches_and_prefixes_only_queries() -> None:
    stub = StubTextEmbedding()
    embedder = FastEmbedEmbedder(BGE, model=stub, batch_size=16)
    vectors = embedder.embed(["Refund windows", "Bank detail changes"])
    assert [len(v) for v in vectors] == [EMBEDDING_DIM, EMBEDDING_DIM]
    assert all(math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-9) for v in vectors)
    query = embedder.embed_query("how long do refunds take")
    assert math.isclose(sum(x * x for x in query), 1.0, rel_tol=1e-9)
    # passages are embedded as-is; the query carries the BGE retrieval instruction from the model card
    assert stub.calls == [
        (["Refund windows", "Bank detail changes"], 16),
        ([BGE_QUERY_INSTRUCTION + "how long do refunds take"], 16),
    ]
    assert embedder.embed([]) == []
    assert len(stub.calls) == 2


def test_query_instruction_is_model_specific_and_overridable() -> None:
    plain = StubTextEmbedding()
    FastEmbedEmbedder("sentence-transformers/all-MiniLM-L6-v2", model=plain).embed_query("q")
    assert plain.calls[0][0] == ["q"]  # not a BGE model: no instruction
    custom = StubTextEmbedding()
    FastEmbedEmbedder(BGE, model=custom, query_instruction="query: ").embed_query("q")
    assert custom.calls[0][0] == ["query: q"]


def test_a_model_with_the_wrong_dimension_is_refused() -> None:
    with pytest.raises(ConfigError, match="not 384-dimensional"):
        FastEmbedEmbedder(BGE, model=StubTextEmbedding(dim=512)).embed(["x"])
    # checked against fastembed's catalog before anything is downloaded
    with pytest.raises(ConfigError, match="768 dimensions"):
        FastEmbedEmbedder("BAAI/bge-base-en-v1.5").embed(["x"])
    with pytest.raises(ConfigError, match="does not provide embedding model"):
        FastEmbedEmbedder("example/not-a-model").embed(["x"])


def test_missing_neural_extra_fails_with_an_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "fastembed", None)
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", None)
    with pytest.raises(ConfigError, match=r"opspilot\[neural\]"):
        FastEmbedEmbedder().embed(["x"])
    with pytest.raises(ConfigError, match=r"opspilot\[neural\]"):
        CrossEncoderReranker().rerank("q", [Candidate("a", 0.1)])


def test_the_installed_fastembed_provides_the_models_and_signatures_the_adapters_use() -> None:
    """No download: the model catalog is static and signatures come from the installed package."""
    embedders = {m["model"]: m for m in fastembed.TextEmbedding.list_supported_models()}
    assert int(embedders[BGE]["dim"]) == EMBEDDING_DIM
    assert MINILM in {m["model"] for m in TextCrossEncoder.list_supported_models()}
    assert {"model_name", "cache_dir", "threads"} <= set(
        inspect.signature(fastembed.TextEmbedding).parameters
    )
    assert "batch_size" in inspect.signature(fastembed.TextEmbedding.embed).parameters
    assert {"model_name", "cache_dir", "threads"} <= set(inspect.signature(TextCrossEncoder).parameters)
    assert {"query", "documents"} <= set(inspect.signature(TextCrossEncoder.rerank).parameters)


# ---- CrossEncoderReranker ----------------------------------------------------------------------------------------
def test_cross_encoder_orders_by_score_and_breaks_ties_by_fused_rank() -> None:
    scores = {"bank details": 5.0, "refund window": 1.0, "invoice notes": 1.0, "gearbox": -3.0}
    stub = StubCrossEncoder(lambda _q, doc: scores[doc])
    items = [
        Candidate("gearbox", 0.05),
        Candidate("refund window", 0.03),
        Candidate("bank details", 0.02),
        Candidate("invoice notes", 0.04),
    ]
    ranked = CrossEncoderReranker(model=stub).rerank("new remit-to account", items)
    assert [c.label for c in ranked] == ["bank details", "invoice notes", "refund window", "gearbox"]
    assert [c.rerank_score for c in ranked] == [5.0, 1.0, 1.0, -3.0]
    assert stub.calls[0][0] == "new remit-to account"


def test_cross_encoder_scores_only_the_best_fused_candidates() -> None:
    stub = StubCrossEncoder(lambda _q, doc: {"a": 0.0, "b": 9.0, "c": 99.0}[doc])
    items = [Candidate("c", 0.01), Candidate("a", 0.05), Candidate("b", 0.03)]
    ranked = CrossEncoderReranker(model=stub, max_candidates=2).rerank("q", items)
    assert stub.calls == [("q", ["a", "b"])]  # the two best by RRF, whatever the input order
    assert [c.label for c in ranked] == ["b", "a", "c"]  # the unscored tail stays behind, in RRF order
    assert ranked[2].rerank_score is None


def test_cross_encoder_edge_cases() -> None:
    stub = StubCrossEncoder(lambda _q, _d: 1.0)
    assert CrossEncoderReranker(model=stub).rerank("q", []) == []
    assert stub.calls == []
    short = StubCrossEncoder(lambda _q, _d: 1.0)
    short.rerank = lambda query, documents, **_: [1.0]  # type: ignore[method-assign]
    with pytest.raises(ConfigError, match="returned 1 scores for 2 candidates"):
        CrossEncoderReranker(model=short).rerank("q", [Candidate("a", 0.2), Candidate("b", 0.1)])
    with pytest.raises(ValueError, match="max_candidates"):
        CrossEncoderReranker(max_candidates=0)
    with pytest.raises(ConfigError, match="does not provide cross-encoder"):
        CrossEncoderReranker("example/not-a-reranker").rerank("q", [Candidate("a", 0.1)])


def _relevance(query: str, doc: str) -> float:
    """A cross-encoder in miniature: a clause answers its own question, a letterhead vaguely matches any of them."""
    answers = {"runbook for checkout": "roll back", "severity levels": "Sev-1 means"}
    if query in answers:
        return 9.0 if answers[query] in doc else 3.0 if "letterhead" in doc else 0.0
    return 5.0 if "letterhead" in doc else 1.0


def test_each_question_of_a_plan_gets_its_own_reading() -> None:
    """Found on live traffic: joined into one string, two questions rank the letterhead above both answers."""
    questions = ["runbook for checkout", "severity levels"]
    items = [Candidate("letterhead", 0.05), Candidate("roll back", 0.04), Candidate("Sev-1 means", 0.03)]
    joined = CrossEncoderReranker(model=StubCrossEncoder(_relevance)).rerank(" ".join(questions), items)
    assert joined[0].label == "letterhead"

    stub = StubCrossEncoder(_relevance)
    ranked = CrossEncoderReranker(model=stub).rerank_queries(questions, items)
    assert [query for query, _docs in stub.calls] == questions
    assert {c.label for c in ranked[:2]} == {"roll back", "Sev-1 means"}
    assert [c.rerank_score for c in ranked] == sorted((c.rerank_score or 0 for c in ranked), reverse=True)


def test_one_question_keeps_the_models_own_score() -> None:
    reranker = CrossEncoderReranker(model=StubCrossEncoder(_relevance))
    items = [Candidate("letterhead", 0.05), Candidate("roll back", 0.04)]
    [best, _] = reranker.rerank_queries(["runbook for checkout"], items)
    assert (best.label, best.rerank_score) == ("roll back", 9.0)


def test_the_keyword_reranker_still_takes_every_term_at_once() -> None:
    def order(rank: Any) -> list[tuple[str, float | None]]:
        items = [
            Candidate("refund window", 0.02),
            Candidate("approval limit", 0.05),
            Candidate("other", 0.04),
        ]
        return [(c.label, c.rerank_score) for c in rank(KeywordCoverageReranker(), items)]

    assert order(lambda r, items: r.rerank_queries(["refund window", "approval limit"], items)) == order(
        lambda r, items: r.rerank("refund window approval limit", items)
    )


async def test_the_cross_encoder_only_ever_sees_chunks_the_persona_may_read(container: Any) -> None:
    """A reranker reorders the RBAC-filtered pool; it can never widen it, so even a model that would rank
    the restricted compensation table first never receives it."""
    stub = StubCrossEncoder(lambda _q, doc: 100.0 if "Compensation" in doc else 0.0)
    retriever = HybridRetriever(container.db, HashingEmbedder(), CrossEncoderReranker(model=stub))
    scope = _scope(container, "acme-finops", "u-bill-01")
    result = await retriever.search(scope, ["executive compensation salary bands"], top_k=5)
    seen = [doc for _query, docs in stub.calls for doc in docs]
    assert seen, "the reranker was called"
    assert not any("Compensation Bands" in doc for doc in seen)
    assert all(
        scope.permits(tenant_id="acme-finops", department=c.department, clearance_rank=c.clearance_rank)
        for c in result.chunks
    )


async def test_the_cross_encoder_reorders_the_hybrid_pool_end_to_end(container: Any) -> None:
    stub = StubCrossEncoder(lambda _q, doc: 10.0 if "Bank Detail Changes" in doc else 0.0)
    retriever = HybridRetriever(container.db, HashingEmbedder(), CrossEncoderReranker(model=stub))
    scope = _scope(container, "acme-finops", "u-ap-01")
    result = await retriever.search(scope, ["vendor asks us to pay a different account"], top_k=3)
    assert result.chunks[0].section == "6. Bank Detail Changes"
    assert result.chunks[0].rerank_score == 10.0


# ---- embedding spaces --------------------------------------------------------------------------------------------
async def test_the_corpus_lives_in_one_recorded_embedding_space(container: Any) -> None:
    spaces = await embedding_spaces(container.db)
    assert set(spaces) == {HashingEmbedder().name}
    assert await container.verify_embedding_space() == spaces


async def test_switching_the_embedder_without_reseeding_is_refused_at_startup(
    make_container: ContainerFactory, tmp_path: Path
) -> None:
    container = await make_container(
        settings_overrides={"embedder_provider": "fastembed", "model_cache_dir": tmp_path}
    )
    with pytest.raises(EmbedderMismatchError, match=r"hashing-v1-384.*scripts\.seed") as error:
        await container.verify_embedding_space()
    assert error.value.details["active"] == f"fastembed:{BGE}"
    app = create_app(container)
    with pytest.raises(EmbedderMismatchError):
        async with app.router.lifespan_context(app):
            pass  # the API never starts serving a mixed index


async def test_reseeding_with_a_new_embedder_re_embeds_unchanged_files_once(
    container: Any, base_settings: Settings
) -> None:
    manifests = [base_settings.pdf_dir / t / "manifest.json" for t in container.registry.ids()]
    indexer = DocumentIndexer(container.db, RenamedEmbedder("example-neural-v2"), container.registry)
    try:
        first = [await indexer.ingest_manifest(path) for path in manifests]
        indexed = [doc for report in first for doc in report.documents if doc.status == "indexed"]
        assert indexed
        assert all(any(w.startswith("re-embedded with") for w in d.warnings) for d in indexed)
        assert set(await embedding_spaces(container.db)) == {"example-neural-v2"}
        await assert_single_space(container.db, "example-neural-v2")
        second = [await indexer.ingest_manifest(path) for path in manifests]
        assert "indexed" not in {d.status for r in second for d in r.documents}  # migrated once, then a no-op
        with pytest.raises(EmbedderMismatchError):
            await assert_single_space(container.db, HashingEmbedder().name)
    finally:  # the Postgres test database is shared across tests: migrate it back
        restore = DocumentIndexer(container.db, HashingEmbedder(), container.registry)
        for path in manifests:
            await restore.ingest_manifest(path)
    await assert_single_space(container.db, HashingEmbedder().name)


async def test_dense_retrieval_never_compares_vectors_across_embedding_spaces(container: Any) -> None:
    async def relabel(name: str) -> None:
        async with container.db.session() as session:
            await session.execute(
                update(Chunk).where(Chunk.doc_id == "acme-ap-procedures").values(embedder=name)
            )

    scope = _scope(container, "acme-finops", "u-ap-01")
    query = ["vendor remit-to bank details change callback by Treasury"]
    dense = HybridRetriever(container.db, HashingEmbedder(), None, channels=("dense",))
    lexical = HybridRetriever(container.db, HashingEmbedder(), None, channels=("bm25",))
    assert any(c.doc_id == "acme-ap-procedures" for c in (await dense.search(scope, query, top_k=10)).chunks)
    await relabel("another-space")
    try:
        found = (await dense.search(scope, query, top_k=10)).chunks
        assert found
        assert all(c.doc_id != "acme-ap-procedures" for c in found)
        assert (await lexical.search(scope, query, top_k=3)).chunks[0].doc_id == "acme-ap-procedures"
    finally:
        await relabel(HashingEmbedder().name)


async def test_a_database_from_before_the_embedder_column_is_upgraded_in_place(database_url: str) -> None:
    db = Database(database_url)
    try:
        async with db.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE chunks DROP COLUMN embedder"))
        await db.init_schema()
        spaces = await embedding_spaces(db)
        assert set(spaces) == {LEGACY_EMBEDDER}
        assert sum(spaces.values()) > 100
    finally:
        await db.dispose()


def test_retrieval_channels_are_validated(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'unused.db').as_posix()}")  # never connected
    with pytest.raises(ValueError, match="channels"):
        HybridRetriever(db, HashingEmbedder(), channels=())
    with pytest.raises(ValueError, match="channels"):
        HybridRetriever(db, HashingEmbedder(), channels=("bm25", "colbert"))


# ---- the semantic retrieval dataset and its benchmark ----------------------------------------------------------
def test_the_dataset_is_stratified_across_both_tenants() -> None:
    cases = eval_retrieval.load_dataset()
    assert len(cases) == 36
    assert len({c["id"] for c in cases}) == 36
    strata = {s: sum(1 for c in cases if c["stratum"] == s) for s in {c["stratum"] for c in cases}}
    assert strata == {"paraphrase": 10, "semantic": 12, "exact_identifier": 8, "rbac_probe": 6}
    for stratum in strata:
        assert {c["tenant_id"] for c in cases if c["stratum"] == stratum} == {
            "acme-finops",
            "nova-it-support",
        }
    assert all(bool(c["relevant"]) != (c["stratum"] == "rbac_probe") for c in cases)
    assert all(bool(c["forbidden_doc_ids"]) == (c["stratum"] == "rbac_probe") for c in cases)


async def test_every_gold_target_is_visible_to_its_persona_and_every_probe_target_is_not(
    container: Any,
) -> None:
    cases = eval_retrieval.load_dataset()
    scopes = {c["id"]: _scope(container, c["tenant_id"], c["user_id"]) for c in cases}
    for case in cases:
        for target in case["relevant"]:  # each target on its own must match a chunk the persona can read
            single = {**case, "relevant": [target]}
            counts = await eval_retrieval.gold_counts(container.db, [single], scopes)
            assert counts[case["id"]] > 0, (case["id"], target)
    async with container.db.read_session() as session:
        for case in (c for c in cases if c["forbidden_doc_ids"]):
            rows = (
                await session.execute(
                    text(
                        "SELECT department, clearance_rank FROM chunks WHERE tenant_id = :t AND doc_id = :d"
                    ),
                    {"t": case["tenant_id"], "d": case["forbidden_doc_ids"][0]},
                )
            ).all()
            assert rows, case["id"]  # the document exists ...
            scope = scopes[case["id"]]  # ... and none of it is visible to the persona
            assert not any(
                scope.permits(tenant_id=case["tenant_id"], department=d, clearance_rank=r) for d, r in rows
            )


def _metrics(arm: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "recall_at_1",
        "recall_at_5",
        "mrr_at_5",
        "ndcg_at_5",
        "rbac_leak_rate",
        "by_stratum",
        "misses_at_5",
    )
    return {key: arm[key] for key in keys}


async def test_the_offline_arms_reproduce_the_committed_report_exactly(base_settings: Settings) -> None:
    """The committed report is generated, not hand-written: rerunning the deterministic arms gives the same
    numbers (and any retrieval change that moves them must regenerate the report)."""
    committed = json.loads(REPORT.read_text(encoding="utf-8"))
    fresh = await eval_retrieval.run(list(eval_retrieval.OFFLINE_ARMS), repeats=1, settings=base_settings)
    assert fresh["gate"]["passed"]
    for name in eval_retrieval.OFFLINE_ARMS:
        assert _metrics(fresh["arms"][name]) == _metrics(committed["arms"][name]), name
        assert [c["first_gold_rank"] for c in fresh["per_case"][name]] == [
            c["first_gold_rank"] for c in committed["per_case"][name]
        ]
        assert fresh["arms"][name]["by_stratum"]["exact_identifier"]["recall_at_5"] == 1.0


def test_the_committed_report_is_complete_and_internally_consistent() -> None:
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    assert report["arm_order"] == list(eval_retrieval.ARMS)
    assert sorted(report["arms"]) == sorted(eval_retrieval.ARMS)
    assert report["gate"]["passed"]
    assert all(a["rbac_leak_rate"] == 0.0 for a in report["arms"].values())
    assert report["arms"]["neural_hybrid_cross_encoder"]["embedder"] == f"fastembed:{BGE}"
    assert report["arms"]["neural_hybrid_cross_encoder"]["reranker"] == f"cross-encoder:{MINILM}"
    for name, arm in report["arms"].items():  # headline metrics recompute from the per-case ranks
        ranks = [c["first_gold_rank"] for c in report["per_case"][name] if c["stratum"] != "rbac_probe"]
        assert arm["recall_at_1"] == pytest.approx(sum(r == 1 for r in ranks if r) / len(ranks))
        assert arm["recall_at_5"] == pytest.approx(sum(1 for r in ranks if r) / len(ranks))
        assert arm["mrr_at_5"] == pytest.approx(sum(1 / r for r in ranks if r) / len(ranks))
    base, cand = (
        [c["first_gold_rank"] for c in report["per_case"][arm] if c["stratum"] != "rbac_probe"]
        for arm in ("hashing_rrf_keyword", "neural_hybrid_cross_encoder")
    )
    for k in (1, 5):
        test = mcnemar_exact([bool(r and r <= k) for r in base], [bool(r and r <= k) for r in cand])
        assert report["comparison"][f"recall_at_{k}"] == {
            "baseline_only": test.only_a,
            "candidate_only": test.only_b,
            "p_value": test.p_value,
        }


# ---- real models (opt-in: pytest -m neural) ----------------------------------------------------------------------
def _real_settings() -> Settings:
    return _settings(embedder_provider="fastembed", reranker_provider="cross_encoder")


@pytest.mark.neural
def test_real_bge_embeddings_are_unit_length_384d_and_semantic() -> None:
    embedder = build_embedder(_real_settings())
    refund, reimburse, gearbox = embedder.embed(
        [
            "Refunds above $100 require Finance Manager approval.",
            "Reimbursements need a manager to sign off.",
            "Gearbox assembly GB-40, quantity 4.",
        ]
    )
    assert len(refund) == EMBEDDING_DIM
    assert math.isclose(sum(x * x for x in refund), 1.0, rel_tol=1e-5)
    assert cosine(refund, reimburse) > cosine(refund, gearbox) + 0.1


@pytest.mark.neural
def test_real_cross_encoder_prefers_the_answering_passage() -> None:
    reranker = build_reranker(_real_settings())
    assert reranker is not None
    items = [
        Candidate("Goods remain the property of the vendor until paid in full.", 0.05),
        Candidate("Changes to vendor remit-to bank details require a verified callback by Treasury.", 0.01),
    ]
    ranked = reranker.rerank("A supplier emailed new bank account details. What do we do?", items)
    assert ranked[0].label.startswith("Changes to vendor remit-to")


@pytest.mark.neural
async def test_real_neural_arms_reproduce_the_committed_quality_numbers(base_settings: Settings) -> None:
    committed = json.loads(REPORT.read_text(encoding="utf-8"))
    neural = [name for name, arm in eval_retrieval.ARMS.items() if arm.neural]
    fresh = await eval_retrieval.run(neural, repeats=1, settings=base_settings)
    assert fresh["gate"]["passed"]
    for name in neural:  # ONNX on CPU is deterministic for a given model and runtime build
        assert [c["first_gold_rank"] for c in fresh["per_case"][name]] == [
            c["first_gold_rank"] for c in committed["per_case"][name]
        ], name
