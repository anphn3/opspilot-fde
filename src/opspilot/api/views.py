"""What a principal may see of a run, and how it is shown: the one place where API responses reveal personal data."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from opspilot.api.schemas import ApprovalView, PrincipalView, RunView, StepView
from opspilot.core.auth import Principal
from opspilot.core.config import Permission
from opspilot.core.errors import NotFoundError
from opspilot.core.jsonutil import new_id
from opspilot.core.models import AgentRun, AgentStep, Approval, AuditEvent
from opspilot.services import Container


def principal_view(principal: Principal) -> PrincipalView:
    return PrincipalView(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        role=principal.role,
        display_name=principal.display_name,
        departments=sorted(principal.departments),
        clearance_rank=principal.clearance_rank,
        permissions=sorted(p.value for p in principal.permissions),
        workflows=sorted(principal.workflows),
    )


def can_view_run(principal: Principal, run: AgentRun) -> bool:
    return (
        run.requested_by == principal.user_id
        or principal.has(Permission.VIEW_ALL_RUNS)
        or principal.has(Permission.APPROVE)
    )


async def reveal(
    container: Container, principal: Principal, run_id: str | None, data: dict[str, Any]
) -> dict[str, Any]:
    """Detokenize PII for `reveal_pii` principals (audited); everyone else sees vault tokens."""
    if not principal.has(Permission.REVEAL_PII):
        return data
    revealed: dict[str, Any] = await container.vault.detokenize_obj(principal.tenant_id, data)
    if revealed != data:
        async with container.db.session() as session:
            session.add(
                AuditEvent(
                    id=new_id(),
                    tenant_id=principal.tenant_id,
                    run_id=run_id,
                    actor=principal.user_id,
                    action="pii.revealed",
                    details={"role": principal.role},
                    created_at=container.clock.now(),
                )
            )
    return revealed


async def run_view(container: Container, principal: Principal, run: AgentRun) -> RunView:
    ctx = run.context or {}
    view = RunView(
        id=run.id,
        tenant_id=run.tenant_id,
        workflow=run.workflow,
        status=run.status,
        outcome=run.outcome,
        final_answer=run.final_answer,
        error=run.error,
        requested_by=run.requested_by,
        router_mode=run.router_mode,
        version=run.version,
        created_at=run.created_at,
        updated_at=run.updated_at,
        completed_at=run.completed_at,
        total_cost_usd=run.total_cost_usd,
        total_latency_ms=run.total_latency_ms,
        total_input_tokens=run.total_input_tokens,
        total_output_tokens=run.total_output_tokens,
        total_cache_read_tokens=run.total_cache_read_tokens,
        total_cache_creation_tokens=run.total_cache_creation_tokens,
        llm_calls=run.llm_calls,
        proposal=ctx.get("proposal"),
        policy=ctx.get("policy"),
        citations=ctx.get("citations") or [],
        approval=ctx.get("approval"),
        signals=ctx.get("signals") or {},
        retrieval=ctx.get("retrieval"),
        evidence=ctx.get("evidence") or [],
    )
    return RunView.model_validate(await reveal(container, principal, run.id, view.model_dump(mode="json")))


async def approval_view(container: Container, principal: Principal, approval: Approval) -> ApprovalView:
    view = ApprovalView.model_validate(approval, from_attributes=True)
    return ApprovalView.model_validate(
        await reveal(container, principal, approval.run_id, view.model_dump(mode="json"))
    )


async def visible_run(container: Container, principal: Principal, run_id: str) -> AgentRun:
    run = await container.engine.get_run(principal.tenant_id, run_id)
    if not can_view_run(principal, run):
        raise NotFoundError("run not found")  # do not reveal that another user's run exists
    return run


async def step_views(
    container: Container, principal: Principal, run_id: str, steps: Sequence[AgentStep]
) -> list[StepView]:
    shown = [StepView.model_validate(step, from_attributes=True).model_dump(mode="json") for step in steps]
    revealed = await reveal(container, principal, run_id, {"steps": shown})
    return [StepView.model_validate(item) for item in revealed["steps"]]
