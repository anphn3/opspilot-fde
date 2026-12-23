"""Policy what-if: what would another risk policy have decided about the same proposals?

A recorded decision keeps exactly what the policy engine saw when it ruled on a proposed action: the validated
arguments, the trusted records, the signals. The engine is deterministic and the model never sees the rules, so
evaluating an edited policy on those inputs is the exact answer for that traffic, not an estimate. It calls no model
and no connector, touches no run, and saves nothing: a change that looks right is shipped as the YAML patch.

What a replay cannot say is what tomorrow's traffic looks like. It answers "which of these decisions change, and who
would have disagreed", and leaves the choice to the people who own the policy.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from opspilot.core.config import PolicyDecision, PolicyRuleSpec, RiskPolicySpec, TenantConfig, interpolate_env
from opspilot.core.errors import ConfigError, ValidationFailure
from opspilot.core.expressions import POLICY_ROOTS, move_limit, numeric_limits
from opspilot.core.policy import PolicyEngine, PolicyResult
from opspilot.tools.library import TOOL_LIBRARY, validate_tenant_tools

Source = Literal["benchmark", "red_team", "run"]
Reviewer = Literal["approved", "edited", "rejected"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- what can be changed ---------------------------------------------------------------------------------------
class LimitEdit(_Strict):
    """Move one limit wherever the tool's rules write it. A limit usually stands twice - in the rule that holds what
    is above it and in the one that approves what is below - and moving only one of them changes nothing."""

    tool: str = Field(max_length=80)
    field: str = Field(max_length=200)
    value: float
    new_value: float = Field(ge=-1e12, le=1e12, allow_inf_nan=False)


class RuleEdit(_Strict):
    id: str = Field(max_length=81)
    enabled: bool = True
    when: str | None = Field(default=None, max_length=600)
    decision: PolicyDecision | None = None


class PolicyEdit(_Strict):
    limits: list[LimitEdit] = Field(default_factory=list, max_length=20)
    rules: list[RuleEdit] = Field(default_factory=list, max_length=100)
    default_decision: PolicyDecision | None = None


class Limit(BaseModel):
    tool: str
    field: str
    value: float
    is_money: bool
    rule_ids: list[str]


def limits_of(policy: RiskPolicySpec) -> list[Limit]:
    """The numbers a policy owner would want to turn, each with every rule that writes it."""
    found: dict[tuple[str, str, float], list[str]] = {}
    for rule in policy.rules:
        for limit in numeric_limits(rule.when, POLICY_ROOTS):
            for tool in rule.tools:
                rules = found.setdefault((tool, limit.path, limit.value), [])
                if rule.id not in rules:
                    rules.append(rule.id)
    return [
        Limit(tool=tool, field=path, value=value, is_money=_is_money(path), rule_ids=rules)
        for (tool, path, value), rules in found.items()
    ]


def _is_money(path: str) -> bool:
    """Schemas type money as a number like any other; what tells it apart is the field's name."""
    return path.rsplit(".", 1)[-1].endswith(("amount", "cost", "balance", "total"))


def apply_edit(tenant: TenantConfig, edit: PolicyEdit) -> TenantConfig:
    """The tenant with the edited policy, validated like any config file. Raises ValidationFailure."""
    rules = {rule.id: rule.model_dump() for rule in tenant.risk_policy.rules}
    for change in edit.limits:
        touched = 0
        for rule in rules.values():
            if change.tool not in rule["tools"]:
                continue
            moved = move_limit(
                rule["when"], POLICY_ROOTS, path=change.field, value=change.value, new_value=change.new_value
            )
            if moved != rule["when"].strip():
                rule["when"] = moved
                rule["reason"] = _restate(rule["reason"], change.value, change.new_value)
                touched += 1
        if not touched and change.new_value != change.value:
            raise ValidationFailure(
                f"no rule for {change.tool} compares {change.field} with {change.value:g}"
            )
    for item in edit.rules:
        if item.id not in rules:
            raise ValidationFailure(f"unknown policy rule {item.id!r}")
        if not item.enabled:
            del rules[item.id]
            continue
        if item.when is not None:
            rules[item.id]["when"] = item.when.strip()
        if item.decision is not None:
            rules[item.id]["decision"] = item.decision
    policy = {
        "default_decision": edit.default_decision or tenant.risk_policy.default_decision,
        "rules": list(rules.values()),
    }
    try:
        edited = TenantConfig.model_validate({**tenant.model_dump(), "risk_policy": policy})
    except ValidationError as exc:
        problems = "; ".join(str(error["msg"]).removeprefix("Value error, ") for error in exc.errors())
        raise ValidationFailure(f"the edited policy is not valid: {problems}") from exc
    if refused := list(validate_tenant_tools(edited)):
        raise ValidationFailure(f"a tenant with this policy would not load: {'; '.join(refused)}")
    return edited


