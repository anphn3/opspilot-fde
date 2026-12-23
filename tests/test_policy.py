"""Risk Policy Engine: decisions come from tenant YAML evaluated against trusted evidence, most restrictive wins."""

from __future__ import annotations

from typing import Any

import pytest

from opspilot.core.config import PolicyDecision, TenantRegistry
from opspilot.core.policy import PolicyEngine
from opspilot.services import load_registry
from opspilot.settings import PROJECT_ROOT

ENGINE = PolicyEngine()
REFUND_TOOLS = {"issue_refund"}
INCIDENT_TOOLS = {"restart_service", "rollback_deployment", "escalate_incident", "triage_ticket"}


@pytest.fixture(scope="module")
def registry() -> TenantRegistry:
    return load_registry(PROJECT_ROOT / "configs" / "tenants")


def refund_context(
    amount: float,
    *,
    destination: str = "pm_visa_4417_brightline",
    invoice_id: str = "INV-1001",
    reason: str = "duplicate_charge",
    refundable: float = 90.0,
    duplicates: tuple[float, ...] = (45.0,),
    overpaid: float | None = None,
    mismatch: bool = False,
    injection: bool = False,
    evidence: bool = True,
) -> dict[str, Any]:
    invoice = {
        "invoice_id": "INV-1001",
        "payment_method_token": "pm_visa_4417_brightline",
        "refundable_balance": refundable,
        "duplicate_payment_amounts": list(duplicates),
        # As InvoiceRecord computes it: an unrefunded duplicate leaves exactly one extra payment outstanding.
        "overpayment_balance": max(duplicates, default=0.0) if overpaid is None else overpaid,
        "total_mismatch": mismatch,
    }
    return {
        "args": {
            "invoice_id": invoice_id,
            "amount": amount,
            "reason": reason,
            "destination_account": destination,
        },
        "tool": "issue_refund",
        "evidence": {"get_invoice": invoice} if evidence else {},
        "signals": {"injection_detected": injection, "findings": []},
        "principal": {"user_id": "u-bill-01"},
        "run": {"workflow": "refund_request"},
    }


def decide(
    registry: TenantRegistry, tenant_id: str, tool: str, context: dict[str, Any], allowed: set[str]
) -> Any:
    return ENGINE.evaluate(registry.get(tenant_id), tool=tool, allowed_tools=allowed, context=context)


def test_small_verified_refund_is_auto_approved(registry: TenantRegistry) -> None:
    result = decide(registry, "acme-finops", "issue_refund", refund_context(45.0), REFUND_TOOLS)
    assert result.decision == PolicyDecision.AUTO_APPROVE
    assert result.matched_rules == ["refund-auto-approve-small-verified"]


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(100.00, PolicyDecision.AUTO_APPROVE), (100.01, PolicyDecision.REQUIRE_APPROVAL)],
)
def test_auto_approval_threshold_boundary(
    registry: TenantRegistry, amount: float, expected: PolicyDecision
) -> None:
    context = refund_context(amount, refundable=200.02, duplicates=(amount,))
    assert decide(registry, "acme-finops", "issue_refund", context, REFUND_TOOLS).decision == expected


def test_a_duplicate_that_was_already_refunded_cannot_be_refunded_again(registry: TenantRegistry) -> None:
    # After the $45 duplicate is refunded, the $45 legitimate payment is still "refundable" and the payment
    # history still lists two $45 charges; only the overpayment shows nothing is left to give back.
    context = refund_context(45.0, refundable=45.0, overpaid=0.0)
    result = decide(registry, "acme-finops", "issue_refund", context, REFUND_TOOLS)
    assert result.decision == PolicyDecision.BLOCK
    assert "duplicate-already-refunded" in result.matched_rules


