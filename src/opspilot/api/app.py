"""FastAPI application factory.

    uvicorn opspilot.api.app:create_app --factory --port 8000

Authorization model (enforced here and in the services, never in prompts):
* every route resolves a Principal from a signed bearer token; tenant comes from the token, never
  from the URL or body, so cross-tenant ids are simply "not found" (IDOR-safe);
* runs are visible to their requester, approvers and `view_all_runs` roles; approvals need
  `approve`/`view_all_runs`; recovery needs `recover_runs`; raw PII is only revealed to
  `reveal_pii` roles and every reveal is audited;
* `/api/v1/dev/*` (the dashboard's persona catalog and demo presets) exists only while dev token
  issuance is enabled, which production settings refuse.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from opspilot.agent.engine import AgentEngine
from opspilot.api.demo import build_catalog, find_scenario, load_scenarios
from opspilot.api.schemas import (
    ApprovalView,
    AuditView,
    DecisionRequest,
    DecisionResponse,
    HealthView,
    PrincipalView,
    RunCreate,
    RunView,
    SearchHit,
    SearchRequest,
    SearchResponse,
    SimulationRequest,
    StepView,
    TokenRequest,
    TokenResponse,
    TraceView,
)
from opspilot.api.slack import parse_block_action, verify_signature
from opspilot.core.auth import Principal, principal_for, scope_for
from opspilot.core.config import Permission
from opspilot.core.errors import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    OpsPilotError,
    UnknownTenantError,
)
from opspilot.core.jsonutil import new_id
from opspilot.core.models import AgentRun, Approval, AuditEvent
from opspilot.governance.simulator import PolicyView, SimulationReport
from opspilot.mock_enterprise.app import build_mock_router
from opspilot.services import Container, build_container
from opspilot.worker import run_recovery_loop

logger = logging.getLogger(__name__)


class BackgroundDrives:
    """Drives runs created with `wait: false` off the request path.

    A drive that dies with the process leaves its run at the last durable checkpoint, where
    `POST /runs/{id}/recover` or the engine's recovery sweep resumes it: the state machine, not this task, is the
    source of truth. Shutdown gives in-flight drives a grace period, then cancels the rest.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self, engine: AgentEngine, tenant_id: str, run_id: str) -> None:
        task = asyncio.create_task(self._drive(engine, tenant_id, run_id), name=f"drive-{run_id}")
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    @staticmethod
    async def _drive(engine: AgentEngine, tenant_id: str, run_id: str) -> None:
        try:
            await engine.resume(tenant_id, run_id)
        except Exception:  # the engine persists step failures itself; this only reaches infrastructure errors
            logger.exception(
                "background drive of run %s stopped; the run stays at its last checkpoint", run_id
            )

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("background drive %s ended abruptly: %r", task.get_name(), exc)

    @property
    def active(self) -> int:
        return len(self._tasks)

    async def aclose(self, grace_s: float = 10.0) -> None:
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_s)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


async def current_principal(
    container: ContainerDep, authorization: Annotated[str | None, Header()] = None
) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError("missing bearer token")
    return container.tokens.verify(authorization[7:].strip(), container.registry)


PrincipalDep = Annotated[Principal, Depends(current_principal)]


def _principal_view(principal: Principal) -> PrincipalView:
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


def _can_view_run(principal: Principal, run: AgentRun) -> bool:
    return (
        run.requested_by == principal.user_id
        or principal.has(Permission.VIEW_ALL_RUNS)
        or principal.has(Permission.APPROVE)
    )


