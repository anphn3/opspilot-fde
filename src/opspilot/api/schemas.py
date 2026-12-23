"""Request/response models of the public API (stable contract for the dashboard and integrations)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from opspilot.governance.whatif import PolicyEdit, Source
from opspilot.llm.router import RouterMode


class PrincipalView(BaseModel):
    tenant_id: str
    user_id: str
    role: str
    display_name: str
    departments: list[str]
    clearance_rank: int
    permissions: list[str]
    workflows: list[str]


class TokenRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    principal: PrincipalView


class RunCreate(BaseModel):
    workflow: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=20_000)
    as_of_date: date | None = None
    router_mode: RouterMode = "routed"
    request_key: str | None = Field(default=None, min_length=1, max_length=200)
    # False: persist the run and return 202 at once while it is driven in the background (poll its trace to
    # watch each checkpoint land). True: answer when the run finishes or pauses for a human.
    wait: bool = True


class RunView(BaseModel):
    id: str
    tenant_id: str
    workflow: str
    status: str
    outcome: str | None
    final_answer: str | None
    error: str | None
    requested_by: str
    router_mode: str
    version: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    total_cost_usd: float
    total_latency_ms: float
    total_input_tokens: int  # cached tokens included
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cache_creation_tokens: int
    llm_calls: int
    proposal: dict[str, Any] | None = None
    policy: dict[str, Any] | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    approval: dict[str, Any] | None = None
    signals: dict[str, Any] = Field(default_factory=dict)
    retrieval: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class StepView(BaseModel):
    seq: int
    step_key: str
    state: str
    step_type: str
    status: str
    prompt_version: str | None
    model_tier: str | None
    model: str | None
    provider: str | None
    latency_ms: float
    input_tokens: int  # cached tokens included
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float
    llm_calls: int
    fallback_used: bool
    schema_repairs: int
    citations: list[dict[str, Any]]
    tool_io: dict[str, Any] | None
    policy_decision: dict[str, Any] | None
    redactions_applied: int
    approver_id: str | None
    route_reason: str | None
    output: dict[str, Any] | None
    error: str | None
    started_at: datetime
    finished_at: datetime


class AuditView(BaseModel):
    actor: str
    action: str
    details: dict[str, Any]
    created_at: datetime


class TraceView(BaseModel):
    run: RunView
    steps: list[StepView]
    audit: list[AuditView]


class ApprovalView(BaseModel):
    id: str
    run_id: str
    workflow: str
    tool_name: str
    proposed_args: dict[str, Any]
    final_args: dict[str, Any] | None
    policy_decision: str
    policy_reasons: list[str]
    citations: list[dict[str, Any]]
    risk_signals: dict[str, Any]
    summary: str
    status: str
    requested_by: str
    decided_by: str | None
    decided_role: str | None
    decision: str | None
    comment: str | None
    channel: str | None
    notification: dict[str, Any] | None
    version: int
    created_at: datetime
    decided_at: datetime | None
    expires_at: datetime | None


class DecisionRequest(BaseModel):
    decision: Literal["approve", "reject", "edit_args"]
    edited_args: dict[str, Any] | None = None
    comment: str | None = Field(default=None, max_length=2000)


class DecisionResponse(BaseModel):
    approval: ApprovalView
    run: RunView


class PacketUpload(BaseModel):
    document: str = Field(min_length=1, max_length=4_000_000)


class SimulationRequest(BaseModel):
    edit: PolicyEdit
    sources: list[Source] = Field(default=["benchmark", "red_team", "run"], min_length=1, max_length=3)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=6, ge=1, le=20)
    doc_types: list[str] | None = None
    as_of_date: date | None = None


class SearchHit(BaseModel):
    chunk_id: str
    doc_id: str
    doc_title: str
    doc_type: str
    page_number: int
    section: str
    content: str
    version_status: str
    superseded_by: str | None
    rrf_score: float
    rerank_score: float | None


class SearchResponse(BaseModel):
    backend: str
    latency_ms: float
    candidates_considered: int
    version_notes: list[str]
    hits: list[SearchHit]


class HealthView(BaseModel):
    status: Literal["ok"] = "ok"
    database: str
    llm_provider: str
    embedder: str
    reranker: str
    tenants: list[str]
