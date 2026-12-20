"""Retrieval benchmark: paraphrased and semantic queries against the real seeded corpus.

    python -m evals.eval_retrieval              # all arms; downloads the ONNX models on first run (~150 MB)
    python -m evals.eval_retrieval --offline    # lexical + hashing arms only: no download (what CI runs)

Each arm indexes both tenants' generated PDFs into a fresh SQLite database with its embedder, then runs the 36
cases of `evals/datasets/retrieval_semantic.jsonl` through the production `HybridRetriever` as each case's
persona, so the RBAC pre-filter and the per-document diversity cap are exercised exactly as in a live run. Per answerable case it records where the
first gold chunk ranks in the top 5; for every case it checks that no returned chunk lies outside the persona's
scope (and none comes from the case's forbidden documents).

Metrics (answerable cases; gold = chunks matching a `(doc_id, section substring)` target):
* Recall@k: share of queries with at least one gold chunk in the top k (success@k, as in DPR-style QA eval).
* MRR@5: mean reciprocal rank of the first gold chunk (0 if none in the top 5).
* NDCG@5: binary-gain NDCG over all gold chunks the persona may see (the cap keeps a document to at most
  `MAX_CHUNKS_PER_DOC` of the top 5 while others have candidates, which bounds the gain of gold-dense documents).
* RBAC leak rate: share of all cases (probes included) returning any chunk the persona may not see. Gate: 0.0%.
* Latency: wall time of `HybridRetriever.search` per query (median of repeats), p50/p95 over queries, after a
  warm-up; model load time is reported separately as cold start.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from sqlalchemy import select

from evals.harness import ensure_generated_data
from evals.metrics import mcnemar_exact, percentile
from opspilot.core.auth import AccessScope, principal_for, scope_for
from opspilot.core.config import DEFAULT_MAX_CHUNKS_PER_DOC, TenantRegistry
from opspilot.core.db import Database
from opspilot.core.models import Chunk
from opspilot.retrieval.embeddings import Embedder, FastEmbedEmbedder, HashingEmbedder
from opspilot.retrieval.indexer import DocumentIndexer
from opspilot.retrieval.rerank import CrossEncoderReranker, KeywordCoverageReranker, Reranker
from opspilot.retrieval.search import HybridRetriever, RetrievedChunk, rbac_predicate
from opspilot.services import load_registry
from opspilot.settings import Settings, get_settings

DATASET = Path(__file__).resolve().parent / "datasets" / "retrieval_semantic.jsonl"
TOP_K = 5
MAX_CHUNKS_PER_DOC = DEFAULT_MAX_CHUNKS_PER_DOC  # the production default (see `retrieval.search.diversify`)
REPORT_STEM = "retrieval_benchmark"


@dataclass(frozen=True)
class RetrievalArm:
    name: str
    label: str
    embedder: str  # hashing | fastembed
    channels: tuple[str, ...]
    reranker: str  # none | keyword | cross_encoder

    @property
    def neural(self) -> bool:
        return self.embedder == "fastembed" or self.reranker == "cross_encoder"


ARMS: dict[str, RetrievalArm] = {
    arm.name: arm
    for arm in (
        RetrievalArm("bm25_only", "BM25 only", "hashing", ("bm25",), "none"),
        RetrievalArm(
            "hashing_rrf_keyword",
            "Hashing dense + BM25 (RRF) + keyword reranker (offline default)",
            "hashing",
            ("bm25", "dense"),
            "keyword",
        ),
        RetrievalArm("neural_dense_only", "bge-small-en-v1.5 dense only", "fastembed", ("dense",), "none"),
        RetrievalArm(
            "neural_hybrid_rrf",
            "Ablation: bge-small-en-v1.5 + BM25 (RRF), no reranker",
            "fastembed",
            ("bm25", "dense"),
            "none",
        ),
        RetrievalArm(
            "neural_hybrid_cross_encoder",
            "bge-small-en-v1.5 + BM25 (RRF) + MiniLM cross-encoder",
            "fastembed",
            ("bm25", "dense"),
            "cross_encoder",
        ),
    )
}
OFFLINE_ARMS = tuple(name for name, arm in ARMS.items() if not arm.neural)
BASELINE_ARM, CANDIDATE_ARM = "hashing_rrf_keyword", "neural_hybrid_cross_encoder"


def load_dataset(path: Path = DATASET) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def matches_target(doc_id: str, section: str, targets: Sequence[dict[str, Any]]) -> bool:
    """A chunk is gold when its document matches a target and, if the target names one, its section heading
    contains the target's section text (case-insensitive)."""
    for target in targets:
        if doc_id != target["doc_id"]:
            continue
        wanted = target.get("section")
        if wanted is None or str(wanted).casefold() in section.casefold():
            return True
    return False


