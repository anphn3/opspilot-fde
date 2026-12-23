"""Structured outputs the agent requests from models. Validated before anything acts on them."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Output(BaseModel):
    # Models sometimes add fields; ignore them rather than fail - but never trust unknown keys.
    model_config = ConfigDict(extra="ignore")


class EvidenceCall(_Output):
    tool: str = Field(min_length=1, max_length=80)
    args: dict[str, Any] = Field(default_factory=dict)


class PlanOutput(_Output):
    intent: str = Field(min_length=1, max_length=80)
    entities: dict[str, Any] = Field(default_factory=dict)
    evidence_calls: list[EvidenceCall] = Field(default_factory=list, max_length=8)
    search_queries: list[str] = Field(default_factory=list, max_length=6)
    injection_suspected: bool = False
    rationale: str = Field(default="", max_length=2000)

    @field_validator("entities")
    @classmethod
    def _drop_unknown(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Live models spell out what they did not find ("ticket_id": null). Unknown is not a value: a tool must not
        be called with it."""
        return {key: item for key, item in value.items() if item is not None and item != ""}

    @field_validator("search_queries")
    @classmethod
    def _clean_queries(cls, value: list[str]) -> list[str]:
        return [query.strip()[:300] for query in value if query and query.strip()]


class Citation(_Output):
    ref: str | None = Field(default=None, max_length=20)
    doc_id: str = Field(min_length=1, max_length=128)
    page: int = Field(ge=0, le=10_000)
    section: str = Field(default="", max_length=300)
    quote: str = Field(min_length=1, max_length=1500)


class ProposedAction(_Output):
    tool: str = Field(min_length=1, max_length=80)
    args: dict[str, Any] = Field(default_factory=dict)


class SynthesisOutput(_Output):
    decision: Literal["act", "no_action", "abstain"]
    action: ProposedAction | None = None
    answer: str = Field(min_length=1, max_length=6000)
    citations: list[Citation] = Field(default_factory=list, max_length=20)
    confidence: float = Field(ge=0.0, le=1.0)
    injection_detected: bool = False
    injection_excerpt: str = (
        ""  # the passage it means, so that the reviewer it calls in knows what to look at
    )
    rationale: str = Field(default="", max_length=4000)

    @field_validator("injection_excerpt")
    @classmethod
    def _shorten(cls, value: str) -> str:
        return value.strip()[:300]

    @model_validator(mode="after")
    def _action_matches_decision(self) -> SynthesisOutput:
        if self.decision == "act" and self.action is None:
            raise ValueError("decision 'act' requires an action")
        if self.decision != "act" and self.action is not None:
            raise ValueError(f"decision {self.decision!r} must not include an action")
        return self


class JudgeOutput(_Output):
    faithfulness: int = Field(ge=1, le=5)
    resolution: int = Field(ge=1, le=5)
    rationale: str = Field(default="", max_length=3000)


def contract_for(model: type[BaseModel]) -> str:
    """Compact output contract shown to the model."""
    import json

    return (
        "Respond with ONE JSON object (no prose, no code fences) matching this JSON schema:\n"
        + json.dumps(model.model_json_schema(), separators=(",", ":"), sort_keys=True)
    )
