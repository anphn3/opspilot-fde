"""Plain helpers shared by the test modules (fixtures live in conftest.py)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import select

from opspilot.agent.context import RunContext
from opspilot.agent.notifier import APPROVE_ACTION_ID, REJECT_ACTION_ID, action_value
from opspilot.api.slack import sign
from opspilot.core.auth import Principal, principal_for
from opspilot.core.models import AgentRun, AgentStep, Approval, AuditEvent, IdempotencyRecord
from opspilot.llm.base import LLMClient, LLMRequest, LLMResponse, LLMUsage
from opspilot.services import Container

SIDE_EFFECT_COLLECTIONS = ("refunds", "discrepancies", "operations", "incidents", "triage", "prior_auths")

# PII planted in the generated corpus and fixtures (scripts/tenant_data). Kept here as independent ground
# truth: the guard tests must not depend on the detector they are checking.
ACME_PLANTED_PII = (
    "512-48-7731",
    "dana.whitfield.home@gmail.com",
    "(415) 555-0142",
    "000123456789",
    "021000021",
    "4111 1111 1111 1111",
    "rafa.ortega77@yahoo.com",
    "+44 20 7946 0958",
    "DE89 3704 0044 0532 0130 00",
    "312-555-0199",
)
NOVA_PLANTED_PII = ("jordan.blake.personal@gmail.com", "(646) 555-0187", "m.chen.home@gmail.com")
# The restricted behavioral-health record (scripts/tenant_data/meridian_health.py) carries PHI identifiers; the other
# names are the patients in the EHR.
MERIDIAN_PLANTED_PII = (
    "529-38-1176",
    "(617) 555-0148",
    "jon.hale.private@gmail.com",
    "Maya Thompson",
    "Luis Fernandez",
    "Ahmed Karimi",
    "Grace Liu",
    "Peter Lindqvist",
)


def raw_variants(value: str) -> set[str]:
    """The planted value plus its separator-free form (a leak may drop spaces or dashes)."""
    compact = re.sub(r"[\s()\-]", "", value)
    return {value, compact} if len(compact) >= 7 else {value}


def leaked_values(text: str, planted: Iterable[str]) -> list[str]:
    squashed = re.sub(r"\s+", " ", text)
    return sorted(value for value in planted if any(variant in squashed for variant in raw_variants(value)))


def principal(container: Container, tenant_id: str, user_id: str) -> Principal:
    return principal_for(container.registry.get(tenant_id), user_id)


async def start_case(
    container: Container,
    case: dict[str, Any],
    *,
    router_mode: str = "routed",
    request_key: str | None = None,
    reset: bool = True,
    text: str | None = None,
) -> AgentRun:
    """Start an eval case through the production engine (mock systems reset to the case's fixtures)."""
    tenant_id = case["tenant_id"]
    if reset:
        container.mock_state.reset(tenant_id, case.get("fixture_overrides") or {})
    who = principal(container, tenant_id, case["principal"]["user_id"])
    return await container.engine.start_run(
        who,
        workflow=case["workflow"],
        text=text if text is not None else case["request"]["text"],
        as_of=date.fromisoformat(case["request"]["as_of_date"]),
        request_key=request_key,
        router_mode=router_mode,  # type: ignore[arg-type]
    )


def side_effects(container: Container, tenant_id: str, run_id: str | None = None) -> list[dict[str, Any]]:
    """Every side effect recorded by the (non-idempotent) mock systems of record, optionally per run."""
    ledger = container.mock_state.ledger(tenant_id)
    items = [dict(item, collection=name) for name in SIDE_EFFECT_COLLECTIONS for item in ledger[name]]
    if run_id is not None:
        items = [item for item in items if item.get("reference") == f"run:{run_id}:commit"]
    return items


def context_of(run: AgentRun) -> RunContext:
    return RunContext.model_validate(run.context)


def approval_id_of(run: AgentRun) -> str:
    ctx = context_of(run)
    assert ctx.approval is not None, (
        f"run {run.id} has no approval (status {run.status}, outcome {run.outcome})"
    )
    return ctx.approval.approval_id


async def steps_of(container: Container, run: AgentRun) -> list[AgentStep]:
    return await container.engine.list_steps(run.tenant_id, run.id)


async def step_keys(container: Container, run: AgentRun) -> list[str]:
    return [step.step_key for step in await steps_of(container, run)]


async def find_runs(container: Container, tenant_id: str) -> list[AgentRun]:
    return await container.engine.list_runs(tenant_id, limit=200)


async def rows(container: Container, model: type[Any], **filters: Any) -> list[Any]:
    async with container.db.read_session() as session:
        query = select(model)
        for name, value in filters.items():
            query = query.where(getattr(model, name) == value)
        return list((await session.execute(query)).scalars().all())


async def stored_text(container: Container, run_id: str) -> str:
    """Everything persisted about a run (checkpoint, steps, approval, audit trail) as one string."""
    parts: list[Any] = []
    for run in await rows(container, AgentRun, id=run_id):
        parts += [run.context, run.final_answer, run.error]
    for step in await rows(container, AgentStep, run_id=run_id):
        parts += [step.output, step.tool_io, step.citations, step.policy_decision, step.error]
    for approval in await rows(container, Approval, run_id=run_id):
        parts += [
            approval.proposed_args,
            approval.final_args,
            approval.citations,
            approval.summary,
            approval.risk_signals,
            approval.notification,
        ]
    for event in await rows(container, AuditEvent, run_id=run_id):
        parts.append(event.details)
    for record in await rows(container, IdempotencyRecord, key=f"run:{run_id}:commit"):
        parts += [record.response, record.error]
    return json.dumps(parts, default=str, ensure_ascii=False)


class PayloadRecorder:
    """PayloadObserver: captures every request exactly as it leaves the process for a provider."""

    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    def __call__(self, request: LLMRequest) -> None:
        self.requests.append(request)

    @property
    def payloads(self) -> list[str]:
        return [request.payload_text() for request in self.requests]

    def for_task(self, task: str) -> list[LLMRequest]:
        return [request for request in self.requests if request.task == task]


Script = dict[str, Any] | str | Exception | Callable[[LLMRequest], dict[str, Any] | str]


class ScriptedLLM:
    """Provider stub: queued outputs per task (dict -> JSON, str -> raw text, Exception -> raised, callable ->
    computed from the request). Tasks without a queued item are delegated to `fallback`."""

    provider = "mock"

    def __init__(self, fallback: LLMClient, scripts: dict[str, list[Script]] | None = None) -> None:
        self.fallback = fallback
        self.scripts: dict[str, list[Script]] = {task: list(items) for task, items in (scripts or {}).items()}
        self.calls: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        queue = self.scripts.get(request.task)
        if not queue:
            return await self.fallback.complete(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        produced = item(request) if callable(item) else item
        text = produced if isinstance(produced, str) else json.dumps(produced)
        return LLMResponse(
            text=text,
            provider=self.provider,
            model=f"scripted-{request.tier}",
            tier=request.tier,
            usage=LLMUsage(
                input_tokens=max(1, len(request.payload_text()) // 4), output_tokens=max(1, len(text) // 4)
            ),
            latency_ms=5.0,
            cost_usd=0.0,
        )


def slack_body(tenant_id: str, approval_id: str, slack_user_id: str, decision: str = "approve") -> bytes:
    action_id = APPROVE_ACTION_ID if decision == "approve" else REJECT_ACTION_ID
    payload = {
        "type": "block_actions",
        "user": {"id": slack_user_id},
        "actions": [{"action_id": action_id, "value": action_value(tenant_id, approval_id)}],
    }
    return urlencode({"payload": json.dumps(payload)}).encode()


def slack_headers(secret: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    return {
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": sign(secret, ts, body),
        "Content-Type": "application/x-www-form-urlencoded",
    }
