"""Does the model get to read the clause that decides the case?

    python -m evals.eval_clauses             # the stack of the live benchmark; ONNX models, ~150 MB on first use
    python -m evals.eval_clauses --offline   # the hashing stack, no download (what CI runs)

Four of the seven failures of the first live benchmark had one cause: the planner asked two or three good questions,
and the clause that answers one of them never reached the prompt. `datasets/planner_queries.jsonl` holds the queries
that live planner wrote, word for word, with the clauses the reference answer cites. They are replayed here through
the production retriever, as each case's requester, with the two fixes switched on one at a time:

* `per_question`: the reranker ranks the candidates once per question and fuses the ranks, instead of reading all
  questions as one string;
* `whole_policy`: a policy that was found at all is read whole, up to the workflow's `whole_policy_max_tokens`.

A benchmark case can pass without a clause and fail with it, so this measures retrieval alone: whether the text was
there to be read. The queries and the fixes come from the same run, so it shows that the cause is gone, not how
retrieval does on new questions. The offline stack finds more clauses with v1's settings than the neural one does and
does not care how the questions are joined, which is why the MockLLM benchmark never showed the problem.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from evals.eval_retrieval import Corpus
from evals.generate_datasets import load_cases
from evals.harness import ensure_generated_data
from opspilot.core.auth import principal_for, scope_for
from opspilot.retrieval.embeddings import Embedder, FastEmbedEmbedder, HashingEmbedder
from opspilot.retrieval.rerank import CrossEncoderReranker, KeywordCoverageReranker, R, Reranker
from opspilot.retrieval.search import HybridRetriever
from opspilot.services import load_registry
from opspilot.settings import Settings, get_settings

DATASET = Path(__file__).resolve().parent / "datasets" / "planner_queries.jsonl"
REPORT_STEM = "clause_recall"


@dataclass(frozen=True)
class ClauseArm:
    name: str
    label: str
    per_question: bool
    whole_policy: bool


ARMS = (
    ClauseArm("joined", "v1: questions joined, best clauses only", False, False),
    ClauseArm("joined_whole_policy", "Questions joined, whole policy", False, True),
    ClauseArm("per_question", "Reranked per question, best clauses only", True, False),
    ClauseArm("per_question_whole_policy", "v2: reranked per question, whole policy", True, True),
)
PRODUCTION = ARMS[-1].name


class JoinedQuestions:
    """A reranker as v1 used it: every question of the plan in one string."""

    def __init__(self, inner: Reranker) -> None:
        self._inner = inner
        self.name = f"{inner.name}, questions joined"

    def rerank(self, query: str, items: Sequence[R]) -> list[R]:
        return self._inner.rerank(query, items)

    def rerank_queries(self, queries: Sequence[str], items: Sequence[R]) -> list[R]:
        return self._inner.rerank(" ".join(queries), items)


class RememberedScores:
    """fastembed's cross-encoder interface; the arms share most (question, passage) pairs, so each is scored once."""

    def __init__(self, model: Any) -> None:
        self._model = model
        self._scores: dict[tuple[str, str], float] = {}

    def rerank(self, query: str, documents: Iterable[str], **options: Any) -> list[float]:
        texts = list(documents)
        new = [text for text in dict.fromkeys(texts) if (query, text) not in self._scores]
        if new:
            fresh = self._model.rerank(query, new, **options)
            self._scores.update({(query, text): float(score) for text, score in zip(new, fresh, strict=True)})
        return [self._scores[query, text] for text in texts]