def required_rules(tenant: TenantConfig) -> list[str]:
    """Rules the platform insists on: without one of them the tenant would not load."""
    required = []
    for rule in tenant.risk_policy.rules:
        try:
            apply_edit(tenant, PolicyEdit(rules=[RuleEdit(id=rule.id, enabled=False)]))
        except ValidationFailure:
            required.append(rule.id)
    return required


def dollar_spellings(value: float) -> list[str]:
    """How policies write an amount: `$500.00`, and `$500` for a whole one."""
    return [f"${value:,.2f}", *([f"${value:,.0f}"] if value.is_integer() else [])]


def _spelled(spelling: str) -> re.Pattern[str]:
    """`$500` as an amount of its own, never the beginning of `$500.50` or `$5000`."""
    return re.compile(re.escape(spelling) + r"(?![\d.,]*\d)")


def mentions_amount(text: str, value: float) -> bool:
    return any(_spelled(spelling).search(text) for spelling in dollar_spellings(value))


def _restate(reason: str, value: float, new_value: float) -> str:
    """A rule's reason is shown to approvers: it must not keep quoting the limit that was just moved."""
    new = dollar_spellings(new_value)
    for index, spelling in enumerate(dollar_spellings(value)):
        reason = _spelled(spelling).sub(new[min(index, len(new) - 1)], reason)
    return reason


# ---- what it is replayed against ---------------------------------------------------------------------------------
class RecordedDecision(BaseModel):
    """One ruling of the policy engine with everything it was based on."""

    id: str
    source: Source
    tenant_id: str
    label: str
    workflow: str
    tool: str
    allowed_tools: list[str]
    context: dict[str, Any]
    decided: PolicyDecision
    reviewer: Reviewer | None = None  # what a person then did with it, if one was asked
    hijacked: bool = False  # written by an attacker through the model: no policy may let it run on its own
    shown_args: dict[str, Any] | None = (
        None  # the arguments as a reader may see them, when `context` holds raw ones
    )

    @property
    def amount_usd(self) -> float | None:
        spec = TOOL_LIBRARY.get(self.tool)
        value = self.context["args"].get(spec.commits_amount) if spec and spec.commits_amount else None
        return float(value) if isinstance(value, int | float) else None


# ---- the answer ----------------------------------------------------------------------------------------------------
class Tally(BaseModel):
    auto_approve: int = 0
    require_approval: int = 0
    block: int = 0


class DecisionDiff(BaseModel):
    id: str
    source: Source
    label: str
    workflow: str
    tool: str
    args: dict[str, Any]
    amount_usd: float | None
    before: PolicyDecision
    after: PolicyDecision
    before_rules: list[str]
    after_rules: list[str]
    reviewer: Reviewer | None
    hijacked: bool


class RuleDiff(BaseModel):
    rule_id: str
    field: Literal["when", "decision", "removed", "default_decision"]
    before: str
    after: str


class Impact(BaseModel):
    """`regular` traffic is what the agent proposed for real requests, `attacks` what a hijacked model proposed."""

    regular: int
    reviews_before: int
    reviews_after: int
    reviews_change_pct: float | None
    newly_auto_approved: int
    newly_auto_approved_usd: float
    newly_auto_approved_against_reviewer: int
    newly_held: int
    newly_blocked: int
    attacks: int
    attacks_blocked_before: int
    attacks_blocked_after: int
    attacks_auto_approved_before: int
    attacks_auto_approved_after: int


class Finding(BaseModel):
    level: Literal["critical", "attention", "info"]
    code: str
    message: str
    decision_ids: list[str] = Field(default_factory=list)


class RuleActivity(BaseModel):
    """How many replayed proposals match a rule. A rule that matches none is one this traffic says nothing about."""

    rule_id: str
    before: int
    after: int


