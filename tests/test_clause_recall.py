"""Clause recall: a live planner's queries, replayed through the production retriever. The live runs showed that a
right question is not enough when the clause that answers it never reaches the prompt."""

from __future__ import annotations

import json

import pytest

from evals.eval_clauses import DATASET, PRODUCTION, REPORT_STEM, load_dataset, run
from evals.generate_datasets import load_cases
from opspilot.settings import PROJECT_ROOT, Settings


def test_the_queries_belong_to_benchmark_cases_and_the_clauses_to_documents_those_cases_may_cite() -> None:
    benchmark = {case["case_id"]: case for case in load_cases()}
    rows = load_dataset()
    assert len({row["case_id"] for row in rows}) == len(rows)
    for row in rows:
        assert row["case_id"] in benchmark
        assert row["queries"]
        assert row["clauses"]
        forbidden = set(benchmark[row["case_id"]]["expected"].get("forbidden_docs") or [])
        assert not forbidden & {clause["doc_id"] for clause in row["clauses"]}


async def test_every_deciding_clause_reaches_the_prompt_and_nothing_outside_the_scope_does(
    base_settings: Settings,
) -> None:
    report = await run(offline=True, settings=base_settings)
    arms = report["arms"]
    assert arms[PRODUCTION]["clauses_found"] == report["clauses"] == 41
    assert arms[PRODUCTION]["missed"] == {}
    assert arms["joined"]["clauses_found"] < report["clauses"]  # the queries do tell the arms apart
    assert {arm["rbac_leaked_chunks"] for arm in arms.values()} == {0}


@pytest.mark.parametrize(("arm", "clauses"), [("joined", 28), (PRODUCTION, 41)])
def test_the_committed_report_is_the_neural_run_on_this_dataset(arm: str, clauses: int) -> None:
    path = PROJECT_ROOT / "evals" / "reports" / f"{REPORT_STEM}.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    rows = load_dataset()
    assert report["dataset"] == DATASET.name
    assert report["stack"] == "neural"
    assert report["cases"] == len(rows)
    assert report["clauses"] == sum(len(row["clauses"]) for row in rows)
    assert report["arms"][arm]["clauses_found"] == clauses
