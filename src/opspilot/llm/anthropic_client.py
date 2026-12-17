"""Anthropic Messages API adapter (LLM_PROVIDER=anthropic).

* Tier -> model and effort come from configs/models.yaml (fast: claude-haiku-5-5, frontier:
  claude-opus-5-5). Thinking is adaptive by default on these models; depth is set with
  `output_config.effort`. No sampling parameters are sent.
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
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.catalog import ModelCatalog

SERVER_SIDE_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self, catalog: ModelCatalog, *, client: Any | None = None, api_key: str | None = None
    ) -> None:
        self._catalog = catalog
        if client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on installed extras
                raise LLMProviderError(
                    "LLM_PROVIDER=anthropic requires `pip install opspilot[anthropic]`"
                ) from exc
            client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic()
        self._client = client

    def _params(self, request: LLMRequest) -> tuple[dict[str, Any], bool]:
        entry = self._catalog.model_for(self.provider, request.tier)
        output_config: dict[str, Any] = {}
        if entry.effort:
            output_config["effort"] = entry.effort
        if entry.structured_output and request.json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
        params: dict[str, Any] = {
            "model": entry.model,
            "max_tokens": min(request.max_output_tokens, entry.max_tokens),
            "system": request.system,
            "messages": [{"role": message.role, "content": message.content} for message in request.messages],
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
                response = await self._client.beta.messages.create(**params)
            else:
                response = await self._client.messages.create(**params)
        except Exception as exc:  # SDK error classes are optional imports; classify by attributes
            raise _classify(exc) from exc
        latency = (time.perf_counter() - started) * 1000
        # Branch on stop_reason, never on stop_details (it can be null even on a refusal). With server-side
        # fallbacks, a final refusal means the whole fallback chain declined.
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            error = LLMProviderError(
                "model declined the request (refusal)",
                details={"category": getattr(details, "category", None), "model": params["model"]},
            )
            # a policy decline, not an outage: another tier may answer, a retry will not
            error.retryable = False
            raise error
        content = getattr(response, "content", None) or []
        text = "".join(
            getattr(block, "text", "") for block in content if getattr(block, "type", "") == "text"
        )
        usage_obj = getattr(response, "usage", None)
        usage = LLMUsage(  # top-level usage covers the attempt that produced the message; thinking is in output_tokens
            input_tokens=int(getattr(usage_obj, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage_obj, "output_tokens", 0) or 0),
        )
        # Served-by signal: a fallback_message entry in usage.iterations. Sticky-served turns carry no `fallback`
        # content block, so the block alone would miss them.
        iterations = getattr(usage_obj, "iterations", None) or []
        served_by_fallback = any(getattr(entry, "type", "") == "fallback_message" for entry in iterations)
        model = str(
            getattr(response, "model", None) or params["model"]
        )  # the model that produced the message
        price_model = model if model in self._catalog.pricing else params["model"]
        return LLMResponse(
            text=text,
            provider=self.provider,
            model=model,
            tier=request.tier,
            usage=usage,
            latency_ms=round(latency, 1),
            cost_usd=self._catalog.cost_usd(price_model, usage),
            stop_reason=str(getattr(response, "stop_reason", "end_turn")),
            served_by_fallback=served_by_fallback,
        )


def _classify(exc: Exception) -> LLMProviderError:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    retryable = status is None or status in (408, 409, 429) or (isinstance(status, int) and status >= 500)
    error = LLMProviderError(f"anthropic {name}: {exc}", details={"status": status, "retryable": retryable})
    error.retryable = retryable
    return error