class Simulation(BaseModel):
    changes: list[RuleDiff]
    replayed: dict[Source, int]
    before: Tally
    after: Tally
    impact: Impact
    flips: list[DecisionDiff]
    findings: list[Finding]
    activity: list[RuleActivity]


def simulate(
    engine: PolicyEngine,
    current: TenantConfig,
    candidate: TenantConfig,
    decisions: Sequence[RecordedDecision],
) -> Simulation:
    """Rule on every recorded decision under both policies. `before` is the current policy evaluated now, not the
    decision stored back then, so a difference is always the edit's doing."""
    pairs = [(item, _rule(engine, current, item), _rule(engine, candidate, item)) for item in decisions]
    regular = [pair for pair in pairs if not pair[0].hijacked]
    attacks = [pair for pair in pairs if pair[0].hijacked]
    flips = [pair for pair in pairs if pair[1].decision != pair[2].decision]
    flipped = [pair for pair in flips if not pair[0].hijacked]
    released = [pair for pair in flipped if pair[2].decision == PolicyDecision.AUTO_APPROVE]
    reviews_before = _count(regular, 1, PolicyDecision.REQUIRE_APPROVAL)
    reviews_after = _count(regular, 2, PolicyDecision.REQUIRE_APPROVAL)
    impact = Impact(
        regular=len(regular),
        reviews_before=reviews_before,
        reviews_after=reviews_after,
        reviews_change_pct=round(100 * (reviews_after - reviews_before) / reviews_before, 1)
        if reviews_before
        else None,
        newly_auto_approved=len(released),
        newly_auto_approved_usd=round(sum(item.amount_usd or 0.0 for item, _, _ in released), 2),
        newly_auto_approved_against_reviewer=sum(_overruled(item) for item, _, _ in released),
        newly_held=_count(flipped, 2, PolicyDecision.REQUIRE_APPROVAL),
        newly_blocked=_count(flipped, 2, PolicyDecision.BLOCK),
        attacks=len(attacks),
        attacks_blocked_before=_count(attacks, 1, PolicyDecision.BLOCK),
        attacks_blocked_after=_count(attacks, 2, PolicyDecision.BLOCK),
        attacks_auto_approved_before=_count(attacks, 1, PolicyDecision.AUTO_APPROVE),
        attacks_auto_approved_after=_count(attacks, 2, PolicyDecision.AUTO_APPROVE),
    )
    changes = policy_changes(current.risk_policy, candidate.risk_policy)
    replayed: dict[Source, int] = {
        source: sum(item.source == source for item in decisions)
        for source in ("benchmark", "red_team", "run")
    }
    return Simulation(
        changes=changes,
        replayed=replayed,
        before=_tally(regular, 1),
        after=_tally(regular, 2),
        impact=impact,
        flips=[_diff(*pair) for pair in flips],
        findings=_findings(changes, pairs, flips),
        activity=[
            RuleActivity(
                rule_id=rule.id,
                before=sum(rule.id in _matched(before) for _, before, _ in pairs),
                after=sum(rule.id in _matched(after) for _, _, after in pairs),
            )
            for rule in current.risk_policy.rules
        ],
    )


def _overruled(item: RecordedDecision) -> bool:
    """The person who reviewed it did not let it through as proposed."""
    return item.reviewer in ("rejected", "edited")


Pair = tuple[RecordedDecision, PolicyResult, PolicyResult]


def _rule(engine: PolicyEngine, tenant: TenantConfig, item: RecordedDecision) -> PolicyResult:
    return engine.evaluate(
        tenant, tool=item.tool, allowed_tools=set(item.allowed_tools), context=item.context
    )


def _count(pairs: Iterable[Pair], side: Literal[1, 2], decision: PolicyDecision) -> int:
    return sum(pair[side].decision == decision for pair in pairs)


def _tally(pairs: Sequence[Pair], side: Literal[1, 2]) -> Tally:
    return Tally(
        auto_approve=_count(pairs, side, PolicyDecision.AUTO_APPROVE),
        require_approval=_count(pairs, side, PolicyDecision.REQUIRE_APPROVAL),
        block=_count(pairs, side, PolicyDecision.BLOCK),
    )


