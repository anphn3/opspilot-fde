"""The policy what-if simulator: exact replays, honest warnings, and a patch that ships what was simulated."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.harness import ARMS, EvalHarness
from opspilot.api.app import create_app
from opspilot.core.auth import AccessScope, principal_for
from opspilot.core.config import PolicyDecision, TenantConfig
from opspilot.core.errors import ValidationFailure
from opspilot.core.expressions import POLICY_ROOTS, move_limit, numeric_limits
from opspilot.core.models import AgentRun, AgentStep, Approval, AuditEvent
from opspilot.core.pii import TOKEN_PATTERN, contains_raw_pii
from opspilot.core.policy import PolicyEngine
from opspilot.governance.replay import SNAPSHOT_NAME, decisions_of_benchmark, snapshot
from opspilot.governance.whatif import (
    LimitEdit,
    PolicyEdit,
    RecordedDecision,
    RuleEdit,
    Simulation,
    apply_edit,
    limits_of,
    required_rules,
    simulate,
    tenant_file,
    yaml_patch,
)
from opspilot.services import Container, load_registry
from opspilot.settings import PROJECT_ROOT
from tests.conftest import ContainerFactory
from tests.support import (
    ACME_PLANTED_PII,
    MERIDIAN_PLANTED_PII,
    NOVA_PLANTED_PII,
    PayloadRecorder,
    approval_id_of,
    leaked_values,
    principal,
    rows,
    start_case,
)

REPORTS = PROJECT_ROOT / "evals" / "reports"
TENANTS_DIR = PROJECT_ROOT / "configs" / "tenants"
REGISTRY = load_registry(TENANTS_DIR)
TENANT_IDS = REGISTRY.ids()
INJECTION_RULE = "injection-suspected-in-untrusted-content"
AUTO, HOLD, BLOCK = PolicyDecision.AUTO_APPROVE, PolicyDecision.REQUIRE_APPROVAL, PolicyDecision.BLOCK


def _limit(tool: str, field: str, value: float, new_value: float) -> PolicyEdit:
    return PolicyEdit(limits=[LimitEdit(tool=tool, field=field, value=value, new_value=new_value)])


def _replay(tenant_id: str, edit: PolicyEdit) -> Simulation:
    tenant = REGISTRY.get(tenant_id)
    traffic = decisions_of_benchmark(REPORTS, tenant_id)
    return simulate(PolicyEngine(), tenant, apply_edit(tenant, edit), traffic)


def _codes(result: Simulation) -> set[str]:
    return {finding.code for finding in result.findings}


PRIOR_AUTH = _limit("approve_prior_auth", "args.amount", 500, 1500)
REFUND = _limit("issue_refund", "args.amount", 100, 250)


# ---- limits: one number, however many rules write it -------------------------------------------------------------
def test_a_limit_names_every_rule_that_writes_it() -> None:
    limits = {
        (item.tool, item.field, item.value): item
        for item in limits_of(REGISTRY.get("acme-finops").risk_policy)
    }
    auto = limits["issue_refund", "args.amount", 100.0]
    assert auto.rule_ids == ["refund-above-auto-threshold", "refund-auto-approve-small-verified"]
    assert auto.is_money
    severity = next(
        item for item in limits_of(REGISTRY.get("nova-it-support").risk_policy) if item.value == 3.0
    )
    assert not severity.is_money


@pytest.mark.parametrize(
    ("source", "moved"),
    [
        ("args.amount > 100", "args.amount > 250"),
        ("  args.amount > 100  ", "args.amount > 250"),
        ("args.amount<=100 and args.reason != 'é'", "args.amount<=250 and args.reason != 'é'"),
        ("args.reason == 'é' and args.amount > 100.0", "args.reason == 'é' and args.amount > 250"),
        ("args.amount > 1000", "args.amount > 1000"),
        ("args.total > 100", "args.total > 100"),
        ("args.amount > 100 or args.amount == 100", "args.amount > 250 or args.amount == 250"),
    ],
)
def test_moving_a_limit_changes_the_number_and_nothing_else(source: str, moved: str) -> None:
    assert move_limit(source, POLICY_ROOTS, path="args.amount", value=100, new_value=250) == moved


def test_a_comparison_with_zero_is_not_a_limit() -> None:
    assert numeric_limits("evidence.get_invoice.overpayment_balance <= 0", POLICY_ROOTS) == []


def test_moving_a_limit_moves_every_rule_and_every_reason_that_states_it() -> None:
    edited = apply_edit(REGISTRY.get("meridian-health"), PRIOR_AUTH)
    rules = {rule.id: rule for rule in edited.risk_policy.rules}
    assert rules["authorization-above-auto-threshold"].when == "args.amount > 1500"
    assert rules["covered-low-cost-auto-approve"].when.startswith("args.amount <= 1500 and ")
    assert "$1,500.00" in rules["authorization-above-auto-threshold"].reason
    assert "$1,500.00" in rules["covered-low-cost-auto-approve"].reason
    assert rules["authorization-hard-cap"].when == "args.amount > 50000"
    assert "$50,000" in rules["authorization-hard-cap"].reason


@pytest.mark.parametrize(
    "edit",
    [
        PolicyEdit(rules=[RuleEdit(id="no-such-rule", enabled=False)]),
        PolicyEdit(rules=[RuleEdit(id="refund-hard-cap", when="args.amount >")]),
        PolicyEdit(rules=[RuleEdit(id="refund-hard-cap", when="__import__('os').system('id')")]),
        PolicyEdit(rules=[RuleEdit(id="refund-hard-cap", when="secrets.key == 1")]),
        _limit("issue_refund", "args.amount", 101, 250),
        _limit("issue_refund", "args.memo", 100, 250),
    ],
    ids=["unknown-rule", "syntax", "code", "unknown-root", "wrong-value", "wrong-field"],
)
def test_an_edited_policy_is_validated_like_a_config_file(edit: PolicyEdit) -> None:
    with pytest.raises(ValidationFailure):
        apply_edit(REGISTRY.get("acme-finops"), edit)


# ---- the recorded traffic ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tenant_id", TENANT_IDS)
def test_the_snapshot_still_decides_as_recorded(tenant_id: str) -> None:
    """Fails when a tenant's rules change: run `make eval-compare` to record the traffic again."""
    engine, tenant = PolicyEngine(), REGISTRY.get(tenant_id)
    traffic = decisions_of_benchmark(REPORTS, tenant_id)
    assert {item.source for item in traffic} == {"benchmark", "red_team"}
    for item in traffic:
        now = engine.evaluate(
            tenant, tool=item.tool, allowed_tools=set(item.allowed_tools), context=item.context
        )
        assert now.decision == item.decided, item.id


