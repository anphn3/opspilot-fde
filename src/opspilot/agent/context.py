"""The run checkpoint: everything needed to resume a run lives in `agent_runs.context` (JSON).

Only redacted data is stored here (PII tokens, never raw values). Retrieved chunk *ids* and their
retrieval annotations are stored, not their text: on resume the text is re-fetched through the RBAC
predicate, so a principal whose access was revoked mid-run cannot receive the content.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class RequestInfo(BaseModel):
    text: str  # redacted
    as_of_date: str
    nonce: str
    redactions: int = 0


class RetrievedRef(BaseModel):
    chunk_id: str
    doc_id: str
    page: int
    section: str
    version_status: str = "unversioned"
    superseded_by: str | None = None
    pinned_by: str | None = None
    rrf: float = 0.0
    rerank: float | None = None
    flagged: bool = False  # its title, heading or text tripped the prompt-injection tripwire


class RetrievalState(BaseModel):
    queries: list[str]
    backend: str
    candidates_considered: int
    latency_ms: float
    chunks: list[RetrievedRef]
    notes: list[str] = Field(default_factory=list)
    policy_conflict: bool = False
    superseded_retrieved: int = 0
    pinned: list[str] = Field(default_factory=list)


class EvidenceEntry(BaseModel):
    step_key: str
    tool: str
    args: dict[str, Any]
    ok: bool
    output: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    not_found: bool = False
    source: str = "plan"  # plan | chained
    latency_ms: float = 0.0
    attempts: int = 0


class Signals(BaseModel):
    injection_detected: bool = False
    findings: list[dict[str, str]] = Field(default_factory=list)
    pii_redactions: int = 0

    def add_findings(self, findings: list[dict[str, str]]) -> None:
        for finding in findings:
            if finding not in self.findings:
                self.findings.append(finding)
        self.injection_detected = self.injection_detected or bool(findings)


class Totals(BaseModel):
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    llm_latency_ms: float = 0.0
    tool_latency_ms: float = 0.0
    retrieval_latency_ms: float = 0.0

    @property
    def latency_ms(self) -> float:
        return self.llm_latency_ms + self.tool_latency_ms + self.retrieval_latency_ms


class ApprovalInfo(BaseModel):
    approval_id: str
    status: str = "pending"
    decision: str | None = None
    decided_by: str | None = None
    final_args: dict[str, Any] | None = None  # redacted
    comment: str | None = None


class RunContext(BaseModel):
    request: RequestInfo
    principal: dict[str, Any]
    workflow: str
    router_mode: str = "routed"
    system_prompt_version: str = ""
    plan: dict[str, Any] | None = None
    retrieval: RetrievalState | None = None
    evidence_queue: list[dict[str, Any]] = Field(default_factory=list)
    evidence: list[EvidenceEntry] = Field(default_factory=list)
    signals: Signals = Field(default_factory=Signals)
    proposal: dict[str, Any] | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    citations_invalid: int = 0
    arg_repairs: int = 0
    policy: dict[str, Any] | None = None
    approval: ApprovalInfo | None = None
    commit: dict[str, Any] | None = None
    commit_error: str | None = None
    outcome: str | None = None
    totals: Totals = Field(default_factory=Totals)

    def evidence_by_tool(self) -> dict[str, dict[str, Any]]:
        """Latest successful output per tool (redacted) plus error stubs for failed lookups."""
        records: dict[str, dict[str, Any]] = {}
        for entry in self.evidence:
            if entry.ok and entry.output is not None:
                records[entry.tool] = entry.output
            elif entry.tool not in records:
                records[entry.tool] = {
                    "error": entry.error_code or "error",
                    "message": entry.error or "",
                    "args": entry.args,
                }
        return records

    def called_signatures(self) -> set[str]:
        return {f"{entry.tool}:{sorted(entry.args.items())}" for entry in self.evidence}
