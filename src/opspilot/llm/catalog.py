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
    structured_output: bool = False


class Price(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input: float = Field(ge=0)
    output: float = Field(ge=0)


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
                if entry.model not in catalog.pricing:
                    raise ConfigError(f"model catalog: no price for {provider}/{tier} model {entry.model!r}")
        return catalog

    def tiers(self, provider: str) -> list[str]:
        return sorted(self.providers.get(provider, {}))

    def model_for(self, provider: str, tier: str) -> TierModel:
        try:
            return self.providers[provider][tier]
        except KeyError as exc:
            raise ConfigError(f"model catalog has no tier {tier!r} for provider {provider!r}") from exc

    def cost_usd(self, model: str, usage: LLMUsage) -> float:
        price = self.pricing[model]
        return (usage.input_tokens * price.input + usage.billable_output_tokens * price.output) / 1_000_000

    def profile(self, model: str) -> MockProfile:
        try:
            return self.mock_profiles[model]
        except KeyError as exc:
            raise ConfigError(f"no mock latency profile for {model!r}") from exc