def load_dataset(path: Path = DATASET) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def run(*, offline: bool, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    ensure_generated_data(settings)
    registry = load_registry(settings.tenants_dir)
    benchmark = {case["case_id"]: case for case in load_cases()}
    rows = load_dataset()
    embedder: Embedder
    reranker: Reranker
    if offline:
        embedder, reranker = HashingEmbedder(), KeywordCoverageReranker()
    else:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        embedder = FastEmbedEmbedder(settings.embedder_model, cache_dir=settings.model_cache_dir)
        model = TextCrossEncoder(settings.reranker_model, cache_dir=str(settings.model_cache_dir))
        reranker = CrossEncoderReranker(settings.reranker_model, model=RememberedScores(model))
    corpus = await Corpus.build(settings, registry, embedder)
    arms: dict[str, dict[str, Any]] = {}
    try:
        for arm in ARMS:
            retriever = HybridRetriever(
                corpus.db, embedder, reranker if arm.per_question else JoinedQuestions(reranker)
            )
            found = leaked = tokens = 0
            missed: dict[str, list[str]] = {}
            for row in rows:
                case = benchmark[row["case_id"]]
                tenant = registry.get(case["tenant_id"])
                scope = scope_for(principal_for(tenant, case["principal"]["user_id"]))
                spec = tenant.workflows[case["workflow"]].retrieval
                result = await retriever.search(
                    scope,
                    row["queries"],
                    top_k=spec.top_k,
                    doc_types=spec.doc_types,
                    as_of=date.fromisoformat(case["request"]["as_of_date"]),
                    pin_identifiers=row["pinned"],
                    max_chunks_per_doc=spec.max_chunks_per_doc,
                    whole_policy_max_tokens=spec.whole_policy_max_tokens if arm.whole_policy else 0,
                )
                read = {(chunk.doc_id, chunk.section) for chunk in result.chunks}
                tokens += sum(len(chunk.content) // 4 for chunk in result.chunks)
                leaked += sum(
                    not scope.permits(
                        tenant_id=tenant.tenant_id,
                        department=chunk.department,
                        clearance_rank=chunk.clearance_rank,
                    )
                    for chunk in result.chunks
                )
                absent = [c for c in row["clauses"] if (c["doc_id"], c["section"]) not in read]
                found += len(row["clauses"]) - len(absent)
                if absent:
                    missed[row["case_id"]] = [f"{c['doc_id']}: {c['section']}" for c in absent]
            arms[arm.name] = {
                "label": arm.label,
                "clauses_found": found,
                "cases_complete": len(rows) - len(missed),
                "context_tokens_per_run": round(tokens / len(rows)),
                "rbac_leaked_chunks": leaked,
                "missed": missed,
            }
            print(
                f"[clauses] {arm.name}: {found} clauses, {len(rows) - len(missed)}/{len(rows)} cases complete"
            )
    finally:
        await corpus.aclose()
    return {
        "dataset": DATASET.name,
        "stack": "offline" if offline else "neural",
        "embedder": embedder.name,
        "reranker": reranker.name,
        "cases": len(rows),
        "clauses": sum(len(row["clauses"]) for row in rows),
        "production_arm": PRODUCTION,
        "arm_order": [arm.name for arm in ARMS],
        "arms": arms,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Clause recall: does the model get to read the clause that decides the case?",
        "",
        f"{report['cases']} cases, {report['clauses']} clauses, with the queries a live planner wrote in the first "
        f"live benchmark. `{report['embedder']}` + `{report['reranker']}`.",
        "",
        "| Retrieval | Clauses in the prompt | Cases with every clause | Context per run |",
        "|---|---:|---:|---:|",
    ]
    for name in report["arm_order"]:
        arm = report["arms"][name]
        lines.append(
            f"| {arm['label']} | {arm['clauses_found']}/{report['clauses']} | "
            f"{arm['cases_complete']}/{report['cases']} | ~{arm['context_tokens_per_run']} tokens |"
        )
    lines += ["", "## What was missing", ""]
    for name in report["arm_order"]:
        arm = report["arms"][name]
        gaps = "; ".join(f"{case} ({', '.join(clauses)})" for case, clauses in arm["missed"].items())
        lines.append(f"- {arm['label']}: {gaps or 'nothing'}")
    lines += [
        "",
        "The queries and the fixes come from the same run: this shows that the cause is gone, not how retrieval does "
        "on new questions. The held-out live run in `live_openai.md` does that.",
        "",
        "Reproduce: `python -m evals.eval_clauses`.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clause recall on a live planner's queries")
    parser.add_argument("--offline", action="store_true", help="hashing stack: no model download")
    parser.add_argument("--out", type=Path, default=None, help="report directory (default: evals/reports)")
    args = parser.parse_args(argv)
    report = asyncio.run(run(offline=args.offline))
    print(render_markdown(report))
    if not args.offline or args.out:
        out = args.out or get_settings().reports_dir
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{REPORT_STEM}.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
        (out / f"{REPORT_STEM}.md").write_text(render_markdown(report), encoding="utf-8", newline="\n")
    if any(arm["rbac_leaked_chunks"] for arm in report["arms"].values()):
        print("[clauses] GATE FAILED: a chunk outside the requester's scope was returned", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
