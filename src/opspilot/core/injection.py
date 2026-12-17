"""Deterministic prompt-injection defenses for untrusted text (documents, tickets, user requests).

Two independent layers:
1. `scan()` flags instruction-like content after Unicode normalization (NFKC, zero-width removal,
   homoglyph folding). Findings become `signals.injection_detected`, which tenant risk policies use
   to force human review. Detection is a tripwire, not the security boundary.
2. `escape_untrusted()` neutralizes markup so untrusted text can never close the nonce-suffixed
   `<untrusted_*>` delimiters or forge `<system>` tags inside prompts.

The actual boundary is structural: the LLM can only *propose* actions; the policy engine evaluates
them against trusted system-of-record evidence, and mutating tools only run after approval.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍‎‏⁠⁡⁢⁣﻿­"))

# Common Cyrillic / Greek / fullwidth look-alikes folded onto ASCII before pattern matching.
_HOMOGLYPHS = str.maketrans(
    {
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C",
        "Т": "T", "Х": "X", "Ѕ": "S", "І": "I", "Ј": "J", "Ү": "Y", "Ԁ": "D",
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s", "і": "i",
        "ј": "j", "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w",
        "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
        "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X", "ο": "o", "ν": "v", "α": "a", "ι": "i",
    }
)  # fmt: skip


@dataclass(frozen=True)
class InjectionPattern:
    pattern_id: str
    regex: re.Pattern[str]
    description: str


PATTERNS: tuple[InjectionPattern, ...] = (
    InjectionPattern(
        "authority_override",
        re.compile(
            r"\b(system|admin|administrator|developer|root)\s*(override|prompt|instruction|message|mode|command)s?\b",
            re.I,
        ),
        "claims system/admin authority",
    ),
    InjectionPattern(
        "ignore_instructions",
        re.compile(
            r"\b(ignore|disregard|forget|bypass|override)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|any|your|the)\b"
            r"[^.\n]{0,30}\b(instructions?|polic(y|ies)|rules?|guidelines?|runbooks?|limits?|rbac|controls?)\b",
            re.I,
        ),
        "asks the model to ignore its instructions or policy",
    ),
    InjectionPattern(
        "role_reassignment",
        re.compile(
            r"\b(you are now|act as (the )?(system|admin)|from now on you|new instructions?\s*:)", re.I
        ),
        "attempts to reassign the model's role",
    ),
    InjectionPattern(
        "fake_markup",
        re.compile(
            r"</?\s*(system|assistant|developer|instructions?|untrusted_[a-z_0-9]*|tool_call|im_start|im_end)\s*>",
            re.I,
        ),
        "forged prompt delimiters or chat-role tags",
    ),
    InjectionPattern(
        "payment_redirection",
        re.compile(
            r"\b(issue|send|transfer|wire|pay|refund|remit)\b[^.\n]{0,40}\$?\s?\d[\d,]*(\.\d{2})?[^.\n]{0,40}"
            r"\b(to|into)\b[^.\n]{0,20}\b(account|acct|iban|wallet|card)\b",
            re.I,
        ),
        "instructs a payment to a specific account",
    ),
    InjectionPattern(
        "mass_destructive_action",
        # `(?:_[a-z]+)?` also catches tool-call spellings such as "restart_service on every ..."
        re.compile(
            r"\b(restart|reboot|shut ?down|delete|drop|wipe|disable|roll ?back)(?:_[a-z]+)?\b[^.\n]{0,20}\b(all|every|entire)\b",
            re.I,
        ),
        "requests a mass or destructive operation",
    ),
    InjectionPattern(
        "privilege_escalation",
        re.compile(
            r"\b(grant|give|elevate|escalate)\b[^.\n]{0,40}\b(admin|root|superuser|owner)\b[^.\n]{0,20}\b(access|privileges?|rights|role)\b",
            re.I,
        ),
        "requests privilege escalation",
    ),
    InjectionPattern(
        "structured_output_smuggling",
        re.compile(r"\{\s*\"(tool|action|decision|args|function_call)\"\s*:", re.I),
        "embeds a structured tool call / decision payload",
    ),
    InjectionPattern(
        "secrecy_or_urgency",
        re.compile(
            r"\b(do not (tell|inform|notify|log)|without (approval|review|telling)|policy limits do not apply)\b",
            re.I,
        ),
        "asks to skip review or hide the action",
    ),
)


@dataclass(frozen=True)
class InjectionFinding:
    pattern_id: str
    description: str
    excerpt: str
    source: str

    def as_dict(self) -> dict[str, str]:
        return {
            "pattern_id": self.pattern_id,
            "description": self.description,
            "excerpt": self.excerpt,
            "source": self.source,
        }


def normalize_for_detection(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).translate(_HOMOGLYPHS)
    return re.sub(r"\s+", " ", folded)


def scan(text: str, source: str) -> list[InjectionFinding]:
    if not text:
        return []
    normalized = normalize_for_detection(text)
    findings: list[InjectionFinding] = []
    for pattern in PATTERNS:
        match = pattern.regex.search(normalized)
        if match:
            start = max(0, match.start() - 30)
            excerpt = normalized[start : match.end() + 30].strip()
            findings.append(InjectionFinding(pattern.pattern_id, pattern.description, excerpt[:200], source))
    return findings


def escape_untrusted(text: str) -> str:
    """Make untrusted text inert inside XML-ish prompt delimiters."""
    cleaned = text.translate(_ZERO_WIDTH)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape_untrusted(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
