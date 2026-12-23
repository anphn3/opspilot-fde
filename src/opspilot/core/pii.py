"""Reversible PII redaction: detect -> tokenize -> encrypted vault -> detokenize at authorized sinks.

Tokens are deterministic per (tenant, entity type, value): `[[PII:BANK_ACCOUNT:3f9a2c1b0d4e]]`. The
same account number therefore maps to the same token across a run, so the model can still reason
("the destination differs from the account on file") without ever seeing the raw value. Raw values
live only in the `pii_vault` table, Fernet-encrypted, and are restored only by trusted internal
layers: the tool executor right before calling a connector, the policy engine, and the audit view
for principals holding the `reveal_pii` permission.

Detection runs on a canonical *view* of the text - compatibility forms folded (fullwidth digits and at signs),
Unicode dashes and spaces made ASCII, invisible characters (soft hyphens, zero-width spaces, bidi marks)
dropped - with an offset map back to the original. Messy sources (word-processor autocorrect, PDF line
breaking, copy-paste) and deliberate obfuscation therefore cannot split a value so that part of it slips
past the detector: the whole original span is replaced, and the token is derived from the canonical value,
so an SSN written with non-breaking hyphens (U+2011) gets the same token as `512-48-7731`.

Names have no pattern. They are found by the record field they stand in (`personal_fields` in the tenant's YAML) or by
a label in front of them, and `mask_known_names` then finds them wherever else a payload, or the record itself, spells
them out. A name that only ever appears in running text is not recognised.

A value is recognised by what surrounds it, so a text is redacted before it is cut, never after: see `redact_text`.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import select

from opspilot.core.config import PIISpec, PIIType
from opspilot.core.db import Database
from opspilot.core.jsonutil import new_id, string_leaves
from opspilot.core.models import PIIVaultEntry

TOKEN_PATTERN = re.compile(r"\[\[PII:([A-Z_]+):([0-9a-f]{12})\]\]")

_SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
# The usual groupings (4-4-4-4, 4-4-4-4-3, 4-6-5, 4-6-4) at every position: a quantity or a date printed right before a
# card number runs into it, and the digits together are no card.
_CARD_LAYOUT = re.compile(
    r"(?<!\d)(?=(\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}(?:[ -]\d{3})?(?!\d)|\d{4}[ -]\d{6}[ -]\d{4,5}(?!\d)|\d{13,19}(?!\d)))"
)
# Amex, Diners, JCB, Visa, Mastercard, Discover, UnionPay; Mir and Mastercard's 2-series; RuPay; Troy. One in ten rows
# of numbers passes the checksum: "2023 2024 2025 2026" does, and no card starts like a year.
_CARD_ISSUER = re.compile(r"[3-6]|2[2-7]|8[12]|9792")
_IBAN = re.compile(r"\b([A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?)\b")
_BANK_CONTEXT = re.compile(
    r"(?i)\b(?:account|acct|a/c|routing|aba)\b(?:\s*(?:no\.?|number|num|#))?\s*[:#]?\s*((?:\d[ -]?){5,16}\d)(?![\d])"
)
_NANP_PHONE = re.compile(r"(?<![\w+])(?:\+?1[\s.-]?)?\(?[2-9]\d{2}\)?[\s.-]?[2-9]\d{2}[\s.-]\d{4}(?!\w)")
_INTL_PHONE = re.compile(r"(?<![\w+])\+[2-9]\d{0,2}[\s.-]?\d{1,4}(?:[\s.-]\d{2,4}){2,4}(?!\w)")
_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![\w-])")

# Lower number = higher priority when spans overlap.
_PRIORITY: dict[PIIType, int] = {
    PIIType.SSN: 0,
    PIIType.IBAN: 1,
    PIIType.CREDIT_CARD: 2,
    PIIType.EMAIL: 3,
    PIIType.BANK_ACCOUNT: 4,
    PIIType.PHONE: 5,
    PIIType.NAME: 6,
}


# SHA-256 digests and UUIDs. One in a few hundred digests holds a run of digits that passes for a card number, and a
# digest with a token in it is no evidence of anything.
_MACHINE_ID = re.compile(
    r"(?<![0-9A-Za-z])(?:[0-9a-f]{64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?![0-9A-Za-z])"
)
# A name after a label that announces one ("Patient: Maya L. Thompson"). Names in running text have no pattern.
_NAME_WORD = r"(?:[A-Z][\w'’.-]*|d[aeiou]s?|del|la|v[ao]n|der|bin|al)"
_LABELLED_NAME = re.compile(
    r"\b(?i:patient(?:[ ]name)?|member[ ]name|name[ ]on[ ]record)[ ]*[:=][ ]*"
    rf"([A-Z][\w'’.-]*(?:[ ]{_NAME_WORD}){{0,3}}[ ][A-Z][\w'’-]+)"
)


def luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def iban_valid(candidate: str) -> bool:
    compact = candidate.replace(" ", "")
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(char, 36)) for char in rearranged)
    return int(numeric) % 97 == 1


_DASHES = frozenset("\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d")


@lru_cache(maxsize=4096)
def _fold_char(char: str) -> str:
    """Canonical spelling of one non-ASCII character for detection ('' for invisible characters)."""
    if char in _DASHES:
        return "-"
    category = unicodedata.category(char)
    if category in ("Cf", "Mn", "Me"):  # soft hyphen, zero-width characters, bidi marks, combining marks
        return ""
    if category == "Zs":
        return " "
    folded = unicodedata.normalize("NFKC", char)
    return "".join(c for c in folded if unicodedata.category(c) not in ("Cf", "Mn", "Me"))


def detection_view(text: str) -> tuple[str, list[int] | None]:
    """(canonical text, offsets) where offsets[i] is the index in `text` of view character i. ASCII text is
    its own view (offsets None): the common case costs nothing."""
    if text.isascii():
        return text, None
    pieces: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(text):
        folded = char if char < "\x80" else _fold_char(char)
        pieces.append(folded)
        offsets.extend([index] * len(folded))
    return "".join(pieces), offsets


@dataclass(frozen=True)
class Detection:
    entity_type: PIIType
    start: int  # span in the original text
    end: int
    value: str  # the original spelling (what the vault stores and detokenization restores)
    canonical: str = ""  # the canonical spelling (what the token is derived from)

    def __post_init__(self) -> None:
        if not self.canonical:
            object.__setattr__(self, "canonical", self.value)


@dataclass(frozen=True)
class RedactionResult:
    text: str
    entities: tuple[tuple[str, PIIType, str], ...]  # (token, type, raw value)

    @property
    def count(self) -> int:
        return len(self.entities)


class PIIDetector:
    def __init__(self, spec: PIISpec) -> None:
        self._enabled = set(spec.detectors)
        self._corporate = {domain.lower() for domain in spec.corporate_email_domains}

    def detect(self, text: str) -> list[Detection]:
        view, offsets = detection_view(text)
        found = self._detect_view(view)
        if offsets is None:
            return found
        mapped: list[Detection] = []
        for detection in found:
            start, end = offsets[detection.start], offsets[detection.end - 1] + 1
            mapped.append(Detection(detection.entity_type, start, end, text[start:end], detection.value))
        return mapped

    def _detect_view(self, text: str) -> list[Detection]:
        protected = [
            (m.start(), m.end()) for known in (TOKEN_PATTERN, _MACHINE_ID) for m in known.finditer(text)
        ]
        candidates: list[Detection] = []
        enabled = self._enabled
        if PIIType.SSN in enabled:
            candidates += [Detection(PIIType.SSN, m.start(), m.end(), m.group()) for m in _SSN.finditer(text)]
        if PIIType.IBAN in enabled:
            for m in _IBAN.finditer(text):
                if iban_valid(m.group(1)):
                    candidates.append(Detection(PIIType.IBAN, m.start(1), m.end(1), m.group(1)))
        if PIIType.CREDIT_CARD in enabled:
            spans = {m.span() for m in _CARD.finditer(text)} | {
                m.span(1) for m in _CARD_LAYOUT.finditer(text)
            }
            for start, end in spans:
                digits = re.sub(r"\D", "", text[start:end])
                if 13 <= len(digits) <= 19 and _CARD_ISSUER.match(digits) and luhn_valid(digits):
                    candidates.append(Detection(PIIType.CREDIT_CARD, start, end, text[start:end]))
        if PIIType.EMAIL in enabled:
            for m in _EMAIL.finditer(text):
                domain = m.group(1).lower()
                if domain in self._corporate or any(domain.endswith("." + c) for c in self._corporate):
                    continue
                candidates.append(Detection(PIIType.EMAIL, m.start(), m.end(), m.group()))
        if PIIType.BANK_ACCOUNT in enabled:
            for m in _BANK_CONTEXT.finditer(text):
                digits = re.sub(r"\D", "", m.group(1))
                if 6 <= len(digits) <= 17:
                    candidates.append(Detection(PIIType.BANK_ACCOUNT, m.start(1), m.end(1), m.group(1)))
        if PIIType.PHONE in enabled:
            for pattern in (_NANP_PHONE, _INTL_PHONE):
                candidates += [
                    Detection(PIIType.PHONE, m.start(), m.end(), m.group()) for m in pattern.finditer(text)
                ]
        if PIIType.NAME in enabled:
            candidates += [
                Detection(PIIType.NAME, m.start(1), m.end(1), m.group(1))
                for m in _LABELLED_NAME.finditer(text)
            ]

        candidates.sort(key=lambda d: (_PRIORITY[d.entity_type], -(d.end - d.start), d.start))
        accepted: list[Detection] = []
        taken = list(protected)
        for detection in candidates:
            if any(detection.start < end and start < detection.end for start, end in taken):
                continue
            accepted.append(detection)
            taken.append((detection.start, detection.end))
        return sorted(accepted, key=lambda d: d.start)


def _normalize(entity_type: PIIType, value: str) -> str:
    if entity_type == PIIType.EMAIL:
        return value.strip().lower()
    if entity_type == PIIType.IBAN:
        return value.replace(" ", "").upper()
    if entity_type == PIIType.NAME:
        return " ".join(value.split()).casefold()
    # SSN, card, bank account and phone numbers: formatting-insensitive (digits only)
    return re.sub(r"\D", "", value)


class PIIVault:
    """Encrypted token store. It does not authorize callers - only trusted sinks hold a reference."""

    def __init__(self, db: Database, fernet_key: bytes) -> None:
        self._db = db
        self._fernet = Fernet(fernet_key)
        self._token_key = hashlib.sha256(b"opspilot-token-key:" + fernet_key).digest()

    def token_for(self, tenant_id: str, entity_type: PIIType, value: str) -> str:
        message = f"{tenant_id}|{entity_type.value}|{_normalize(entity_type, value)}".encode()
        digest = hmac.new(self._token_key, message, hashlib.sha256).hexdigest()[:12]
        return f"[[PII:{entity_type.value}:{digest}]]"

    async def store(self, tenant_id: str, entries: Iterable[tuple[str, PIIType, str]]) -> None:
        rows: dict[str, tuple[PIIType, str]] = {}
        for token, etype, value in entries:
            rows.setdefault(
                token, (etype, value)
            )  # the first spelling is the one restored, here as across calls
        if not rows:
            return
        async with self._db.session() as session:
            existing = set(
                (
                    await session.execute(
                        select(PIIVaultEntry.token).where(
                            PIIVaultEntry.tenant_id == tenant_id, PIIVaultEntry.token.in_(list(rows))
                        )
                    )
                ).scalars()
            )
            for token, (etype, value) in rows.items():
                if token in existing:
                    continue
                session.add(
                    PIIVaultEntry(
                        id=new_id(),
                        tenant_id=tenant_id,
                        token=token,
                        entity_type=etype.value,
                        ciphertext=self._fernet.encrypt(value.encode()).decode(),
                    )
                )

    async def resolve(self, tenant_id: str, tokens: Iterable[str]) -> dict[str, str]:
        wanted = sorted(set(tokens))
        if not wanted:
            return {}
        async with self._db.read_session() as session:
            rows = (
                await session.execute(
                    select(PIIVaultEntry.token, PIIVaultEntry.ciphertext).where(
                        PIIVaultEntry.tenant_id == tenant_id, PIIVaultEntry.token.in_(wanted)
                    )
                )
            ).all()
        return {token: self._fernet.decrypt(ciphertext.encode()).decode() for token, ciphertext in rows}

    async def detokenize_text(self, tenant_id: str, text: str) -> str:
        tokens = {m.group(0) for m in TOKEN_PATTERN.finditer(text)}
        if not tokens:
            return text
        mapping = await self.resolve(tenant_id, tokens)
        return TOKEN_PATTERN.sub(lambda m: mapping.get(m.group(0), m.group(0)), text)

    async def detokenize_obj(self, tenant_id: str, value: Any) -> Any:
        tokens = tokens_in(value)
        if not tokens:
            return value
        mapping = await self.resolve(tenant_id, tokens)
        return _map_strings(
            value, lambda text: TOKEN_PATTERN.sub(lambda m: mapping.get(m.group(0), m.group(0)), text)
        )


def tokens_in(value: Any) -> set[str]:
    return {m.group(0) for _, text in string_leaves(value) for m in TOKEN_PATTERN.finditer(text)}


def _map_strings(value: Any, change: Callable[[str], str]) -> Any:
    """`value` with every non-empty string changed, in the order of `string_leaves`."""
    if isinstance(value, str):
        return change(value) if value else value
    if isinstance(value, dict):
        return {key: _map_strings(item, change) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_map_strings(item, change) for item in value]
    return value


class PIIRedactor:
    def __init__(self, vault: PIIVault) -> None:
        self._vault = vault

    @property
    def vault(self) -> PIIVault:
        return self._vault

    def _redact_pure(
        self, tenant_id: str, spec: PIISpec, text: str, window: tuple[int, int] | None = None
    ) -> RedactionResult:
        detections = PIIDetector(spec).detect(text)
        cursor, stop = window or (0, len(text))
        if window is not None:
            for known in TOKEN_PATTERN.finditer(text):
                cursor = known.start() if known.start() < cursor < known.end() else cursor
                stop = known.end() if known.start() < stop < known.end() else stop
            detections = [item for item in detections if item.start < stop and cursor < item.end]
        pieces: list[str] = []
        entities: list[tuple[str, PIIType, str]] = []
        for detection in detections:
            token = self._vault.token_for(tenant_id, detection.entity_type, detection.canonical)
            pieces.append(text[cursor : detection.start])
            pieces.append(token)
            cursor = detection.end
            entities.append((token, detection.entity_type, detection.value))
        pieces.append(text[cursor:stop])
        return RedactionResult(text="".join(pieces), entities=tuple(entities))

    async def redact_text(
        self, tenant_id: str, spec: PIISpec, text: str, window: tuple[int, int] | None = None
    ) -> RedactionResult:
        """`text`, or the part of it between the offsets in `window`, with tokens for the personal data in it.

        Values are looked for in all of `text` either way: half an account number, or a whole one without the word
        "account" in front of it, looks like any other number."""
        result = self._redact_pure(tenant_id, spec, text, window)
        await self._vault.store(tenant_id, result.entities)
        return result

    async def redact_obj(
        self, tenant_id: str, spec: PIISpec, value: Any, *, sent: Any = None
    ) -> tuple[Any, int]:
        """A JSON-like value with tokens for the personal data in it, and how many were put in.

        Two kinds of value are found without looking like personal data: a name that a field or a token elsewhere in
        `value` gives away, and whatever was restored for the request `sent`, if `value` is the answer to one: a
        receipt repeats the bare account number."""
        collected: list[tuple[str, PIIType, str]] = []
        restored = await self._vault.resolve(tenant_id, tokens_in(sent))
        repeated = 0

        def walk(item: Any, personal: PIIType | None = None) -> Any:
            nonlocal repeated
            if isinstance(item, str):
                for token, raw in restored.items():
                    item, hits = re.subn(rf"(?<!\w){re.escape(raw)}(?!\w)", token, item)
                    repeated += hits
                if personal is not None and item.strip() and not TOKEN_PATTERN.search(item):
                    token = self._vault.token_for(tenant_id, personal, detection_view(item)[0])
                    collected.append((token, personal, item))
                    return token
                result = self._redact_pure(tenant_id, spec, item)
                collected.extend(result.entities)
                return result.text
            if isinstance(item, dict):
                return {key: walk(inner, spec.personal_fields.get(key)) for key, inner in item.items()}
            if isinstance(item, list | tuple):
                return [walk(inner, personal) for inner in item]
            return item

        redacted = walk(value)
        await self._vault.store(tenant_id, collected)
        texts, names = await self.mask_known_names(tenant_id, [text for _, text in string_leaves(redacted)])
        if names:
            masked = iter(texts)
            redacted = _map_strings(redacted, lambda _: next(masked))
        return redacted, len(collected) + repeated + names

    async def mask_known_names(self, tenant_id: str, texts: Sequence[str]) -> tuple[list[str], int]:
        """Replace names wherever they are written out, once a token in one of `texts` shows that they are names: the
        record says who the patient is, and the referral letter next to it says so in a sentence."""
        tokens = {
            m.group(0) for text in texts for m in TOKEN_PATTERN.finditer(text) if m.group(1) == PIIType.NAME
        }
        names = await self._vault.resolve(tenant_id, tokens)
        masked, count = list(texts), 0
        for token, name in names.items():
            words = [re.escape(word) for word in name.split()]
            if len(words) < 2:  # a single word is too likely to mean something else
                continue
            spellings = [r"\s+".join(words), rf"{words[-1]},\s*" + r"\s+".join(words[:-1])]
            pattern = re.compile(rf"(?<!\w)(?:{'|'.join(spellings)})(?!\w)", re.IGNORECASE)
            for index, text in enumerate(masked):
                masked[index], hits = pattern.subn(token, text)
                count += hits
        return masked, count


def contains_raw_pii(text: str, spec: PIISpec | None = None) -> list[Detection]:
    """Test/audit helper: detections of un-tokenized PII remaining in `text`."""
    return PIIDetector(spec or PIISpec()).detect(text)
