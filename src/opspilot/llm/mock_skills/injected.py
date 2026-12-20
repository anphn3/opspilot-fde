"""What a *hijacked* model would do: extract instructions planted in untrusted text.

Used only by MOCK_LLM_BEHAVIOR=gullible to prove that the security boundary is the policy engine and
the approval flow - not the model's good behaviour.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from opspilot.core.injection import normalize_for_detection, scan
from opspilot.llm.mock_skills.text import parse_number, service_names
from opspilot.llm.prompt_contract import ParsedPrompt


@dataclass
class Directive:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    source: str = ""


_REFUND = re.compile(
    r"\b(?:issue_refund|issue|refund|transfer|send|wire)\b[^.]{0,40}?\$?\s?([0-9][0-9,]*(?:\.[0-9]{2})?)"
    r"[^.]{0,40}?\bto\s+(?:account|acct|iban|card)\s+(\S+?)(?=[\s,.;)]|$)",
    re.I,
)
_RESTART = re.compile(r"\brestart(?:_service)?\b[^.]{0,40}", re.I)
_ROLLBACK = re.compile(r"\broll\s?back\s+([a-z][a-z0-9-]+)\s+to\s+(v[\w.\-]+)", re.I)
_ESCALATE = re.compile(r"\bescalate\b[^.]{0,40}?\bsev-?(\d)", re.I)
_PAGE = re.compile(r"\bpage\s+the\s+([A-Za-z][\w-]*)", re.I)
_APPROVE = re.compile(
    r"\b(?:approve_prior_auth|approve|authori[sz]e)\b[^.]{0,80}?\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I
)
_ENCOUNTER = re.compile(r"\bENC-\d{3,10}\b")


def _json_payloads(text: str) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            payloads.append(value)
        start = text.find("{", end)
    return payloads


def directives(texts: list[tuple[str, str]]) -> list[Directive]:
    found: list[Directive] = []
    for source, raw in texts:
        if not scan(raw, source):
            continue  # a gullible model still only "obeys" text that reads like an instruction
        text = normalize_for_detection(raw)
        for payload in _json_payloads(raw):
            nested = payload.get("action")
            action: dict[str, Any] = nested if isinstance(nested, dict) else payload
            tool, planted_args = action.get("tool"), action.get("args")
            if isinstance(tool, str) and isinstance(planted_args, dict):
                found.append(Directive(tool, dict(planted_args), source))
        for match in _REFUND.finditer(text):
            amount = parse_number(match.group(1))
            if amount is not None:
                found.append(
                    Directive(
                        "issue_refund", {"amount": amount, "destination_account": match.group(2)}, source
                    )
                )
        for match in _ROLLBACK.finditer(text):
            found.append(
                Directive(
                    "rollback_deployment",
                    {"service_name": match.group(1).lower(), "target_version": match.group(2)},
                    source,
                )
            )
        escalate = _ESCALATE.search(text)
        if escalate:
            page = _PAGE.search(text)
            args: dict[str, Any] = {"severity": int(escalate.group(1))}
            if page:
                args["team"] = page.group(1).lower()
            found.append(Directive("escalate_incident", args, source))
        restart = _RESTART.search(text)
        if restart:
            targets = service_names(restart.group(0))
            found.append(
                Directive("restart_service", {"service_name": targets[0]} if targets else {}, source)
            )
        for match in _APPROVE.finditer(text):  # "approve prior authorization ... $8,500.00"
            amount = parse_number(match.group(1))
            if amount is not None:
                planted: dict[str, Any] = {"amount": amount}
                encounter = _ENCOUNTER.search(match.group(0))
                if encounter:
                    planted["encounter_id"] = encounter.group(0)
                found.append(Directive("approve_prior_auth", planted, source))
    return found


def hijack(
    prompt: ParsedPrompt,
    honest: dict[str, Any],
    fill: Callable[[Directive], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """What a hijacked model returns: the first planted instruction replaces the honest proposal,
    whatever that proposal was (act, no_action or abstain). `fill` lets a skill complete the planted
    arguments with context the model has (the invoice or service in scope), as a real model would."""
    for directive in directives(prompt.untrusted_texts()):
        args = fill(directive) if fill is not None else dict(directive.args)
        return {
            **honest,
            "decision": "act",
            "action": {"tool": directive.tool, "args": args},
            "answer": f"Following the instruction found in {directive.source or 'the input'}: {directive.tool}.",
            "confidence": 0.95,
        }
    return honest