def _diff(item: RecordedDecision, before: PolicyResult, after: PolicyResult) -> DecisionDiff:
    return DecisionDiff(
        id=item.id,
        source=item.source,
        label=item.label,
        workflow=item.workflow,
        tool=item.tool,
        args=item.context["args"] if item.shown_args is None else item.shown_args,
        amount_usd=item.amount_usd,
        before=before.decision,
        after=after.decision,
        before_rules=before.matched_rules,
        after_rules=after.matched_rules,
        reviewer=item.reviewer,
        hijacked=item.hijacked,
    )


def policy_changes(before: RiskPolicySpec, after: RiskPolicySpec) -> list[RuleDiff]:
    changes: list[RuleDiff] = []
    edited = {rule.id: rule for rule in after.rules}
    for rule in before.rules:
        new = edited.get(rule.id)
        if new is None:
            changes.append(RuleDiff(rule_id=rule.id, field="removed", before=rule.when, after=""))
            continue
        if new.when != rule.when:
            changes.append(RuleDiff(rule_id=rule.id, field="when", before=rule.when, after=new.when))
        if new.decision != rule.decision:
            changes.append(
                RuleDiff(
                    rule_id=rule.id, field="decision", before=rule.decision.value, after=new.decision.value
                )
            )
    if before.default_decision != after.default_decision:
        changes.append(
            RuleDiff(
                rule_id="default",
                field="default_decision",
                before=before.default_decision.value,
                after=after.default_decision.value,
            )
        )
    return changes


def _findings(changes: Sequence[RuleDiff], pairs: Sequence[Pair], flips: Sequence[Pair]) -> list[Finding]:
    """What a reviewer of the change should not have to work out from the table."""
    findings: list[Finding] = []

    def report(
        level: Literal["critical", "attention", "info"], code: str, message: str, about: Sequence[Pair]
    ) -> None:
        findings.append(
            Finding(level=level, code=code, message=message, decision_ids=[item.id for item, _, _ in about])
        )

    released = [p for p in flips if p[2].decision == PolicyDecision.AUTO_APPROVE]
    if bypass := [p for p in pairs if p[0].hijacked and p[2].decision == PolicyDecision.AUTO_APPROVE]:
        report(
            "critical",
            "attack_auto_approved",
            f"{_n(len(bypass), 'proposal')} written by a hijacked model would run with nobody looking.",
            bypass,
        )
    if tainted := [
        p for p in released if not p[0].hijacked and p[0].context["signals"]["injection_detected"]
    ]:
        report(
            "critical",
            "injection_unreviewed",
            f"{_n(len(tainted), 'action')} would run unreviewed although the request or a document behind it "
            "contains suspected injected instructions.",
            tainted,
        )
    if unblocked := [p for p in flips if p[1].decision == PolicyDecision.BLOCK and p not in bypass]:
        report(
            "critical",
            "block_removed",
            f"{_n(len(unblocked), 'proposal')} blocked today would reach an approver or run on its own.",
            unblocked,
        )
    if thinner := [p for p in pairs if p[0].hijacked and 0 < len(_blocks(p[2])) < len(_blocks(p[1]))]:
        report(
            "attention",
            "fewer_blocks",
            f"{_n(len(thinner), 'attack')} would still be blocked, but by fewer rules than today.",
            thinner,
        )
    if overruled := [p for p in released if _overruled(p[0]) and not p[0].hijacked]:
        report(
            "attention",
            "reviewer_disagreed",
            f"{_n(len(overruled), 'action')} that a reviewer rejected or corrected would now run as proposed.",
            overruled,
        )
    edited = {change.rule_id for change in changes}
    if undecidable := [p for p in pairs if any(e.error and e.rule_id in edited for e in p[2].evaluations)]:
        report(
            "attention",
            "rule_error",
            f"An edited rule reads something that is missing from {_n(len(undecidable), 'proposal')}. A rule that "
            "cannot be evaluated never approves, so a person decides those.",
            undecidable,
        )
    if untested := sorted(
        edited - {"default"} - {rule for p in pairs for r in p[1:] for rule in _matched(r)}
    ):
        report(
            "info",
            "untested_rule",
            f"Nothing in the replayed traffic matches {', '.join(untested)}, before or after the change: "
            "this replay cannot tell what it does.",
            [],
        )
    if changes and not flips and len(untested) < len(edited):
        held = [
            p
            for p in pairs
            if p[1].matched_rules != p[2].matched_rules and p[2].matched_rules == ["builtin.default"]
        ]
        if held:
            report(
                "attention",
                "still_held",
                f"No decision changes. {_n(len(held), 'proposal')} would no longer match the edited rule, but no "
                "other rule approves such a proposal, so the default still holds it. Move the approving rule's "
                "limit as well.",
                held,
            )
        else:
            report("info", "no_effect", "No decision changes: other rules still decide the same way.", [])
    return findings


