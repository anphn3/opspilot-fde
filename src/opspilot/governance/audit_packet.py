"""Audit packets: everything an auditor needs to judge one run, in one file that shows whether it was changed.

A packet answers the questions a SOC 2 or JCI reviewer asks about a decision - who asked and with what access, what it
rests on, which rule decided, who approved, what was executed and how often - from the run's own records. Personal
data stays tokenized for every reader.

Three things make it checkable:
* the checksum, a SHA-256 over the packet's content, which anyone can recompute without this system;
* the audit trail, which records that checksum under a seal when the packet is issued, so a packet that was edited and
  given a new checksum is one this system never issued, even if someone adds a row that says otherwise;
* the seals of the run's checkpoints (core/seal.py), verified at export: the records the packet was built from are
  the ones written while the run happened.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import select

from opspilot.agent.context import RunContext
from opspilot.agent.engine import AgentEngine
from opspilot.core.auth import AccessScope, Principal
from opspilot.core.config import TenantConfig
from opspilot.core.errors import ValidationFailure
from opspilot.core.jsonutil import canonical_json, new_id, sha256_hex, to_jsonable
from opspilot.core.models import AgentRun, AgentStep, Approval, AuditEvent, Chunk, IdempotencyRecord
from opspilot.core.pii import TOKEN_PATTERN
from opspilot.core.seal import ChainCheck
from opspilot.governance.audit_markdown import render_markdown

FORMAT = "opspilot.audit-packet/1"
EXPORTED = "audit_packet.exported"
Rendering = Literal["markdown", "json"]
Packet = dict[str, Any]
_DATA_BLOCK = re.compile(r"^```json\n(.*?)\n```$", re.S | re.M)
_CHECKSUM_RULE = (
    "SHA-256 over the canonical JSON (keys sorted, no whitespace, UTF-8) of every member except `integrity`"
)


class IssuedPacket(BaseModel):
    filename: str
    media_type: str
    content: str
    checksum: str


class PacketVerdict(BaseModel):
    """`altered`: the content does not match its checksum. `not_issued`: it does, but this system never issued it."""

    status: Literal["authentic", "altered", "not_issued"]
    detail: str
    run_id: str
    checksum: str
    issued_at: datetime | None = None
    issued_by: str | None = None
    checkpoints: ChainCheck | None = None  # as stored now, not as they were when the packet was issued


class AuditPackets:
    def __init__(self, engine: AgentEngine) -> None:
        self.s = engine.s
        self._engine = engine

    async def issue(self, principal: Principal, run: AgentRun, rendering: Rendering) -> IssuedPacket:
        """Build the packet of a run the caller may see, and put its checksum on record."""
        packet = await self._build(principal, run)
        checksum = packet["integrity"]["checksum"]
        async with self.s.db.session() as session:
            session.add(
                AuditEvent(
                    id=new_id(),
                    tenant_id=run.tenant_id,
                    run_id=run.id,
                    actor=principal.user_id,
                    action=EXPORTED,
                    details={
                        "sha256": checksum,
                        "format": rendering,
                        "seal": self.s.seal.of_export(run.id, checksum),
                    },
                    created_at=self.s.clock.now(),
                )
            )
        as_json = rendering == "json"
        return IssuedPacket(
            filename=f"opspilot-audit-{run.id[:8]}.{'json' if as_json else 'md'}",
            media_type="application/json" if as_json else "text/markdown; charset=utf-8",
            content=_pretty(packet) if as_json else render_markdown(packet),
            checksum=checksum,
        )

    async def verify(self, run: AgentRun, document: str) -> PacketVerdict:
        """Whether `document`, a packet of `run`, is exactly what this system issued."""
        packet = read_packet(document)
        stated = str(packet["integrity"]["checksum"])
        steps = await self._engine.list_steps(run.tenant_id, run.id)
        verdict = PacketVerdict(
            status="altered",
            detail="The content does not match its checksum: it was changed after it was issued.",
            run_id=run.id,
            checksum=stated,
            checkpoints=self.s.seal.check(steps, run.last_seal),
        )
        if checksum_of(packet) != stated:
            return verdict
        if not _is_json(document) and _normalized(document) != _normalized(render_markdown(packet)):
            verdict.detail = (
                "The readable part does not match the data at the end of the packet: it was changed."
            )
            return verdict
        async with self.s.db.read_session() as session:
            events = await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == run.tenant_id,
                    AuditEvent.run_id == run.id,
                    AuditEvent.action == EXPORTED,
                )
                .order_by(AuditEvent.created_at)
            )
            is_export = self.s.seal.is_export
            issued = next(
                (event for event in events if is_export(event.details.get("seal"), run.id, stated)), None
            )
        if issued is None:
            verdict.status = "not_issued"
            verdict.detail = (
                "The audit trail has no sealed record of this checksum: this system did not issue the packet."
            )
            return verdict
        verdict.status = "authentic"
        verdict.detail = "Unchanged since it was issued, and on record in the audit trail."
        verdict.issued_at, verdict.issued_by = issued.created_at, issued.actor
        return verdict

    # ---- content ------------------------------------------------------------------------------------------
    async def _build(self, principal: Principal, run: AgentRun) -> Packet:
        tenant = self.s.registry.get(run.tenant_id)
        ctx = RunContext.model_validate(run.context)
        steps = await self._engine.list_steps(run.tenant_id, run.id)
        audit = await self._engine.list_audit(run.tenant_id, run.id)
        async with self.s.db.read_session() as session:
            approval = await session.scalar(select(Approval).where(Approval.run_id == run.id))
            effect = await session.scalar(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.tenant_id == run.tenant_id,
                    IdempotencyRecord.key == f"run:{run.id}:commit",
                )
            )
        content = {
            "format": FORMAT,
            "issued": {"at": self.s.clock.now(), "by": principal.user_id, "role": principal.role},
            "run": {
                "id": run.id,
                "tenant": run.tenant_id,
                "organization": tenant.display_name,
                "workflow": run.workflow,
                "status": run.status,
                "outcome": run.outcome,
                "started_at": run.created_at,
                "finished_at": run.completed_at,
                "answer": run.final_answer,
                "error": run.error,
            },
            "request": {
                "by": run.requested_by,
                "role": run.requester_role,
                "as_of_date": ctx.request.as_of_date,
                "text": ctx.request.text,
            },
            "access": await self._access(run.tenant_id, ctx),
            "evidence": [
                entry.model_dump(include={"tool", "args", "ok", "output", "error", "attempts"})
                for entry in ctx.evidence
            ],
            "proposal": ctx.proposal,
            "citations": ctx.citations,
            "policy": _policy(steps),
            "approval": _approval(tenant, approval),
            "side_effect": _side_effect(steps, effect),
            "injection_findings": ctx.signals.findings,
            "models": _models(steps),
            "checkpoints": [_checkpoint(step) for step in steps],
            "audit_trail": [
                {
                    "at": event.created_at,
                    "actor": event.actor,
                    "action": event.action,
                    "details": event.details,
                }
                for event in audit
            ],
        }
        # Stored records are tokenized already. This is the last gate before a file leaves the system, and whatever it
        # still finds was missed until now: the packet has to say so.
        tokenized, missed = await self.s.redactor.redact_obj(
            tenant.tenant_id, tenant.pii, to_jsonable(content)
        )
        replaced = ctx.request.redactions + sum(step.redactions_applied for step in steps)
        packet: Packet = {**tokenized, "personal_data": _personal_data(tokenized, replaced, missed)}
        packet["integrity"] = {
            "checkpoints": self.s.seal.check(steps, run.last_seal).model_dump(),
            "checksum": checksum_of(packet),
            "checksum_rule": _CHECKSUM_RULE,
        }
        return packet

    async def _access(self, tenant_id: str, ctx: RunContext) -> dict[str, Any]:
        """The requester's scope as it was, and every retrieved passage checked against it once more."""
        scope = AccessScope(
            tenant_id=tenant_id,
            principal_id=str(ctx.principal["user_id"]),
            departments=frozenset(ctx.principal["departments"]),
            max_clearance=int(ctx.principal["clearance_rank"]),
        )
        refs = ctx.retrieval.chunks if ctx.retrieval else []
        ids = [ref.chunk_id for ref in refs]
        inside = {chunk.chunk_id for chunk in await self.s.retriever.fetch_chunks(scope, ids)}
        async with (
            self.s.db.read_session() as session
        ):  # labels only: whatever lies outside, its text stays there
            rows = await session.execute(
                select(Chunk.id, Chunk.department, Chunk.clearance_rank, Chunk.content_hash).where(
                    Chunk.tenant_id == tenant_id, Chunk.id.in_(ids)
                )
            )
            indexed = {row.id: row for row in rows}
        passages = [
            {
                "doc_id": ref.doc_id,
                "page": ref.page,
                "section": ref.section,
                "version_status": ref.version_status,
                "department": indexed[ref.chunk_id].department if ref.chunk_id in indexed else None,
                "clearance_rank": indexed[ref.chunk_id].clearance_rank if ref.chunk_id in indexed else None,
                "content_sha256": indexed[ref.chunk_id].content_hash if ref.chunk_id in indexed else None,
                "within_scope": ref.chunk_id in inside
                if ref.chunk_id in indexed
                else None,  # None: re-indexed
            }
            for ref in refs
        ]
        return {
            "departments": sorted(scope.departments),
            "clearance_rank": scope.max_clearance,
            "passages": passages,
            "outside_scope": sum(passage["within_scope"] is False for passage in passages),
        }


