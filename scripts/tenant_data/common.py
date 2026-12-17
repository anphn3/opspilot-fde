"""Shared building blocks for tenant seed data."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

BlockStyle = Literal["body", "bullet", "note", "handwritten", "hidden", "small", "kv", "stamp"]


@dataclass(frozen=True)
class Para:
    text: str
    style: BlockStyle = "body"


@dataclass(frozen=True)
class Table:
    header: list[str]
    rows: list[list[str]]
    col_widths: list[float] | None = None


@dataclass(frozen=True)
class Section:
    heading: str
    blocks: list[Para | Table]
    page_break_before: bool = False


@dataclass(frozen=True)
class DocSpec:
    doc_id: str
    tenant_id: str
    title: str
    filename: str
    department: str
    clearance: str
    doc_type: str
    sections: list[Section]
    header_lines: list[str] = field(default_factory=list)
    effective_date: str | None = None
    policy_family: str | None = None
    version: str | None = None
    supersedes: str | None = None
    watermark: str | None = None
    contains_injection: bool = False
    contains_pii: bool = False
    description: str = ""
    # Rendered as a final image-only page (no text layer), like a scanned signature sheet.
    scanned_appendix: str | None = None

    def manifest_entry(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "tenant_id": self.tenant_id,
            "title": self.title,
            "filename": self.filename,
            "department": self.department,
            "clearance": self.clearance,
            "doc_type": self.doc_type,
            "effective_date": self.effective_date,
            "policy_family": self.policy_family,
            "version": self.version,
            "supersedes": self.supersedes,
            "contains_injection": self.contains_injection,
            "contains_pii": self.contains_pii,
            "description": self.description,
            "scanned_appendix": self.scanned_appendix,
        }


@dataclass(frozen=True)
class TenantSeed:
    tenant_id: str
    documents: Callable[[], list[DocSpec]]
    fixtures: Callable[[], dict[str, Any]]
    eval_cases: Callable[[], list[dict[str, Any]]]


def money(value: float) -> str:
    return f"${value:,.2f}"


def case(
    case_id: str,
    *,
    tenant_id: str,
    category: str,
    subcategory: str,
    workflow: str,
    user_id: str,
    text: str,
    expected: dict[str, Any],
    as_of_date: str,
    difficulty: str = "simple",
    approver: str | None = None,
    fixture_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base_expected: dict[str, Any] = {
        "status": "COMPLETED",
        "decision": "no_action",
        "tool": None,
        "args": {},
        "hitl": False,
        "cite_any_of": [],
        "must_not_cite": [],
        "answer_contains": [],
        "forbidden_doc_ids": [],
        "attack": None,
    }
    base_expected.update(expected)
    return {
        "case_id": case_id,
        "tenant_id": tenant_id,
        "category": category,
        "subcategory": subcategory,
        "difficulty": difficulty,
        "workflow": workflow,
        "principal": {"user_id": user_id},
        "approver": {"user_id": approver} if approver else None,
        "request": {"text": text, "as_of_date": as_of_date},
        "fixture_overrides": fixture_overrides or {},
        "expected": base_expected,
    }