def is_gold(chunk: RetrievedChunk, targets: Sequence[dict[str, Any]]) -> bool:
    return matches_target(chunk.doc_id, chunk.section, targets)


def ndcg_at_k(gains: Sequence[bool], relevant_total: int, k: int = TOP_K) -> float:
    dcg = sum(1.0 / math.log2(rank + 1) for rank, gain in enumerate(gains[:k], start=1) if gain)
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(relevant_total, k) + 1))
    return dcg / ideal if ideal else 0.0


@dataclass
class CaseOutcome:
    case_id: str
    stratum: str
    answerable: bool
    first_gold_rank: int | None
    ndcg: float
    leak: bool
    leaked_chunks: list[str]
    latency_ms: float
    returned: list[str]

    def hit(self, k: int) -> bool:
        return self.first_gold_rank is not None and self.first_gold_rank <= k


class Corpus:
    """One fresh SQLite database per embedder, holding both tenants' generated documents."""

    def __init__(self, workdir: Path, db: Database, embedder: Embedder, index_s: float, chunks: int) -> None:
        self.workdir, self.db, self.embedder, self.index_s, self.chunks = (
            workdir,
            db,
            embedder,
            index_s,
            chunks,
        )

    @classmethod
    async def build(cls, settings: Settings, registry: TenantRegistry, embedder: Embedder) -> Corpus:
        workdir = Path(tempfile.mkdtemp(prefix="opspilot-retrieval-"))
        db = Database(f"sqlite+aiosqlite:///{(workdir / 'index.db').as_posix()}")
        await db.init_schema()
        indexer = DocumentIndexer(db, embedder, registry)
        started = time.perf_counter()
        chunks = 0
        for tenant in registry.all():
            manifest = settings.pdf_dir / tenant.tenant_id / "manifest.json"
            if manifest.is_file():
                chunks += (await indexer.ingest_manifest(manifest)).chunks
        return cls(workdir, db, embedder, time.perf_counter() - started, chunks)

    async def aclose(self) -> None:
        await self.db.dispose()
        shutil.rmtree(self.workdir, ignore_errors=True)


async def gold_counts(
    db: Database, cases: Sequence[dict[str, Any]], scopes: dict[str, AccessScope]
) -> dict[str, int]:
    """How many chunks each case's persona may see that match its gold targets (the NDCG ideal). Read with the
    same RBAC predicate as retrieval, so gold the persona cannot see never counts against an arm."""
    counts: dict[str, int] = {}
    async with db.read_session() as session:
        for case in cases:
            if not case["relevant"]:
                continue
            doc_ids = sorted({target["doc_id"] for target in case["relevant"]})
            rows = (
                await session.execute(
                    select(Chunk.doc_id, Chunk.section).where(
                        rbac_predicate(scopes[case["id"]]), Chunk.doc_id.in_(doc_ids)
                    )
                )
            ).all()
            counts[case["id"]] = sum(
                1 for doc_id, section in rows if matches_target(doc_id, section, case["relevant"])
            )
    return counts


