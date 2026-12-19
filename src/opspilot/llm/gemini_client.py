"""Google Gemini adapter (LLM_PROVIDER=gemini), on the official `google-genai` SDK.

* Tier -> model and effort come from configs/models.yaml (fast: gemini-3.8-flash, frontier: gemini-4-carbon).
  The catalog `effort` becomes `thinking_config.thinking_level`; no sampling parameters are sent.
* Structured output: when the request carries a JSON schema and the tier has `structured_output`, the call asks
  for `application/json` constrained by `response_json_schema`.
* Usage: Gemini reports thinking separately from the answer (`thoughts_token_count`), and bills it at output
  rates, so it is recorded as `reasoning_tokens` rather than folded into `output_tokens`.
* A safety block (on the prompt or on the candidate) is a non-retryable provider error, so the router falls
  back to another tier instead of retrying. HTTP failures are classified by status like the other adapters.
* The SDK is an optional dependency (`pip install opspilot[gemini]`), imported lazily. A client object can be
  injected (tests use a stub). Credentials: GEMINI_API_KEY (or GOOGLE_API_KEY, which the SDK also reads).
"""

from __future__ import annotations

import time
from typing import Any

from opspilot.core.errors import LLMProviderError
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.catalog import ModelCatalog

# Finish/block reasons that mean the model or a safety filter declined the content: retrying the same request
# cannot change the answer, another tier might.
POLICY_STOPS = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "MODEL_ARMOR"})
_ROLES = {"user": "user", "assistant": "model"}


class GeminiClient:
    provider = "gemini"

    def __init__(
        self, catalog: ModelCatalog, *, client: Any | None = None, api_key: str | None = None
    ) -> None:
        self._catalog = catalog
        if client is None:
            try:
                from google import genai
            except ImportError as exc:  # pragma: no cover - depends on installed extras
                raise LLMProviderError("LLM_PROVIDER=gemini requires `pip install opspilot[gemini]`") from exc
            try:
                client = genai.Client(api_key=api_key) if api_key else genai.Client()
            # raised when there is no key: neither an argument nor GEMINI_API_KEY/GOOGLE_API_KEY
            except ValueError as exc:
                raise LLMProviderError(f"LLM_PROVIDER=gemini: {exc}") from exc
        self._client = client

    def _params(self, request: LLMRequest) -> dict[str, Any]:
        entry = self._catalog.model_for(self.provider, request.tier)
        config: dict[str, Any] = {
            "system_instruction": request.system,
            "max_output_tokens": min(request.max_output_tokens, entry.max_tokens),
        }
        if entry.effort:
            config["thinking_config"] = {"thinking_level": entry.effort.upper()}
        if entry.structured_output and request.json_schema is not None:
            config["response_mime_type"] = "application/json"
            config["response_json_schema"] = request.json_schema
        return {
            "model": entry.model,
            "contents": [
                {"role": _ROLES[message.role], "parts": [{"text": message.content}]}
                for message in request.messages
            ],
            "config": config,
        }

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params = self._params(request)
        started = time.perf_counter()
        try:
            response = await self._client.aio.models.generate_content(**params)
        except Exception as exc:  # SDK error classes are optional imports; classify by attributes
            raise _classify(exc) from exc
        latency = (time.perf_counter() - started) * 1000

        feedback = getattr(response, "prompt_feedback", None)
        block_reason = _name(getattr(feedback, "block_reason", None))
        if block_reason:
            raise _policy_decline(
                f"gemini blocked the prompt ({block_reason})", block_reason, params["model"]
            )
        candidates = getattr(response, "candidates", None) or []
        candidate = candidates[0] if candidates else None
        finish_reason = _name(getattr(candidate, "finish_reason", None)) or "STOP"
        if finish_reason in POLICY_STOPS:
            raise _policy_decline(
                f"gemini declined the request ({finish_reason})", finish_reason, params["model"]
            )

        parts = getattr(getattr(candidate, "content", None), "parts", None) or []
        text = "".join(
            str(getattr(part, "text", None) or "") for part in parts if not getattr(part, "thought", False)
        )
        usage_obj = getattr(response, "usage_metadata", None)
        usage = LLMUsage(
            input_tokens=int(getattr(usage_obj, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(usage_obj, "candidates_token_count", 0) or 0),
            reasoning_tokens=int(getattr(usage_obj, "thoughts_token_count", 0) or 0),
        )
        model = str(getattr(response, "model_version", None) or params["model"])
        price_model = model if model in self._catalog.pricing else params["model"]
        return LLMResponse(
            text=text,
            provider=self.provider,
            model=model,
            tier=request.tier,
            usage=usage,
            latency_ms=round(latency, 1),
            cost_usd=self._catalog.cost_usd(price_model, usage),
            stop_reason=finish_reason.lower(),
        )


def _name(value: Any) -> str:
    """Enum members (FinishReason.SAFETY) and plain strings ("SAFETY") both become "SAFETY"; None becomes ""."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).upper()


def _policy_decline(message: str, reason: str, model: str) -> LLMProviderError:
    error = LLMProviderError(message, details={"reason": reason, "model": model})
    error.retryable = False  # a policy decline, not an outage: another tier may answer, a retry will not
    return error


def _classify(exc: Exception) -> LLMProviderError:
    # google.genai.errors.APIError carries the HTTP status on `code`; other SDKs (and httpx) use `status_code`.
    status = getattr(exc, "status_code", None)
    if status is None:
        code = getattr(exc, "code", None)
        status = code if isinstance(code, int) else None
    retryable = status is None or status in (408, 409, 429) or (isinstance(status, int) and status >= 500)
    error = LLMProviderError(
        f"gemini {type(exc).__name__}: {exc}", details={"status": status, "retryable": retryable}
    )
    error.retryable = retryable
    return error
