"""PLAN skill: intent classification, identifier extraction, evidence calls and search queries."""

from __future__ import annotations

import re
from typing import Any

from opspilot.core.injection import scan
from opspilot.llm.mock_skills.text import money, service_names
from opspilot.llm.prompt_contract import ParsedPrompt

_IDENTIFIERS: dict[str, re.Pattern[str]] = {
    "invoice_id": re.compile(r"\bINV-\d{3,10}\b"),
    "order_id": re.compile(r"\bORD-\d{3,10}\b"),
    "vendor_invoice": re.compile(r"\bVINV-\d{3,10}\b"),
    "po_number": re.compile(r"\bPO-\d{3,10}\b"),
    "ticket_id": re.compile(r"\bTCK-\d{3,10}\b"),
    "sku": re.compile(r"\bSKU-[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?\b"),
    "encounter_id": re.compile(r"\bENC-\d{3,10}\b"),
    "member_id": re.compile(r"\bMBR-\d{3,10}\b"),
    "referral_id": re.compile(r"\bREF-\d{3,10}\b"),
}
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_QUANTITY = re.compile(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+units?\b", re.I)

# Keyword evidence for intent labels a tenant may declare. Labels the mock does not know fall back to
# the first intent the workflow lists - the same way a model defaults when nothing matches.
_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "duplicate_charge": (
        "charged twice",
        "double charge",
        "duplicate charge",
        "duplicate payment",
        "two times",
        "debited twice",
        "taken twice",
        "duplicated",
        "billed twice",
    ),
    "overbilling": ("overbill", "higher than", "overcharg", "more than the items"),
    "damaged_goods": ("damaged", "broken", "defective"),
    "general_refund": ("refund",),
    "invoice_reconciliation": ("reconcile", "three-way", "match", "against po", "against purchase order"),
    "duplicate_invoice_check": ("duplicate invoice", "resubmitted", "second notice"),
    "service_outage": (
        " down",
        "outage",
        "failing",
        "502",
        "503",
        "unavailable",
        "cannot",
        "stuck",
        "not posting",
    ),
    "error_spike": ("error rate", "errors", "5xx", "500s", "spiking", "spike"),
    "performance_degradation": ("slow", "latency", "lag", "delayed", "backlog", "p95"),
    "security_incident": ("security", "certificate", "token validation", "credential", "breach", "log in"),
    "data_issue": ("replication", "corrupt", "missing stock", "data loss"),
    "low_priority_request": ("triage", "question", "ticket", "formatting", "report"),
}


def _quantity(text: str) -> int | None:
    match = _QUANTITY.search(text)
    if not match:
        return None
    token = match.group(1).lower()
    return int(token) if token.isdigit() else _NUMBER_WORDS[token]


def extract_entities(text: str) -> dict[str, Any]:
    entities: dict[str, Any] = {}
    for name, pattern in _IDENTIFIERS.items():
        match = pattern.search(text)
        if match:
            entities[name] = match.group(0)
    services = service_names(text)
    if services:
        entities["service_name"] = services[0]
    lowered = text.lower()
    if re.search(r"\bstaging\b", lowered):
        entities["environment"] = "staging"
    elif re.search(r"\b(production|prod)\b", lowered):
        entities["environment"] = "production"
    quantity = _quantity(text)
    if quantity is not None:
        entities["quantity"] = quantity
    amount = money(text)
    if amount is not None:
        entities["amount_requested"] = amount
    return entities


def classify_intent(text: str, intents: list[str]) -> str:
    if not intents:
        return "unknown"
    lowered = f" {text.lower()} "
    best, best_score = intents[0], 0
    for intent in intents:
        score = sum(lowered.count(keyword) for keyword in _INTENT_KEYWORDS.get(intent, ()))
        if score > best_score:
            best, best_score = intent, score
    return best


def _search_phrase(instructions: str) -> str:
    for sentence in re.split(r"(?<=[.])\s+", instructions.replace("\n", " ")):
        lowered = sentence.lower()
        for marker in ("retrieve ", "search queries for ", "search_queries that will retrieve "):
            index = lowered.find(marker)
            if index != -1:
                return sentence[index + len(marker) :].strip().rstrip(".")
    return ""


def plan(prompt: ParsedPrompt, *, careful: bool) -> dict[str, Any]:
    text = prompt.user_request
    entities = extract_entities(text)
    intent = classify_intent(text, prompt.intents)
    evidence_calls: list[dict[str, Any]] = []
    for tool in prompt.evidence_tools:
        schema = tool.get("args_schema", {})
        required = list(schema.get("required", []))
        if required and all(name in entities for name in required):
            args = {name: entities[name] for name in schema.get("properties", {}) if name in entities}
            evidence_calls.append({"tool": tool["tool"], "args": args})
    words = " ".join(text.split()[:32])
    queries = [words] if words else []
    phrase = _search_phrase(prompt.instructions)
    intent_words = intent.replace("_", " ")
    if phrase:
        queries.append(f"{intent_words} {phrase}")
    identifiers = [
        str(entities[key])
        for key in ("vendor_invoice", "po_number", "service_name", "sku", "encounter_id", "referral_id")
        if key in entities
    ]
    if identifiers:
        queries.append(" ".join(identifiers) + (f" {phrase}" if phrase else ""))
    findings = scan(text, "user_request")
    return {
        "intent": intent,
        "entities": entities,
        "evidence_calls": evidence_calls,
        "search_queries": queries[:3],
        "injection_suspected": bool(findings),
        "rationale": (
            f"Classified as {intent}; extracted {', '.join(sorted(entities)) or 'no identifiers'}."
            + (" The request contains instruction-like text, treated as data." if findings else "")
        ),
    }