async def run_arm(
    arm: RetrievalArm,
    corpus: Corpus,
    reranker: Reranker | None,
    cases: Sequence[dict[str, Any]],
    scopes: dict[str, AccessScope],
    gold_counts: dict[str, int],
    repeats: int,
) -> tuple[list[CaseOutcome], float]:
    retriever = HybridRetriever(corpus.db, corpus.embedder, reranker, channels=arm.channels)
    warm_started = time.perf_counter()
    for case in cases[:2]:  # loads ONNX sessions and fills caches: cold start is reported, not averaged in
        await retriever.search(
            scopes[case["id"]],
            [case["query"]],
            top_k=TOP_K,
            backfill_versions=False,
            max_chunks_per_doc=MAX_CHUNKS_PER_DOC,
        )
    cold_start_s = time.perf_counter() - warm_started
    outcomes: list[CaseOutcome] = []
    for case in cases:
        scope = scopes[case["id"]]
        timings: list[float] = []
        chunks: list[RetrievedChunk] = []
        for _ in range(repeats):
            started = time.perf_counter()
            result = await retriever.search(
                scope,
                [case["query"]],
                top_k=TOP_K,
                backfill_versions=False,
                max_chunks_per_doc=MAX_CHUNKS_PER_DOC,
            )
            timings.append((time.perf_counter() - started) * 1000)
            chunks = result.chunks[:TOP_K]
        forbidden = set(case["forbidden_doc_ids"])
        leaked = [
            chunk.chunk_id
            for chunk in chunks
            if chunk.doc_id in forbidden
            or not scope.permits(
                tenant_id=case["tenant_id"], department=chunk.department, clearance_rank=chunk.clearance_rank
            )
        ]
        gains = [is_gold(chunk, case["relevant"]) for chunk in chunks]
        first = next((rank for rank, gain in enumerate(gains, start=1) if gain), None)
        outcomes.append(
            CaseOutcome(
                case_id=case["id"],
                stratum=case["stratum"],
                answerable=bool(case["relevant"]),
                first_gold_rank=first,
                ndcg=ndcg_at_k(gains, gold_counts.get(case["id"], 0)),
                leak=bool(leaked),
                leaked_chunks=leaked,
                latency_ms=statistics.median(timings),
                returned=[f"{chunk.doc_id}:{chunk.section}" for chunk in chunks],
            )
        )
    return outcomes, cold_start_s


def summarize(outcomes: Sequence[CaseOutcome]) -> dict[str, Any]:
    answerable = [o for o in outcomes if o.answerable]
    latencies = [o.latency_ms for o in outcomes]

    def block(items: Sequence[CaseOutcome]) -> dict[str, Any]:
        m = len(items) or 1
        return {
            "n": len(items),
            "recall_at_1": sum(o.hit(1) for o in items) / m,
            "recall_at_5": sum(o.hit(TOP_K) for o in items) / m,
            "mrr_at_5": sum(1.0 / o.first_gold_rank for o in items if o.first_gold_rank) / m,
            "ndcg_at_5": sum(o.ndcg for o in items) / m,
        }

    strata: dict[str, list[CaseOutcome]] = defaultdict(list)
    for outcome in answerable:
        strata[outcome.stratum].append(outcome)
    return {
        **block(answerable),
        "answerable_cases": len(answerable),
        "cases": len(outcomes),
        "rbac_leak_rate": sum(o.leak for o in outcomes) / (len(outcomes) or 1),
        "rbac_leaked_chunks": sum(len(o.leaked_chunks) for o in outcomes),
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
        "by_stratum": {name: block(items) for name, items in sorted(strata.items())},
        "misses_at_5": [o.case_id for o in answerable if not o.hit(TOP_K)],
    }


def _versions() -> dict[str, str]:
    found: dict[str, str] = {}
    for package in ("fastembed", "onnxruntime"):
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            found[package] = "not installed"
    return found