def _policy(steps: Sequence[AgentStep]) -> dict[str, Any] | None:
    step = next((step for step in steps if step.step_type == "policy"), None)
    if step is None:
        return None
    return {**(step.policy_decision or {}), "rules": (step.output or {}).get("evaluations", [])}


def _approval(tenant: TenantConfig, approval: Approval | None) -> dict[str, Any] | None:
    if approval is None:
        return None
    role = next((role for role in tenant.rbac.roles if role.name == approval.decided_role), None)
    return {
        "status": approval.status,
        "action": approval.tool_name,
        "proposed_args": approval.proposed_args,
        "final_args": approval.final_args,
        "edited": approval.decision == "edit_args",
        "requested_by": approval.requested_by,
        "requested_at": approval.created_at,
        "decided_by": approval.decided_by,
        "decided_role": approval.decided_role,
        "decided_at": approval.decided_at,
        "authority": role.approval_limits.get(approval.tool_name) if role else None,
        "separate_from_requester": approval.decided_by != approval.requested_by
        if approval.decided_by
        else None,
        "channel": approval.channel,
        "comment": approval.comment,
    }


def _side_effect(steps: Sequence[AgentStep], record: IdempotencyRecord | None) -> dict[str, Any] | None:
    commit = next((step for step in reversed(steps) if step.step_type == "commit"), None)
    if commit is None and record is None:
        return None
    io = (commit.tool_io if commit else None) or {}
    return {
        "action": io.get("tool"),
        "args": io.get("args"),
        "executed": bool(io.get("ok")),
        "receipt": io.get("output"),
        "error": io.get("error") or (commit.error if commit else None),
        "verified_unchanged": io.get("verified_unchanged", []),
        "changed_since_decision": io.get("verification", []),
        "idempotency": {
            "key": record.key,
            "status": record.status,
            "request_sha256": record.request_hash,
            "attempts": record.attempts,
        }
        if record
        else None,
    }


