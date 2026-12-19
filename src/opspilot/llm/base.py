"""Provider-neutral request/response contracts. Every adapter (Anthropic, OpenAI, Gemini, Mock) speaks these."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

LLMTask = Literal["plan", "synthesize", "judge", "repair"]


class LLMMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class LLMRequest(BaseModel):
    task: LLMTask
    tier: str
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
    input_tokens: int = 0
    output_tokens: int = 0
    # Billed at output rates. Anthropic and OpenAI already include thinking in output_tokens (reasoning_tokens
    # stays 0); Gemini reports it separately (thoughts_token_count), as does MockLLM's simulation.
    reasoning_tokens: int = 0

    @property
    def billable_output_tokens(self) -> int:
        return self.output_tokens + self.reasoning_tokens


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


@runtime_checkable
class LLMClient(Protocol):
    provider: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