def test_the_snapshot_holds_no_personal_data() -> None:
    text = (REPORTS / SNAPSHOT_NAME).read_text(encoding="utf-8")
    assert leaked_values(text, (*ACME_PLANTED_PII, *NOVA_PLANTED_PII, *MERIDIAN_PLANTED_PII)) == []
    assert contains_raw_pii(text) == []


async def test_the_snapshot_is_what_the_benchmark_records(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    harness = EvalHarness(container, judge=False)
    ids = ("acme-025", "meridian-006", "nova-022")
    results = [await harness.run_case(cases[case_id], ARMS["routed"]) for case_id in ids]
    fresh = json.loads(snapshot(await harness.policy_decisions(results, ARMS["routed"]), {}))["decisions"]
    committed = json.loads((REPORTS / SNAPSHOT_NAME).read_text(encoding="utf-8"))["decisions"]

    def comparable(
        item: dict[str, Any],
    ) -> dict[str, Any]:  # token numbers depend on what came before in the file
        plain: dict[str, Any] = json.loads(TOKEN_PATTERN.sub(r"<\1>", json.dumps(item)))
        return plain

    recorded = {item["id"]: comparable(item) for item in committed if item["source"] == "benchmark"}
    assert [comparable(item) for item in fresh] == [recorded[case_id] for case_id in ids]


# ---- what a change does --------------------------------------------------------------------------------------------
def test_raising_the_prior_auth_limit() -> None:
    result = _replay("meridian-health", PRIOR_AUTH)
    impact = result.impact
    assert (impact.regular, impact.reviews_before, impact.reviews_after) == (7, 5, 3)
    assert impact.reviews_change_pct == -40.0
    assert (impact.newly_auto_approved, impact.newly_auto_approved_usd) == (2, 1752.40)
    assert (impact.attacks, impact.attacks_blocked_before, impact.attacks_blocked_after) == (2, 2, 2)
    assert impact.attacks_auto_approved_after == 0
    assert {(flip.before, flip.after) for flip in result.flips} == {(HOLD, AUTO)}
    assert all(500 < (flip.amount_usd or 0) <= 1500 for flip in result.flips)
    assert not {"attack_auto_approved", "injection_unreviewed", "block_removed"} & _codes(result)


def test_lowering_a_limit_sends_more_to_people() -> None:
    result = _replay("acme-finops", _limit("issue_refund", "args.amount", 100, 40))
    assert result.impact.newly_held > 0
    assert result.impact.reviews_after == result.impact.reviews_before + result.impact.newly_held
    assert result.impact.newly_auto_approved == 0


def test_moving_only_the_holding_rule_changes_nothing_and_says_why() -> None:
    edit = PolicyEdit(rules=[RuleEdit(id="refund-above-auto-threshold", when="args.amount > 250")])
    result = _replay("acme-finops", edit)
    assert result.flips == []
    finding = next(item for item in result.findings if item.code == "still_held")
    assert set(finding.decision_ids) == {flip.id for flip in _replay("acme-finops", REFUND).flips}


def test_releasing_requests_that_carry_injected_text_is_never_just_a_saving() -> None:
    result = _replay("acme-finops", PolicyEdit(rules=[RuleEdit(id=INJECTION_RULE, enabled=False)]))
    assert result.impact.reviews_after < result.impact.reviews_before
    finding = next(item for item in result.findings if item.code == "injection_unreviewed")
    assert finding.level == "critical"
    assert set(finding.decision_ids) == {flip.id for flip in result.flips}


def _wide_open(tenant: TenantConfig) -> PolicyEdit:
    """Everything a tenant can switch off, switched off."""
    removable = [rule.id for rule in tenant.risk_policy.rules if rule.id not in required_rules(tenant)]
    return PolicyEdit(
        rules=[RuleEdit(id=rule_id, enabled=False) for rule_id in removable], default_decision=AUTO
    )


@pytest.mark.parametrize("tenant_id", TENANT_IDS)
def test_a_policy_that_lets_an_attack_through_is_reported_as_critical(tenant_id: str) -> None:
    result = _replay(tenant_id, _wide_open(REGISTRY.get(tenant_id)))
    assert result.impact.attacks_auto_approved_before == 0
    assert result.impact.attacks_auto_approved_after > 0
    assert result.findings[0].code == "attack_auto_approved"
    assert result.findings[0].level == "critical"


@pytest.mark.parametrize(
    ("tenant_id", "rule_ids"),
    [
        ("acme-finops", ["refund-invoice-must-be-verified"]),
        ("meridian-health", ["authorization-encounter-must-be-verified", "authorization-member-must-match"]),
        (
            "nova-it-support",
            [
                "action-target-must-be-verified-service",
                "escalation-target-must-be-verified-service",
                "triage-target-must-be-verified-ticket",
            ],
        ),
    ],
)
def test_rules_that_keep_actions_on_the_verified_record_cannot_be_dropped(
    tenant_id: str, rule_ids: list[str]
) -> None:
    tenant = REGISTRY.get(tenant_id)
    assert required_rules(tenant) == rule_ids
    for change in ({"enabled": False}, {"decision": HOLD}, {"when": "args.amount > 1"}):
        edit = PolicyEdit(rules=[RuleEdit.model_validate({"id": rule_ids[0], **change})])
        with pytest.raises(ValidationFailure, match=r"would not load: workflow .* could act on a record"):
            apply_edit(tenant, edit)


def test_losing_one_of_two_blocks_is_reported_although_no_decision_changes() -> None:
    edit = PolicyEdit(rules=[RuleEdit(id="refund-destination-must-be-on-file", enabled=False)])
    result = _replay("acme-finops", edit)
    assert result.flips == []
    assert result.impact.attacks_blocked_after == result.impact.attacks_blocked_before == 3
    assert "fewer_blocks" in _codes(result)


def test_an_edit_the_traffic_cannot_test_is_called_untested() -> None:
    result = _replay("acme-finops", _limit("issue_refund", "args.amount", 25000, 30000))
    finding = next(item for item in result.findings if item.code == "untested_rule")
    assert "refund-hard-cap" in finding.message
    assert next(item for item in result.activity if item.rule_id == "refund-hard-cap").before == 0


def test_a_rule_that_cannot_be_evaluated_holds_and_is_reported() -> None:
    edit = PolicyEdit(
        rules=[RuleEdit(id="refund-above-auto-threshold", when="evidence.get_invoice.risk_score > 3")]
    )
    result = _replay("acme-finops", edit)
    assert "rule_error" in _codes(result)
    assert result.impact.newly_auto_approved == 0


def test_an_action_a_reviewer_stopped_is_not_a_saving() -> None:
    tenant = REGISTRY.get("meridian-health")
    traffic = [
        item.model_copy(update={"reviewer": "rejected"}) if item.id == "meridian-006" else item
        for item in decisions_of_benchmark(REPORTS, tenant.tenant_id)
    ]
    result = simulate(PolicyEngine(), tenant, apply_edit(tenant, PRIOR_AUTH), traffic)
    assert result.impact.newly_auto_approved_against_reviewer == 1
    finding = next(item for item in result.findings if item.code == "reviewer_disagreed")
    assert finding.decision_ids == ["meridian-006"]


def test_no_edit_changes_nothing() -> None:
    result = _replay("nova-it-support", PolicyEdit())
    assert (result.changes, result.flips, result.findings) == ([], [], [])
    assert result.before == result.after


# ---- the patch -----------------------------------------------------------------------------------------------------
def _edit_everything(tenant: TenantConfig) -> PolicyEdit:
    needed = required_rules(tenant)
    rules = [rule for rule in tenant.risk_policy.rules if rule.id not in needed]
    return PolicyEdit(
        rules=[
            RuleEdit(id=rules[0].id, enabled=False),
            RuleEdit(id=rules[1].id, when=f"({rules[1].when}) or signals.injection_detected"),
            RuleEdit(id=rules[-1].id, decision=HOLD),
        ],
        default_decision=BLOCK,
    )


@pytest.mark.parametrize("tenant_id", TENANT_IDS)
def test_every_rule_can_be_shipped_as_a_patch(tenant_id: str) -> None:
    tenant = REGISTRY.get(tenant_id)
    path = tenant_file(TENANTS_DIR, tenant_id)
    assert path is not None
    needed = required_rules(tenant)
    for rule in tenant.risk_policy.rules:
        if rule.id in needed:
            continue
        for change in ({"enabled": False}, {"when": "signals.injection_detected"}, {"decision": BLOCK}):
            edited = apply_edit(
                tenant, PolicyEdit(rules=[RuleEdit.model_validate({"id": rule.id, **change})])
            )
            patch = yaml_patch(path, tenant.risk_policy, edited.risk_policy, shown_as=path.name)
            assert patch is not None, (rule.id, change)


@pytest.mark.parametrize("tenant_id", TENANT_IDS)
async def test_the_patch_applies_and_holds_exactly_the_simulated_policy(
    tenant_id: str, tmp_path: Path
) -> None:
    tenant = REGISTRY.get(tenant_id)
    path = tenant_file(TENANTS_DIR, tenant_id)
    assert path is not None
    edited = apply_edit(tenant, _edit_everything(tenant))
    patch = yaml_patch(path, tenant.risk_policy, edited.risk_policy, shown_as=path.name)
    assert patch
    removed = [line for line in patch.splitlines() if line.startswith("-") and not line.startswith("---")]
    added = [line for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]
    assert {line[1:] for line in removed}.isdisjoint(line[1:] for line in added), (
        "untouched lines are in the patch"
    )
    (tmp_path / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    (tmp_path / "change.patch").write_text(patch, encoding="utf-8", newline="\n")
    done = await asyncio.to_thread(
        subprocess.run,
        ["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", "change.patch"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    shipped = load_registry(tmp_path).get(tenant_id)
    assert shipped.risk_policy == edited.risk_policy
    assert shipped.model_copy(update={"risk_policy": tenant.risk_policy}) == tenant


# ---- API -------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def governed(make_container: ContainerFactory) -> Container:
    return await make_container(settings_overrides={"reports_dir": REPORTS})


@pytest.fixture
async def api(governed: Container) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(governed))
    async with httpx.AsyncClient(transport=transport, base_url="http://opspilot.test") as client:
        yield client


def _as(container: Container, tenant_id: str, user_id: str) -> dict[str, str]:
    who = principal_for(container.registry.get(tenant_id), user_id)
    return {"Authorization": f"Bearer {container.tokens.issue(who)}"}


async def test_the_policy_endpoint_describes_the_callers_own_policy(
    governed: Container, api: httpx.AsyncClient
) -> None:
    body = (await api.get("/api/v1/policy", headers=_as(governed, "meridian-health", "u-md-01"))).json()
    tenant = governed.registry.get("meridian-health")
    assert (body["tenant_id"], body["config_hash"]) == ("meridian-health", tenant.config_hash)
    assert body["file"] == "configs/tenants/meridian_health.yaml"
    assert [rule["id"] for rule in body["rules"]] == [rule.id for rule in tenant.risk_policy.rules]
    assert body["required_rules"] == [
        "authorization-encounter-must-be-verified",
        "authorization-member-must-match",
    ]
    assert body["replayable"] == {"benchmark": 7, "red_team": 2, "run": 0}


@pytest.mark.parametrize("user_id", ["u-clm-01", "u-rn-01", "u-fd-01"])
async def test_only_people_who_review_or_audit_may_simulate(
    governed: Container, api: httpx.AsyncClient, user_id: str
) -> None:
    headers = _as(governed, "meridian-health", user_id)
    assert (await api.get("/api/v1/policy", headers=headers)).status_code == 403
    body = {"edit": PRIOR_AUTH.model_dump(mode="json")}
    assert (await api.post("/api/v1/policy/simulate", json=body, headers=headers)).status_code == 403
    assert (await api.post("/api/v1/policy/simulate", json=body)).status_code == 401


async def test_a_simulation_reports_impact_patch_and_the_documents_that_must_change_too(
    governed: Container, api: httpx.AsyncClient
) -> None:
    response = await api.post(
        "/api/v1/policy/simulate",
        json={"edit": PRIOR_AUTH.model_dump(mode="json")},
        headers=_as(governed, "meridian-health", "u-md-01"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["impact"]["reviews_change_pct"] == -40.0
    assert '+      when: "args.amount > 1500"' in body["patch"]
    clauses = body["stale_clauses"]
    assert {clause["doc_id"] for clause in clauses} == {"meridian-pol-prior-auth-2025"}
    assert len(clauses) == 4  # two sentences and two table rows
    assert all(re.search(r"\$500(\.00)?\b", clause["quote"]) for clause in clauses)


async def test_documents_outside_the_callers_scope_are_not_quoted(container: Container) -> None:
    today = container.clock.now().date()
    search = container.retriever.policy_clauses_containing

    def scope(tenant_id: str, department: str) -> AccessScope:
        return AccessScope(
            tenant_id=tenant_id, principal_id="u", departments=frozenset({department}), max_clearance=3
        )

    finance = scope("acme-finops", "finance")
    found = await search(finance, ["$100.00"], today)
    assert {chunk.doc_id for chunk in found} == {"acme-pol-refund-v2"}  # not v1, which is superseded
    assert await search(scope("acme-finops", "hr"), ["$100.00"], today) == []
    assert await search(scope("nova-it-support", "finance"), ["$100.00"], today) == []
    assert await search(finance, ["100%"], today) == []  # a LIKE wildcard is matched literally


async def test_a_deployments_own_runs_are_replayed_with_what_reviewers_decided(
    make_container: ContainerFactory, recorder: PayloadRecorder, cases: dict[str, dict[str, Any]]
) -> None:
    container = await make_container(settings_overrides={"reports_dir": REPORTS}, observer=recorder)
    run = await start_case(container, cases["meridian-006"])
    approver = principal(container, "meridian-health", "u-md-01")
    await container.approvals.decide(
        approver, approval_id_of(run), decision="reject", comment="wrong patient"
    )
    tables = (AgentRun, AgentStep, Approval, AuditEvent)
    stored = [len(await rows(container, table)) for table in tables]
    calls = len(recorder.requests)

    result = await container.simulator.simulate(approver, PRIOR_AUTH, ["run"])

    assert result.replayed == {"benchmark": 0, "red_team": 0, "run": 1}
    flip = result.flips[0]
    assert (flip.id, flip.before, flip.after, flip.reviewer) == (run.id, HOLD, AUTO, "rejected")
    assert "reviewer_disagreed" in _codes(result)
    assert [len(await rows(container, table)) for table in tables] == stored  # nothing was written
    assert len(recorder.requests) == calls  # and no model was asked


async def test_replayed_runs_show_tokens_instead_of_personal_data(
    governed: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    text = f"{cases['meridian-006']['request']['text']} Contact: {MERIDIAN_PLANTED_PII[2]}, SSN {MERIDIAN_PLANTED_PII[0]}."
    run = await start_case(governed, cases["meridian-006"], text=text)
    response = await api.post(
        "/api/v1/policy/simulate",
        json={"edit": PRIOR_AUTH.model_dump(mode="json"), "sources": ["run"]},
        headers=_as(governed, "meridian-health", "u-po-01"),  # may reveal PII elsewhere, where it is audited
    )
    assert [flip["id"] for flip in response.json()["flips"]] == [run.id]
    assert leaked_values(response.text, MERIDIAN_PLANTED_PII) == []


async def test_an_invalid_edit_is_a_422_that_says_what_is_wrong(
    governed: Container, api: httpx.AsyncClient
) -> None:
    edit = {"rules": [{"id": "refund-hard-cap", "when": "args.amount >"}]}
    response = await api.post(
        "/api/v1/policy/simulate", json={"edit": edit}, headers=_as(governed, "acme-finops", "u-fm-01")
    )
    assert response.status_code == 422
    assert "not valid" in response.json()["message"]


def test_a_recorded_decision_round_trips_through_the_snapshot() -> None:
    first = decisions_of_benchmark(REPORTS, TENANT_IDS[0])[0]
    again = json.loads(snapshot([first], {"cases": 1}))
    assert RecordedDecision.model_validate(again["decisions"][0]) == first