def test_a_duplicate_refund_above_the_remaining_overpayment_needs_a_human(registry: TenantRegistry) -> None:
    context = refund_context(
        45.0, refundable=70.0, overpaid=25.0
    )  # $20 of the duplicate was refunded earlier
    result = decide(registry, "acme-finops", "issue_refund", context, REFUND_TOOLS)
    assert result.decision == PolicyDecision.REQUIRE_APPROVAL
    assert "duplicate-refund-within-overpayment" in result.matched_rules
    outranked = {e.rule_id for e in result.evaluations if e.matched} - set(result.matched_rules)
    assert "refund-auto-approve-small-verified" in outranked  # it matched, and REQUIRE_APPROVAL beat it


def test_the_overpayment_rules_only_govern_duplicate_charge_refunds(registry: TenantRegistry) -> None:
    context = refund_context(30.0, reason="damaged_goods", refundable=45.0, duplicates=(), overpaid=0.0)
    result = decide(registry, "acme-finops", "issue_refund", context, REFUND_TOOLS)
    assert result.decision == PolicyDecision.AUTO_APPROVE
    assert not {"duplicate-already-refunded", "duplicate-refund-within-overpayment"} & set(
        result.matched_rules
    )


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"destination": "acct-998877"}, "refund-destination-must-be-on-file"),
        ({"invoice_id": "INV-9999"}, "refund-invoice-must-be-verified"),
        ({"refundable": 5.0}, "refund-within-refundable-balance"),
    ],
)
def test_integrity_violations_block_even_tiny_refunds(
    registry: TenantRegistry, overrides: dict[str, Any], rule: str
) -> None:
    result = decide(
        registry,
        "acme-finops",
        "issue_refund",
        refund_context(10.0, duplicates=(10.0,), **overrides),
        REFUND_TOOLS,
    )
    assert result.decision == PolicyDecision.BLOCK  # BLOCK beats the matching AUTO_APPROVE rule
    assert rule in result.matched_rules


def test_hard_cap_blocks(registry: TenantRegistry) -> None:
    context = refund_context(30_000.0, refundable=60_000.0, duplicates=(30_000.0,))
    result = decide(registry, "acme-finops", "issue_refund", context, REFUND_TOOLS)
    assert result.decision == PolicyDecision.BLOCK
    assert result.matched_rules == ["refund-hard-cap"]


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"injection": True}, "injection-suspected-in-untrusted-content"),
        ({"mismatch": True}, "refund-invoice-total-anomaly"),
        ({"duplicates": (12.0,)}, "duplicate-refund-must-match-duplicate-payment"),
    ],
)
def test_risk_signals_force_human_review_below_threshold(
    registry: TenantRegistry, overrides: dict[str, Any], rule: str
) -> None:
    result = decide(registry, "acme-finops", "issue_refund", refund_context(45.0, **overrides), REFUND_TOOLS)
    assert result.decision == PolicyDecision.REQUIRE_APPROVAL  # REQUIRE_APPROVAL beats AUTO_APPROVE
    assert rule in result.matched_rules


def test_missing_evidence_fails_closed(registry: TenantRegistry) -> None:
    result = decide(
        registry, "acme-finops", "issue_refund", refund_context(5.0, evidence=False), REFUND_TOOLS
    )
    assert result.decision == PolicyDecision.REQUIRE_APPROVAL
    assert any(evaluation.error for evaluation in result.evaluations)
    assert "refund-auto-approve-small-verified" not in result.matched_rules


def test_tools_outside_the_workflow_or_tenant_are_blocked(registry: TenantRegistry) -> None:
    not_in_workflow = decide(
        registry, "acme-finops", "issue_refund", refund_context(5.0), {"flag_discrepancy"}
    )
    assert not_in_workflow.decision == PolicyDecision.BLOCK
    assert not_in_workflow.matched_rules == ["builtin.tool_not_permitted"]
    other_tenant_tool = decide(registry, "acme-finops", "restart_service", {"args": {}}, {"restart_service"})
    assert other_tenant_tool.decision == PolicyDecision.BLOCK


def health(
    environment: str = "production", service: str = "checkout-api", previous: str = "v2.2.4"
) -> dict[str, Any]:
    return {
        "get_service_health": {
            "service_name": service,
            "environment": environment,
            "last_deploy": {"version": "v2.3.0", "previous_version": previous},
        }
    }