async def _reveal(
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


async def _run_view(container: Container, principal: Principal, run: AgentRun) -> RunView:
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
    return RunView.model_validate(await _reveal(container, principal, run.id, view.model_dump(mode="json")))


async def _approval_view(container: Container, principal: Principal, approval: Approval) -> ApprovalView:
    view = ApprovalView.model_validate(approval, from_attributes=True)
    return ApprovalView.model_validate(
        await _reveal(container, principal, approval.run_id, view.model_dump(mode="json"))
    )


def _report(container: Container, filename: str, missing: str) -> dict[str, Any]:
    path = container.settings.reports_dir / filename
    if not path.is_file():
        raise NotFoundError(missing)
    report: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return report


async def _visible_run(container: Container, principal: Principal, run_id: str) -> AgentRun:
    run = await container.engine.get_run(principal.tenant_id, run_id)
    if not _can_view_run(principal, run):
        raise NotFoundError("run not found")  # do not reveal that another user's run exists
    return run


def create_app(container: Container | None = None) -> FastAPI:
    owned = container is None
    resolved = container or build_container()
    drives = BackgroundDrives()
    # Validated against the registry now, so a preset that no longer matches its tenant fails at startup.
    scenarios = (
        load_scenarios(resolved.settings.demo_scenarios_path, resolved.registry)
        if resolved.settings.enable_dev_auth
        else []
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await resolved.startup()
        await resolved.verify_embedding_space()
        recovery_stop = asyncio.Event()
        recovery_task: asyncio.Task[None] | None = None
        if resolved.settings.recovery_sweep_interval_s > 0:
            recovery_task = asyncio.create_task(
                run_recovery_loop(
                    resolved.engine,
                    interval_s=resolved.settings.recovery_sweep_interval_s,
                    older_than_s=resolved.settings.recovery_stale_after_s,
                    stop_event=recovery_stop,
                )
            )
        try:
            yield
        finally:
            recovery_stop.set()
            if recovery_task is not None:
                recovery_task.cancel()
                await asyncio.gather(recovery_task, return_exceptions=True)
            await drives.aclose()
            if owned:
                await resolved.aclose()

    app = FastAPI(title="OpsPilot", version="0.1.0", lifespan=lifespan)
    app.state.container = resolved
    app.state.drives = drives
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )

    @app.exception_handler(OpsPilotError)
    async def _domain_error(_: Request, exc: OpsPilotError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": exc.code, "message": exc.message, "details": exc.details},
        )

    if resolved.settings.mount_mock_enterprise:
        app.include_router(build_mock_router(resolved.mock_state))

    @app.get("/healthz", response_model=HealthView)
    async def healthz(c: ContainerDep) -> HealthView:
        return HealthView(
            database=c.db.backend,
            llm_provider=c.router.provider,
            embedder=c.retriever.embedder.name,
            reranker=c.retriever.reranker.name if c.retriever.reranker else "none",
            tenants=c.registry.ids(),
        )

    @app.post("/api/v1/auth/token", response_model=TokenResponse)
    async def issue_token(body: TokenRequest, c: ContainerDep) -> TokenResponse:
        if not c.settings.enable_dev_auth:
            raise NotFoundError("dev token issuance is disabled; use your identity provider")
        try:
            tenant = c.registry.get(body.tenant_id)
        except UnknownTenantError as exc:
            raise AuthenticationError("unknown tenant or user") from exc
        principal = principal_for(tenant, body.user_id)
        return TokenResponse(
            access_token=c.tokens.issue(principal),
            expires_in=c.settings.token_ttl_minutes * 60,
            principal=_principal_view(principal),
        )

    @app.get("/api/v1/me", response_model=PrincipalView)
    async def me(principal: PrincipalDep) -> PrincipalView:
        return _principal_view(principal)

    @app.post("/api/v1/runs", response_model=RunView, status_code=201)
    async def create_run(
        body: RunCreate,
        c: ContainerDep,
        principal: PrincipalDep,
        response: Response,
        idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
    ) -> RunView:
        key = body.request_key or idempotency_key
        if body.wait:
            run = await c.engine.start_run(
                principal,
                workflow=body.workflow,
                text=body.text,
                as_of=body.as_of_date,
                request_key=key,
                router_mode=body.router_mode,
            )
            return await _run_view(c, principal, run)
        run, created = await c.engine.create_run(
            principal,
            workflow=body.workflow,
            text=body.text,
            as_of=body.as_of_date,
            request_key=key,
            router_mode=body.router_mode,
        )
        if created:
            drives.start(c.engine, principal.tenant_id, run.id)
            response.status_code = 202
        else:  # a retry of an earlier request: nothing new was accepted
            response.status_code = 200
        return await _run_view(c, principal, run)

    @app.get("/api/v1/runs", response_model=list[RunView])
    async def list_runs(
        c: ContainerDep,
        principal: PrincipalDep,
        status: str | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[RunView]:
        mine_only = not principal.has(Permission.VIEW_ALL_RUNS)
        runs = await c.engine.list_runs(
            principal.tenant_id,
            requested_by=principal.user_id if mine_only else None,
            status=status,
            limit=limit,
        )
        return [await _run_view(c, principal, run) for run in runs]

    @app.get("/api/v1/runs/{run_id}", response_model=RunView)
    async def get_run(run_id: str, c: ContainerDep, principal: PrincipalDep) -> RunView:
        return await _run_view(c, principal, await _visible_run(c, principal, run_id))

    @app.get("/api/v1/runs/{run_id}/trace", response_model=TraceView)
    async def get_trace(run_id: str, c: ContainerDep, principal: PrincipalDep) -> TraceView:
        run = await _visible_run(c, principal, run_id)
        steps = await c.engine.list_steps(principal.tenant_id, run_id)
        audit = await c.engine.list_audit(principal.tenant_id, run_id)
        step_views = [StepView.model_validate(step, from_attributes=True) for step in steps]
        revealed_steps = await _reveal(
            c, principal, run_id, {"steps": [s.model_dump(mode="json") for s in step_views]}
        )
        return TraceView(
            run=await _run_view(c, principal, run),
            steps=[StepView.model_validate(item) for item in revealed_steps["steps"]],
            audit=[AuditView.model_validate(event, from_attributes=True) for event in audit],
        )

    @app.post("/api/v1/runs/{run_id}/recover", response_model=RunView)
    async def recover_run(run_id: str, c: ContainerDep, principal: PrincipalDep) -> RunView:
        if not principal.has(Permission.RECOVER_RUNS):
            raise AuthorizationError("the recover_runs permission is required")
        run = await c.engine.resume(principal.tenant_id, run_id)
        return await _run_view(c, principal, run)

    @app.get("/api/v1/approvals", response_model=list[ApprovalView])
    async def list_approvals(
        c: ContainerDep,
        principal: PrincipalDep,
        status: str | None = "pending",
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> list[ApprovalView]:
        approvals = await c.approvals.list_approvals(principal, status=status or None, limit=limit)
        return [await _approval_view(c, principal, approval) for approval in approvals]

    @app.get("/api/v1/approvals/{approval_id}", response_model=ApprovalView)
    async def get_approval(approval_id: str, c: ContainerDep, principal: PrincipalDep) -> ApprovalView:
        if not principal.has(Permission.APPROVE) and not principal.has(Permission.VIEW_ALL_RUNS):
            raise AuthorizationError("viewing approvals requires the approve or view_all_runs permission")
        return await _approval_view(c, principal, await c.approvals.get(principal, approval_id))

    @app.post("/api/v1/approvals/{approval_id}/decision", response_model=DecisionResponse)
    async def decide(
        approval_id: str, body: DecisionRequest, c: ContainerDep, principal: PrincipalDep
    ) -> DecisionResponse:
        approval, run = await c.approvals.decide(
            principal,
            approval_id,
            decision=body.decision,
            edited_args=body.edited_args,
            comment=body.comment,
            channel="api",
        )
        return DecisionResponse(
            approval=await _approval_view(c, principal, approval), run=await _run_view(c, principal, run)
        )

    @app.post("/api/v1/integrations/slack/interactions")
    async def slack_interactions(request: Request, c: ContainerDep) -> dict[str, Any]:
        body = await request.body()
        verify_signature(
            c.settings.slack_signing_secret.get_secret_value(),
            timestamp=request.headers.get("X-Slack-Request-Timestamp"),
            signature=request.headers.get("X-Slack-Signature"),
            body=body,
            now=c.clock.now().timestamp(),
        )
        action = parse_block_action(body)
        try:
            tenant = c.registry.get(action.tenant_id)
        except UnknownTenantError as exc:
            raise NotFoundError("approval not found") from exc
        user = tenant.user_by_slack_id(action.slack_user_id)
        if user is None:
            raise AuthorizationError("this Slack user is not mapped to a user of the tenant")
        principal = principal_for(tenant, user.user_id)
        approval, run = await c.approvals.decide(
            principal, action.approval_id, decision=action.decision, channel="slack"
        )
        return {
            "replace_original": True,
            "text": f"{approval.tool_name} {approval.status} by {principal.display_name}; run {run.id} is {run.status}.",
        }

    @app.post("/api/v1/search", response_model=SearchResponse)
    async def search(body: SearchRequest, c: ContainerDep, principal: PrincipalDep) -> SearchResponse:
        result = await c.retriever.search(
            scope_for(principal),
            [body.query],
            top_k=body.top_k,
            doc_types=body.doc_types,
            as_of=body.as_of_date,
        )
        # The index holds source text, PII included. Clearance for a document is not clearance for the personal data
        # inside it: tokenize like every other payload, then reveal (audited) only to `reveal_pii` principals.
        texts = [
            {"doc_title": chunk.doc_title, "section": chunk.section, "content": chunk.content}
            for chunk in result.chunks
        ]
        tokenized, _ = await c.redactor.redact_obj(
            principal.tenant_id, c.registry.get(principal.tenant_id).pii, texts
        )
        shown = (await _reveal(c, principal, None, {"hits": tokenized}))["hits"]
        hits = [
            SearchHit(
                chunk_id=chunk.chunk_id,
                doc_id=chunk.doc_id,
                doc_title=text["doc_title"],
                doc_type=chunk.doc_type,
                page_number=chunk.page_number,
                section=text["section"],
                content=text["content"],
                version_status=chunk.version_status,
                superseded_by=chunk.superseded_by,
                rrf_score=chunk.rrf_score,
                rerank_score=chunk.rerank_score,
            )
            for chunk, text in zip(result.chunks, shown, strict=True)
        ]
        return SearchResponse(
            backend=result.backend,
            latency_ms=round(result.latency_ms, 2),
            candidates_considered=result.candidates_considered,
            version_notes=result.version_notes,
            hits=hits,
        )

    @app.get("/api/v1/evals/latest")
    async def latest_eval(c: ContainerDep, _: PrincipalDep) -> dict[str, Any]:
        return _report(c, "latest_benchmark.json", "no benchmark report yet; run `make eval-compare`")

    @app.get("/api/v1/evals/calibration")
    async def calibration_report(c: ContainerDep, _: PrincipalDep) -> dict[str, Any]:
        return _report(c, "calibration.json", "no judge calibration report yet; run `make calibrate`")

    @app.get("/api/v1/evals/retrieval")
    async def retrieval_report(c: ContainerDep, _: PrincipalDep) -> dict[str, Any]:
        """The retrieval ablation (BM25 / hashing / neural dense / neural hybrid + cross-encoder)."""
        return _report(c, "retrieval_benchmark.json", "no retrieval benchmark yet; run `make eval-retrieval`")

    # ---- governance ----------------------------------------------------------------------------------------
    @app.get("/api/v1/policy", response_model=PolicyView)
    async def risk_policy(c: ContainerDep, principal: PrincipalDep) -> PolicyView:
        """The caller's risk policy as it is in force, with the limits it sets and the traffic it can be tested on."""
        return await c.simulator.policy(principal)

    @app.post("/api/v1/policy/simulate", response_model=SimulationReport)
    async def simulate_policy(
        body: SimulationRequest, c: ContainerDep, principal: PrincipalDep
    ) -> SimulationReport:
        """What an edited policy would have decided about recorded proposals. Changes nothing and calls no model."""
        return await c.simulator.simulate(principal, body.edit, body.sources)

    # ---- dashboard demo affordances (dev auth only) ------------------------------------------------------
    @app.get("/api/v1/dev/catalog")
    async def dev_catalog(c: ContainerDep) -> dict[str, Any]:
        """Tenants, personas and presets for the dashboard's persona switcher. Served without a token, like
        dev token issuance itself, and only while dev auth is enabled."""
        if not c.settings.enable_dev_auth:
            raise NotFoundError("the demo catalog is disabled; use your identity provider")
        return build_catalog(
            c.registry,
            scenarios,
            llm_provider=c.router.provider,
            mock_llm_behavior=c.settings.mock_llm_behavior if c.router.provider == "mock" else None,
            mock_enterprise=c.settings.mount_mock_enterprise,
        )

    @app.post("/api/v1/dev/scenarios/{scenario_id}/prepare")
    async def prepare_scenario(scenario_id: str, c: ContainerDep, principal: PrincipalDep) -> dict[str, Any]:
        """Reset the caller's tenant in the mock ERP/ITSM to the preset's fixtures, so a demo can be replayed."""
        if not (c.settings.enable_dev_auth and c.settings.mount_mock_enterprise):
            raise NotFoundError("scenario preparation needs dev auth and the mock enterprise systems")
        scenario = find_scenario(scenarios, scenario_id)
        if scenario is None or scenario.tenant_id != principal.tenant_id:
            raise NotFoundError("scenario not found")
        c.mock_state.reset(scenario.tenant_id, scenario.fixture_overrides)
        async with c.db.session() as session:
            session.add(
                AuditEvent(
                    id=new_id(),
                    tenant_id=principal.tenant_id,
                    run_id=None,
                    actor=principal.user_id,
                    action="demo.scenario_prepared",
                    details={"scenario_id": scenario.id, "overrides": sorted(scenario.fixture_overrides)},
                    created_at=c.clock.now(),
                )
            )
        return {"scenario_id": scenario.id, "tenant_id": scenario.tenant_id, "reset": True}

    return app
