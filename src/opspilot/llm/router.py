"""Cost/latency-aware model router with provider fallback and schema repair.

Routing is data: each tenant's `model_router.rules` (YAML) map a step + features to a tier. Modes:
* routed    - first matching tenant rule wins (default);
* baseline  - every call on the tenant's `baseline_tier` (frontier-only benchmark arm);
* fast_only - every call on the cheapest tier (ablation arm).

Reliability ladder for one logical call:
1. call the routed tier; on provider error try the tenant's fallback tiers in order;
2. parse + validate the JSON against the step's Pydantic schema; on failure send a repair turn
   (previous output + validation error) up to `max_schema_retries` times;
3. if the fast tier still fails validation, escalate once to the next tier.
A run-level cost guard downgrades frontier calls once the tenant's SLA budget is nearly spent.

Whatever the ladder spends is accounted for even when it fails: the error it raises carries the tokens and cost of
every call it made (`LLMError.spent`), billed refusals included.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError

from opspilot.core.config import TenantConfig
from opspilot.core.errors import LLMError, LLMOutputError, LLMProviderError
from opspilot.core.expressions import ROUTER_ROOTS, ExpressionError, compile_expression
from opspilot.llm.base import LLMClient, LLMMessage, LLMRequest, LLMResponse, ModelDeclinedError
from opspilot.llm.jsonparse import extract_json_object

RouterMode = Literal["routed", "baseline", "fast_only"]
T = TypeVar("T", bound=BaseModel)

COST_GUARD_FRACTION = 0.8


class RouteDecision(BaseModel):
    tier: str
    rule_id: str
    reason: str
    mode: RouterMode


class CallTrace(BaseModel):
    tier: str
    model: str
    provider: str
    input_tokens: int = 0  # cached tokens included
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    outcome: str  # ok | invalid_output | declined | provider_error
    error: str | None = None


class RoutedCompletion(BaseModel):
    output: dict[str, Any]
    route: RouteDecision
    tier: str
    model: str
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    llm_calls: int = 0
    fallback_used: bool = False
    schema_repairs: int = 0
    redactions_applied: int = 0
    calls: list[CallTrace] = Field(default_factory=list)

    def record(self, response: LLMResponse, *, outcome: str = "ok", error: str | None = None) -> None:
        """Account for one answered call. Refusals are answers too, and may be billed like any other."""
        usage = response.usage
        self.llm_calls += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.billable_output_tokens
        self.cache_read_tokens += usage.cache_read_tokens
        self.cache_creation_tokens += usage.cache_creation_tokens
        self.latency_ms += response.latency_ms
        self.cost_usd += response.cost_usd
        self.redactions_applied += response.redactions_applied
        self.calls.append(
            CallTrace(
                tier=response.tier,
                model=response.model,
                provider=response.provider,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_creation_tokens=usage.cache_creation_tokens,
                latency_ms=response.latency_ms,
                cost_usd=response.cost_usd,
                outcome=outcome,
                error=error,
            )
        )


class ModelRouter:
    def __init__(self, client: LLMClient, *, fast_tier: str = "fast") -> None:
        self._client = client
        self.fast_tier = fast_tier

    @property
    def provider(self) -> str:
        return self._client.provider

    def route(
        self,
        tenant: TenantConfig,
        *,
        step: str,
        features: Mapping[str, Any],
        signals: Mapping[str, Any],
        run: Mapping[str, Any],
        mode: RouterMode = "routed",
        spent_usd: float = 0.0,
    ) -> RouteDecision:
        spec = tenant.model_router
        if mode == "baseline":
            return RouteDecision(
                tier=spec.baseline_tier,
                rule_id="mode.baseline",
                reason="baseline arm: frontier only",
                mode=mode,
            )
        if mode == "fast_only":
            return RouteDecision(
                tier=self.fast_tier, rule_id="mode.fast_only", reason="ablation arm: fast only", mode=mode
            )
        context = {"step": step, "features": dict(features), "signals": dict(signals), "run": dict(run)}
        decision = RouteDecision(
            tier=spec.default_tier, rule_id="default", reason="no rule matched", mode=mode
        )
        for rule in spec.rules:
            if rule.step != step:
                continue
            try:
                matched = compile_expression(rule.when, ROUTER_ROOTS).evaluate_bool(context)
            except ExpressionError:
                matched = False  # routing is a cost/quality choice, never a security boundary
            if matched:
                decision = RouteDecision(
                    tier=rule.tier, rule_id=rule.id, reason=rule.reason or rule.id, mode=mode
                )
                break
        budget = tenant.sla.max_cost_usd_per_run
        if decision.tier != self.fast_tier and spent_usd >= budget * COST_GUARD_FRACTION:
            decision = RouteDecision(
                tier=self.fast_tier,
                rule_id=f"{decision.rule_id}+cost_guard",
                reason=f"SLA cost guard: ${spent_usd:.4f} of ${budget:.2f} budget spent",
                mode=mode,
            )
        return decision

    async def complete_json(
        self,
        tenant: TenantConfig,
        request: LLMRequest,
        schema: type[T],
        route: RouteDecision,
    ) -> tuple[T, RoutedCompletion]:
        tiers = [route.tier] + [
            t for t in tenant.model_router.fallback.get(route.tier, []) if t != route.tier
        ]
        result = RoutedCompletion(output={}, route=route, tier=route.tier, model="", provider=self.provider)
        try:
            return await self._climb(tenant, request, schema, tiers, result), result
        except LLMError as exc:
            exc.spent = result
            raise

    async def _climb(
        self,
        tenant: TenantConfig,
        request: LLMRequest,
        schema: type[T],
        tiers: list[str],
        result: RoutedCompletion,
    ) -> T:
        """The reliability ladder. `result` accumulates every call it makes, also when it ends in an error."""
        last_error: Exception | None = None
        provider_errors: list[LLMProviderError] = []
        escalated = False
        index = 0
        while index < len(tiers):
            tier = tiers[index]
            messages = list(request.messages)
            attempt_request = request.model_copy(update={"tier": tier, "messages": messages})
            try:
                response = await self._call(attempt_request, result)
            except LLMProviderError as exc:
                last_error = exc
                provider_errors.append(exc)
                result.fallback_used = True
                index += 1
                continue
            for repair in range(tenant.model_router.max_schema_retries + 1):
                try:
                    payload = extract_json_object(response.text)
                    parsed = schema.model_validate(payload)
                except (LLMOutputError, ValidationError) as exc:
                    last_error = exc
                    result.calls[-1].outcome = "invalid_output"
                    result.calls[-1].error = _short(exc)
                    if repair == tenant.model_router.max_schema_retries:
                        break
                    result.schema_repairs += 1
                    messages = [
                        *messages,
                        # providers reject an empty turn, and an answer can be empty (budget spent on thinking)
                        LLMMessage(role="assistant", content=response.text[:4000].strip() or "(no output)"),
                        LLMMessage(role="user", content=_repair_turn(response.text, exc)),
                    ]
                    repair_request = request.model_copy(
                        update={"tier": tier, "task": "repair", "messages": messages}
                    )
                    try:
                        response = await self._call(repair_request, result)
                    except LLMProviderError as provider_exc:
                        last_error = provider_exc
                        provider_errors.append(provider_exc)
                        break
                    continue
                result.output = parsed.model_dump(mode="json")
                result.tier, result.model, result.provider = tier, response.model, response.provider
                return parsed
            # validation kept failing on this tier: escalate once from the fast tier, else give up
            if tier == self.fast_tier and not escalated and index + 1 < len(tiers):
                escalated = True
                result.fallback_used = True
                index += 1
                continue
            break
        if isinstance(last_error, LLMProviderError):
            error = LLMProviderError(
                f"all tiers failed for {request.task}: {last_error.message}",
                details={"tiers": tiers[: index + 1]},
            )
            # worth retrying later only if some tier failed transiently (an outage, not rejected credentials)
            error.retryable = any(item.retryable for item in provider_errors)
            raise error from last_error
        raise LLMOutputError(
            f"model output for {request.task} failed validation: {_short(last_error)}"
        ) from last_error

    async def _call(self, request: LLMRequest, result: RoutedCompletion) -> LLMResponse:
        try:
            response = await self._client.complete(request)
        except ModelDeclinedError as exc:
            result.record(exc.response, outcome="declined", error=exc.message)
            raise
        except LLMProviderError as exc:
            result.llm_calls += 1
            result.calls.append(
                CallTrace(
                    tier=request.tier,
                    model="",
                    provider=self.provider,
                    outcome="provider_error",
                    error=exc.message,
                )
            )
            raise
        result.record(response)
        return response


def _short(exc: BaseException | None) -> str:
    if exc is None:
        return "unknown error"
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'root'}: {e['msg']}" for e in exc.errors()[:5])
    return str(exc)[:300]


def _repair_turn(previous: str, error: BaseException) -> str:
    return (
        "<previous_output>\n" + previous[:2000].replace("<", "\\u003c") + "\n</previous_output>\n"
        "<validation_error>\n" + _short(error).replace("<", "\\u003c") + "\n</validation_error>\n"
        "Your previous output did not satisfy the output contract. Return ONE corrected JSON object only."
    )


__all__ = ["CallTrace", "ModelRouter", "RouteDecision", "RoutedCompletion", "RouterMode"]
