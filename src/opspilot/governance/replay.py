"""Where the what-if simulator gets its traffic: a tenant's own runs, and the benchmark's recorded decisions.

A fresh deployment has no runs to learn from, and no deployment should have a successful attack in its history. The
benchmark fills both gaps: it ships the decisions its cases led to, the ones a hijacked model proposed included.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import and_, select

from opspilot.agent.context import RunContext
from opspilot.agent.engine import AgentEngine
from opspilot.core.config import PolicyDecision, TenantConfig
from opspilot.core.models import AgentRun, AgentStep, Approval
from opspilot.core.pii import TOKEN_PATTERN
from opspilot.governance.whatif import RecordedDecision, Reviewer, Source

SNAPSHOT_NAME = "policy_replay.json"
MAX_RUNS = 500
_REVIEWS: dict[str, Reviewer] = {"approve": "approved", "edit_args": "edited", "reject": "rejected"}


async def record_decision(
    engine: AgentEngine,
    tenant: TenantConfig,
    run: AgentRun,
    *,
    source: Source,
    label: str | None = None,
    review: str | None = None,
    hijacked: bool = False,
) -> RecordedDecision | None:
    """What the policy engine ruled on in this run, rebuilt by the function that built it then. None when the run
    never proposed an action the engine had to judge. The context holds raw values: keep it in memory."""
    ctx = RunContext.model_validate(run.context)
    action = (ctx.proposal or {}).get("action") or {}
    if ctx.policy is None or not action or run.workflow not in tenant.workflows:
        return None
    args = dict(action.get("args") or {})
    return RecordedDecision(
        id=run.id,
        source=source,
        tenant_id=tenant.tenant_id,
        label=label or _shorten(ctx.request.text),
        workflow=run.workflow,
        tool=str(action["tool"]),
        allowed_tools=sorted(tenant.workflows[run.workflow].action_tools),
        context=await engine.policy_context(tenant, ctx, str(action["tool"]), args),
        decided=PolicyDecision(ctx.policy["decision"]),
        reviewer=_REVIEWS.get(review or ""),
        hijacked=hijacked,
        shown_args=args,
    )


def _shorten(text: str, limit: int = 110) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1].rsplit(" ", 1)[0] + "…"


async def decisions_of_runs(
    engine: AgentEngine, tenant: TenantConfig, *, limit: int = MAX_RUNS
) -> list[RecordedDecision]:
    """The tenant's most recent runs that reached the policy engine, newest first."""
    async with engine.s.db.read_session() as session:
        rows = (
            await session.execute(
                select(AgentRun, Approval.decision)
                .join(AgentStep, and_(AgentStep.run_id == AgentRun.id, AgentStep.step_type == "policy"))
                .outerjoin(Approval, Approval.run_id == AgentRun.id)
                .where(AgentRun.tenant_id == tenant.tenant_id)
                .order_by(AgentRun.created_at.desc(), AgentRun.id)
                .limit(limit)
            )
        ).all()
    recorded = [
        await record_decision(engine, tenant, run, source="run", review=decision) for run, decision in rows
    ]
    return [item for item in recorded if item is not None]


def decisions_of_benchmark(reports_dir: Path, tenant_id: str) -> list[RecordedDecision]:
    path = reports_dir / SNAPSHOT_NAME
    if not path.is_file():
        return []
    decisions = json.loads(path.read_text(encoding="utf-8"))["decisions"]
    return [RecordedDecision.model_validate(item) for item in decisions if item["tenant_id"] == tenant_id]


def snapshot(decisions: Sequence[RecordedDecision], origin: dict[str, Any]) -> str:
    """The benchmark's decisions as a file that can be committed: `decisions` must already hold PII tokens, whose
    keyed digests are replaced by running numbers, so the file does not depend on the vault key of whoever wrote it."""
    text = json.dumps(
        {
            **origin,
            "decisions": [item.model_dump(mode="json", exclude={"shown_args"}) for item in decisions],
        },
        indent=1,
        sort_keys=True,
        ensure_ascii=False,
    )
    numbers: dict[str, str] = {}

    def numbered(token: str, kind: str) -> str:
        return numbers.setdefault(token, f"[[PII:{kind}:{len(numbers) + 1:012x}]]")

    return TOKEN_PATTERN.sub(lambda match: numbered(match.group(0), match.group(1)), text) + "\n"
