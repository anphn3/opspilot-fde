"""Demo catalog for the Ops Dashboard: tenants, personas and preset scenarios (served only with dev auth on).

Everything here is data. Tenants, users and roles come from the validated tenant registry, and the preset
scenarios come from `configs/demo/scenarios.yaml`. When the scenarios are loaded, each one is checked against
the registry: its tenant, requester, workflow, approver and comparison persona must exist and hold the
permissions the story relies on. A renamed role or user therefore fails at startup instead of producing a
broken demo. A scenario whose tenant is not loaded in this deployment is skipped with a warning.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from opspilot.agent.states import RunState
from opspilot.core.auth import principal_for
from opspilot.core.config import Permission, PolicyDecision, TenantConfig, TenantRegistry
from opspilot.core.errors import AuthenticationError, ConfigError
from opspilot.llm.router import RouterMode

logger = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ScenarioExpectation(_Strict):
    status: RunState
    outcome: str | None = None
    policy: PolicyDecision | None = None
    tool: str | None = None


class DemoScenario(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=1000)
    tenant_id: str
    user_id: str
    workflow: str
    text: str = Field(min_length=1, max_length=20_000)
    as_of_date: date | None = None
    approver_id: str | None = None
    compare_user_id: str | None = None
    fixture_overrides: dict[str, Any] = Field(default_factory=dict)
    expect: ScenarioExpectation
    talking_points: list[str] = Field(default_factory=list)


class _ScenarioFile(_Strict):
    version: int = Field(ge=1)
    scenarios: list[DemoScenario] = Field(default_factory=list)


def load_scenarios(path: Path, registry: TenantRegistry) -> list[DemoScenario]:
    """Parse and validate the preset file; a missing file means no presets."""
    if not path.is_file():
        return []
    try:
        parsed = _ScenarioFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"invalid demo scenario file {path}: {exc}") from exc
    seen: set[str] = set()
    loaded: list[DemoScenario] = []
    for scenario in parsed.scenarios:
        if scenario.id in seen:
            raise ConfigError(f"demo scenario {scenario.id!r} is defined twice in {path}")
        seen.add(scenario.id)
        if scenario.tenant_id not in registry:
            logger.warning(
                "demo scenario %s skipped: tenant %s is not loaded", scenario.id, scenario.tenant_id
            )
            continue
        problems = _problems(scenario, registry.get(scenario.tenant_id))
        if problems:
            raise ConfigError(
                f"demo scenario {scenario.id!r} is inconsistent with its tenant: {'; '.join(problems)}"
            )
        loaded.append(scenario)
    return loaded


def _problems(scenario: DemoScenario, tenant: TenantConfig) -> list[str]:
    problems: list[str] = []
    workflow = tenant.workflow(scenario.workflow)
    if workflow is None:
        return [f"workflow {scenario.workflow!r} does not exist"]
    if scenario.expect.tool is not None and scenario.expect.tool not in workflow.action_tools:
        problems.append(f"expected tool {scenario.expect.tool!r} is not an action of {scenario.workflow!r}")
    for label, user_id in (("requester", scenario.user_id), ("comparison persona", scenario.compare_user_id)):
        if user_id is None:
            continue
        try:
            principal = principal_for(tenant, user_id)
        except AuthenticationError:
            problems.append(f"{label} {user_id!r} is not a user of the tenant")
            continue
        if scenario.workflow not in principal.workflows:
            problems.append(f"{label} {user_id!r} ({principal.role}) may not run {scenario.workflow!r}")
    if scenario.approver_id is not None:
        try:
            approver = principal_for(tenant, scenario.approver_id)
        except AuthenticationError:
            problems.append(f"approver {scenario.approver_id!r} is not a user of the tenant")
        else:
            if not approver.has(Permission.APPROVE):
                problems.append(
                    f"approver {scenario.approver_id!r} ({approver.role}) lacks the approve permission"
                )
            if tenant.rbac.separation_of_duties and scenario.approver_id == scenario.user_id:
                problems.append("separation of duties: the approver cannot be the requester")
    return problems


def find_scenario(scenarios: list[DemoScenario], scenario_id: str) -> DemoScenario | None:
    return next((scenario for scenario in scenarios if scenario.id == scenario_id), None)


def _tenant_entry(tenant: TenantConfig) -> dict[str, Any]:
    users = []
    for user in tenant.rbac.users:
        role = tenant.role(user.role)
        users.append(
            {
                "user_id": user.user_id,
                "display_name": user.display_name,
                "role": role.name,
                "role_description": role.description,
                "departments": list(role.departments),
                "clearance": role.clearance,
                "clearance_rank": tenant.clearance_rank(role.clearance),
                "permissions": sorted(p.value for p in role.permissions),
                "workflows": list(role.workflows),
                "approval_limits": dict(role.approval_limits),
            }
        )
    return {
        "tenant_id": tenant.tenant_id,
        "display_name": tenant.display_name,
        "industry": tenant.industry,
        "config_version": tenant.config_version,
        "separation_of_duties": tenant.rbac.separation_of_duties,
        "workflows": [
            {"name": name, "description": spec.description, "action_tools": list(spec.action_tools)}
            for name, spec in tenant.workflows.items()
        ],
        "users": users,
        "sla": tenant.sla.model_dump(mode="json"),
        "approval_ttl_hours": tenant.hitl.approval_ttl_hours,
    }


def build_catalog(
    registry: TenantRegistry,
    scenarios: list[DemoScenario],
    *,
    llm_provider: str,
    mock_llm_behavior: str | None,
    mock_enterprise: bool,
) -> dict[str, Any]:
    return {
        "llm_provider": llm_provider,
        "mock_llm_behavior": mock_llm_behavior,
        "mock_enterprise": mock_enterprise,
        "router_modes": list(get_args(RouterMode)),
        "tenants": [_tenant_entry(tenant) for tenant in registry.all()],
        "scenarios": [scenario.model_dump(mode="json") for scenario in scenarios],
    }
