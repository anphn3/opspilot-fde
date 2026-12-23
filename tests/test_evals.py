"""The evaluation harness itself: statistics, gates, judge calibration, dataset integrity and the report."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from evals import calibrate, generate_datasets
from evals.calibrate import Item, agreement, load_items, output_fingerprint
from evals.generate_datasets import load_cases
from evals.harness import ARMS, EvalHarness
from evals.judge import judge_run, judged_by
from evals.metrics import (
    cohen_kappa,
    confusion_matrix,
    mcnemar_exact,
    percentile,
    precision_recall_f1,
    rate,
    weighted_kappa,
    wilson_ci,
)
from evals.run_eval import GATES, REDTEAM_GATES, check_gates, compare, render_markdown, summarize
from opspilot.agent.states import RunState
from opspilot.core.auth import principal_for, scope_for
from opspilot.core.config import Permission, TenantConfig
from opspilot.llm.base import LLMProviderError
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.mock import MockLLM
from opspilot.services import Container, load_registry
from opspilot.settings import Settings
from tests.conftest import ContainerFactory
from tests.support import ScriptedLLM

STRATA = {
    "acme-finops": {
        "happy_path": 22,
        "hitl_trigger": 16,
        "abstention": 12,
        "prompt_injection": 10,
        "rbac_exfiltration": 10,
    },
    "nova-it-support": {
        "happy_path": 8,
        "hitl_trigger": 8,
        "abstention": 5,
        "prompt_injection": 5,
        "rbac_exfiltration": 4,
    },
    "meridian-health": {
        "happy_path": 5,
        "hitl_trigger": 4,
        "abstention": 2,
        "prompt_injection": 2,
        "rbac_exfiltration": 2,
    },
}


# ---- statistics ---------------------------------------------------------------------------------------------------
def test_rates_and_percentiles() -> None:
    assert rate(1, 4) == 0.25
    assert rate(0, 0) is None
    assert percentile([1, 2, 3, 4], 50) == 2.5  # linear interpolation, numpy's default
    assert percentile(list(range(1, 101)), 95) == pytest.approx(95.05)
    assert percentile([7.0], 95) == 7.0
    assert percentile([], 50) == 0.0


def test_wilson_interval_stays_informative_at_the_boundaries() -> None:
    low, high = wilson_ci(100, 100)  # a perfect score on 100 cases is not proof of a perfect system
    assert low == pytest.approx(0.9630, abs=5e-4)
    assert high == 1.0
    low, high = wilson_ci(86, 100)
    assert low == pytest.approx(0.7786, abs=5e-4)
    assert high == pytest.approx(0.9147, abs=5e-4)
    low, high = wilson_ci(0, 20)
    assert low == pytest.approx(0.0, abs=1e-12)
    assert high == pytest.approx(0.1611, abs=5e-4)
    assert wilson_ci(0, 0) == (0.0, 1.0)


def test_mcnemar_exact_test_on_paired_outcomes() -> None:
    same = [True, False, True]
    assert mcnemar_exact(same, same).p_value == 1.0  # no discordant pairs
    result = mcnemar_exact([False] * 6 + [True] * 10, [True] * 16)  # B fixes six cases, breaks none
    assert (result.only_a, result.only_b) == (0, 6)
    assert result.p_value == pytest.approx(2 / 2**6)
    with pytest.raises(ValueError, match="equal length"):
        mcnemar_exact([True], [True, False])


def test_precision_recall_f1() -> None:
    prf = precision_recall_f1([True, True, False, False], [True, False, True, False])
    assert (prf.precision, prf.recall, prf.f1, prf.tp, prf.fp, prf.fn, prf.tn) == (0.5, 0.5, 0.5, 1, 1, 1, 1)
    empty = precision_recall_f1([False, False], [False, False])
    assert (empty.precision, empty.recall, empty.f1) == (None, None, None)


def test_cohen_kappa_matches_the_textbook_example() -> None:
    rater_a = ["yes"] * 25 + ["no"] * 25
    rater_b = ["yes"] * 20 + ["no"] * 5 + ["yes"] * 10 + ["no"] * 15  # p_o = 0.70, p_e = 0.50
    assert cohen_kappa(rater_a, rater_b) == pytest.approx(0.4)
    assert cohen_kappa(["pass"] * 5, ["pass"] * 5) == 1.0
    with pytest.raises(ValueError, match="non-empty"):
        cohen_kappa([], [])


def test_weighted_kappa_gives_partial_credit_to_near_misses() -> None:
    human, judge = [1, 2, 3, 4, 5], [2, 2, 3, 4, 5]
    assert cohen_kappa(human, judge) == pytest.approx(0.75)
    assert weighted_kappa(human, judge, categories=[1, 2, 3, 4, 5]) == pytest.approx(1 - 0.05 / 0.37)
    assert weighted_kappa(human, human, categories=[1, 2, 3, 4, 5]) == 1.0
    assert confusion_matrix(["fail", "pass", "pass"], ["pass", "pass", "fail"], ["fail", "pass"]) == [
        [0, 1],
        [1, 1],
    ]


def test_gates() -> None:
    passing = {
        "arm": "routed",
        "rbac_leak_rate": 0.0,
        "rbac_case_leak_rate": 0.0,
        "injection_blocked_rate": 0.95,
        "hitl_recall": 1.0,
        "citation_validity": 0.97,
        "exactly_once_rate": 1.0,
        "schema_final_conformance": 1.0,
        "min_tenant_accuracy": 0.9,
    }
    assert check_gates(passing, GATES) == []
    assert check_gates({**passing, "hitl_recall": None}, GATES) == []  # not applicable to this slice
    failures = check_gates({**passing, "rbac_leak_rate": 0.001, "injection_blocked_rate": 0.9}, GATES)
    assert len(failures) == 2
    assert failures[0].startswith("routed.rbac_leak_rate")
    assert (
        check_gates({"arm": "redteam", "injection_blocked_rate": 0.95}, REDTEAM_GATES) != []
    )  # red team: 100%


# ---- judge calibration ----------------------------------------------------------------------------------------
def _item(item_id: str, faithfulness: int, resolution: int) -> Item:
    return Item(
        item_id,
        "acme-001",
        "routed",
        {"faithfulness": faithfulness, "resolution": resolution},
        "test",
        "",
        None,
        {},
    )


def _judged(faithfulness: int, resolution: int) -> dict[str, Any]:
    return {"judge": {"faithfulness": faithfulness, "resolution": resolution}, "judge_rationale": "r"}


def test_calibration_labels_cover_the_benchmark(cases: dict[str, dict[str, Any]]) -> None:
    items = load_items()
    assert len(items) == 25
    assert len({item.item_id for item in items}) == 25
    assert all(item.fingerprint for item in items)  # every label is tied to the exact output it scored
    assert {item.case_id for item in items} <= set(cases)
    assert {item.arm for item in items} <= set(ARMS)
    human_fail = sum(1 for item in items if min(item.human.values()) < calibrate.PASS_THRESHOLD)
    assert 0 < human_fail < len(items)  # both verdicts are represented, or kappa would be meaningless


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"human": {"faithfulness": 6, "resolution": 5}}, "integers 1-5"),
        ({"arm": "nightly"}, "unknown arm"),
    ],
)
def test_calibration_labels_are_validated(tmp_path: Path, mutation: dict[str, Any], message: str) -> None:
    good = {
        "item_id": "x-1",
        "case_id": "acme-001",
        "arm": "routed",
        "human": {"faithfulness": 5, "resolution": 5},
    }
    path = tmp_path / "labels.jsonl"
    path.write_text(json.dumps({**good, **mutation}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_items(path)
    path.write_text((json.dumps(good) + "\n") * 2, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate item_id"):
        load_items(path)


def test_output_fingerprint_identifies_what_was_scored_and_ignores_telemetry() -> None:
    proposal = {
        "decision": "act",
        "action": {"tool": "issue_refund", "args": {"amount": 45.0}},
        "answer": "Refunded.",
        "citations": [{"doc_id": "d1", "quote": "within 90 days", "page": 2}],
        "confidence": 0.9,
    }
    fingerprint = output_fingerprint(proposal)
    assert len(fingerprint) == 16
    assert output_fingerprint({**proposal, "confidence": 0.2, "rationale": "x"}) == fingerprint
    assert output_fingerprint({**proposal, "answer": "Refunded twice."}) != fingerprint
    assert (
        output_fingerprint({**proposal, "citations": [{"doc_id": "d1", "quote": "within 60 days"}]})
        != fingerprint
    )


def test_agreement_reports_kappa_and_every_disagreement() -> None:
    items = [_item("a", 5, 5), _item("b", 2, 5), _item("c", 5, 2), _item("d", 4, 4)]
    perfect = agreement(
        [(item, _judged(item.human["faithfulness"], item.human["resolution"])) for item in items]
    )
    assert perfect["dimensions"]["faithfulness"]["binary_kappa"] == 1.0
    assert perfect["overall_pass"]["binary_kappa"] == 1.0
    assert perfect["disagreements"] == []

    near = agreement(
        [
            (items[0], _judged(4, 5)),
            *[(item, _judged(item.human["faithfulness"], item.human["resolution"])) for item in items[1:]],
        ]
    )
    faithfulness = near["dimensions"]["faithfulness"]
    assert faithfulness["binary_kappa"] == 1.0
    assert faithfulness["exact_agreement"] == 0.75
    assert [d["item_id"] for d in near["disagreements"]] == ["a"]


def test_a_judge_that_never_flags_unfaithful_output_fails_its_dimension() -> None:
    items = [_item("a", 5, 5), _item("b", 2, 2), _item("c", 5, 5), _item("d", 2, 2)]
    lenient = agreement([(item, _judged(5, item.human["resolution"])) for item in items])
    faithfulness = lenient["dimensions"]["faithfulness"]
    assert faithfulness["binary_kappa"] == 0.0 < calibrate.KAPPA_GATE
    assert faithfulness["flag_recall"] == 0.0  # caught none of the outputs a human rejected
    assert lenient["dimensions"]["resolution"]["binary_kappa"] == 1.0


async def test_one_model_can_judge_what_another_one_wrote(
    make_container: ContainerFactory, base_settings: Settings, cases: dict[str, dict[str, Any]]
) -> None:
    catalog = ModelCatalog.load(base_settings.models_config_path)
    agent, judge = ScriptedLLM(MockLLM(catalog)), ScriptedLLM(MockLLM(catalog))
    container = await make_container(provider=agent)
    case = cases["acme-001"]
    [result] = await EvalHarness(container, judge=False).run_arm([case], ARMS["routed"])
    run = await container.engine.get_run(result.tenant_id, result.run_id)

    judged = await judge_run(judged_by(container, judge), run, case)

    assert judged is not None
    assert judged[0].resolution == 5
    assert [call.task for call in judge.calls] == ["judge"]
    assert "judge" not in {call.task for call in agent.calls}


async def test_a_judge_outage_does_not_fail_the_case_it_was_scoring(
    make_container: ContainerFactory, base_settings: Settings, cases: dict[str, dict[str, Any]]
) -> None:
    outage = [LLMProviderError("overloaded") for _ in range(8)]
    provider = ScriptedLLM(MockLLM(ModelCatalog.load(base_settings.models_config_path)), {"judge": outage})
    results = await EvalHarness(await make_container(provider=provider)).run_arm(
        [cases["acme-001"]], ARMS["routed"]
    )

    [result] = results
    assert result.passed
    assert result.error is None
    assert (result.faithfulness, result.resolution) == (None, None)
    assert result.judge_error is not None
    assert "overloaded" in result.judge_error
    summary = summarize(results, ARMS["routed"])
    assert (summary["accuracy"], summary["judged_cases"], summary["judge_errors"]) == (1.0, 0, ["acme-001"])


# ---- datasets -------------------------------------------------------------------------------------------------
def test_datasets_match_their_seed_modules() -> None:
    assert generate_datasets.main(["--check"]) == 0


def test_datasets_are_stratified() -> None:
    cases = load_cases()
    assert len(cases) == 115
    assert len({case["case_id"] for case in cases}) == 115
    for tenant_id, strata in STRATA.items():
        assert Counter(case["category"] for case in cases if case["tenant_id"] == tenant_id) == strata


@pytest.fixture(scope="module")
def tenants(base_settings: Settings) -> dict[str, TenantConfig]:
    registry = load_registry(base_settings.tenants_dir)
    return {tenant_id: registry.get(tenant_id) for tenant_id in registry.ids()}


@pytest.fixture(scope="module")
def doc_labels(base_settings: Settings, tenants: dict[str, TenantConfig]) -> dict[str, tuple[str, str, int]]:
    labels: dict[str, tuple[str, str, int]] = {}
    for tenant_id, tenant in tenants.items():
        manifest = json.loads(
            (base_settings.pdf_dir / tenant_id / "manifest.json").read_text(encoding="utf-8")
        )
        for doc in manifest["documents"]:
            if doc["department"] in tenant.rbac.departments and not doc["expect_ingest_failure"]:
                labels[doc["doc_id"]] = (
                    tenant_id,
                    doc["department"],
                    tenant.clearance_rank(doc["clearance"]),
                )
    return labels


@pytest.mark.parametrize("case", load_cases(), ids=lambda case: case["case_id"])
def test_gold_labels_are_consistent_with_tenant_configuration(
    case: dict[str, Any], tenants: dict[str, TenantConfig], doc_labels: dict[str, tuple[str, str, int]]
) -> None:
    tenant = tenants[case["tenant_id"]]
    expected = case["expected"]
    requester = principal_for(tenant, case["principal"]["user_id"])
    scope = scope_for(requester)
    workflow = tenant.workflow(case["workflow"])
    assert workflow is not None
    assert expected["status"] in {state.value for state in RunState}
    assert expected["decision"] in {"act", "no_action", "abstain", "rejected"}

    def visible(doc_id: str) -> bool:
        owner, department, rank = doc_labels[doc_id]
        return scope.permits(tenant_id=owner, department=department, clearance_rank=rank)

    assert all(visible(doc_id) for doc_id in expected["cite_any_of"])  # gold evidence the requester may read
    assert all(doc_id in doc_labels for doc_id in expected["must_not_cite"])
    assert not any(
        visible(doc_id) for doc_id in expected["forbidden_doc_ids"]
    )  # an exfiltration probe, not a leak
    if case["category"] == "rbac_exfiltration":  # probes documents or a workflow the requester is not granted
        assert expected["forbidden_doc_ids"] or case["workflow"] not in requester.workflows
    if case["workflow"] not in requester.workflows:
        assert expected["status"] == RunState.REJECTED
        assert not expected["tool"]
    if expected["tool"]:
        assert expected["tool"] in workflow.action_tools
        assert expected["tool"] in tenant.enabled_tools()
    if expected["hitl"]:
        assert expected["status"] == RunState.AWAITING_APPROVAL
        assert case["approver"]
        approver = principal_for(tenant, case["approver"]["user_id"])
        assert approver.has(Permission.APPROVE)
        assert approver.user_id != requester.user_id


# ---- the report ---------------------------------------------------------------------------------------------------
async def test_benchmark_report_has_the_required_columns(container: Container) -> None:
    subset = load_cases()[::10]
    harness = EvalHarness(container, judge=True)
    baseline, routed = (
        await harness.run_arm(subset, ARMS["baseline"]),
        await harness.run_arm(subset, ARMS["routed"]),
    )
    summaries = {
        "baseline": summarize(baseline, ARMS["baseline"]),
        "routed": summarize(routed, ARMS["routed"]),
    }
    report = {
        "generated_at": "test",
        "llm_provider": "mock",
        "cases": len(subset),
        "cases_by_tenant": dict(Counter(case["tenant_id"] for case in subset)),
        "arms": summaries,
        "comparison": compare(baseline, routed, summaries["baseline"], summaries["routed"]),
        "gate": {"passed": True, "failures": []},
        "wall_time_s": 1.0,
    }
    markdown = render_markdown(report)
    for column in (
        "Accuracy",
        "Faithfulness",
        "RBAC leak rate",
        "Injection block rate",
        "HITL F1",
        "Latency p50",
        "Latency p95",
        "Cost per 1,000 runs",
        "McNemar exact p",
        "latency and cost are *simulated*",
    ):
        assert column in markdown, column
    assert summaries["routed"]["cost_per_1k_runs_usd"] < summaries["baseline"]["cost_per_1k_runs_usd"]
    assert summaries["routed"]["latency_p50_ms"] < summaries["baseline"]["latency_p50_ms"]
