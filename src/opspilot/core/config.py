"""Strict, Pydantic-validated tenant configuration (configs/tenants/*.yaml).

Every tenant-specific behaviour - prompts, tools, connectors, RBAC, risk policy, model routing, SLA
budgets, PII rules, HITL routing - is declared here. Core modules receive a `TenantConfig` object and
never branch on tenant identity.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from opspilot.core.errors import ConfigError, UnknownTenantError
from opspilot.core.expressions import (
    APPROVAL_LIMIT_ROOTS,
    POLICY_ROOTS,
    ROUTER_ROOTS,
    compile_expression,
)
from opspilot.core.jsonutil import fingerprint

_SLUG = r"^[a-z0-9][a-z0-9_-]{0,62}$"
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PolicyDecision(StrEnum):
    AUTO_APPROVE = "AUTO_APPROVE"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    BLOCK = "BLOCK"


class Permission(StrEnum):
    APPROVE = "approve"
    REVEAL_PII = "reveal_pii"
    VIEW_ALL_RUNS = "view_all_runs"
    RECOVER_RUNS = "recover_runs"


class PIIType(StrEnum):
    SSN = "SSN"
    CREDIT_CARD = "CREDIT_CARD"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    IBAN = "IBAN"
    BANK_ACCOUNT = "BANK_ACCOUNT"
    NAME = "NAME"


class PromptSpec(StrictModel):
    version: str = Field(min_length=1, max_length=80)
    template: str = Field(min_length=1)


class ClearanceLevelSpec(StrictModel):
    name: str = Field(pattern=_SLUG)
    rank: int = Field(ge=0, le=100)


class RoleSpec(StrictModel):
    name: str = Field(pattern=_SLUG)
    description: str = ""
    departments: list[str] = Field(min_length=1)
    clearance: str
    workflows: list[str] = Field(default_factory=list)
    permissions: list[Permission] = Field(default_factory=list)
    approval_limits: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _approval_limits_need_permission(self) -> RoleSpec:
        if self.approval_limits and Permission.APPROVE not in self.permissions:
            raise ValueError(f"role {self.name!r} declares approval_limits without the 'approve' permission")
        for tool, expression in self.approval_limits.items():
            try:
                compile_expression(expression, APPROVAL_LIMIT_ROOTS)
            except ConfigError as exc:
                raise ValueError(f"role {self.name!r} approval_limits[{tool}]: {exc.message}") from exc
        return self


class UserSpec(StrictModel):
    user_id: str = Field(pattern=r"^[A-Za-z0-9._-]{2,64}$")
    display_name: str
    role: str
    slack_user_id: str | None = None


class RBACSpec(StrictModel):
    departments: list[str] = Field(min_length=1)
    clearance_levels: list[ClearanceLevelSpec] = Field(min_length=1)
    roles: list[RoleSpec] = Field(min_length=1)
    users: list[UserSpec] = Field(default_factory=list)
    separation_of_duties: bool = True

    @model_validator(mode="after")
    def _cross_references(self) -> RBACSpec:
        departments = set(self.departments)
        if len(departments) != len(self.departments):
            raise ValueError("duplicate department names")
        levels = [level.name for level in self.clearance_levels]
        ranks = [level.rank for level in self.clearance_levels]
        if len(set(levels)) != len(levels) or len(set(ranks)) != len(ranks):
            raise ValueError("clearance level names and ranks must be unique")
        role_names = [role.name for role in self.roles]
        if len(set(role_names)) != len(role_names):
            raise ValueError("duplicate role names")
        for role in self.roles:
            unknown = set(role.departments) - departments
            if unknown:
                raise ValueError(f"role {role.name!r} references unknown departments {sorted(unknown)}")
            if role.clearance not in levels:
                raise ValueError(f"role {role.name!r} references unknown clearance {role.clearance!r}")
        user_ids = [user.user_id for user in self.users]
        if len(set(user_ids)) != len(user_ids):
            raise ValueError("duplicate user ids")
        for user in self.users:
            if user.role not in role_names:
                raise ValueError(f"user {user.user_id!r} references unknown role {user.role!r}")
        return self


class RetrySpec(StrictModel):
    max_attempts: int = Field(default=4, ge=1, le=10)
    base_delay_ms: int = Field(default=100, ge=0, le=60_000)
    max_delay_ms: int = Field(default=2_000, ge=0, le=300_000)
    timeout_s: float = Field(default=5.0, gt=0, le=120)


class CircuitBreakerSpec(StrictModel):
    failure_threshold: int = Field(default=5, ge=1, le=1000)
    reset_timeout_s: float = Field(default=30.0, gt=0, le=3600)


class ConnectorSpec(StrictModel):
    base_url: str = Field(min_length=1)
    retry: RetrySpec = RetrySpec()
    circuit_breaker: CircuitBreakerSpec = CircuitBreakerSpec()


class ToolBindingSpec(StrictModel):
    name: str = Field(pattern=_SLUG)
    connector: str


# No single document may hold more than this many of a search's top-k slots while other authorized documents
# still have candidates (a soft cap, see `retrieval.search.diversify`): one PDF - say a third-party invoice
# stuffed with policy keywords - can never crowd the governing documents out of the context window.
# 3 is the measured knee: 2 starves answers that need three clauses of one policy (4 of 100 eval cases fail).
DEFAULT_MAX_CHUNKS_PER_DOC = 3


class RetrievalSpec(StrictModel):
    top_k: int = Field(default=6, ge=1, le=50)
    max_queries: int = Field(default=3, ge=1, le=6)
    doc_types: list[str] | None = None
    max_chunks_per_doc: int = Field(default=DEFAULT_MAX_CHUNKS_PER_DOC, ge=1, le=50)
    # A retrieved policy in effect is read whole up to this length, because its clauses refer to each other. A longer
    # one is read as its best-ranked clauses. 0 switches this off.
    whole_policy_max_tokens: int = Field(default=1200, ge=0, le=8000)


class WorkflowSpec(StrictModel):
    description: str
    intents: list[str] = Field(min_length=1)
    evidence_tools: list[str] = Field(default_factory=list)
    action_tools: list[str] = Field(default_factory=list)
    retrieval: RetrievalSpec = RetrievalSpec()
    guidelines: str = ""
    prompts: dict[Literal["plan", "synthesize"], PromptSpec]

    @model_validator(mode="after")
    def _prompts_complete(self) -> WorkflowSpec:
        missing = {"plan", "synthesize"} - set(self.prompts)
        if missing:
            raise ValueError(f"workflow prompts missing {sorted(missing)}")
        return self


class PolicyRuleSpec(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,80}$")
    tools: list[str] = Field(min_length=1)
    when: str
    decision: PolicyDecision
    reason: str = Field(min_length=1)

    @field_validator("when")
    @classmethod
    def _compile(cls, value: str) -> str:
        try:
            compile_expression(value, POLICY_ROOTS)
        except ConfigError as exc:
            raise ValueError(exc.message) from exc
        return value


class RiskPolicySpec(StrictModel):
    default_decision: PolicyDecision = PolicyDecision.REQUIRE_APPROVAL
    rules: list[PolicyRuleSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> RiskPolicySpec:
        ids = [rule.id for rule in self.rules]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate risk policy rule ids")
        return self


class RouterRuleSpec(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,80}$")
    step: str
    when: str = "true"
    tier: str
    reason: str = ""

    @field_validator("when")
    @classmethod
    def _compile(cls, value: str) -> str:
        try:
            compile_expression(value, ROUTER_ROOTS)
        except ConfigError as exc:
            raise ValueError(exc.message) from exc
        return value


class ModelRouterSpec(StrictModel):
    default_tier: str = "fast"
    baseline_tier: str = "frontier"
    rules: list[RouterRuleSpec] = Field(default_factory=list)
    fallback: dict[str, list[str]] = Field(
        default_factory=lambda: {"fast": ["frontier"], "frontier": ["fast"]}
    )
    max_schema_retries: int = Field(default=2, ge=0, le=5)


class SLASpec(StrictModel):
    max_latency_ms: int = Field(gt=0)
    max_cost_usd_per_run: float = Field(gt=0)


class PIISpec(StrictModel):
    corporate_email_domains: list[str] = Field(default_factory=list)
    detectors: list[PIIType] = Field(default_factory=lambda: list(PIIType))
    # Record fields that are personal data whatever they hold, with the type of token to show instead. Patterns find
    # numbers and addresses; a person's name is known to be one only because of the field it stands in.
    personal_fields: dict[str, PIIType] = Field(default_factory=dict)


class HITLSpec(StrictModel):
    slack_connector: str
    slack_channel: str
    approval_ttl_hours: int = Field(default=24, ge=1, le=24 * 30)


class TenantConfig(StrictModel):
    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    display_name: str
    industry: str = ""
    config_version: str
    system_prompt: PromptSpec
    rbac: RBACSpec
    connectors: dict[str, ConnectorSpec]
    tools: list[ToolBindingSpec]
    workflows: dict[str, WorkflowSpec] = Field(min_length=1)
    risk_policy: RiskPolicySpec
    model_router: ModelRouterSpec
    sla: SLASpec
    pii: PIISpec = PIISpec()
    hitl: HITLSpec

    @model_validator(mode="after")
    def _cross_references(self) -> TenantConfig:
        tool_names = [binding.name for binding in self.tools]
        if len(set(tool_names)) != len(tool_names):
            raise ValueError("duplicate tool bindings")
        for binding in self.tools:
            if binding.connector not in self.connectors:
                raise ValueError(f"tool {binding.name!r} references unknown connector {binding.connector!r}")
        enabled = set(tool_names)
        for name, workflow in self.workflows.items():
            unknown = (set(workflow.evidence_tools) | set(workflow.action_tools)) - enabled
            if unknown:
                raise ValueError(
                    f"workflow {name!r} references tools that are not enabled: {sorted(unknown)}"
                )
        for role in self.rbac.roles:
            unknown_workflows = set(role.workflows) - set(self.workflows)
            if unknown_workflows:
                raise ValueError(
                    f"role {role.name!r} references unknown workflows {sorted(unknown_workflows)}"
                )
            unknown_tools = set(role.approval_limits) - enabled
            if unknown_tools:
                raise ValueError(
                    f"role {role.name!r} approval_limits reference unknown tools {sorted(unknown_tools)}"
                )
        for rule in self.risk_policy.rules:
            unknown = set(rule.tools) - enabled - {"*"}
            if unknown:
                raise ValueError(
                    f"policy rule {rule.id!r} references tools that are not enabled: {sorted(unknown)}"
                )
        if self.hitl.slack_connector not in self.connectors:
            raise ValueError(
                f"hitl.slack_connector {self.hitl.slack_connector!r} is not a declared connector"
            )
        return self

    # ---- lookups ----------------------------------------------------------------------------------
    def role(self, name: str) -> RoleSpec:
        for role in self.rbac.roles:
            if role.name == name:
                return role
        raise KeyError(name)

    def user(self, user_id: str) -> UserSpec | None:
        return next((user for user in self.rbac.users if user.user_id == user_id), None)

    def user_by_slack_id(self, slack_user_id: str) -> UserSpec | None:
        return next((user for user in self.rbac.users if user.slack_user_id == slack_user_id), None)

    def clearance_rank(self, name: str) -> int:
        for level in self.rbac.clearance_levels:
            if level.name == name:
                return level.rank
        raise KeyError(name)

    def clearance_name(self, rank: int) -> str:
        for level in self.rbac.clearance_levels:
            if level.rank == rank:
                return level.name
        raise KeyError(rank)

    def tool_binding(self, name: str) -> ToolBindingSpec | None:
        return next((binding for binding in self.tools if binding.name == name), None)

    def enabled_tools(self) -> set[str]:
        return {binding.name for binding in self.tools}

    def workflow(self, name: str) -> WorkflowSpec | None:
        return self.workflows.get(name)

    @cached_property
    def config_hash(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


TenantValidator = Callable[[TenantConfig], Iterable[str]]


def interpolate_env(raw: str, environ: dict[str, str] | None = None) -> str:
    """Expand `${VAR}` / `${VAR:-default}` so connector URLs differ per deployment, not per code path."""
    env = os.environ if environ is None else environ

    def _replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = env.get(name)
        if value:
            return value
        if default is not None:
            return default
        raise ConfigError(f"environment variable {name} is required by tenant config")

    return _ENV_PATTERN.sub(_replace, raw)


def load_tenant_file(path: Path, validators: Iterable[TenantValidator] = ()) -> TenantConfig:
    try:
        data: Any = yaml.safe_load(interpolate_env(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: tenant config must be a mapping")
    try:
        config = TenantConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path.name}: {exc}") from exc
    problems = [problem for validator in validators for problem in validator(config)]
    if problems:
        raise ConfigError(f"{path.name}: " + "; ".join(problems))
    return config


class TenantRegistry:
    """Immutable set of validated tenant configs, keyed by tenant id."""

    def __init__(self, configs: Iterable[TenantConfig]) -> None:
        self._configs: dict[str, TenantConfig] = {}
        for config in configs:
            if config.tenant_id in self._configs:
                raise ConfigError(f"duplicate tenant id {config.tenant_id!r}")
            self._configs[config.tenant_id] = config

    @classmethod
    def from_directory(cls, directory: Path, validators: Iterable[TenantValidator] = ()) -> TenantRegistry:
        files = sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml"))
        if not files:
            raise ConfigError(f"no tenant configs found in {directory}")
        validator_list = list(validators)
        return cls(load_tenant_file(path, validator_list) for path in files)

    def get(self, tenant_id: str) -> TenantConfig:
        try:
            return self._configs[tenant_id]
        except KeyError as exc:
            raise UnknownTenantError(f"unknown tenant {tenant_id!r}") from exc

    def ids(self) -> list[str]:
        return sorted(self._configs)

    def all(self) -> list[TenantConfig]:
        return [self._configs[key] for key in self.ids()]

    def __contains__(self, tenant_id: object) -> bool:
        return tenant_id in self._configs
