"""OpenAI Chat Completions adapter (LLM_PROVIDER=openai). Optional dependency, imported lazily.

* Prompt caching: on tiers with `prompt_cache`, the system prompt ends in an explicit cache breakpoint and automatic
  breakpoints are off. The automatic mode would also write each request's unique tail (documents, records) to the
  cache, and these models bill cache writes above the input rate, so it would cost more than it saves. Prefixes under
  the provider's minimum (1,024 tokens) are not cached and cost nothing extra.
* `service_tier="default"` is always sent: leaving it out means `auto`, which follows the project's setting and could
  bill at priority rates.
"""

from __future__ import annotations

import time
from typing import Any

from opspilot.core.errors import LLMProviderError
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage, ModelDeclinedError
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.provider_errors import provider_error

STANDARD_TIER = "default"


class OpenAIClient:
    provider = "openai"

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
                import openai
            except ImportError as exc:  # pragma: no cover - depends on installed extras
                raise LLMProviderError("LLM_PROVIDER=openai requires `pip install opspilot[openai]`") from exc
            client = openai.AsyncOpenAI(api_key=api_key or None, max_retries=max_retries, timeout=timeout_s)
        self._client = client

    def _params(self, request: LLMRequest) -> dict[str, Any]:
        entry = self._catalog.model_for(self.provider, request.tier)
        system: str | list[dict[str, Any]] = request.system
        if entry.prompt_cache:
            system = [
                {"type": "text", "text": request.system, "prompt_cache_breakpoint": {"mode": "explicit"}}
            ]
        params: dict[str, Any] = {
            "model": entry.model,
            "messages": [{"role": "system", "content": system}]
            + [{"role": message.role, "content": message.content} for message in request.messages],
            "max_completion_tokens": min(request.max_output_tokens, entry.max_tokens),
            "service_tier": STANDARD_TIER,
        }
        if entry.prompt_cache:
            params["prompt_cache_options"] = {"mode": "explicit"}
        if entry.effort:
            params["reasoning_effort"] = entry.effort
        if request.json_schema is not None:
            params["response_format"] = {"type": "json_object"}
        return params

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params = self._params(request)
        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**params)
        except Exception as exc:  # SDK error classes are optional imports; classify by attributes
            raise provider_error(self.provider, exc) from exc
        latency = (time.perf_counter() - started) * 1000
        choice = completion.choices[0]
        usage = _usage(getattr(completion, "usage", None))
        model = str(params["model"])
        response = LLMResponse(
            text=str(choice.message.content or ""),
            provider=self.provider,
            model=model,
            tier=request.tier,
            usage=usage,
            latency_ms=round(latency, 1),
            cost_usd=self._catalog.cost_usd(model, usage),
            stop_reason=str(getattr(choice, "finish_reason", None) or "stop"),
            service_tier=getattr(completion, "service_tier", None),
        )
        if response.stop_reason == "content_filter":
            raise ModelDeclinedError(
                "openai content filter declined the request", response=response, details={"model": model}
            )
        return response


def _usage(source: Any) -> LLMUsage:
    """`prompt_tokens` is the whole prompt; the details say how much of it was read from or written to the cache."""
    details = getattr(source, "prompt_tokens_details", None)
    return LLMUsage(
        input_tokens=int(getattr(source, "prompt_tokens", 0) or 0),
        output_tokens=int(getattr(source, "completion_tokens", 0) or 0),
        cache_read_tokens=int(getattr(details, "cached_tokens", 0) or 0),
        cache_creation_tokens=int(getattr(details, "cache_write_tokens", 0) or 0),
    )
