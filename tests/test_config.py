"""Tenant YAML is the only place tenant behaviour lives: strict schema, cross-references, fail-fast rules."""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from opspilot.core.config import TenantRegistry, interpolate_env, load_tenant_file
from opspilot.core.errors import ConfigError, UnknownTenantError
from opspilot.services import load_registry
from opspilot.settings import PROJECT_ROOT
from opspilot.tools.library import validate_tenant_tools

TENANTS_DIR = PROJECT_ROOT / "configs" / "tenants"


def _tenant_data(name: str = "acme_finops.yaml") -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(interpolate_env((TENANTS_DIR / name).read_text(encoding="utf-8")))
    return data


def _write(tmp_path: Path, data: dict[str, Any], name: str = "tenant.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_every_tenant_loads_with_distinct_behaviour_from_identical_code() -> None:
    registry = load_registry(TENANTS_DIR)
    assert registry.ids() == ["acme-finops", "meridian-health", "nova-it-support"]
    acme, nova = registry.get("acme-finops"), registry.get("nova-it-support")
    meridian = registry.get("meridian-health")
    assert meridian.workflows["prior_auth_review"].evidence_tools == ["get_encounter", "get_coverage"]
    assert meridian.workflows["prior_auth_review"].action_tools == ["approve_prior_auth"]
    assert {"procedure-must-be-covered", "authorization-above-auto-threshold"} <= {
        rule.id for rule in meridian.risk_policy.rules
    }
    assert len({acme.config_hash, nova.config_hash, meridian.config_hash}) == 3
    assert acme.workflows["refund_request"].action_tools == ["issue_refund"]
    assert set(nova.workflows["incident_response"].action_tools) == {
        "restart_service",
        "rollback_deployment",
        "escalate_incident",
        "triage_ticket",
    }
    assert {rule.id for rule in acme.risk_policy.rules} & {"refund-above-auto-threshold"}
    assert {rule.id for rule in nova.risk_policy.rules} & {"production-change-needs-incident-commander"}
    assert acme.config_hash != nova.config_hash
    assert acme.hitl.approval_ttl_hours == 24
    assert nova.hitl.approval_ttl_hours == 4


def test_unknown_tenant_is_a_typed_error() -> None:
    with pytest.raises(UnknownTenantError):
        load_registry(TENANTS_DIR).get("globex-finops")


def _set(path: list[Any], value: Any) -> Callable[[dict[str, Any]], None]:
    def mutate(data: dict[str, Any]) -> None:
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _append(path: list[Any], value: Any) -> Callable[[dict[str, Any]], None]:
    def mutate(data: dict[str, Any]) -> None:
        target = data
        for key in path:
            target = target[key]
        target.append(copy.deepcopy(value))

    return mutate


INVALID_CONFIGS: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
    (
        "unknown tool",
        _append(["tools"], {"name": "wire_transfer", "connector": "erp"}),
        "not in the tool library",
    ),
    (
        "tool on undeclared connector",
        _append(["tools"], {"name": "get_ticket", "connector": "itsm"}),
        "unknown connector",
    ),
    (
        "workflow uses unbound tool",
        _set(["workflows", "refund_request", "action_tools"], ["restart_service"]),
        "not enabled",
    ),
    (
        "read-only tool as action",
        _set(["workflows", "refund_request", "action_tools"], ["get_invoice"]),
        "is read-only",
    ),
    (
        "mutating tool as evidence",
        _set(["workflows", "refund_request", "evidence_tools"], ["issue_refund"]),
        "has side effects",
    ),
    (
        "action on a record that was not read",
        _set(["risk_policy", "rules", 1, "when"], "args.invoice_id == ''"),
        "no BLOCK rule compares args.invoice_id of 'issue_refund' with evidence.get_invoice.invoice_id",
    ),
    (
        "unread record only held for approval",
        _set(["risk_policy", "rules", 1, "decision"], "REQUIRE_APPROVAL"),
        "no BLOCK rule compares args.invoice_id",
    ),
    (
        "code injection in policy",
        _set(["risk_policy", "rules", 0, "when"], "__import__('os').system('id')"),
        "whitelisted functions",
    ),
    (
        "dunder access in policy",
        _set(["risk_policy", "rules", 0, "when"], "args.__class__ == 1"),
        "private attribute",
    ),
    (
        "exponent DoS in policy",
        _set(["risk_policy", "rules", 0, "when"], "args.amount ** 99999999 > 1"),
        "disallowed syntax",
    ),
    (
        "unknown root in policy",
        _set(["risk_policy", "rules", 0, "when"], "secrets.amount > 1"),
        "unknown name",
    ),
    ("unknown decision", _set(["risk_policy", "rules", 0, "decision"], "MAYBE"), "decision"),
    (
        "duplicate rule ids",
        _set(["risk_policy", "rules", 1, "id"], "refund-destination-must-be-on-file"),
        "duplicate risk policy rule ids",
    ),
    (
        "limits without approve permission",
        _set(["rbac", "roles", 4, "approval_limits"], {"issue_refund": "true"}),
        "without the 'approve' permission",
    ),
    (
        "approval limit outside its roots",
        _set(
            ["rbac", "roles", 2, "approval_limits", "issue_refund"],
            "evidence.get_invoice.refundable_balance > 1",
        ),
        "approval_limits",
    ),
    (
        "role in unknown department",
        _set(["rbac", "roles", 0, "departments"], ["finance", "legal"]),
        "unknown departments",
    ),
    (
        "role with unknown clearance",
        _set(["rbac", "roles", 0, "clearance"], "top_secret"),
        "unknown clearance",
    ),
    (
        "user with unknown role",
        _append(["rbac", "users"], {"user_id": "u-x", "display_name": "X", "role": "ceo"}),
        "unknown role",
    ),
    (
        "role with unknown workflow",
        _set(["rbac", "roles", 0, "workflows"], ["wire_money"]),
        "unknown workflows",
    ),
    ("typo in top-level key", _set(["risk_polcy"], {}), "Extra inputs are not permitted"),
    ("undeclared slack connector", _set(["hitl", "slack_connector"], "teams"), "not a declared connector"),
    (
        "router rule with bad syntax",
        _set(["model_router", "rules", 0, "when"], "features.intent ="),
        "syntax",
    ),
]


