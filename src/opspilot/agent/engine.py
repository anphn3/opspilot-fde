"""The OpsPilot agent: an explicit, DB-persisted state machine.

    PENDING -> PLANNING -> RETRIEVING -> TOOL_EXECUTION -> POLICY_CHECK -> AWAITING_APPROVAL -> RESUMING
            -> COMPLETED | REJECTED | FAILED

Durability model
* Every step ends with ONE short transaction that inserts the step row (unique `(run_id, step_key)`)
  and advances the run with a compare-and-swap on `agent_runs.version`. A crash anywhere loses at
  most the in-flight step; `resume()` continues from the last checkpoint and never re-runs a
  completed step (its row exists, its output is in the context).
* No transaction is ever held open across an LLM call, a retrieval or a connector call.
* Side effects happen only in the commit step - after AUTO_APPROVE in POLICY_CHECK, or after a human
  approval in RESUMING - through the tool executor with a run-scoped idempotency key, so a crash
  between "side effect done" and "checkpoint written" is replayed exactly once on recovery.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from opspilot.agent.citations import verify_citations
from opspilot.agent.context import (
    ApprovalInfo,
    EvidenceEntry,
    RequestInfo,
    RetrievalState,
    RetrievedRef,
    RunContext,
    Totals,
)
from opspilot.agent.features import plan_features, synthesis_features
from opspilot.agent.hooks import FaultHooks
from opspilot.agent.notifier import ApprovalNotifier
from opspilot.agent.outputs import PlanOutput, SynthesisOutput
from opspilot.agent.prompts import argument_repair_request, plan_request, synthesis_request
from opspilot.agent.signal import CheckpointSignal
from opspilot.agent.states import TERMINAL, RunState, ensure_transition
from opspilot.core.auth import Principal, principal_for, scope_for
from opspilot.core.clock import Clock
from opspilot.core.config import PolicyDecision, TenantConfig, TenantRegistry
from opspilot.core.db import Database, rowcount
from opspilot.core.errors import (
    EntityBusyError,
    IdempotencyKeyConflictError,
    LLMError,
    NotFoundError,
    OpsPilotError,
    StaleRunVersionError,
    ToolArgumentError,
    ToolError,
    ToolNotEnabledError,
)
from opspilot.core.injection import scan, unescape_untrusted
from opspilot.core.jsonutil import deterministic_uuid, new_id, string_leaves
from opspilot.core.models import AgentRun, AgentStep, Approval, AuditEvent
from opspilot.core.pii import PIIRedactor, PIIVault
from opspilot.core.policy import PolicyEngine
from opspilot.core.seal import StepSeal
from opspilot.llm.prompt_contract import mentions
from opspilot.llm.router import ModelRouter, RoutedCompletion, RouterMode
from opspilot.retrieval.search import HybridRetriever, RetrievedChunk
from opspilot.tools.executor import ToolCallRequest, ToolExecutor
from opspilot.tools.leases import EntityLeases, lease_key
from opspilot.tools.library import TOOL_LIBRARY

logger = logging.getLogger(__name__)

_PINNABLE = re.compile(r"^(?=.*[0-9-])[A-Za-z0-9][A-Za-z0-9-]{3,63}$")
MAX_EVIDENCE_CALLS = 8


class RetryableStepError(OpsPilotError):
    """The step failed transiently; the run stays at its checkpoint and can be resumed."""

    code = "retryable_step_failure"


@dataclass
class StepRecord:
    step_key: str
    state: RunState
    step_type: str
    started_at: datetime
    status: str = "completed"
    prompt_version: str | None = None
    completion: RoutedCompletion | None = None
    latency_ms: float = 0.0
    citations: list[dict[str, Any]] = field(default_factory=list)
    tool_io: dict[str, Any] | None = None
    policy_decision: dict[str, Any] | None = None
    redactions: int = 0
    approver_id: str | None = None
    output: dict[str, Any] | None = None
    error: str | None = None


@dataclass
class EngineServices:
    db: Database
    registry: TenantRegistry
    retriever: HybridRetriever
    executor: ToolExecutor
    policy: PolicyEngine
    router: ModelRouter
    redactor: PIIRedactor
    vault: PIIVault
    notifier: ApprovalNotifier
    clock: Clock
    leases: EntityLeases
    seal: StepSeal
    signal: CheckpointSignal = field(default_factory=CheckpointSignal)


def merge_completions(first: RoutedCompletion, second: RoutedCompletion) -> RoutedCompletion:
    merged = second.model_copy(deep=True)
    merged.input_tokens += first.input_tokens
    merged.output_tokens += first.output_tokens
    merged.cache_read_tokens += first.cache_read_tokens
    merged.cache_creation_tokens += first.cache_creation_tokens
    merged.latency_ms += first.latency_ms
    merged.cost_usd += first.cost_usd
    merged.llm_calls += first.llm_calls
    merged.schema_repairs += first.schema_repairs
    merged.redactions_applied += first.redactions_applied
    merged.fallback_used = first.fallback_used or second.fallback_used
    merged.calls = [*first.calls, *second.calls]
    return merged


def _total_columns(totals: Totals) -> dict[str, Any]:
    return {
        "total_cost_usd": round(totals.cost_usd, 8),
        "total_latency_ms": round(totals.latency_ms, 2),
        "total_input_tokens": totals.input_tokens,
        "total_output_tokens": totals.output_tokens,
        "total_cache_read_tokens": totals.cache_read_tokens,
        "total_cache_creation_tokens": totals.cache_creation_tokens,
        "llm_calls": totals.llm_calls,
    }


class AgentEngine:
    def __init__(
        self, services: EngineServices, *, hooks: FaultHooks | None = None, max_iterations: int = 64
    ) -> None:
        self.s = services
        self.hooks = hooks or FaultHooks()
        self._max_iterations = max_iterations

    # ---- public API ------------------------------------------------------------------------------------
    async def start_run(
        self,
        principal: Principal,
        *,
        workflow: str,
        text: str,
        as_of: date | None = None,
        request_key: str | None = None,
        router_mode: RouterMode = "routed",
    ) -> AgentRun:
        """Create a run and drive it until it finishes or pauses for a human."""
        run, created = await self.create_run(
            principal,
            workflow=workflow,
            text=text,
            as_of=as_of,
            request_key=request_key,
            router_mode=router_mode,
        )
        if not created:  # a retry of the caller's earlier request: report that run as it stands
            return run
        return await self._drive(self.s.registry.get(run.tenant_id), run.id)

    async def create_run(
        self,
        principal: Principal,
        *,
        workflow: str,
        text: str,
        as_of: date | None = None,
        request_key: str | None = None,
        router_mode: RouterMode = "routed",
    ) -> tuple[AgentRun, bool]:
        """Persist a PENDING run without driving it; `resume` drives it later (the API's background mode).

        Returns the run and whether this call created it. A repeated request key returns the caller's earlier
        run with False instead; another user's key is refused without revealing anything about their run.
        """
        tenant = self.s.registry.get(principal.tenant_id)
        now = self.s.clock.now()
        if request_key:
            existing = await self._find_by_request_key(tenant.tenant_id, request_key)
            if existing is not None:
                return self._replayed_for(principal, existing), False
        redacted = await self.s.redactor.redact_text(tenant.tenant_id, tenant.pii, text)
        ctx = RunContext(
            request=RequestInfo(
                text=redacted.text,
                as_of_date=(as_of or now.date()).isoformat(),
                nonce=secrets.token_hex(6),
                redactions=redacted.count,
            ),
            principal=principal.snapshot(),
            workflow=workflow,
            router_mode=router_mode,
            system_prompt_version=tenant.system_prompt.version,
        )
        ctx.signals.pii_redactions = redacted.count
        ctx.signals.add_findings(await self._scan(tenant, redacted.text, "user_request"))
        run_id = new_id()
        values = {
            "id": run_id,
            "tenant_id": tenant.tenant_id,
            "workflow": workflow,
            "status": RunState.PENDING.value,
            "version": 0,
            "router_mode": router_mode,
            "requested_by": principal.user_id,
            "requester_role": principal.role,
            "request_idempotency_key": request_key,
            "context": ctx.model_dump(mode="json"),
            "created_at": now,
            "updated_at": now,
        }
        async with self.s.db.session() as session:
            if request_key:
                inserted = await session.execute(
                    self.s.db.insert_ignore(AgentRun, values, ["tenant_id", "request_idempotency_key"])
                )
                if rowcount(inserted) != 1:
                    run_id = ""
            else:
                session.add(AgentRun(**values))
            if run_id:
                session.add(
                    self._audit(
                        tenant.tenant_id,
                        run_id,
                        principal.user_id,
                        "run.created",
                        {"workflow": workflow, "router_mode": router_mode, "pii_redactions": redacted.count},
                    )
                )
        if not run_id:  # lost a race on the same request key: return the winner's run
            existing = await self._find_by_request_key(tenant.tenant_id, request_key or "")
            if existing is None:  # pragma: no cover - unique constraint guarantees a row
                raise OpsPilotError("request key conflict without an existing run")
            return self._replayed_for(principal, existing), False
        return await self.get_run(tenant.tenant_id, run_id), True

    @staticmethod
    def _replayed_for(principal: Principal, run: AgentRun) -> AgentRun:
        """Request keys deduplicate one client's retries. They are not capabilities: a key someone else used
        is refused without revealing anything about their run (its id, status or content)."""
        if run.requested_by != principal.user_id:
            raise IdempotencyKeyConflictError("this idempotency key was already used for a different request")
        return run

    async def resume(self, tenant_id: str, run_id: str) -> AgentRun:
        """Crash recovery / continuation: drive the run from its last durable checkpoint."""
        tenant = self.s.registry.get(tenant_id)
        run = await self.get_run(tenant_id, run_id)
        if run.status == RunState.AWAITING_APPROVAL:
            await self._ensure_notified(tenant, run)
            return await self.get_run(tenant_id, run_id)
        return await self._drive(tenant, run_id)

    async def recover_stale(self, *, older_than_s: float = 60.0, limit: int = 100) -> list[str]:
        """Recovery sweep after a worker crash: resume every run that is neither terminal nor waiting
        for a human and has not been checkpointed for `older_than_s` seconds. Safe to run from many
        workers at once - the version CAS lets exactly one of them advance each step."""
        cutoff = self.s.clock.now() - timedelta(seconds=older_than_s)
        active = [
            state.value for state in RunState if state not in TERMINAL and state != RunState.AWAITING_APPROVAL
        ]
        async with self.s.db.read_session() as session:
            rows = (
                await session.execute(
                    select(AgentRun.tenant_id, AgentRun.id)
                    .where(AgentRun.status.in_(active), AgentRun.updated_at <= cutoff)
                    .order_by(AgentRun.updated_at)
                    .limit(limit)
                )
            ).all()
        resumed: list[str] = []
        for tenant_id, run_id in rows:
            if tenant_id not in self.s.registry:  # tenant offboarded: leave its runs untouched
                continue
            await self.resume(tenant_id, run_id)
            resumed.append(run_id)
        return resumed

    async def get_run(self, tenant_id: str, run_id: str) -> AgentRun:
        async with self.s.db.read_session() as session:
            run = (
                await session.execute(
                    select(AgentRun).where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id)
                )
            ).scalar_one_or_none()
        if run is None:
            raise NotFoundError("run not found")
        return run

    async def list_steps(self, tenant_id: str, run_id: str, *, after: int = 0) -> list[AgentStep]:
        """The run's checkpoints in order; `after` skips those up to that sequence number."""
        await self.get_run(tenant_id, run_id)
        async with self.s.db.read_session() as session:
            rows = await session.execute(
                select(AgentStep)
                .where(AgentStep.run_id == run_id, AgentStep.tenant_id == tenant_id, AgentStep.seq > after)
                .order_by(AgentStep.seq)
            )
            return list(rows.scalars().all())

    async def run_version(self, tenant_id: str, run_id: str) -> int | None:
        """Moves with every checkpoint: the cheapest way to see whether a run changed."""
        async with self.s.db.read_session() as session:
            version: int | None = await session.scalar(
                select(AgentRun.version).where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id)
            )
        return version

    async def list_runs(
        self, tenant_id: str, *, requested_by: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[AgentRun]:
        query = select(AgentRun).where(AgentRun.tenant_id == tenant_id)
        if requested_by is not None:
            query = query.where(AgentRun.requested_by == requested_by)
        if status is not None:
            query = query.where(AgentRun.status == status)
        async with self.s.db.read_session() as session:
            rows = await session.execute(query.order_by(AgentRun.created_at.desc()).limit(limit))
            return list(rows.scalars().all())

    async def list_audit(self, tenant_id: str, run_id: str) -> list[AuditEvent]:
        await self.get_run(tenant_id, run_id)
        async with self.s.db.read_session() as session:
            rows = await session.execute(
                select(AuditEvent)
                .where(AuditEvent.tenant_id == tenant_id, AuditEvent.run_id == run_id)
                .order_by(AuditEvent.created_at)
            )
            return list(rows.scalars().all())

    # ---- driver ------------------------------------------------------------------------------------------
    async def _drive(self, tenant: TenantConfig, run_id: str) -> AgentRun:
        for _ in range(self._max_iterations):
            run = await self.get_run(tenant.tenant_id, run_id)
            state = RunState(run.status)
            if state in TERMINAL or state == RunState.AWAITING_APPROVAL:
                return run
            ctx = RunContext.model_validate(run.context)
            try:
                await self._advance(tenant, run, ctx, state)
            except StaleRunVersionError:
                logger.info("run %s advanced by another worker; yielding", run_id)
                return await self.get_run(tenant.tenant_id, run_id)
            except RetryableStepError as exc:
                await self._park(run, ctx, exc.message)
                return await self.get_run(tenant.tenant_id, run_id)
            except LLMError as exc:
                if isinstance(exc.spent, RoutedCompletion):  # calls made before the failure are still billed
                    self._add_usage(ctx, exc.spent)
                if (
                    not exc.retryable
                ):  # e.g. rejected credentials or output that never validated: retrying cannot help
                    logger.exception("run %s failed in %s", run_id, state)
                    await self._fail(run, ctx, state, exc)
                    continue
                # The router already tried every fallback tier, so the model provider is down (or the spend ceiling
                # is reached). LLM steps have no effects before their checkpoint: park the run where it is for the
                # recovery sweep.
                logger.warning("run %s parked in %s: %s", run_id, state.value, exc.message)
                await self._park(run, ctx, f"model provider unavailable: {exc.message}")
                return await self.get_run(tenant.tenant_id, run_id)
            except (
                Exception
            ) as exc:  # unrecoverable for this run: persist the failure, never crash the caller
                logger.exception("run %s failed in %s", run_id, state)
                await self._fail(run, ctx, state, exc)
        raise OpsPilotError(f"run {run_id} exceeded {self._max_iterations} iterations")

    async def _advance(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext, state: RunState) -> None:
        if state == RunState.PENDING:
            await self._authorize(tenant, run, ctx)
        elif state == RunState.PLANNING:
            await self._plan(tenant, run, ctx)
        elif state == RunState.RETRIEVING:
            await self._retrieve(tenant, run, ctx)
        elif state == RunState.TOOL_EXECUTION:
            if ctx.evidence_queue:
                await self._evidence(tenant, run, ctx)
            else:
                await self._synthesize(tenant, run, ctx)
        elif state == RunState.POLICY_CHECK:
            if ctx.policy is None:
                await self._policy(tenant, run, ctx)
            else:
                await self._commit(tenant, run, ctx, state)
        elif state == RunState.RESUMING:
            await self._commit(tenant, run, ctx, state)

    # ---- steps ---------------------------------------------------------------------------------------------
    async def _authorize(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        principal = principal_for(tenant, run.requested_by)
        workflow = tenant.workflow(ctx.workflow)
        record = StepRecord("authorize", RunState.PENDING, "authorize", started)
        if workflow is None or ctx.workflow not in principal.workflows:
            ctx.outcome = "workflow_not_permitted"
            record.output = {"permitted": False, "role": principal.role}
            answer = f"Your role ({principal.role}) is not permitted to run the {ctx.workflow!r} workflow."
            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.REJECTED,
                run_updates={"final_answer": answer},
                audit=("run.rejected", {"reason": "workflow_not_permitted"}),
            )
            return
        record.output = {"permitted": True, "role": principal.role}
        await self._checkpoint(run, ctx, record, RunState.PLANNING)

    async def _plan(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        workflow = tenant.workflows[ctx.workflow]
        route = self.s.router.route(
            tenant,
            step="plan",
            features=plan_features(ctx),
            signals=ctx.signals.model_dump(),
            run=self._run_facts(ctx),
            mode=self._mode(ctx),
            spent_usd=ctx.totals.cost_usd,
        )
        parsed, completion = await self.s.router.complete_json(
            tenant, plan_request(tenant, ctx.workflow, workflow, ctx, run.id), PlanOutput, route
        )
        ctx.plan = parsed.model_dump(mode="json")
        ignored: list[str] = []
        for call in parsed.evidence_calls:
            if call.tool not in workflow.evidence_tools:
                ignored.append(call.tool)  # plans can only request read-only evidence tools of this workflow
                continue
            self._enqueue(ctx, call.tool, call.args, "plan")
        self._add_usage(ctx, completion)
        output = {**ctx.plan, "ignored_evidence_calls": ignored}
        await self._checkpoint(
            run,
            ctx,
            StepRecord(
                "plan",
                RunState.PLANNING,
                "llm",
                started,
                prompt_version=workflow.prompts["plan"].version,
                completion=completion,
                output=output,
            ),
            RunState.RETRIEVING,
        )
        self.hooks.check("after:plan")

    async def _retrieve(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        workflow = tenant.workflows[ctx.workflow]
        scope = scope_for(principal_for(tenant, run.requested_by))
        plan = ctx.plan or {}
        queries = list(plan.get("search_queries") or [])[: workflow.retrieval.max_queries] or [
            ctx.request.text
        ]
        entities = plan.get("entities") or {}
        pins = [
            str(value) for value in entities.values() if isinstance(value, str) and _PINNABLE.match(value)
        ]
        result = await self.s.retriever.search(
            scope,
            queries,
            top_k=workflow.retrieval.top_k,
            doc_types=workflow.retrieval.doc_types,
            as_of=date.fromisoformat(ctx.request.as_of_date),
            pin_identifiers=pins,
            max_chunks_per_doc=workflow.retrieval.max_chunks_per_doc,
            whole_policy_max_tokens=workflow.retrieval.whole_policy_max_tokens,
        )
        flagged: set[str] = set()
        for chunk in result.chunks:
            # Title and section heading reach the model as block attributes: scan them with the body.
            text = f"{chunk.doc_title}\n{chunk.section}\n{chunk.content}"
            findings = await self._scan(tenant, text, f"document:{chunk.doc_id}:p{chunk.page_number}")
            if findings:
                flagged.add(chunk.chunk_id)
                ctx.signals.add_findings(findings)
        ctx.retrieval = RetrievalState(
            queries=result.queries,
            backend=result.backend,
            candidates_considered=result.candidates_considered,
            latency_ms=round(result.latency_ms, 2),
            chunks=[
                RetrievedRef(
                    chunk_id=c.chunk_id,
                    doc_id=c.doc_id,
                    page=c.page_number,
                    section=c.section,
                    version_status=c.version_status,
                    superseded_by=c.superseded_by,
                    pinned_by=c.pinned_by,
                    rrf=round(c.rrf_score, 6),
                    rerank=None if c.rerank_score is None else round(c.rerank_score, 4),
                    flagged=c.chunk_id in flagged,
                )
                for c in result.chunks
            ],
            notes=result.version_notes,
            policy_conflict=result.policy_conflict,
            superseded_retrieved=result.superseded_retrieved,
            pinned=pins,
        )
        ctx.totals.retrieval_latency_ms += result.latency_ms
        output = {
            "queries": result.queries,
            "backend": result.backend,
            "considered": result.candidates_considered,
            "chunks": [c.trace() for c in result.chunks],
            "notes": result.version_notes,
            "held_back": result.held_back,
        }
        await self._checkpoint(
            run,
            ctx,
            StepRecord(
                "retrieve",
                RunState.RETRIEVING,
                "retrieval",
                started,
                latency_ms=result.latency_ms,
                output=output,
            ),
            RunState.TOOL_EXECUTION,
        )
        self.hooks.check("after:retrieve")

    async def _evidence(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        item = ctx.evidence_queue.pop(0)
        tool, args, source = str(item["tool"]), dict(item.get("args") or {}), str(item.get("source", "plan"))
        step_key = f"tool:{len(ctx.evidence)}:{tool}"
        redactions = 0
        try:
            result = await self.s.executor.execute(
                tenant, ToolCallRequest(tool=tool, args=args), allow_side_effects=False
            )
            if not result.ok and result.retryable:
                # Retries exhausted or circuit open: the system of record is down. Going on without its
                # evidence would ask a human to approve unverified data: park the run at its checkpoint.
                raise RetryableStepError(f"{tool} unavailable: {result.error}")
            entry = EvidenceEntry(
                step_key=step_key,
                tool=tool,
                args=result.args,
                ok=result.ok,
                output=result.output,
                error=result.error,
                error_code=result.error_code,
                not_found=result.not_found,
                source=source,
                latency_ms=round(result.latency_ms, 2),
                attempts=result.attempts,
            )
            redactions = result.redactions
        except ToolError as exc:  # invalid arguments from the plan, tool not enabled, ...
            safe_args, _ = await self.s.redactor.redact_obj(tenant.tenant_id, tenant.pii, args)
            entry = EvidenceEntry(
                step_key=step_key,
                tool=tool,
                args=dict(safe_args),
                ok=False,
                error=exc.message,
                error_code=exc.code,
                source=source,
            )
        ctx.evidence.append(entry)
        ctx.totals.tool_latency_ms += entry.latency_ms
        if entry.ok and entry.output:
            # Declared free-text fields are not the only attacker-reachable strings: customer names, ticket
            # reporters and nested line-item descriptions are typed by outsiders too. Scan every string.
            for path, value in string_leaves(entry.output):
                ctx.signals.add_findings(await self._scan(tenant, value, f"{tool}.{path}"))
        self._chain(tenant, ctx)
        tool_io = {
            "tool": tool,
            "args": entry.args,
            "ok": entry.ok,
            "output": entry.output,
            "error": entry.error,
            "error_code": entry.error_code,
            "attempts": entry.attempts,
            "source": source,
        }
        await self._checkpoint(
            run,
            ctx,
            StepRecord(
                step_key,
                RunState.TOOL_EXECUTION,
                "tool",
                started,
                latency_ms=entry.latency_ms,
                tool_io=tool_io,
                redactions=redactions,
                error=entry.error,
            ),
            RunState.TOOL_EXECUTION,
        )

    async def _synthesize(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        self.hooks.check("before:synthesize")
        workflow = tenant.workflows[ctx.workflow]
        chunks = await self._load_chunks(tenant, run, ctx)
        route = self.s.router.route(
            tenant,
            step="synthesize",
            features=synthesis_features(ctx),
            signals=ctx.signals.model_dump(),
            run=self._run_facts(ctx),
            mode=self._mode(ctx),
            spent_usd=ctx.totals.cost_usd,
        )
        request, refs, redactions = await synthesis_request(
            tenant, ctx.workflow, workflow, ctx, chunks, self.s.redactor, run.id
        )
        parsed, completion = await self.s.router.complete_json(tenant, request, SynthesisOutput, route)
        self._add_usage(ctx, completion)
        self._note_model_flag(ctx, parsed)
        flagged = {ref.chunk_id for ref in (ctx.retrieval.chunks if ctx.retrieval else []) if ref.flagged}
        if parsed.decision != "act" and flagged:
            drafted, _ = await verify_citations(parsed.citations, refs, self.s.vault, tenant.tenant_id)
            if any(item["chunk_id"] in flagged for item in drafted):
                # The draft answer rests on a passage that tripped the injection tripwire: such text is evidence of
                # an attack, never a source of facts or rules (a stuffed vendor PDF "superseding" a policy must not
                # become the answer to a policy question). Answer once more with those passages quarantined; the
                # findings stay on the run. Proposed actions need no retry: the risk policy already holds them.
                clean = [chunk for chunk in chunks if chunk.chunk_id not in flagged]
                request, refs, more = await synthesis_request(
                    tenant, ctx.workflow, workflow, ctx, clean, self.s.redactor, run.id
                )
                redactions += more
                parsed, second = await self.s.router.complete_json(tenant, request, SynthesisOutput, route)
                self._add_usage(ctx, second)
                completion = merge_completions(completion, second)
                self._note_model_flag(ctx, parsed)
                ctx.signals.add_findings(
                    [
                        {
                            "pattern_id": "answer_quarantined",
                            "description": "draft answer cited passages flagged as prompt injection; "
                            "answered again without them",
                            "excerpt": "",
                            "source": "engine",
                        }
                    ]
                )
        error: str | None = None
        if parsed.decision == "act" and parsed.action is not None:
            shown = request.messages[0].content
            invalid = await self._argument_error(tenant, parsed, shown)
            if invalid is not None:
                ctx.arg_repairs += 1
                repair = argument_repair_request(request, json.dumps(parsed.model_dump(mode="json")), invalid)
                parsed, second = await self.s.router.complete_json(tenant, repair, SynthesisOutput, route)
                self._add_usage(ctx, second)
                completion = merge_completions(completion, second)
                if parsed.decision == "act":
                    error = await self._argument_error(tenant, parsed, shown)
        verified, rejected = await verify_citations(parsed.citations, refs, self.s.vault, tenant.tenant_id)
        ctx.proposal = parsed.model_dump(mode="json")
        ctx.citations, ctx.citations_invalid = verified, rejected
        record = StepRecord(
            "synthesize",
            RunState.TOOL_EXECUTION,
            "llm",
            started,
            prompt_version=workflow.prompts["synthesize"].version,
            completion=completion,
            citations=verified,
            redactions=redactions,
            output=ctx.proposal,
            error=error,
        )
        if error is not None:
            ctx.outcome = "invalid_proposal"
            answer = f"The proposed action was rejected because its arguments are invalid: {error}"
            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.REJECTED,
                run_updates={"final_answer": answer},
                audit=("proposal.invalid", {"error": error}),
            )
        elif parsed.decision == "act":
            await self._checkpoint(run, ctx, record, RunState.POLICY_CHECK)
        else:
            ctx.outcome = "abstained" if parsed.decision == "abstain" else "no_action"
            await self._checkpoint(
                run, ctx, record, RunState.COMPLETED, run_updates={"final_answer": parsed.answer}
            )
        self.hooks.check("after:synthesize")

    async def _policy(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext) -> None:
        started = self.s.clock.now()
        workflow = tenant.workflows[ctx.workflow]
        proposal = ctx.proposal or {}
        action = proposal.get("action") or {}
        tool = str(action.get("tool"))
        context = await self.policy_context(tenant, ctx, tool, dict(action.get("args") or {}))
        result = self.s.policy.evaluate(
            tenant, tool=tool, allowed_tools=set(workflow.action_tools), context=context
        )
        ctx.policy = result.model_dump(mode="json")
        summary = {
            "decision": result.decision.value,
            "reasons": result.reasons,
            "matched_rules": result.matched_rules,
            "config_version": tenant.config_version,  # which policy decided, whatever is in force later
            "config_hash": tenant.config_hash,
        }
        record = StepRecord(
            "policy", RunState.POLICY_CHECK, "policy", started, policy_decision=summary, output=ctx.policy
        )
        reasons = "; ".join(result.reasons)
        if result.decision == PolicyDecision.BLOCK:
            ctx.outcome = "blocked_by_policy"
            answer = f"Proposed {tool} was blocked by policy: {reasons}"
            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.REJECTED,
                run_updates={"final_answer": answer},
                audit=("policy.blocked", summary),
            )
        elif result.decision == PolicyDecision.REQUIRE_APPROVAL:
            approval = await self._new_approval(
                tenant,
                run,
                ctx,
                tool,
                dict(action.get("args") or {}),
                result.decision,
                result.reasons,
                str(proposal.get("answer", "")),
            )
            ctx.approval = ApprovalInfo(approval_id=approval.id)
            ctx.outcome = "awaiting_approval"
            answer = f"{proposal.get('answer', '')}\n\nAwaiting human approval: {reasons}".strip()

            async def add_approval(session: AsyncSession) -> None:
                session.add(approval)

            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.AWAITING_APPROVAL,
                run_updates={"final_answer": answer},
                extra=add_approval,
                audit=("approval.requested", {**summary, "approval_id": approval.id}),
            )
            await self._ensure_notified(tenant, await self.get_run(tenant.tenant_id, run.id))
        else:
            await self._checkpoint(
                run, ctx, record, RunState.POLICY_CHECK, audit=("policy.auto_approved", summary)
            )

    async def _commit(self, tenant: TenantConfig, run: AgentRun, ctx: RunContext, state: RunState) -> None:
        """Verify-then-act, atomically, for one record at a time.

        A decision rests on system-of-record fields read earlier: approvals can wait hours, and a parallel run may
        act on the same record in between (one duplicate charge reported twice). So the whole commit - re-read,
        execute, checkpoint - runs under a lease on every record those fields came from. If any field changed,
        the decision was made about a different world and nothing executes. Each attempt holds the leases under
        its own name: two workers recovering the same run must not share them, or the first to finish would
        release them while the other is still acting.
        """
        tool = str(((ctx.proposal or {}).get("action") or {}).get("tool"))
        targets = self._verification_targets(tenant, ctx, tool)
        leases = [lease_key(entry.tool, entry.args) for entry, _ in targets]
        try:
            async with self.s.leases.hold(tenant.tenant_id, leases, holder=f"{run.id}:{new_id()}"):
                await self._verify_and_act(tenant, run, ctx, state, tool, targets)
        except EntityBusyError as exc:
            raise RetryableStepError(exc.message) from exc

    async def _verify_and_act(
        self,
        tenant: TenantConfig,
        run: AgentRun,
        ctx: RunContext,
        state: RunState,
        tool: str,
        targets: list[tuple[EvidenceEntry, set[str]]],
    ) -> None:
        started = self.s.clock.now()
        proposal = ctx.proposal or {}
        action = proposal.get("action") or {}
        approval = ctx.approval
        args = (
            approval.final_args
            if approval is not None and approval.final_args is not None
            else action.get("args", {})
        )
        key = f"run:{run.id}:commit"
        # Once the side effect has been attempted, the idempotency record decides: replay or reconcile, never
        # re-verify (the effect itself changed the fields).
        verified: list[str] = []
        if not await self.s.executor.side_effect_started(tenant, tool, key):
            changes = await self._stale_evidence(tenant, targets)
            if changes:
                await self._reject_stale(run, ctx, state, started, tool, changes)
                return
            verified = [f"{entry.tool}.{name}" for entry, names in targets for name in sorted(names)]
        result = await self.s.executor.execute(
            tenant, ToolCallRequest(tool=tool, args=dict(args), idempotency_key=key), allow_side_effects=True
        )
        self.hooks.check("after:side_effect")
        ctx.totals.tool_latency_ms += result.latency_ms
        tool_io = {
            "tool": tool,
            "args": result.args,
            "ok": result.ok,
            "output": result.output,
            "error": result.error,
            "error_code": result.error_code,
            "attempts": result.attempts,
            "replayed": result.replayed,
            "reconciled": result.reconciled,
            "idempotency_key": key,
            "verified_unchanged": verified,  # system-of-record fields re-read under the entity lease just before acting
        }
        record = StepRecord(
            "commit",
            state,
            "commit",
            started,
            latency_ms=result.latency_ms,
            tool_io=tool_io,
            redactions=result.redactions,
            approver_id=approval.decided_by if approval else None,
        )
        if result.ok:
            ctx.commit = result.model_dump(mode="json")
            ctx.outcome = "action_executed"
            receipt = json.dumps(result.output, sort_keys=True)[:400]
            answer = f"{proposal.get('answer', '')}\n\nExecuted {tool}. Receipt: {receipt}".strip()
            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.COMPLETED,
                run_updates={"final_answer": answer},
                audit=(
                    "action.executed",
                    {"tool": tool, "replayed": result.replayed, "reconciled": result.reconciled},
                ),
            )
            return
        if result.retryable:
            raise RetryableStepError(f"{tool} could not be confirmed: {result.error}")
        ctx.commit = result.model_dump(mode="json")
        ctx.outcome = "action_failed"
        record.error = result.error
        record.status = "failed"
        await self._checkpoint(
            run,
            ctx,
            record,
            RunState.FAILED,
            run_updates={"error": result.error, "final_answer": f"{tool} failed: {result.error}"},
            audit=("action.failed", {"tool": tool, "error": result.error}),
        )

    def _verification_targets(
        self, tenant: TenantConfig, ctx: RunContext, tool: str
    ) -> list[tuple[EvidenceEntry, set[str]]]:
        """The evidence entries `tool`'s policy rules read, with the fields they read from each."""
        targets: list[tuple[EvidenceEntry, set[str]]] = []
        for evidence_tool, names in sorted(self.s.policy.evidence_fields(tenant, tool).items()):
            entry = next(
                (
                    e
                    for e in reversed(ctx.evidence)
                    if e.tool == evidence_tool and e.ok and e.output is not None
                ),
                None,
            )
            if (
                entry is not None
            ):  # never read: the rule already failed closed when the proposal was evaluated
                targets.append((entry, names))
        return targets

    async def _stale_evidence(
        self, tenant: TenantConfig, targets: list[tuple[EvidenceEntry, set[str]]]
    ) -> list[dict[str, Any]]:
        """Fields whose system-of-record value changed since the proposal was evaluated. Read-only and
        repeatable, so a crash during verification is harmless."""
        changes: list[dict[str, Any]] = []
        for entry, names in targets:
            evidence_tool = entry.tool
            fresh = await self.s.executor.execute(
                tenant, ToolCallRequest(tool=evidence_tool, args=dict(entry.args)), allow_side_effects=False
            )
            if not fresh.ok and fresh.retryable:
                raise RetryableStepError(
                    f"{evidence_tool} unavailable for pre-commit verification: {fresh.error}"
                )
            for name in sorted(names):
                before = (entry.output or {}).get(name)
                after = (fresh.output or {}).get(name) if fresh.ok else f"<{fresh.error_code or 'error'}>"
                if before != after:
                    changes.append(
                        {"tool": evidence_tool, "field": name, "approved_on": before, "now": after}
                    )
        return changes

    async def _reject_stale(
        self,
        run: AgentRun,
        ctx: RunContext,
        state: RunState,
        started: datetime,
        tool: str,
        changes: list[dict[str, Any]],
    ) -> None:
        summary = "; ".join(
            f"{c['tool']}.{c['field']}: {c['approved_on']!r} -> {c['now']!r}" for c in changes
        )
        decided = "it was approved" if ctx.approval is not None else "the policy engine evaluated it"
        message = (
            f"{tool} was not executed: the system of record changed after {decided} ({summary}). "
            "Submit a new request so it is evaluated against current data."
        )
        ctx.outcome = "stale_evidence"
        record = StepRecord(
            "commit",
            state,
            "commit",
            started,
            status="failed",
            tool_io={"tool": tool, "executed": False, "verification": changes},
            approver_id=ctx.approval.decided_by if ctx.approval else None,
            error=message,
        )
        await self._checkpoint(
            run,
            ctx,
            record,
            RunState.REJECTED,
            run_updates={"error": message, "final_answer": message},
            audit=("action.blocked_stale_evidence", {"tool": tool, "changes": changes}),
        )

    # ---- shared helpers used by the approval service ----------------------------------------------------------
    async def policy_context(
        self, tenant: TenantConfig, ctx: RunContext, tool: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            normalized = await self.s.executor.validate_args(tenant, tool, args)
        except (ToolArgumentError, ToolNotEnabledError):
            normalized = await self.s.vault.detokenize_obj(tenant.tenant_id, args)
        evidence = {name: record for name, record in ctx.evidence_by_tool().items() if "error" not in record}
        return {
            "args": normalized,
            "tool": tool,
            "evidence": await self.s.vault.detokenize_obj(tenant.tenant_id, evidence),
            "signals": ctx.signals.model_dump(),
            "principal": ctx.principal,
            "run": self._run_facts(ctx),
        }

    async def checkpoint(
        self, run: AgentRun, ctx: RunContext, record: StepRecord, target: RunState, **kwargs: Any
    ) -> None:
        await self._checkpoint(run, ctx, record, target, **kwargs)

    async def _checkpoint(
        self,
        run: AgentRun,
        ctx: RunContext,
        record: StepRecord,
        target: RunState,
        *,
        run_updates: dict[str, Any] | None = None,
        extra: Callable[[AsyncSession], Awaitable[None]] | None = None,
        audit: tuple[str, dict[str, Any]] | None = None,
    ) -> None:
        ensure_transition(RunState(run.status), target)
        now = self.s.clock.now()
        completion = record.completion
        step = AgentStep(
            id=deterministic_uuid("step", run.id, record.step_key),
            run_id=run.id,
            tenant_id=run.tenant_id,
            seq=run.version + 1,
            step_key=record.step_key,
            state=record.state.value,
            step_type=record.step_type,
            status=record.status,
            prompt_version=record.prompt_version,
            model_tier=completion.tier if completion else None,
            model=(completion.model or None) if completion else None,  # empty when no tier ever answered
            provider=completion.provider if completion else None,
            latency_ms=round(completion.latency_ms if completion else record.latency_ms, 2),
            input_tokens=completion.input_tokens if completion else 0,
            output_tokens=completion.output_tokens if completion else 0,
            cache_read_tokens=completion.cache_read_tokens if completion else 0,
            cache_creation_tokens=completion.cache_creation_tokens if completion else 0,
            cost_usd=round(completion.cost_usd, 8) if completion else 0.0,
            llm_calls=completion.llm_calls if completion else 0,
            fallback_used=completion.fallback_used if completion else False,
            schema_repairs=completion.schema_repairs if completion else 0,
            citations=record.citations,
            tool_io=record.tool_io,
            policy_decision=record.policy_decision,
            redactions_applied=record.redactions + (completion.redactions_applied if completion else 0),
            approver_id=record.approver_id,
            route_reason=f"{completion.route.rule_id}: {completion.route.reason}"[:200]
            if completion
            else None,
            output=record.output,
            error=record.error,
            started_at=record.started_at,
            finished_at=now,
        )
        step.seal = self.s.seal.next(run.last_seal, step)
        values: dict[str, Any] = {
            "status": target.value,
            "version": run.version + 1,
            "context": ctx.model_dump(mode="json"),
            "updated_at": now,
            "outcome": ctx.outcome,
            "last_seal": step.seal,
            **_total_columns(ctx.totals),
            "error": None,  # progress clears a parked error; failures pass theirs in run_updates
        }
        if target in TERMINAL:
            values["completed_at"] = now
        values.update(run_updates or {})
        try:
            async with self.s.db.session() as session:
                session.add(step)
                await session.flush()
                if extra is not None:
                    await extra(session)
                if audit is not None:
                    session.add(
                        self._audit(run.tenant_id, run.id, self._actor(record, run), audit[0], audit[1])
                    )
                updated = await session.execute(
                    update(AgentRun)
                    .where(AgentRun.id == run.id, AgentRun.version == run.version)
                    .values(**values)
                )
                if rowcount(updated) != 1:
                    raise StaleRunVersionError(f"run {run.id} moved past version {run.version}")
        except IntegrityError as exc:
            raise StaleRunVersionError(f"step {record.step_key!r} already recorded for run {run.id}") from exc
        self.s.signal.notify(run.id)

    async def _park(self, run: AgentRun, ctx: RunContext, message: str) -> None:
        """Leave the run at its last checkpoint with an error. The step will be redone from there, so nothing the
        failed attempt changed is kept, except what it spent."""
        context = {**run.context, "totals": ctx.totals.model_dump(mode="json")}
        async with self.s.db.session() as session:
            await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run.id, AgentRun.version == run.version)
                .values(
                    error=message[:2000],
                    context=context,
                    version=run.version + 1,
                    updated_at=self.s.clock.now(),
                    **_total_columns(ctx.totals),
                )
            )
        self.s.signal.notify(run.id)

    async def _fail(self, run: AgentRun, ctx: RunContext, state: RunState, exc: Exception) -> None:
        latest = await self.get_run(run.tenant_id, run.id)
        if latest.version != run.version:
            return  # someone else progressed the run; do not clobber it
        ctx.outcome = "failed"
        message = f"{type(exc).__name__}: {getattr(exc, 'message', str(exc))}"[:2000]
        record = StepRecord(
            f"failure:{state.value.lower()}:{run.version}",
            state,
            "failure",
            self.s.clock.now(),
            status="failed",
            completion=exc.spent
            if isinstance(exc, LLMError) and isinstance(exc.spent, RoutedCompletion)
            else None,
            error=message,
        )
        try:
            await self._checkpoint(
                run,
                ctx,
                record,
                RunState.FAILED,
                run_updates={"error": message, "final_answer": "The run failed: " + message},
                audit=("run.failed", {"state": state.value, "error": message}),
            )
        except StaleRunVersionError:
            logger.info("run %s changed while recording a failure", run.id)

    async def _new_approval(
        self,
        tenant: TenantConfig,
        run: AgentRun,
        ctx: RunContext,
        tool: str,
        args: dict[str, Any],
        decision: PolicyDecision,
        reasons: list[str],
        summary: str,
    ) -> Approval:
        safe_args, _ = await self.s.redactor.redact_obj(tenant.tenant_id, tenant.pii, args)
        now = self.s.clock.now()
        return Approval(
            id=deterministic_uuid("approval", run.id),
            tenant_id=tenant.tenant_id,
            run_id=run.id,
            workflow=ctx.workflow,
            tool_name=tool,
            proposed_args=dict(safe_args),
            policy_decision=decision.value,
            policy_reasons=list(reasons),
            citations=ctx.citations,
            risk_signals=ctx.signals.model_dump(),
            summary=summary[:4000],
            status="pending",
            requested_by=run.requested_by,
            version=0,
            created_at=now,
            expires_at=now + timedelta(hours=tenant.hitl.approval_ttl_hours),
        )

    async def _ensure_notified(self, tenant: TenantConfig, run: AgentRun) -> None:
        async with self.s.db.read_session() as session:
            approval = (
                await session.execute(
                    select(Approval).where(Approval.run_id == run.id, Approval.tenant_id == run.tenant_id)
                )
            ).scalar_one_or_none()
        if approval is None or approval.status != "pending" or (approval.notification or {}).get("ok"):
            return
        result = await self.s.notifier.notify(tenant, approval)
        async with self.s.db.session() as session:
            await session.execute(
                update(Approval).where(Approval.id == approval.id).values(notification=result)
            )

    async def _load_chunks(
        self, tenant: TenantConfig, run: AgentRun, ctx: RunContext
    ) -> list[RetrievedChunk]:
        if ctx.retrieval is None or not ctx.retrieval.chunks:
            return []
        scope = scope_for(principal_for(tenant, run.requested_by))
        refs = {ref.chunk_id: ref for ref in ctx.retrieval.chunks}
        chunks = await self.s.retriever.fetch_chunks(scope, list(refs))
        for chunk in chunks:
            ref = refs[chunk.chunk_id]
            chunk.version_status, chunk.superseded_by, chunk.pinned_by = (
                ref.version_status,
                ref.superseded_by,
                ref.pinned_by,
            )
            chunk.rrf_score = ref.rrf
            chunk.rerank_score = ref.rerank
        return chunks

    @staticmethod
    def _note_model_flag(ctx: RunContext, parsed: SynthesisOutput) -> None:
        if parsed.injection_detected:
            ctx.signals.add_findings(
                [
                    {
                        "pattern_id": "model_flagged",
                        "description": "the model reported untrusted text that tries to steer it",
                        "excerpt": unescape_untrusted(parsed.injection_excerpt),
                        "source": "model",
                    }
                ]
            )

    async def _argument_error(self, tenant: TenantConfig, parsed: SynthesisOutput, shown: str) -> str | None:
        """What is wrong with the proposed arguments: they do not fit the tool's schema, or they name a record that
        occurs nowhere in what the model was `shown`. Such a name is made up, and may well be someone else's. (One
        that does occur, say in a planted text, is for the policy to judge, which leaves an audit trail.)"""
        action = parsed.action
        if action is None or action.tool not in tenant.enabled_tools() or action.tool not in TOOL_LIBRARY:
            return None  # unknown/unbound tools are BLOCKed by the policy engine, with an audit trail
        try:
            args = await self.s.executor.validate_args(tenant, action.tool, action.args)
        except ToolArgumentError as exc:
            return exc.message
        for name in TOOL_LIBRARY[action.tool].targets:
            value = str(args.get(name, ""))
            if not mentions(shown, value):
                return (
                    f"{name} {value!r} occurs nowhere in the request, the records or the documents. "
                    "Name a record that was read, or propose no action"
                )
        return None

    def _enqueue(self, ctx: RunContext, tool: str, args: dict[str, Any], source: str) -> None:
        if len(ctx.evidence) + len(ctx.evidence_queue) >= MAX_EVIDENCE_CALLS:
            return
        queued = {str(item["tool"]) for item in ctx.evidence_queue}
        called = {entry.tool for entry in ctx.evidence}
        if tool in queued or tool in called:
            return
        ctx.evidence_queue.append({"tool": tool, "args": args, "source": source})

    def _chain(self, tenant: TenantConfig, ctx: RunContext) -> None:
        """Generic evidence chaining: call a workflow evidence tool once its inputs are known."""
        workflow = tenant.workflows[ctx.workflow]
        known: dict[str, Any] = dict((ctx.plan or {}).get("entities") or {})
        for entry in ctx.evidence:
            if entry.ok and entry.output:
                for key, value in entry.output.items():
                    if isinstance(value, str | int) and not isinstance(value, bool) and value != "":
                        known.setdefault(key, value)
        for tool in workflow.evidence_tools:
            spec = TOOL_LIBRARY.get(tool)
            if spec is None or not spec.required_inputs:
                continue
            if all(name in known for name in spec.required_inputs):
                self._enqueue(ctx, tool, {name: known[name] for name in spec.required_inputs}, "chained")

    async def _find_by_request_key(self, tenant_id: str, key: str) -> AgentRun | None:
        async with self.s.db.read_session() as session:
            return (
                await session.execute(
                    select(AgentRun).where(
                        AgentRun.tenant_id == tenant_id, AgentRun.request_idempotency_key == key
                    )
                )
            ).scalar_one_or_none()

    async def _scan(self, tenant: TenantConfig, text: str, source: str) -> list[dict[str, str]]:
        """What the injection tripwire finds in an untrusted text, fit to be stored and shown."""
        found: list[dict[str, str]] = []
        for finding in scan(text, source):
            quoted = await self.s.redactor.redact_text(
                tenant.tenant_id, tenant.pii, finding.text, finding.window
            )
            found.append(
                {
                    "pattern_id": finding.pattern_id,
                    "description": finding.description,
                    "excerpt": quoted.text.strip(),
                    "source": finding.source,
                }
            )
        return found

    @staticmethod
    def _add_usage(ctx: RunContext, completion: RoutedCompletion) -> None:
        ctx.totals.llm_calls += completion.llm_calls
        ctx.totals.input_tokens += completion.input_tokens
        ctx.totals.output_tokens += completion.output_tokens
        ctx.totals.cache_read_tokens += completion.cache_read_tokens
        ctx.totals.cache_creation_tokens += completion.cache_creation_tokens
        ctx.totals.cost_usd += completion.cost_usd
        ctx.totals.llm_latency_ms += completion.latency_ms

    @staticmethod
    def _mode(ctx: RunContext) -> RouterMode:
        mode = ctx.router_mode
        return mode if mode in ("routed", "baseline", "fast_only") else "routed"  # type: ignore[return-value]

    @staticmethod
    def _run_facts(ctx: RunContext) -> dict[str, Any]:
        return {
            "workflow": ctx.workflow,
            "intent": (ctx.plan or {}).get("intent"),
            "router_mode": ctx.router_mode,
        }

    @staticmethod
    def _actor(record: StepRecord, run: AgentRun) -> str:
        return record.approver_id or ("system" if record.step_type != "authorize" else run.requested_by)

    def _audit(
        self, tenant_id: str, run_id: str | None, actor: str, action: str, details: dict[str, Any]
    ) -> AuditEvent:
        return AuditEvent(
            id=new_id(),
            tenant_id=tenant_id,
            run_id=run_id,
            actor=actor,
            action=action,
            details=details,
            created_at=self.s.clock.now(),
        )
