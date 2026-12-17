"""Deterministic features the model router evaluates (`features.*` in tenant router rules)."""

from __future__ import annotations

from typing import Any

from opspilot.agent.context import RunContext


def _count_record_items(record: dict[str, Any]) -> int:
    return sum(
        sum(1 for item in value if isinstance(item, dict))
        for value in record.values()
        if isinstance(value, list)
    )


def plan_features(ctx: RunContext) -> dict[str, Any]:
    return {"injection_suspected": ctx.signals.injection_detected, "intent": None}


def synthesis_features(ctx: RunContext) -> dict[str, Any]:
    plan = ctx.plan or {}
    retrieval = ctx.retrieval
    evidence = {entry.tool: entry.output for entry in ctx.evidence if entry.ok and entry.output is not None}
    versioned = (
        {ref.doc_id for ref in retrieval.chunks if ref.version_status != "unversioned"}
        if retrieval
        else set()
    )
    amounts = [
        float(value)
        for value in (plan.get("entities") or {}).values()
        if isinstance(value, int | float) and not isinstance(value, bool)
    ]
    return {
        "intent": plan.get("intent"),
        "policy_conflict": bool(retrieval and retrieval.policy_conflict),
        "policy_versions": len(versioned),
        "retrieved_docs": len({ref.doc_id for ref in retrieval.chunks}) if retrieval else 0,
        "record_list_items": sum(_count_record_items(record) for record in evidence.values()),
        "evidence_tools": sorted(evidence),
        "evidence": evidence,
        "injection_suspected": ctx.signals.injection_detected or bool(plan.get("injection_suspected")),
        "max_amount": max(amounts, default=0.0),
    }
