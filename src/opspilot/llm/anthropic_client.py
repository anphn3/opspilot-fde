"""Anthropic Messages API adapter (LLM_PROVIDER=anthropic).

* Tier -> model and effort come from configs/models.yaml (fast: claude-haiku-5-5, frontier:
  claude-opus-5-5). Thinking is adaptive by default on these models; depth is set with
  `output_config.effort`. No sampling parameters are sent.
* Prompt caching: on tiers with `prompt_cache`, the system prompt (all operator-written text, identical for every
  run of a workflow step) ends in a `cache_control` breakpoint. Prefixes under the model's minimum (512 tokens on
  these models) are silently not cached and cost nothing extra.
* Every request asks for standard processing (`service_tier="standard_only"`), so an organization's priority
  capacity is never drawn down by this service. `speed` is never sent.
* Frontier calls opt into server-side refusal fallbacks (`fallbacks="default"` with the
  `server-side-fallback-2026-07-01` beta) so a policy decline is retried on a fallback model inside
  the same call. A final `stop_reason == "refusal"` is surfaced as a provider error so the router can
  fall back to another tier.
* The SDK is an optional dependency (`pip install opspilot[anthropic]`), imported lazily. A client
  object can be injected (tests use a stub). Credentials resolve the SDK's usual way
  (ANTHROPIC_API_KEY, or a profile created with `ant auth login`).
"""

from __future__ import annotations

import time
from typing import Any

from opspilot.core.errors import LLMProviderError
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage, ModelDeclinedError
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.provider_errors import provider_error

SERVER_SIDE_FALLBACK_BETA = "server-side-fallback-2026-07-01"
STANDARD_TIER = "standard_only"
# An attempt declined partway through its answer is always billed. One declined before any output is billed only in
# these categories: https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/pricing
BILLED_BEFORE_OUTPUT = frozenset({"bio", "frontier_llm", "reasoning_extraction"})


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self,
        catalog: ModelCatalog,
        *,
        client: Any | None = None,
        api_key: str | None = None,
        max_retries: int = 2,
        timeout_s: float = 300.0,
    ) -> None:
        self._catalog = catalog
        if client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on installed extras
                raise LLMProviderError(
                    "LLM_PROVIDER=anthropic requires `pip install opspilot[anthropic]`"
                ) from exc
            client = anthropic.AsyncAnthropic(
                api_key=api_key or None, max_retries=max_retries, timeout=timeout_s
            )
        self._client = client

    def _params(self, request: LLMRequest) -> tuple[dict[str, Any], bool]:
        entry = self._catalog.model_for(self.provider, request.tier)
        output_config: dict[str, Any] = {}
        if entry.effort:
            output_config["effort"] = entry.effort
        if entry.structured_output and request.json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
        system: str | list[dict[str, Any]] = request.system
        if entry.prompt_cache:
            system = [{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}]
        params: dict[str, Any] = {
            "model": entry.model,
            "max_tokens": min(request.max_output_tokens, entry.max_tokens),
            "system": system,
            "messages": [{"role": message.role, "content": message.content} for message in request.messages],
            "service_tier": STANDARD_TIER,
        }
        if output_config:
            params["output_config"] = output_config
        if entry.server_side_fallback:
            params["betas"] = [SERVER_SIDE_FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params, entry.server_side_fallback

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params, use_beta = self._params(request)
        started = time.perf_counter()
        try:
            if use_beta:
                message = await self._client.beta.messages.create(**params)
            else:
                message = await self._client.messages.create(**params)
        except Exception as exc:  # SDK error classes are optional imports; classify by attributes
            raise provider_error(self.provider, exc) from exc
        latency = (time.perf_counter() - started) * 1000

        content = getattr(message, "content", None) or []
        usage_obj = getattr(message, "usage", None)
        # Served-by signal: a fallback_message entry in usage.iterations. Sticky-served turns carry no `fallback`
        # content block, so the block alone would miss them.
        iterations = getattr(usage_obj, "iterations", None) or []
        stop_reason = str(getattr(message, "stop_reason", None) or "end_turn")
        response = LLMResponse(
            text="".join(
                getattr(block, "text", "") for block in content if getattr(block, "type", "") == "text"
            ),
            provider=self.provider,
            model=str(
                getattr(message, "model", None) or params["model"]
            ),  # the model that produced the message
            tier=request.tier,
            usage=_usage(
                usage_obj
            ),  # covers the attempt that produced the message; thinking is in output_tokens
            latency_ms=round(latency, 1),
            cost_usd=self._cost_usd(message, str(params["model"])),
            stop_reason=stop_reason,
            served_by_fallback=any(getattr(entry, "type", "") == "fallback_message" for entry in iterations),
            service_tier=getattr(usage_obj, "service_tier", None),
        )
        # Branch on stop_reason, never on stop_details (it can be null even on a refusal). With server-side
        # fallbacks, a final refusal means the whole fallback chain declined.
        if stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            raise ModelDeclinedError(
                "model declined the request (refusal)",
                response=response,
                details={"category": getattr(details, "category", None), "model": params["model"]},
            )
        return response

    def _cost_usd(self, message: Any, requested_model: str) -> float:
        """What the request is billed: every attempt it made, each at the rates of the model that ran it.

        `usage.iterations` lists the attempts in order; the top-level usage describes only the last one. A declined
        attempt reports its tokens whether or not it is billed, so its category decides: from the `fallback` block
        that follows it, or from `stop_details` when the last attempt declined too.
        """
        usage_obj = getattr(message, "usage", None)
        attempts = getattr(usage_obj, "iterations", None) or [usage_obj]
        declined = [
            getattr(getattr(block, "trigger", None), "category", None)
            for block in getattr(message, "content", None) or []
            if getattr(block, "type", "") == "fallback"
        ]
        if getattr(message, "stop_reason", None) == "refusal":
            declined.append(getattr(getattr(message, "stop_details", None), "category", None))
        total = 0.0
        for index, attempt in enumerate(attempts):
            usage = _usage(attempt)
            was_declined = index < len(declined)
            if was_declined and usage.output_tokens == 0 and declined[index] not in BILLED_BEFORE_OUTPUT:
                continue
            default = getattr(message, "model", None) if len(attempts) == 1 else None
            model = str(getattr(attempt, "model", None) or default or requested_model)
            priced = model if model in self._catalog.pricing else requested_model
            total += self._catalog.cost_usd(priced, usage)
        return total


def _usage(source: Any) -> LLMUsage:
    """Anthropic counts cached tokens apart from `input_tokens`; LLMUsage.input_tokens is the whole prompt."""
    read = int(getattr(source, "cache_read_input_tokens", 0) or 0)
    created = int(getattr(source, "cache_creation_input_tokens", 0) or 0)
    return LLMUsage(
        input_tokens=int(getattr(source, "input_tokens", 0) or 0) + read + created,
        output_tokens=int(getattr(source, "output_tokens", 0) or 0),
        cache_read_tokens=read,
        cache_creation_tokens=created,
    )
