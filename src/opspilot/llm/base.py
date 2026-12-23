"""Provider-neutral request/response contracts. Every adapter (Anthropic, OpenAI, Gemini, Mock) speaks these."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from opspilot.core.errors import LLMProviderError

LLMTask = Literal["plan", "synthesize", "judge", "repair"]


class LLMMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class LLMRequest(BaseModel):
    task: LLMTask
    tier: str
    # Operator-written text only, byte-identical for every run of the same workflow step: tiers with `prompt_cache`
    # mark its end as the provider's cache breakpoint. Dates, nonces, ids and all untrusted data belong in `messages`.
    system: str
    messages: list[LLMMessage]
    # Total output budget, model thinking included (adaptive thinking shares max_tokens with the answer); adapters cap
    # it at the tier's catalog max_tokens.
    max_output_tokens: int = Field(default=4096, ge=16, le=64_000)
    json_schema: dict[str, Any] | None = None
    # Routing/tracing metadata (tenant_id, run_id, step_key). Never sent to a provider as content.
    metadata: dict[str, Any] = Field(default_factory=dict)

    def payload_text(self) -> str:
        """Everything a provider would receive as content (used for PII audits and token estimates)."""
        return "\n".join([self.system, *(message.content for message in self.messages)])


class LLMUsage(BaseModel):
    # Every prompt token, however it was served. Providers disagree on this (Anthropic reports uncached tokens only,
    # OpenAI and Gemini report the total), so adapters normalize to the total.
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # Billed at output rates. Anthropic and OpenAI already include thinking in output_tokens (reasoning_tokens
    # stays 0); Gemini reports it separately (thoughts_token_count), as does MockLLM's simulation.
    reasoning_tokens: int = Field(default=0, ge=0)
    # The parts of input_tokens read from, and written to, the provider's prompt cache. Each has its own rate.
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_creation_tokens: int = Field(default=0, ge=0)

    @property
    def billable_output_tokens(self) -> int:
        return self.output_tokens + self.reasoning_tokens

    @property
    def uncached_input_tokens(self) -> int:
        return max(0, self.input_tokens - self.cache_read_tokens - self.cache_creation_tokens)


class LLMResponse(BaseModel):
    text: str
    provider: str
    model: str
    tier: str
    usage: LLMUsage
    latency_ms: float
    cost_usd: float
    stop_reason: str = "end_turn"
    served_by_fallback: bool = False  # provider-side fallback (e.g. Anthropic server-side refusal fallback)
    redactions_applied: int = 0
    service_tier: str | None = None  # the processing tier the provider says it used, when it says


class ModelDeclinedError(LLMProviderError):
    """The provider answered and the answer was a refusal.

    A policy decline, not an outage: another tier may answer, a retry will not. The provider may still bill for it, so
    the response (its usage and cost; never text to show) travels with the error.
    """

    code = "llm_declined"
    retryable = False

    def __init__(self, message: str, *, response: LLMResponse, details: dict[str, object]) -> None:
        super().__init__(message, details=details)
        self.response = response


@runtime_checkable
class LLMClient(Protocol):
    provider: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