@pytest.mark.parametrize(
    ("label", "mutate", "message"), INVALID_CONFIGS, ids=[item[0] for item in INVALID_CONFIGS]
)
def test_invalid_tenant_configs_fail_at_load_time(
    tmp_path: Path, label: str, mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    data = _tenant_data()
    mutate(data)
    with pytest.raises(ConfigError, match=message):
        load_tenant_file(_write(tmp_path, data), [validate_tenant_tools])


def test_registry_rejects_duplicate_tenant_ids(tmp_path: Path) -> None:
    data = _tenant_data()
    _write(tmp_path, data, "a.yaml")
    _write(tmp_path, data, "b.yaml")
    with pytest.raises(ConfigError, match="duplicate tenant id"):
        TenantRegistry.from_directory(tmp_path, [validate_tenant_tools])


def test_empty_config_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no tenant configs"):
        TenantRegistry.from_directory(tmp_path)


def test_environment_interpolation_defaults_and_requirements() -> None:
    assert interpolate_env("${ERP_URL:-http://erp.local}/v1", {}) == "http://erp.local/v1"
    assert (
        interpolate_env("${ERP_URL:-http://erp.local}/v1", {"ERP_URL": "https://erp.prod"})
        == "https://erp.prod/v1"
    )
    with pytest.raises(ConfigError, match="ERP_TOKEN"):
        interpolate_env("token=${ERP_TOKEN}", {})


def test_role_lookups_and_clearance_ranks() -> None:
    acme = load_registry(TENANTS_DIR).get("acme-finops")
    assert acme.clearance_rank("restricted") == 3
    assert acme.clearance_name(2) == "confidential"
    assert acme.user_by_slack_id("UACMEFM01") is not None
    assert acme.user_by_slack_id("UNOVAIC01") is None  # Slack ids are tenant scoped
    assert acme.role("finance_manager").approval_limits["issue_refund"] == "args.amount <= 5000"
