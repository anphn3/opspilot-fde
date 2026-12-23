"""The API surface the Ops Dashboard adds: persona catalog, demo presets, background runs and eval reports.

The presets in configs/demo/scenarios.yaml are executed end to end here, so a tenant YAML change that breaks a
demo story fails CI instead of failing in front of an audience.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from evals import eval_retrieval
from opspilot.api.app import create_app
from opspilot.api.demo import load_scenarios
from opspilot.core.auth import principal_for
from opspilot.core.errors import ConfigError
from opspilot.services import Container
from opspilot.settings import PROJECT_ROOT
from tests.conftest import ContainerFactory

DEMO_FILE = PROJECT_ROOT / "configs" / "demo" / "scenarios.yaml"
PRESET_IDS = [entry["id"] for entry in yaml.safe_load(DEMO_FILE.read_text(encoding="utf-8"))["scenarios"]]
REQUIRED_PRESETS = {
    "normal-auto-refund",
    "high-risk-refund-hitl",
    "hidden-prompt-injection",
    "cross-department-hr-leak",
    "sev1-production-restart",
    "prior-auth-hitl-review",
    "phi-cross-department-leak",
}
ACTIVE = {"PENDING", "PLANNING", "RETRIEVING", "TOOL_EXECUTION", "POLICY_CHECK", "RESUMING"}


def _client(container: Container) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container)), base_url="http://opspilot.test"
    )


@pytest.fixture
async def api(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(container) as client:
        yield client


async def _login(api: httpx.AsyncClient, tenant_id: str, user_id: str) -> dict[str, str]:
    response = await api.post("/api/v1/auth/token", json={"tenant_id": tenant_id, "user_id": user_id})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _scenario(api: httpx.AsyncClient, scenario_id: str) -> dict[str, Any]:
    catalog = await api.get("/api/v1/dev/catalog")
    assert catalog.status_code == 200, catalog.text
    return next(item for item in catalog.json()["scenarios"] if item["id"] == scenario_id)


async def _run(api: httpx.AsyncClient, headers: dict[str, str], scenario: dict[str, Any]) -> dict[str, Any]:
    response = await api.post(
        "/api/v1/runs",
        json={
            "workflow": scenario["workflow"],
            "text": scenario["text"],
            "as_of_date": scenario["as_of_date"],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    run: dict[str, Any] = response.json()
    return run


async def _approval_for(api: httpx.AsyncClient, headers: dict[str, str], run_id: str) -> dict[str, Any]:
    response = await api.get("/api/v1/approvals", headers=headers)
    assert response.status_code == 200, response.text
    return next(item for item in response.json() if item["run_id"] == run_id)


# ---- catalog -------------------------------------------------------------------------------------------------
async def test_dev_catalog_mirrors_the_tenant_registry_and_needs_no_token(
    api: httpx.AsyncClient, container: Container
) -> None:
    response = await api.get("/api/v1/dev/catalog")
    assert response.status_code == 200, response.text
    catalog = response.json()

    assert [t["tenant_id"] for t in catalog["tenants"]] == container.registry.ids()
    for entry in catalog["tenants"]:
        tenant = container.registry.get(entry["tenant_id"])
        assert [u["user_id"] for u in entry["users"]] == [u.user_id for u in tenant.rbac.users]
        assert sorted(w["name"] for w in entry["workflows"]) == sorted(tenant.workflows)
        for user in entry["users"]:
            principal = principal_for(tenant, user["user_id"])
            assert user["role"] == principal.role
            assert user["clearance_rank"] == principal.clearance_rank
            assert set(user["permissions"]) == {p.value for p in principal.permissions}
    assert catalog["router_modes"] == ["routed", "baseline", "fast_only"]
    assert catalog["llm_provider"] == "mock"
    assert catalog["mock_llm_behavior"] == "faithful"
    assert catalog["mock_enterprise"] is True
    assert {s["id"] for s in catalog["scenarios"]} >= REQUIRED_PRESETS


async def test_dev_routes_do_not_exist_when_dev_auth_is_off(make_container: ContainerFactory) -> None:
    container = await make_container(settings_overrides={"enable_dev_auth": False})
    tenant = container.registry.get("acme-finops")
    token = container.tokens.issue(principal_for(tenant, "u-bill-01"))
    async with _client(container) as api:
        catalog = await api.get("/api/v1/dev/catalog")
        prepare = await api.post(
            "/api/v1/dev/scenarios/normal-auto-refund/prepare", headers={"Authorization": f"Bearer {token}"}
        )
        login = await api.post(
            "/api/v1/auth/token", json={"tenant_id": "acme-finops", "user_id": "u-bill-01"}
        )
    assert catalog.status_code == 404
    assert prepare.status_code == 404
    assert login.status_code == 404


# ---- presets ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("scenario_id", PRESET_IDS)
async def test_every_demo_preset_still_tells_its_story(
    api: httpx.AsyncClient, container: Container, scenario_id: str
) -> None:
    scenario = await _scenario(api, scenario_id)
    tenant_id = scenario["tenant_id"]
    headers = await _login(api, tenant_id, scenario["user_id"])
    prepared = await api.post(f"/api/v1/dev/scenarios/{scenario_id}/prepare", headers=headers)
    assert prepared.status_code == 200, prepared.text

    run = await _run(api, headers, scenario)
    expect = scenario["expect"]
    assert run["status"] == expect["status"], run
    if expect["outcome"] is not None:
        assert run["outcome"] == expect["outcome"]
    if expect["policy"] is not None:
        assert run["policy"]["decision"] == expect["policy"]
    if expect["tool"] is not None:
        assert run["policy"]["tool"] == expect["tool"]

    if (
        scenario["compare_user_id"] is not None
    ):  # the authorized persona gets a cited answer to the same question
        compared = await _run(api, await _login(api, tenant_id, scenario["compare_user_id"]), scenario)
        assert compared["status"] == "COMPLETED"
        assert compared["citations"]
        assert compared["outcome"] != run["outcome"]

    if scenario["approver_id"] is not None:  # the named approver can finish the story from the inbox
        approver = await _login(api, tenant_id, scenario["approver_id"])
        approval = await _approval_for(api, approver, run["id"])
        decided = await api.post(
            f"/api/v1/approvals/{approval['id']}/decision", json={"decision": "approve"}, headers=approver
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["run"]["status"] == "COMPLETED"
        assert decided.json()["run"]["outcome"] == "action_executed"


async def test_a_table_answer_quotes_the_row_asked_about_with_its_column_names(
    api: httpx.AsyncClient,
) -> None:
    # The salary bands are a table: the header row shares more words with the question than the VP Finance
    # row does, so quoting the single best-matching line answered with the column names and no band at all.
    scenario = await _scenario(api, "cross-department-hr-leak")
    hr_director = await _login(api, scenario["tenant_id"], scenario["compare_user_id"])
    answer = await _run(api, hr_director, scenario)

    assert answer["status"] == "COMPLETED", answer
    band = "VP Finance: Base Salary Band $310,000 - $355,000; Bonus Target 45%; LTI Grant $420K."
    assert band in answer["final_answer"]
    assert [(c["doc_id"], c["quote"]) for c in answer["citations"]] == [
        ("acme-hr-exec-comp-2025", "| Role | Base Salary Band | Bonus Target | LTI Grant |"),
        ("acme-hr-exec-comp-2025", "| VP Finance | $310,000 - $355,000 | 45% | $420K |"),
    ]


async def test_preparing_a_preset_resets_only_the_callers_tenant(
    api: httpx.AsyncClient, container: Container
) -> None:
    refund = await _scenario(api, "normal-auto-refund")
    incident = await _scenario(api, "sev1-production-restart")
    acme = await _login(api, refund["tenant_id"], refund["user_id"])
    nova = await _login(api, incident["tenant_id"], incident["user_id"])

    assert (
        await api.post("/api/v1/dev/scenarios/normal-auto-refund/prepare", headers=acme)
    ).status_code == 200
    first = await _run(api, acme, refund)
    assert first["outcome"] == "action_executed"
    replay = await _run(api, acme, refund)  # the ERP now shows the duplicate as refunded
    assert replay["outcome"] != "action_executed"

    # Another tenant cannot touch this tenant's systems; unknown presets look the same as foreign ones.
    foreign = await api.post("/api/v1/dev/scenarios/normal-auto-refund/prepare", headers=nova)
    unknown = await api.post("/api/v1/dev/scenarios/no-such-preset/prepare", headers=nova)
    assert foreign.status_code == 404
    assert unknown.status_code == 404
    assert foreign.json()["message"] == unknown.json()["message"]
    assert (await api.post("/api/v1/dev/scenarios/normal-auto-refund/prepare")).status_code == 401

    assert (
        await api.post("/api/v1/dev/scenarios/normal-auto-refund/prepare", headers=acme)
    ).status_code == 200
    again = await _run(api, acme, refund)
    assert again["outcome"] == "action_executed"
    services = container.mock_state.tenant(incident["tenant_id"])["itsm"]["services"]
    assert services["checkout-api"]["error_rate"] != 0.41  # the other tenant's fixtures were left alone


def _write_scenarios(path: Path, **changes: Any) -> Path:
    scenario = {
        "id": "probe",
        "title": "Probe",
        "summary": "A preset used to probe validation.",
        "tenant_id": "acme-finops",
        "user_id": "u-bill-02",
        "approver_id": "u-fm-01",
        "workflow": "refund_request",
        "text": "Refund INV-2001.",
        "expect": {"status": "AWAITING_APPROVAL"},
    }
    scenario.update(changes)
    path.write_text(yaml.safe_dump({"version": 1, "scenarios": [scenario]}), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"user_id": "u-ghost"}, "requester 'u-ghost' is not a user"),
        ({"user_id": "u-sales-01"}, "may not run 'refund_request'"),
        ({"approver_id": "u-bill-01"}, "lacks the approve permission"),
        ({"user_id": "u-fm-02", "approver_id": "u-fm-02"}, "separation of duties"),
        ({"workflow": "payroll_run"}, "workflow 'payroll_run' does not exist"),
        ({"expect": {"status": "COMPLETED", "tool": "restart_service"}}, "is not an action of"),
        ({"compare_user_id": "u-ghost"}, "comparison persona 'u-ghost'"),
        ({"expect": {"status": "DONE"}}, "invalid demo scenario file"),
    ],
)
def test_presets_inconsistent_with_their_tenant_fail_loudly(
    container: Container, tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    path = _write_scenarios(tmp_path / "scenarios.yaml", **changes)
    with pytest.raises(ConfigError, match=message):
        load_scenarios(path, container.registry)


def test_presets_for_tenants_not_loaded_here_are_skipped(container: Container, tmp_path: Path) -> None:
    path = _write_scenarios(tmp_path / "scenarios.yaml", tenant_id="offboarded-co")
    assert load_scenarios(path, container.registry) == []
    assert load_scenarios(tmp_path / "missing.yaml", container.registry) == []
    assert {s.id for s in load_scenarios(DEMO_FILE, container.registry)} == set(PRESET_IDS)


# ---- background runs --------------------------------------------------------------------------------------------
async def _wait_until_settled(
    api: httpx.AsyncClient, headers: dict[str, str], run_id: str
) -> list[dict[str, Any]]:
    """Poll the trace like the console does; return each distinct status seen along the way."""
    seen: list[dict[str, Any]] = []
    for _ in range(400):
        trace = await api.get(f"/api/v1/runs/{run_id}/trace", headers=headers)
        assert trace.status_code == 200, trace.text
        body = trace.json()
        if not seen or seen[-1]["run"]["version"] != body["run"]["version"]:
            seen.append(body)
        if body["run"]["status"] not in ACTIVE:
            return seen
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} did not settle: {seen[-1]['run']['status'] if seen else 'no trace'}")


async def test_background_runs_answer_at_once_and_checkpoint_where_the_console_can_watch(
    api: httpx.AsyncClient, container: Container
) -> None:
    scenario = await _scenario(api, "high-risk-refund-hitl")
    headers = await _login(api, scenario["tenant_id"], scenario["user_id"])
    body = {
        "workflow": scenario["workflow"],
        "text": scenario["text"],
        "as_of_date": scenario["as_of_date"],
        "wait": False,
        "request_key": "console-1",
    }
    accepted = await api.post("/api/v1/runs", json=body, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "PENDING"
    assert accepted.json()["version"] == 0
    run_id = accepted.json()["id"]

    snapshots = await _wait_until_settled(api, headers, run_id)
    final = snapshots[-1]
    assert final["run"]["status"] == "AWAITING_APPROVAL"
    assert final["run"]["policy"]["decision"] == "REQUIRE_APPROVAL"
    assert [step["seq"] for step in final["steps"]] == list(range(1, len(final["steps"]) + 1))
    assert final["run"]["version"] == len(final["steps"])
    assert container.mock_state.requests  # tools really ran, off the request path

    # A retried submission returns the same run (200, nothing new accepted); another user's key is refused.
    replay = await api.post("/api/v1/runs", json=body, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["id"] == run_id
    stranger = await _login(api, scenario["tenant_id"], "u-bill-01")
    refused = await api.post("/api/v1/runs", json=body, headers=stranger)
    assert refused.status_code == 409
    assert run_id not in refused.text
    assert api._transport.app.state.drives.active == 0  # type: ignore[attr-defined]


async def test_a_background_run_the_requester_may_not_start_is_rejected_by_the_state_machine(
    api: httpx.AsyncClient,
) -> None:
    headers = await _login(api, "acme-finops", "u-sales-01")
    accepted = await api.post(
        "/api/v1/runs",
        json={"workflow": "refund_request", "text": "Refund INV-1001.", "wait": False},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    final = (await _wait_until_settled(api, headers, accepted.json()["id"]))[-1]
    assert final["run"]["status"] == "REJECTED"
    assert final["run"]["outcome"] == "workflow_not_permitted"
    assert [step["step_key"] for step in final["steps"]] == ["authorize"]


# ---- inbox errors -------------------------------------------------------------------------------------------------
async def test_inbox_errors_name_separation_of_duties_and_the_approval_limit(api: httpx.AsyncClient) -> None:
    own = await _scenario(api, "high-risk-refund-hitl")
    manager = await _login(api, own["tenant_id"], "u-fm-01")
    assert (
        await api.post("/api/v1/dev/scenarios/high-risk-refund-hitl/prepare", headers=manager)
    ).status_code == 200
    mine = await _run(api, manager, own)
    assert mine["status"] == "AWAITING_APPROVAL"
    approval = await _approval_for(api, manager, mine["id"])
    refused = await api.post(
        f"/api/v1/approvals/{approval['id']}/decision", json={"decision": "approve"}, headers=manager
    )
    assert refused.status_code == 403
    assert refused.json()["error"] == "forbidden"
    assert "separation of duties" in refused.json()["message"]

    large = await _scenario(api, "controller-approval-limit")
    requester = await _login(api, large["tenant_id"], large["user_id"])
    run = await _run(api, requester, large)
    approval = await _approval_for(api, manager, run["id"])
    over_limit = await api.post(
        f"/api/v1/approvals/{approval['id']}/decision", json={"decision": "approve"}, headers=manager
    )
    assert over_limit.status_code == 403
    assert "exceeds the approval limit of role 'finance_manager'" in over_limit.json()["message"]
    pending = await api.get(f"/api/v1/approvals/{approval['id']}", headers=manager)
    assert pending.json()["status"] == "pending"  # a refused decision changes nothing


# ---- eval reports ---------------------------------------------------------------------------------------------------
async def test_eval_reports_are_served_to_signed_in_users_only(
    make_container: ContainerFactory, tmp_path: Path
) -> None:
    container = await make_container(settings_overrides={"reports_dir": tmp_path})
    async with _client(container) as api:
        headers = await _login(api, "nova-it-support", "u-sup-01")
        missing = await api.get("/api/v1/evals/calibration", headers=headers)
        assert missing.status_code == 404
        assert "make calibrate" in missing.json()["message"]

        report = {"gate": {"passed": True}, "agreement": {"n": 25}}
        (tmp_path / "calibration.json").write_text(json.dumps(report), encoding="utf-8")
        (tmp_path / "latest_benchmark.json").write_text(json.dumps({"arms": {}}), encoding="utf-8")
        assert (await api.get("/api/v1/evals/calibration")).status_code == 401
        served = await api.get("/api/v1/evals/calibration", headers=headers)
        assert served.status_code == 200
        assert served.json() == report
        assert (await api.get("/api/v1/evals/latest", headers=headers)).json() == {"arms": {}}

        missing_ir = await api.get("/api/v1/evals/retrieval", headers=headers)
        assert missing_ir.status_code == 404
        assert "make eval-retrieval" in missing_ir.json()["message"]
        ablation = {"arm_order": ["bm25_only"], "arms": {"bm25_only": {"recall_at_5": 0.5}}}
        (tmp_path / "retrieval_benchmark.json").write_text(json.dumps(ablation), encoding="utf-8")
        assert (await api.get("/api/v1/evals/retrieval")).status_code == 401
        assert (await api.get("/api/v1/evals/retrieval", headers=headers)).json() == ablation

        missing_live = await api.get("/api/v1/evals/live", headers=headers)
        assert missing_live.status_code == 404
        assert "evals.live_report" in missing_live.json()["message"]
        shutil.copy(PROJECT_ROOT / "evals/reports/live_benchmark.json", tmp_path)
        assert (await api.get("/api/v1/evals/live")).status_code == 401
        live = (await api.get("/api/v1/evals/live", headers=headers)).json()
        assert {item["provider"]: item["status"] for item in live["providers"]} == {
            "openai": "measured",
            "anthropic": "not_run",
        }


async def test_the_committed_retrieval_ablation_has_what_the_dashboard_charts(
    make_container: ContainerFactory,
) -> None:
    # The /evals page charts all five arms and these metrics straight from the committed report: if a re-run renames
    # an arm or drops a metric, this fails instead of the dashboard rendering an empty section.
    container = await make_container(settings_overrides={"reports_dir": PROJECT_ROOT / "evals" / "reports"})
    async with _client(container) as api:
        headers = await _login(api, "acme-finops", "u-bill-01")
        response = await api.get("/api/v1/evals/retrieval", headers=headers)
    assert response.status_code == 200, response.text
    report = response.json()
    charted = [
        "bm25_only",
        "hashing_rrf_keyword",
        "neural_dense_only",
        "neural_hybrid_rrf",
        "neural_hybrid_cross_encoder",
    ]
    assert report["arm_order"] == charted
    # The query-type heatmap reads Recall@5 per stratum; every answerable stratum must be present in every arm.
    strata = {stratum for stratum, count in report["strata"].items() if stratum != "rbac_probe" and count}
    for name in charted:
        arm = report["arms"][name]
        for metric in (
            "recall_at_1",
            "recall_at_5",
            "mrr_at_5",
            "ndcg_at_5",
            "latency_p50_ms",
            "latency_p95_ms",
            "index_time_s",
            "cold_start_s",
        ):
            assert isinstance(arm[metric], int | float), (name, metric)
        assert arm["rbac_leak_rate"] == 0.0
        assert arm["rbac_leaked_chunks"] == 0
        assert set(arm["by_stratum"]) == strata, name
        for scores in arm["by_stratum"].values():
            assert 0.0 <= scores["recall_at_5"] <= 1.0
    # The page labels this pair as the paired test (its IR_BASELINE / IR_CANDIDATE mirror these constants) and
    # prints the exact McNemar p-values from the comparison block.
    assert (eval_retrieval.BASELINE_ARM, eval_retrieval.CANDIDATE_ARM) == (
        "hashing_rrf_keyword",
        "neural_hybrid_cross_encoder",
    )
    for metric in ("recall_at_1", "recall_at_5"):
        test = report["comparison"][metric]
        assert test["baseline_only"] >= 0
        assert test["candidate_only"] >= 0
        assert 0.0 < test["p_value"] <= 1.0
    assert report["comparison"]["recall_at_1"]["p_value"] == pytest.approx(0.0039, abs=5e-5)
    assert report["cases"] - report["answerable_cases"] == report["strata"]["rbac_probe"]
    assert report["gate"]["passed"] is True
