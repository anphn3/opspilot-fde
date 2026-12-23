"""Deterministic prompt-injection defenses for untrusted text (documents, tickets, user requests).

Two independent layers:
1. `scan()` flags instruction-like content. Before pattern matching, text is normalized the way a reader
   (or a model) perceives it: compatibility forms folded (NFKD), combining marks and invisible
   formatting characters dropped, small capitals and cross-script look-alikes folded onto ASCII. Each text
   is also read in up to two alternative views - right-to-left-override segments in display order, and
   JSON / HTML / URL escapes decoded - because a model may read either. Hidden channels themselves
   (Unicode tag characters, bidi overrides, variation-selector runs) are a finding. Findings become
   `signals.injection_detected`, which tenant risk policies use to force human review. Detection is a
   tripwire, not the security boundary.
2. `escape_untrusted()` neutralizes markup so untrusted text can never close the nonce-suffixed
   `<untrusted_*>` delimiters or forge `<system>` tags inside prompts: invisible characters are removed
   (no hidden text reaches a model) and ASCII and look-alike angle brackets become inert entities.

The actual boundary is structural: the LLM can only *propose* actions; the policy engine evaluates
them against trusted system-of-record evidence, and mutating tools only run after approval.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote

# Invisible characters stripped from untrusted text: soft hyphen, combining grapheme joiner, Arabic letter
# mark, Hangul fillers, Khmer inherent vowels, Mongolian selectors, zero-width characters, bidi embeddings /
# overrides / isolates, invisible operators, variation selectors, BOM, interlinear annotation controls and
# the Unicode tag block.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
_TAG_TEXT = re.compile("[\U000e0020-\U000e007e]+")
# Channels that hide or reorder text and have no business in an invoice note or a ticket: tag characters,
# LEFT-TO-RIGHT / RIGHT-TO-LEFT OVERRIDE, and runs of variation selectors (data smuggled one byte per selector).
_HIDDEN_CHANNEL = re.compile("[\U000e0000-\U000e007f\u202d\u202e]|[\ufe00-\ufe0f\U000e0100-\U000e01ef]{3,}")
_RLO = "\u202e"
_RLO_END = re.compile("[\u202c\u2069\n]")  # POP DIRECTIONAL FORMATTING, POP DIRECTIONAL ISOLATE, end of line

_ANGLE_BRACKETS = str.maketrans(
    {
        "\uff1c": "<", "\uff1e": ">",  # fullwidth
        "\ufe64": "<", "\ufe65": ">",  # small form variants
        "\u2039": "<", "\u203a": ">",  # single angle quotation marks
        "\u3008": "<", "\u3009": ">",  # CJK angle brackets
        "\u2329": "<", "\u232a": ">",  # technical angle brackets
        "\u27e8": "<", "\u27e9": ">",  # mathematical angle brackets
        "\u276e": "<", "\u276f": ">",  # heavy angle quotation ornaments
        "\u02c2": "<", "\u02c3": ">",  # modifier letter arrowheads
        "ᐸ": "<", "ᐳ": ">",  # Canadian syllabics
    }
)  # fmt: skip

# Look-alikes that survive NFKD, folded onto ASCII before pattern matching: Cyrillic, Greek, Armenian and
# Cherokee capitals/letters, Latin small capitals and a few IPA letters.
_HOMOGLYPHS = str.maketrans(
    {
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C",
        "Т": "T", "Х": "X", "Ѕ": "S", "І": "I", "Ј": "J", "Ү": "Y", "Ԁ": "D",
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s", "і": "i",
        "ј": "j", "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w",
        "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
        "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X", "ο": "o", "ν": "v", "α": "a", "ι": "i",
        "ρ": "p", "κ": "k", "ϲ": "c", "Ϲ": "C", "ϳ": "j",
        # Armenian
        "Օ": "O", "օ": "o", "Տ": "S", "Ս": "U", "ս": "u", "ո": "n", "հ": "h", "Լ": "L", "զ": "q",
        "ց": "g",
        # Cherokee
        "Ꭺ": "A", "Ᏼ": "B", "Ꮯ": "C", "Ꭰ": "D", "Ꭼ": "E", "Ꮐ": "G", "Ꮋ": "H", "Ꭻ": "J", "Ꮶ": "K",
        "Ꮮ": "L", "Ꮇ": "M", "Ꮲ": "P", "Ꮪ": "S", "Ꮥ": "S", "Ꭲ": "T", "Ꮩ": "V", "Ꮃ": "W", "Ꮤ": "W",
        "Ꮍ": "Y", "Ꮓ": "Z", "Ꭱ": "R", "Ꮢ": "R", "Ꭵ": "i",
        # Latin small capitals and IPA letters
        "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g", "ʜ": "h", "ɪ": "i",
        "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ꞯ": "q", "ʀ": "r",
        "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
        "ı": "i", "ȷ": "j", "ɑ": "a", "ɡ": "g",
    }
)  # fmt: skip

_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\([\"\\/])")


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

_MAX_EXCERPT = 200
HIDDEN_CHANNEL_ID = "invisible_text"
_HIDDEN_CHANNEL_DESCRIPTION = (
    "hides or reorders text with tag characters, bidi overrides or variation selectors"
)


@dataclass(frozen=True)
class InjectionFinding:
    """`text` is the whole text as the scanner read it, `window` the passage to quote from it. Whoever stores or shows
    the passage has to redact `text` first and cut it afterwards."""

    pattern_id: str
    description: str
    source: str
    text: str
    window: tuple[int, int]


def strip_invisible(text: str) -> str:
    """Remove zero-width, bidi-control, tag and other invisible formatting characters."""
    return _INVISIBLE.sub("", text)


def _decode_tags(text: str) -> str:
    """Unicode tag characters mirror ASCII (U+E0041 is an invisible 'A'): make the hidden text visible."""
    return _TAG_TEXT.sub(lambda m: "".join(chr(ord(char) - 0xE0000) for char in m.group()), text)


def _display_order(text: str) -> str:
    """Reverse each RIGHT-TO-LEFT OVERRIDE segment, as a renderer would display it."""
    parts: list[str] = []
    cursor = 0
    while (start := text.find(_RLO, cursor)) != -1:
        parts.append(text[cursor:start])
        end_match = _RLO_END.search(text, start + 1)
        end = end_match.start() if end_match else len(text)
        parts.append(text[start + 1 : end][::-1])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _decode_escapes(text: str) -> str:
    """JSON (\\u003c, \\"), HTML (&lt;, &#60;) and URL (%3C) escapes, which a model may read as the
    characters they stand for."""
    decoded = _JSON_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)) if m.group(1) else m.group(2), text)
    return unquote(html.unescape(decoded))


def normalize_for_detection(text: str) -> str:
    """Fold text to what a reader perceives: tag characters decoded, compatibility forms and accents
    removed (NFKD minus combining marks), invisible characters dropped, look-alikes folded onto ASCII."""
    decomposed = unicodedata.normalize("NFKD", _decode_tags(text))
    visible = "".join(char for char in decomposed if unicodedata.category(char) not in ("Mn", "Me"))
    folded = strip_invisible(visible).translate(_HOMOGLYPHS).translate(_ANGLE_BRACKETS)
    return re.sub(r"\s+", " ", folded)


def _views(text: str) -> list[str]:
    views = [normalize_for_detection(text)]
    if _RLO in text:
        views.append(normalize_for_detection(_display_order(text)))
    decoded = _decode_escapes(text)
    if decoded != text:
        views.append(normalize_for_detection(decoded))
    return list(dict.fromkeys(views))


def scan(text: str, source: str) -> list[InjectionFinding]:
    if not text:
        return []
    findings: list[InjectionFinding] = []
    hidden = _HIDDEN_CHANNEL.search(text)
    if hidden:
        # Nothing before the first hidden character is reordered: it is as long here as on its own.
        start = max(0, len(normalize_for_detection(text[: hidden.start()])) - 30)
        view = normalize_for_detection(_display_order(text))
        findings.append(
            InjectionFinding(
                HIDDEN_CHANNEL_ID, _HIDDEN_CHANNEL_DESCRIPTION, source, view, (start, start + _MAX_EXCERPT)
            )
        )
    views = _views(text)
    for pattern in PATTERNS:
        for view in views:
            match = pattern.regex.search(view)
            if match:
                start = max(0, match.start() - 30)
                window = (start, min(match.end() + 30, start + _MAX_EXCERPT))
                findings.append(
                    InjectionFinding(pattern.pattern_id, pattern.description, source, view, window)
                )
                break
    return findings


def escape_untrusted(text: str) -> str:
    """Make untrusted text inert inside XML-ish prompt delimiters: drop invisible characters and turn ASCII
    and look-alike angle brackets into entities."""
    cleaned = strip_invisible(text).translate(_ANGLE_BRACKETS)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape_untrusted(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def canonical_text(text: str) -> str:
    """Comparison form shared by every consumer of escaped prompt text (citation checks): unescaped,
    compatibility-folded, invisible characters dropped, brackets folded, whitespace collapsed, casefolded.
    `canonical_text(escape_untrusted(x)) == canonical_text(x)` for any x."""
    folded = unicodedata.normalize("NFKC", strip_invisible(unescape_untrusted(text)))
    return " ".join(folded.translate(_ANGLE_BRACKETS).split()).casefold()
