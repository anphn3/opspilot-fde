"""The policy simulator as a service: who may ask, on which traffic, and what has to ship with the change."""

from __future__ import annotations

import re
from collections.abc import Collection
from pathlib import Path

from pydantic import BaseModel

from opspilot.agent.engine import AgentEngine
from opspilot.core.auth import Principal, scope_for
from opspilot.core.config import Permission, PolicyDecision, PolicyRuleSpec, TenantConfig
from opspilot.core.errors import AuthorizationError
from opspilot.governance.replay import decisions_of_benchmark, decisions_of_runs
from opspilot.governance.whatif import (
    Limit,
    PolicyEdit,
    RecordedDecision,
    Simulation,
    Source,
    apply_edit,
    dollar_spellings,
    limits_of,
    mentions_amount,
    required_rules,
    simulate,
    tenant_file,
    yaml_patch,
)
from opspilot.settings import PROJECT_ROOT, Settings

SOURCES: tuple[Source, ...] = ("benchmark", "red_team", "run")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


class PolicyView(BaseModel):
    tenant_id: str
    display_name: str
    config_version: str
    config_hash: str
    file: str | None
    default_decision: PolicyDecision
    rules: list[PolicyRuleSpec]
    required_rules: list[str]  # the platform insists on these: an edit that drops one is refused
    limits: list[Limit]
    replayable: dict[Source, int]


class StaleClause(BaseModel):
    """A policy document in effect that still states a limit the edit moves. The agent quotes these documents:
    shipping the rule alone would have it cite a limit that no longer applies."""

    doc_id: str
    doc_title: str
    page: int
    section: str
    quote: str


class SimulationReport(Simulation):
    config_version: str
    config_hash: str
    patch: str | None  # None: the tenant's file is laid out in a way that takes a person to edit
    stale_clauses: list[StaleClause]


class PolicySimulator:
    def __init__(self, engine: AgentEngine, settings: Settings) -> None:
        self._engine = engine
        self._settings = settings

    async def policy(self, principal: Principal) -> PolicyView:
        tenant = self._tenant(principal)
        path = tenant_file(self._settings.tenants_dir, tenant.tenant_id)
        traffic = await self._traffic(tenant, SOURCES)
        return PolicyView(
            tenant_id=tenant.tenant_id,
            display_name=tenant.display_name,
            config_version=tenant.config_version,
            config_hash=tenant.config_hash,
            file=_shown(path) if path else None,
            default_decision=tenant.risk_policy.default_decision,
            rules=list(tenant.risk_policy.rules),
            required_rules=required_rules(tenant),
            limits=limits_of(tenant.risk_policy),
            replayable={source: sum(item.source == source for item in traffic) for source in SOURCES},
        )

    async def simulate(
        self, principal: Principal, edit: PolicyEdit, sources: Collection[Source] = SOURCES
    ) -> SimulationReport:
        tenant = self._tenant(principal)
        candidate = apply_edit(tenant, edit)
        result = simulate(self._engine.s.policy, tenant, candidate, await self._traffic(tenant, sources))
        path = tenant_file(self._settings.tenants_dir, tenant.tenant_id)
        return SimulationReport(
            **dict(result),
            config_version=tenant.config_version,
            config_hash=tenant.config_hash,
            patch=yaml_patch(path, tenant.risk_policy, candidate.risk_policy, shown_as=_shown(path))
            if path
            else None,
            stale_clauses=await self._stale_clauses(principal, tenant, candidate),
        )

    def _tenant(self, principal: Principal) -> TenantConfig:
        """The caller's own tenant, from the token. The replayed runs are the ones these permissions may read."""
        if not (principal.has(Permission.APPROVE) or principal.has(Permission.VIEW_ALL_RUNS)):
            raise AuthorizationError("the policy simulator requires the approve or view_all_runs permission")
        return self._engine.s.registry.get(principal.tenant_id)

    async def _traffic(self, tenant: TenantConfig, sources: Collection[Source]) -> list[RecordedDecision]:
        recorded = decisions_of_benchmark(self._settings.reports_dir, tenant.tenant_id)
        runs = await decisions_of_runs(self._engine, tenant) if "run" in sources else []
        return [item for item in recorded if item.source in sources] + runs

    async def _stale_clauses(
        self, principal: Principal, tenant: TenantConfig, candidate: TenantConfig
    ) -> list[StaleClause]:
        kept = {(limit.tool, limit.field, limit.value) for limit in limits_of(candidate.risk_policy)}
        moved = {
            limit.value
            for limit in limits_of(tenant.risk_policy)
            if limit.is_money and (limit.tool, limit.field, limit.value) not in kept
        }
        phrases = [spelling for value in sorted(moved) for spelling in dollar_spellings(value)]
        chunks = await self._engine.s.retriever.policy_clauses_containing(
            scope_for(principal), phrases, self._engine.s.clock.now().date()
        )
        clauses: list[StaleClause] = []
        for chunk in chunks:
            for statement in _statements(chunk.content):
                if not any(mentions_amount(statement, value) for value in moved):
                    continue
                redacted = await self._engine.s.redactor.redact_text(tenant.tenant_id, tenant.pii, statement)
                clauses.append(
                    StaleClause(
                        doc_id=chunk.doc_id,
                        doc_title=chunk.doc_title,
                        page=chunk.page_number,
                        section=chunk.section,
                        quote=redacted.text,
                    )
                )
        return clauses


def _statements(content: str) -> list[str]:
    """A passage as the units someone would edit: its sentences, and the rows of its tables."""
    lines = content.splitlines()
    prose = " ".join(line.strip() for line in lines if not line.startswith("|"))
    return _SENTENCE_BREAK.split(prose) + [line.strip("| ") for line in lines if line.startswith("|")]


def _shown(path: Path) -> str:
    return (
        path.relative_to(PROJECT_ROOT) if path.is_relative_to(PROJECT_ROOT) else Path(path.name)
    ).as_posix()