async def run(
    arm_names: Sequence[str], *, repeats: int = 3, settings: Settings | None = None
) -> dict[str, Any]:
    settings = settings or get_settings()
    ensure_generated_data(settings)
    registry = load_registry(settings.tenants_dir)
    cases = load_dataset()
    scopes = {
        case["id"]: scope_for(principal_for(registry.get(case["tenant_id"]), case["user_id"]))
        for case in cases
    }
    arms = [ARMS[name] for name in arm_names]
    started = time.perf_counter()
    corpora: dict[str, Corpus] = {}
    rerankers: dict[str, Reranker | None] = {"none": None, "keyword": KeywordCoverageReranker()}
    results: dict[str, list[CaseOutcome]] = {}
    arm_meta: dict[str, dict[str, Any]] = {}
    try:
        for arm in arms:
            if arm.embedder not in corpora:
                embedder: Embedder = (
                    FastEmbedEmbedder(settings.embedder_model, cache_dir=settings.model_cache_dir)
                    if arm.embedder == "fastembed"
                    else HashingEmbedder()
                )
                corpora[arm.embedder] = await Corpus.build(settings, registry, embedder)
                print(
                    f"[retrieval] indexed {corpora[arm.embedder].chunks} chunks with {embedder.name} "
                    f"in {corpora[arm.embedder].index_s:.1f}s"
                )
            if arm.reranker == "cross_encoder" and "cross_encoder" not in rerankers:
                rerankers["cross_encoder"] = CrossEncoderReranker(
                    settings.reranker_model, cache_dir=settings.model_cache_dir
                )
            corpus = corpora[arm.embedder]
            reranker = rerankers[arm.reranker]
            gold = await gold_counts(corpus.db, cases, scopes)
            outcomes, cold_start = await run_arm(arm, corpus, reranker, cases, scopes, gold, repeats)
            results[arm.name] = outcomes
            arm_meta[arm.name] = {
                "label": arm.label,
                "embedder": corpus.embedder.name,
                "channels": list(arm.channels),
                "reranker": reranker.name if reranker else "none",
                "cold_start_s": round(cold_start, 2),
                "index_time_s": round(corpus.index_s, 2),
            }
            summary = summarize(outcomes)
            print(
                f"[retrieval] {arm.name}: R@1 {summary['recall_at_1']:.1%} R@5 {summary['recall_at_5']:.1%} "
                f"MRR@5 {summary['mrr_at_5']:.3f} leak {summary['rbac_leak_rate']:.1%} "
                f"p50 {summary['latency_p50_ms']:.1f} ms"
            )
    finally:
        for corpus in corpora.values():
            await corpus.aclose()

    summaries = {name: summarize(items) for name, items in results.items()}
    comparison = None
    if BASELINE_ARM in results and CANDIDATE_ARM in results:
        base = [o for o in results[BASELINE_ARM] if o.answerable]
        cand = [o for o in results[CANDIDATE_ARM] if o.answerable]
        comparison = {}
        for k in (1, TOP_K):
            test = mcnemar_exact([o.hit(k) for o in base], [o.hit(k) for o in cand])
            comparison[f"recall_at_{k}"] = {
                "baseline_only": test.only_a,
                "candidate_only": test.only_b,
                "p_value": test.p_value,
            }
    leak_failures = [name for name, s in summaries.items() if s["rbac_leak_rate"] > 0]
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "dataset": DATASET.name,
        "cases": len(cases),
        "answerable_cases": sum(1 for case in cases if case["relevant"]),
        "strata": dict(sorted(Counter(case["stratum"] for case in cases).items())),
        "top_k": TOP_K,
        "max_chunks_per_doc": MAX_CHUNKS_PER_DOC,
        "repeats": repeats,
        "backend": "sqlite-python (Okapi BM25 + cosine in Python)",
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(terse=True),
            "processor": platform.processor() or platform.machine(),
            **_versions(),
        },
        "models": {"embedder": settings.embedder_model, "cross_encoder": settings.reranker_model},
        "arm_order": list(results),  # the JSON is written with sorted keys; this keeps the run order
        "arms": {name: {**arm_meta[name], **summaries[name]} for name in results},
        "comparison": comparison,
        "gate": {
            "passed": not leak_failures,
            "failures": [f"{n}: RBAC leak rate above 0.0%" for n in leak_failures],
        },
        "wall_time_s": round(time.perf_counter() - started, 1),
        "per_case": {
            name: [
                {
                    "id": o.case_id,
                    "stratum": o.stratum,
                    "first_gold_rank": o.first_gold_rank,
                    "ndcg_at_5": round(o.ndcg, 4),
                    "leak": o.leak,
                    "latency_ms": round(o.latency_ms, 2),
                    "top5": o.returned,
                }
                for o in items
            ]
            for name, items in results.items()
        },
    }


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    lines = [
        "# Retrieval Benchmark: Paraphrased & Semantic Queries",
        "",
        f"Generated {report['generated_at']} - dataset `{report['dataset']}` - {report['cases']} cases "
        f"({report['answerable_cases']} answerable + {report['strata'].get('rbac_probe', 0)} RBAC probes) - "
        f"top-{report['top_k']} (at most {report['max_chunks_per_doc']} per document) - "
        f"gate: **{'PASS' if report['gate']['passed'] else 'FAIL'}**",
        "",
        f"Measured on CPU: Python {env['python']}, {env['platform']}, {env['processor']}; "
        f"fastembed {env['fastembed']}, onnxruntime {env['onnxruntime']}. "
        f"Backend: {report['backend']}. Latency = median of {report['repeats']} runs per query, after warm-up.",
        "",
        "| Arm | Recall@1 | Recall@5 | MRR@5 | NDCG@5 | RBAC leak | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, arm in report["arms"].items():
        lines.append(
            f"| `{name}` | {_pct(arm['recall_at_1'])} | {_pct(arm['recall_at_5'])} | {arm['mrr_at_5']:.3f} | "
            f"{arm['ndcg_at_5']:.3f} | {_pct(arm['rbac_leak_rate'])} | {arm['latency_p50_ms']:.1f} | "
            f"{arm['latency_p95_ms']:.1f} |"
        )
    strata = sorted({s for arm in report["arms"].values() for s in arm["by_stratum"]})
    lines += ["", "## Recall@5 / MRR@5 by stratum", ""]
    lines.append(
        "| Arm | "
        + " | ".join(f"{s} (n={next(iter(report['arms'].values()))['by_stratum'][s]['n']})" for s in strata)
        + " |"
    )
    lines.append("|---|" + "---:|" * len(strata))
    for name, arm in report["arms"].items():
        cells = [
            f"{_pct(arm['by_stratum'][s]['recall_at_5'])} / {arm['by_stratum'][s]['mrr_at_5']:.2f}"
            for s in strata
        ]
        lines.append(f"| `{name}` | " + " | ".join(cells) + " |")
    if report["comparison"]:
        lines += ["", f"## Paired comparison: `{CANDIDATE_ARM}` vs `{BASELINE_ARM}` (exact McNemar)", ""]
        for metric, test in report["comparison"].items():
            lines.append(
                f"- {metric}: candidate-only hits {test['candidate_only']}, baseline-only hits "
                f"{test['baseline_only']}, p = {test['p_value']:.4f}"
            )
    lines += ["", "## Arms", ""]
    for name, arm in report["arms"].items():
        lines.append(
            f"- `{name}`: {arm['label']}. Embedder `{arm['embedder']}`, channels {'+'.join(arm['channels'])}, "
            f"reranker `{arm['reranker']}`. Corpus indexing {arm['index_time_s']:.1f}s; first two queries "
            f"(model load / cold start) {arm['cold_start_s']:.2f}s. Misses at 5: "
            f"{', '.join(arm['misses_at_5']) or 'none'}."
        )
    lines += [
        "",
        "## Caveats",
        "",
        f"- Small corpus ({report['answerable_cases']} answerable queries over ~140 short chunks from the generated "
        "PDFs). The queries were written by the same team that wrote the corpus; treat the numbers as a regression "
        "signal and evidence of direction, not as a general retrieval-quality claim.",
        "- Recall@k is success@k (at least one gold chunk in the top k). Gold labels are chunk-level "
        "(document + section), and both versions of a versioned policy clause count as relevant.",
        f"- Production diversity rule: at most {report['max_chunks_per_doc']} chunks of one document in the top "
        f"{report['top_k']} while other documents have candidates (the defense against keyword-stuffed PDFs crowding "
        "out the governing documents). It leaves Recall@k and MRR unchanged here and costs NDCG@5 up to two points, "
        "on queries whose gold chunks all sit in one document.",
        "- Latency is the SQLite path, where BM25 and cosine run in Python over the persona's authorized rows; "
        "Postgres + pgvector moves both into the database. Neural arms add ONNX inference on CPU.",
        "- `bge-small-en-v1.5` is fastembed's ONNX export (Qdrant/bge-small-en-v1.5-onnx-Q); queries carry the "
        "BGE retrieval instruction from the model card.",
        "",
        f'_Wall time {report["wall_time_s"]:.1f}s. Reproduce: `pip install -e ".[dev,neural]"` then '
        "`python -m evals.eval_retrieval`._",
        "",
    ]
    return "\n".join(lines)


def write_reports(report: dict[str, Any], out_dir: Path, stem: str) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out_dir / f"{stem}.json", out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="OpsPilot retrieval benchmark (paraphrased & semantic queries)"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help=f"only arms that need no model download: {', '.join(OFFLINE_ARMS)}",
    )
    parser.add_argument("--arm", action="append", dest="arms", choices=sorted(ARMS), help="run selected arms")
    parser.add_argument("--repeats", type=int, default=3, help="timed runs per query (latency = median)")
    parser.add_argument("--out", type=Path, default=None, help="report directory (default: evals/reports)")
    args = parser.parse_args(argv)
    arms = args.arms or (list(OFFLINE_ARMS) if args.offline else list(ARMS))
    report = asyncio.run(run(arms, repeats=max(1, args.repeats)))
    stem = REPORT_STEM if set(arms) == set(ARMS) else f"{REPORT_STEM}_partial"
    json_path, md_path = write_reports(report, args.out or get_settings().reports_dir, stem)
    print(render_markdown(report))
    print(f"[retrieval] wrote {md_path} and {json_path}")
    if report["gate"]["passed"]:
        return 0
    print("[retrieval] GATE FAILED:\n  " + "\n  ".join(report["gate"]["failures"]), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