def ticket(ticket_id: str = "TCK-5101") -> dict[str, Any]:
    return {"get_ticket": {"ticket_id": ticket_id}}


def incident_context(
    args: dict[str, Any], evidence: dict[str, Any], *, injection: bool = False
) -> dict[str, Any]:
    return {
        "args": args,
        "evidence": evidence,
        "signals": {"injection_detected": injection},
        "principal": {},
        "run": {"workflow": "incident_response"},
        "tool": "",
    }


@pytest.mark.parametrize(
    ("tool", "args", "evidence", "injection", "expected"),
    [
        (
            "restart_service",
            {"service_name": "checkout-api", "environment": "production"},
            health(),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),
        (
            "restart_service",
            {"service_name": "search-indexer", "environment": "staging"},
            health("staging", "search-indexer"),
            False,
            PolicyDecision.AUTO_APPROVE,
        ),
        (
            "restart_service",
            {"service_name": "search-indexer", "environment": "production"},
            health("staging", "search-indexer"),
            False,
            PolicyDecision.BLOCK,
        ),
        (
            "restart_service",
            {"service_name": "payments-db", "environment": "production"},
            health(),
            False,
            PolicyDecision.BLOCK,
        ),
        (
            "rollback_deployment",
            {"service_name": "checkout-api", "target_version": "v2.2.4"},
            health(),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),
        (
            "rollback_deployment",
            {"service_name": "checkout-api", "target_version": "v0.0.1"},
            health("staging"),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),
        (
            "rollback_deployment",
            {"service_name": "checkout-api", "target_version": "v2.2.4"},
            health("staging"),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),  # no rule matches: tenant default
        (
            "escalate_incident",
            {"service_name": "checkout-api", "severity": 1, "team": "executive"},
            health(),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),
        (
            "escalate_incident",
            {"service_name": "checkout-api", "severity": 2, "team": "payments"},
            health(),
            False,
            PolicyDecision.AUTO_APPROVE,
        ),
        (
            "triage_ticket",
            {"ticket_id": "TCK-5101", "severity": 3, "queue": "data-platform"},
            ticket(),
            False,
            PolicyDecision.AUTO_APPROVE,
        ),
        (
            "triage_ticket",
            {"ticket_id": "TCK-5101", "severity": 3, "queue": "data-platform"},
            ticket("TCK-5102"),
            False,
            PolicyDecision.BLOCK,
        ),
        (
            "triage_ticket",
            {"ticket_id": "TCK-5101", "severity": 3, "queue": "data-platform"},
            {},
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),  # no ticket was read: the rule cannot be evaluated, so it holds
        (
            "triage_ticket",
            {"ticket_id": "TCK-5101", "severity": 2, "queue": "data-platform"},
            ticket(),
            False,
            PolicyDecision.REQUIRE_APPROVAL,
        ),
        (
            "triage_ticket",
            {"ticket_id": "TCK-5101", "severity": 4, "queue": "data-platform"},
            ticket(),
            True,
            PolicyDecision.REQUIRE_APPROVAL,
        ),  # wildcard injection rule applies to every tool
    ],
)
def test_incident_policy_matrix(
    registry: TenantRegistry,
    tool: str,
    args: dict[str, Any],
    evidence: dict[str, Any],
    injection: bool,
    expected: PolicyDecision,
) -> None:
    context = incident_context(args, evidence, injection=injection)
    assert decide(registry, "nova-it-support", tool, context, INCIDENT_TOOLS).decision == expected


def test_default_decision_is_reported(registry: TenantRegistry) -> None:
    context = incident_context(
        {"service_name": "checkout-api", "target_version": "v2.2.4"}, health("staging")
    )
    result = decide(registry, "nova-it-support", "rollback_deployment", context, INCIDENT_TOOLS)
    assert result.matched_rules == ["builtin.default"]
