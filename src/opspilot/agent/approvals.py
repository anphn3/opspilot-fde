"""Human-in-the-loop decisions: approve, reject or edit the arguments of a paused action.

Guarantees
* Tenant isolation / IDOR: approvals are looked up by (id, tenant_id); a foreign id is a 404.
* Authority: the approver needs the `approve` permission, an `approval_limits` entry for the tool that
  evaluates true on the final arguments, and (with separation of duties) must not be the requester.
* Edited arguments are schema-validated and re-checked by the policy engine: an edit can never turn a
  proposal into something the policy BLOCKs, and the tool itself can never be changed.
* Exactly-once decisions: the approval row moves `pending -> decided` with a compare-and-swap in the
  same transaction as the run checkpoint. Replaying the same decision (duplicate Slack webhook,
  client retry) is idempotent; a conflicting second decision is a 409.
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from opspilot.agent.context import ApprovalInfo, RunContext
from opspilot.agent.engine import AgentEngine, StepRecord
from opspilot.agent.states import RunState
from opspilot.core.auth import Principal
from opspilot.core.config import Permission, PolicyDecision, TenantConfig
from opspilot.core.db import rowcount
from opspilot.core.errors import (
    AuthorizationError,
    ConfigError,
    ConflictError,
    NotFoundError,
    StaleRunVersionError,
    ToolArgumentError,
    ValidationFailure,
)
from opspilot.core.expressions import APPROVAL_LIMIT_ROOTS, ExpressionError, compile_expression
from opspilot.core.jsonutil import canonical_json
from opspilot.core.models import AgentRun, Approval

Decision = Literal["approve", "reject", "edit_args"]
_MAX_ATTEMPTS = 3


class ApprovalService:
    def __init__(self, engine: AgentEngine) -> None:
        self.engine = engine
        self.s = engine.s

    async def list_approvals(
        self, principal: Principal, *, status: str | None = "pending", limit: int = 100
    ) -> list[Approval]:
        if not principal.has(Permission.APPROVE) and not principal.has(Permission.VIEW_ALL_RUNS):
            raise AuthorizationError("listing approvals requires the approve or view_all_runs permission")
        query = select(Approval).where(Approval.tenant_id == principal.tenant_id)
        if status:
            query = query.where(Approval.status == status)
        async with self.s.db.read_session() as session:
            rows = await session.execute(query.order_by(Approval.created_at.desc()).limit(limit))
            return list(rows.scalars().all())

    async def get(self, principal: Principal, approval_id: str) -> Approval:
        async with self.s.db.read_session() as session:
            approval = (
                await session.execute(
                    select(Approval).where(
                        Approval.id == approval_id, Approval.tenant_id == principal.tenant_id
                    )
                )
            ).scalar_one_or_none()
        if approval is None:
            raise NotFoundError("approval not found")
        return approval

    async def decide(
        self,
        principal: Principal,
        approval_id: str,
        *,
        decision: Decision,
        edited_args: dict[str, Any] | None = None,
        comment: str | None = None,
        channel: str = "api",
    ) -> tuple[Approval, AgentRun]:
        tenant = self.s.registry.get(principal.tenant_id)
        # Authorize before looking anything up: a caller without approval authority gets the same answer for a
        # pending, a decided and a non-existent approval (no existence, status or decider oracle).
        if not principal.has(Permission.APPROVE):
            raise AuthorizationError("the approve permission is required")
        if comment:  # free text: an approver may well type a name and a number into it
            comment = (await self.s.redactor.redact_text(tenant.tenant_id, tenant.pii, comment)).text
        for _ in range(_MAX_ATTEMPTS):
            approval = await self.get(principal, approval_id)
            run = await self.engine.get_run(tenant.tenant_id, approval.run_id)
            if approval.status != "pending":
                return await self._replay(tenant, principal, approval, run, decision, edited_args)
            if run.status != RunState.AWAITING_APPROVAL:
                # The approval and the run are read in separate snapshots. When a concurrent decision commits
                # in between, the approval looks pending while the run has already moved on: re-read, so a
                # duplicate of that decision replays idempotently instead of failing.
                if (await self.get(principal, approval_id)).status != "pending":
                    continue
                raise ConflictError(f"run is {run.status}, not awaiting approval")
            if approval.expires_at is not None and self.s.clock.now() > approval.expires_at:
                await self._expire(approval, run)
                raise ConflictError("approval expired; the run was rejected")
            try:
                await self._apply(tenant, principal, approval, run, decision, edited_args, comment, channel)
            except StaleRunVersionError:
                continue  # decided or advanced concurrently: re-read, then replay or retry
            self.engine.hooks.check("after:approval_decision")
            if decision == "reject":
                run = await self.engine.get_run(tenant.tenant_id, run.id)
            else:
                run = await self.engine.resume(tenant.tenant_id, run.id)
            return await self.get(principal, approval_id), run
        raise ConflictError("approval is being decided concurrently; retry")

    async def _apply(
        self,
        tenant: TenantConfig,
        principal: Principal,
        approval: Approval,
        run: AgentRun,
        decision: Decision,
        edited_args: dict[str, Any] | None,
        comment: str | None,
        channel: str,
    ) -> None:
        ctx = RunContext.model_validate(run.context)
        final_args: dict[str, Any] = dict(approval.proposed_args)
        if decision == "edit_args":
            final_args = await self._validated_edit(tenant, ctx, approval, edited_args)
        approved = decision != "reject"
        if approved:
            if tenant.rbac.separation_of_duties and principal.user_id == approval.requested_by:
                raise AuthorizationError("separation of duties: requesters cannot approve their own actions")
            await self._check_limit(tenant, principal, approval.tool_name, final_args)

        now = self.s.clock.now()
        status = "approved" if approved else "rejected"
        ctx.approval = ApprovalInfo(
            approval_id=approval.id,
            status=status,
            decision=decision,
            decided_by=principal.user_id,
            final_args=final_args if approved else None,
            comment=comment,
        )
        if not approved:
            ctx.outcome = "rejected_by_approver"
        values = {
            "status": status,
            "decision": decision,
            "decided_by": principal.user_id,
            "decided_role": principal.role,
            "comment": comment,
            "channel": channel,
            "final_args": final_args if approved else None,
            "decided_at": now,
            "version": approval.version + 1,
        }

        async def cas_approval(session: AsyncSession) -> None:
            result = await session.execute(
                update(Approval)
                .where(
                    Approval.id == approval.id,
                    Approval.status == "pending",
                    Approval.version == approval.version,
                )
                .values(**values)
            )
            if rowcount(result) != 1:
                raise StaleRunVersionError("approval was decided concurrently")

        record = StepRecord(
            "approval_decision",
            RunState.AWAITING_APPROVAL,
            "hitl",
            now,
            approver_id=principal.user_id,
            output={
                "decision": decision,
                "comment": comment,
                "channel": channel,
                "edited": decision == "edit_args",
                "approver_role": principal.role,
            },
        )
        run_updates = None
        if not approved:
            run_updates = {
                "final_answer": f"Rejected by {principal.display_name}: {comment or 'no comment given'}"
            }
        await self.engine.checkpoint(
            run,
            ctx,
            record,
            RunState.RESUMING if approved else RunState.REJECTED,
            run_updates=run_updates,
            extra=cas_approval,
            audit=(
                "approval.decided",
                {
                    "approval_id": approval.id,
                    "decision": decision,
                    "channel": channel,
                    "approver_role": principal.role,
                },
            ),
        )

    async def _validated_edit(
        self, tenant: TenantConfig, ctx: RunContext, approval: Approval, edited_args: dict[str, Any] | None
    ) -> dict[str, Any]:
        if not edited_args:
            raise ValidationFailure("edit_args requires edited_args")
        try:
            await self.s.executor.validate_args(tenant, approval.tool_name, edited_args)
        except ToolArgumentError as exc:
            raise ValidationFailure(exc.message) from exc
        context = await self.engine.policy_context(tenant, ctx, approval.tool_name, edited_args)
        workflow = tenant.workflows[approval.workflow]
        check = self.s.policy.evaluate(
            tenant, tool=approval.tool_name, allowed_tools=set(workflow.action_tools), context=context
        )
        if check.decision == PolicyDecision.BLOCK:
            raise ValidationFailure("edited arguments are blocked by policy: " + "; ".join(check.reasons))
        safe, _ = await self.s.redactor.redact_obj(tenant.tenant_id, tenant.pii, edited_args)
        return dict(safe)

    async def _check_limit(
        self, tenant: TenantConfig, principal: Principal, tool: str, final_args: dict[str, Any]
    ) -> None:
        role = tenant.role(principal.role)
        limit = role.approval_limits.get(tool)
        if limit is None:
            raise AuthorizationError(f"role {role.name!r} has no approval authority for {tool}")
        try:
            raw_args = await self.s.executor.validate_args(tenant, tool, final_args)
        except ToolArgumentError as exc:
            raise ValidationFailure(exc.message) from exc
        try:
            allowed = compile_expression(limit, APPROVAL_LIMIT_ROOTS).evaluate_bool(
                {"args": raw_args, "approver": {"user_id": principal.user_id, "role": principal.role}}
            )
        except (ExpressionError, ConfigError) as exc:
            raise AuthorizationError(f"approval limit for {tool} could not be evaluated: {exc}") from exc
        if not allowed:
            raise AuthorizationError(f"{tool} exceeds the approval limit of role {role.name!r} ({limit})")

    async def _replay(
        self,
        tenant: TenantConfig,
        principal: Principal,
        approval: Approval,
        run: AgentRun,
        decision: Decision,
        edited_args: dict[str, Any] | None,
    ) -> tuple[Approval, AgentRun]:
        if approval.status == "expired":
            raise ConflictError("approval expired; the run was rejected")
        same = approval.decided_by == principal.user_id and approval.decision == decision
        if same and decision == "edit_args":
            same = await self._same_args(
                tenant, approval.tool_name, approval.final_args or {}, edited_args or {}
            )
        if not same:
            raise ConflictError(f"approval already {approval.status} by {approval.decided_by}")
        if run.status == RunState.RESUMING:  # decided, but the commit was interrupted: finish it now
            run = await self.engine.resume(tenant.tenant_id, run.id)
        return approval, run

    async def _same_args(
        self, tenant: TenantConfig, tool: str, stored: dict[str, Any], given: dict[str, Any]
    ) -> bool:
        try:
            left = await self.s.executor.validate_args(tenant, tool, stored)
            right = await self.s.executor.validate_args(tenant, tool, given)
        except ToolArgumentError:
            return False
        return canonical_json(left) == canonical_json(right)

    async def _expire(self, approval: Approval, run: AgentRun) -> None:
        if run.status != RunState.AWAITING_APPROVAL:
            return
        ctx = RunContext.model_validate(run.context)
        ctx.outcome = "approval_expired"
        ctx.approval = ApprovalInfo(approval_id=approval.id, status="expired")

        async def mark(session: AsyncSession) -> None:
            await session.execute(
                update(Approval)
                .where(Approval.id == approval.id, Approval.status == "pending")
                .values(status="expired", version=approval.version + 1)
            )

        record = StepRecord(
            "approval_expired", RunState.AWAITING_APPROVAL, "hitl", self.s.clock.now(), status="expired"
        )
        try:
            await self.engine.checkpoint(
                run,
                ctx,
                record,
                RunState.REJECTED,
                extra=mark,
                run_updates={"final_answer": "The approval request expired before anyone decided."},
                audit=("approval.expired", {"approval_id": approval.id}),
            )
        except StaleRunVersionError:
            return
