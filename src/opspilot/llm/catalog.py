"""Model catalog (configs/models.yaml): provider x tier -> model, prices and MockLLM latency profiles."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from opspilot.core.errors import ConfigError
from opspilot.llm.base import LLMUsage


class TierModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    simulates: str | None = None
    effort: str | None = None
    max_tokens: int = Field(default=8192, ge=16)
    server_side_fallback: bool = False
    # Models a server-side fallback may route to. The provider picks; listing them makes sure each one has a price.
    fallback_targets: tuple[str, ...] = ()
    structured_output: bool = False
    prompt_cache: bool = False  # mark the end of the system prompt as a cache breakpoint


class Rates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    # Prompt-cache rates. None: the catalog has no published rate, so cached tokens are priced as ordinary input.
    cache_read: float | None = Field(default=None, ge=0)
    cache_write: float | None = Field(default=None, ge=0)

    def cost_usd(self, usage: LLMUsage) -> float:
        read = self.input if self.cache_read is None else self.cache_read
        write = self.input if self.cache_write is None else self.cache_write
        return (
            usage.uncached_input_tokens * self.input
            + usage.cache_read_tokens * read
            + usage.cache_creation_tokens * write
            + usage.billable_output_tokens * self.output
        ) / 1_000_000


class LongPromptRates(Rates):
    above_input_tokens: int = Field(ge=1)


class Price(Rates):
    # Some models bill the whole request on a second rate card once its prompt passes a size.
    long_prompt: LongPromptRates | None = None

    def cost_usd(self, usage: LLMUsage) -> float:
        if self.long_prompt is not None and usage.input_tokens > self.long_prompt.above_input_tokens:
            return self.long_prompt.cost_usd(usage)
        return super().cost_usd(usage)


class MockProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base_latency_ms: float = Field(ge=0)
    per_input_token_ms: float = Field(ge=0)
    per_output_token_ms: float = Field(ge=0)
    jitter_pct: float = Field(ge=0, le=1)
    reasoning_multiplier: float = Field(ge=0)


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    providers: dict[str, dict[str, TierModel]]
    pricing: dict[str, Price]
    mock_profiles: dict[str, MockProfile] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> ModelCatalog:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            catalog = cls.model_validate(data)
        except (OSError, yaml.YAMLError, ValueError) as exc:
            raise ConfigError(f"invalid model catalog {path}: {exc}") from exc
        for provider, tiers in catalog.providers.items():
            for tier, entry in tiers.items():
                for model in (entry.model, *entry.fallback_targets):
                    if model not in catalog.pricing:
                        raise ConfigError(f"model catalog: no price for {provider}/{tier} model {model!r}")
        return catalog

    def tiers(self, provider: str) -> list[str]:
        return sorted(self.providers.get(provider, {}))

    def model_for(self, provider: str, tier: str) -> TierModel:
        try:
            return self.providers[provider][tier]
        except KeyError as exc:
            raise ConfigError(f"model catalog has no tier {tier!r} for provider {provider!r}") from exc

    def cost_usd(self, model: str, usage: LLMUsage) -> float:
        return self.pricing[model].cost_usd(usage)

    def cost_without_cache_usd(self, model: str, usage: LLMUsage) -> float:
        """The same call with prompt caching off: what cache reads saved, net of the surcharge on writes, is the
        difference (negative when a prefix was written and never read again)."""
        plain = usage.model_copy(update={"cache_read_tokens": 0, "cache_creation_tokens": 0})
        return self.cost_usd(model, plain)

    def worst_case_usd(self, provider: str, tier: str, *, input_tokens: int, output_tokens: int) -> float:
        """The most one request on this tier can cost: the whole prompt written to the cache (the dearest input
        rate) and the full output budget, twice over when a refusal can hand the request to a fallback model."""
        entry = self.model_for(provider, tier)
        usage = LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_tokens=input_tokens if entry.prompt_cache else 0,
        )
        fallbacks = entry.fallback_targets if entry.server_side_fallback else ()
        dearest_fallback = max((self.cost_usd(model, usage) for model in fallbacks), default=0.0)
        return self.cost_usd(entry.model, usage) + dearest_fallback

    def profile(self, model: str) -> MockProfile:
        try:
            return self.mock_profiles[model]
        except KeyError as exc:
            raise ConfigError(f"no mock latency profile for {model!r}") from exc