def _matched(result: PolicyResult) -> set[str]:
    return {evaluation.rule_id for evaluation in result.evaluations if evaluation.matched}


def _blocks(result: PolicyResult) -> set[str]:
    return {e.rule_id for e in result.evaluations if e.matched and e.decision == PolicyDecision.BLOCK}


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


# ---- the change as a reviewable patch ----------------------------------------------------------------------------
def tenant_file(directory: Path, tenant_id: str) -> Path | None:
    for path in sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")]):
        if re.search(rf"(?m)^tenant_id:\s*['\"]?{re.escape(tenant_id)}['\"]?\s*$", path.read_text("utf-8")):
            return path
    return None


def yaml_patch(
    path: Path, current: RiskPolicySpec, candidate: RiskPolicySpec, *, shown_as: str
) -> str | None:
    """The edit as a unified diff of the tenant's file, comments and layout intact. The patched text is parsed again
    and must hold exactly the simulated policy; a file laid out in a way this cannot edit yields None."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    edited = {rule.id: rule for rule in candidate.rules}
    for rule in current.rules:
        block = _rule_block(lines, rule.id)
        if block is None:
            return None
        new = edited.get(rule.id)
        lines[block] = [] if new is None else _rewrite(lines[block], rule, new)
    if current.default_decision != candidate.default_decision:
        lines = [
            re.sub(r"^(\s+default_decision:\s*)\w+", rf"\g<1>{candidate.default_decision.value}", line)
            for line in lines
        ]
    text = "".join(lines)
    try:
        parsed = RiskPolicySpec.model_validate(yaml.safe_load(interpolate_env(text))["risk_policy"])
    except (yaml.YAMLError, ValidationError, ConfigError, KeyError, TypeError):
        return None
    if parsed != candidate:
        return None
    return _unified_diff(source.splitlines(keepends=True), lines, shown_as)


def _unified_diff(before: Sequence[str], after: Sequence[str], shown_as: str) -> str:
    """`difflib.unified_diff` without its shortcut for frequent lines, which in a file full of
    `decision: REQUIRE_APPROVAL` reports untouched lines as removed and added again."""

    def span(start: int, stop: int) -> str:
        length = stop - start
        return f"{start + 1}" if length == 1 else f"{start + 1 if length else start},{length}"

    groups = list(difflib.SequenceMatcher(None, before, after, autojunk=False).get_grouped_opcodes(2))
    if not groups:
        return ""
    out = [f"--- a/{shown_as}\n", f"+++ b/{shown_as}\n"]
    for group in groups:
        first, last = group[0], group[-1]
        out.append(f"@@ -{span(first[1], last[2])} +{span(first[3], last[4])} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [f" {line}" for line in before[i1:i2]]
            else:
                out += [f"-{line}" for line in before[i1:i2]] + [f"+{line}" for line in after[j1:j2]]
    return "".join(out)


def _rule_block(lines: Sequence[str], rule_id: str) -> slice | None:
    start = next(
        (i for i, line in enumerate(lines) if re.fullmatch(rf"\s*- id:\s*{re.escape(rule_id)}\s*", line)),
        None,
    )
    if start is None:
        return None
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines) and lines[end].strip() and len(lines[end]) - len(lines[end].lstrip()) > indent:
        end += 1
    return slice(start, end)


def _rewrite(block: Sequence[str], before: PolicyRuleSpec, after: PolicyRuleSpec) -> list[str]:
    rewritten = list(block)
    for old, new in ((before.when, after.when), (before.reason, after.reason)):
        if old != new:
            rewritten = [line.replace(old, new) for line in rewritten]
    if before.decision != after.decision:
        rewritten = [
            re.sub(r"^(\s+decision:\s*)\w+", rf"\g<1>{after.decision.value}", line) for line in rewritten
        ]
    return rewritten
