"""Risk Policy Engine: decides AUTO_APPROVE / REQUIRE_APPROVAL / BLOCK for a proposed action.

Decision algebra (most restrictive wins):  BLOCK  >  REQUIRE_APPROVAL  >  AUTO_APPROVE  >  default.
* A rule whose expression cannot be evaluated (missing evidence, type error) never auto-approves; a
  restrictive rule that errors contributes REQUIRE_APPROVAL ("fail closed, but let a human decide").
* Tools not enabled for the tenant / workflow are blocked before any rule runs.
* Inputs are trusted only if they come from systems of record (`evidence`) or deterministic
  detectors (`signals`). The LLM can influence `args` and nothing else - so injected text cannot move
  a threshold, only propose arguments that the rules then check against trusted evidence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from opspilot.core.config import PolicyDecision, TenantConfig
from opspilot.core.expressions import POLICY_ROOTS, ExpressionError, compile_expression

_EVIDENCE_REFERENCE = re.compile(r"\bevidence\.([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)")

_RANK = {
    PolicyDecision.AUTO_APPROVE: 0,
    PolicyDecision.REQUIRE_APPROVAL: 1,
    PolicyDecision.BLOCK: 2,
}


class RuleEvaluation(BaseModel):
    rule_id: str
    decision: PolicyDecision
    matched: bool
    reason: str
    error: str | None = None


class PolicyResult(BaseModel):
    tool: str
    decision: PolicyDecision
    reasons: list[str] = Field(default_factory=list)
    matched_rules: list[str] = Field(default_factory=list)
    evaluations: list[RuleEvaluation] = Field(default_factory=list)


class PolicyEngine:
    @staticmethod
    def evidence_fields(tenant: TenantConfig, tool: str) -> dict[str, set[str]]:
        """System-of-record fields (`evidence.<tool>.<field>`) that the tenant's rules for `tool` read. An
        approval is only as good as these values: they are re-verified right before an approved action runs."""
        fields: dict[str, set[str]] = {}
        for rule in tenant.risk_policy.rules:
            if tool in rule.tools or "*" in rule.tools:
                for evidence_tool, name in _EVIDENCE_REFERENCE.findall(rule.when):
                    fields.setdefault(evidence_tool, set()).add(name)
        return fields

    def evaluate(
        self,
        tenant: TenantConfig,
        *,
        tool: str,
        allowed_tools: set[str],
        context: Mapping[str, Any],
    ) -> PolicyResult:
        if tool not in tenant.enabled_tools() or tool not in allowed_tools:
            reason = f"Tool {tool!r} is not permitted for this tenant/workflow."
            return PolicyResult(
                tool=tool,
                decision=PolicyDecision.BLOCK,
                reasons=[reason],
                matched_rules=["builtin.tool_not_permitted"],
                evaluations=[
                    RuleEvaluation(
                        rule_id="builtin.tool_not_permitted",
                        decision=PolicyDecision.BLOCK,
                        matched=True,
                        reason=reason,
                    )
                ],
            )

        evaluations: list[RuleEvaluation] = []
        contributions: list[tuple[PolicyDecision, str, str]] = []
        for rule in tenant.risk_policy.rules:
            if tool not in rule.tools and "*" not in rule.tools:
                continue
            expression = compile_expression(rule.when, POLICY_ROOTS)
            try:
                matched = expression.evaluate_bool(context)
            except ExpressionError as exc:
                evaluations.append(
                    RuleEvaluation(
                        rule_id=rule.id,
                        decision=rule.decision,
                        matched=False,
                        reason=rule.reason,
                        error=str(exc),
                    )
                )
                if rule.decision != PolicyDecision.AUTO_APPROVE:
                    contributions.append(
                        (PolicyDecision.REQUIRE_APPROVAL, rule.id, f"{rule.reason} (fail-closed: {exc})")
                    )
                continue
            evaluations.append(
                RuleEvaluation(rule_id=rule.id, decision=rule.decision, matched=matched, reason=rule.reason)
            )
            if matched:
                contributions.append((rule.decision, rule.id, rule.reason))

        if not contributions:
            default = tenant.risk_policy.default_decision
            return PolicyResult(
                tool=tool,
                decision=default,
                reasons=[f"No rule matched; tenant default is {default.value}."],
                matched_rules=["builtin.default"],
                evaluations=evaluations,
            )

        final = max((decision for decision, _, _ in contributions), key=lambda d: _RANK[d])
        winning = [(rule_id, reason) for decision, rule_id, reason in contributions if decision == final]
        return PolicyResult(
            tool=tool,
            decision=final,
            reasons=[reason for _, reason in winning],
            matched_rules=[rule_id for rule_id, _ in winning],
            evaluations=evaluations,
        )
