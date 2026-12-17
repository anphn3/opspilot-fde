"""OpenAI Chat Completions adapter (LLM_PROVIDER=openai). Optional dependency, imported lazily."""

from __future__ import annotations

import time
from typing import Any

from opspilot.core.errors import LLMProviderError
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.catalog import ModelCatalog


class OpenAIClient:
    provider = "openai"

    def __init__(
        self, catalog: ModelCatalog, *, client: Any | None = None, api_key: str | None = None
    ) -> None:
        self._catalog = catalog
        if client is None:
            try:
                import openai
            except ImportError as exc:  # pragma: no cover - depends on installed extras
                raise LLMProviderError("LLM_PROVIDER=openai requires `pip install opspilot[openai]`") from exc
            client = openai.AsyncOpenAI(api_key=api_key) if api_key else openai.AsyncOpenAI()
        self._client = client

    async def complete(self, request: LLMRequest) -> LLMResponse:
        entry = self._catalog.model_for(self.provider, request.tier)
        params: dict[str, Any] = {
            "model": entry.model,
            "messages": [{"role": "system", "content": request.system}]
            + [{"role": message.role, "content": message.content} for message in request.messages],
            "max_completion_tokens": min(request.max_output_tokens, entry.max_tokens),
        }
        if entry.effort:
            params["reasoning_effort"] = entry.effort
        if request.json_schema is not None:
            params["response_format"] = {"type": "json_object"}
        started = time.perf_counter()
        try:
            response = await self._client.chat.completions.create(**params)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            error = LLMProviderError(f"openai {type(exc).__name__}: {exc}", details={"status": status})
            error.retryable = (
                status is None or status in (408, 409, 429) or (isinstance(status, int) and status >= 500)
            )
            raise error from exc
        latency = (time.perf_counter() - started) * 1000
        choice = response.choices[0]
        if getattr(choice, "finish_reason", None) == "content_filter":
            error = LLMProviderError(
                "openai content filter declined the request", details={"model": entry.model}
            )
            # a policy decline, not an outage: another tier may answer, a retry will not
            error.retryable = False
            raise error
        usage_obj = getattr(response, "usage", None)
        usage = LLMUsage(
            input_tokens=int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage_obj, "completion_tokens", 0) or 0),
        )
        return LLMResponse(
            text=str(choice.message.content or ""),
            provider=self.provider,
            model=entry.model,
            tier=request.tier,
            usage=usage,
            latency_ms=round(latency, 1),
            cost_usd=self._catalog.cost_usd(entry.model, usage),
            stop_reason=str(getattr(choice, "finish_reason", "stop")),
        )