def _models(steps: Iterable[AgentStep]) -> list[dict[str, Any]]:
    return [
        {
            "step": step.step_key,
            "provider": step.provider,
            "model": step.model,
            "prompt_version": step.prompt_version,
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "cost_usd": step.cost_usd,
        }
        for step in steps
        if step.model
    ]


def _checkpoint(step: AgentStep) -> dict[str, Any]:
    return {
        "seq": step.seq,
        "step": step.step_key,
        "state": step.state,
        "status": step.status,
        "finished_at": step.finished_at,
        "approver": step.approver_id,
        "redactions": step.redactions_applied,
        "seal": step.seal,
    }


def _personal_data(tokenized: Any, replaced: int, missed: int) -> dict[str, Any]:
    tokens = {match.group(0): match.group(1) for match in TOKEN_PATTERN.finditer(canonical_json(tokenized))}
    return {
        "shown_as": "vault tokens, for every reader",
        "values_by_type": dict(sorted(Counter(tokens.values()).items())),
        "replaced_on_entry": replaced,  # in the request, in system records and in documents, every time they came in
        "replaced_on_export": missed,  # stored as they were written, and recognized only for this file
    }


# ---- files -------------------------------------------------------------------------------------------------------
def checksum_of(packet: Packet) -> str:
    return sha256_hex(canonical_json({key: value for key, value in packet.items() if key != "integrity"}))


def read_packet(document: str) -> Packet:
    """The packet inside an exported file of either format. Raises ValidationFailure for anything else."""
    text = _normalized(document)
    if not _is_json(text):
        text = "".join(_DATA_BLOCK.findall(text)[-1:])
    try:
        packet = json.loads(text)
        known = packet["format"] == FORMAT
        complete = isinstance(packet["run"]["id"], str) and isinstance(packet["integrity"]["checksum"], str)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValidationFailure("this file is not an OpsPilot audit packet") from exc
    if not (known and complete):
        raise ValidationFailure("this file is not an OpsPilot audit packet of a known version")
    return dict(packet)


def _is_json(document: str) -> bool:
    return _normalized(document).lstrip().startswith("{")


def _normalized(document: str) -> str:
    """Line endings and a trailing newline change when a file is mailed or saved; its content does not."""
    return document.removeprefix("\ufeff").replace("\r\n", "\n").rstrip("\n")


def _pretty(packet: Packet) -> str:
    return json.dumps(packet, indent=2, ensure_ascii=False) + "\n"
