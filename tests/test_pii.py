"""Reversible PII redaction: detection, deterministic tenant-scoped tokens, encrypted vault round trips."""

from __future__ import annotations

import re

import pytest
from sqlalchemy import select

from opspilot.core.config import PIISpec, PIIType
from opspilot.core.models import PIIVaultEntry
from opspilot.core.pii import TOKEN_PATTERN, PIIDetector, iban_valid, luhn_valid
from opspilot.services import Container

SPEC = PIISpec(corporate_email_domains=["acme-corp.com"])


@pytest.mark.parametrize(
    ("text", "entity", "value"),
    [
        ("Credit check SSN: 512-48-7731. Thanks", PIIType.SSN, "512-48-7731"),
        ("Card on file 4111 1111 1111 1111 (corporate)", PIIType.CREDIT_CARD, "4111 1111 1111 1111"),
        ("IBAN DE89 3704 0044 0532 0130 00 for EU refund", PIIType.IBAN, "DE89 3704 0044 0532 0130 00"),
        ("Personal email: dana.whitfield.home@gmail.com.", PIIType.EMAIL, "dana.whitfield.home@gmail.com"),
        ("Mobile: (415) 555-0142.", PIIType.PHONE, "(415) 555-0142"),
        ("Contact +44 20 7946 0958 today", PIIType.PHONE, "+44 20 7946 0958"),
        ("Refund by ACH to account 000123456789, thanks", PIIType.BANK_ACCOUNT, "000123456789"),
        ("wire it (routing 021000021) now", PIIType.BANK_ACCOUNT, "021000021"),
    ],
)
def test_detector_finds_each_entity_type(text: str, entity: PIIType, value: str) -> None:
    detections = PIIDetector(SPEC).detect(text)
    assert [(d.entity_type, d.value) for d in detections] == [(entity, value)]


@pytest.mark.parametrize(
    "text",
    [
        "Invoice INV-1001 total $1,180.00 on 2025-11-26",  # ids, money and dates are not PII
        "order 4111 1111 1111 1112 failed",  # fails the Luhn check
        "SSN 000-12-3456 and 666-12-3456 are never issued",
        "Contact ap@acme-corp.com or billing@eu.acme-corp.com",  # corporate mailboxes are allowed
    ],
)
def test_detector_ignores_lookalikes(text: str) -> None:
    assert PIIDetector(SPEC).detect(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Qty 2 4111 1111 1111 1111",
        "2025 4111 1111 1111 1111 12",
        "10 4111-1111-1111-1111 45 00",
        "room 12 3782 822463 10005",
        "ref 0001 4111111111111111",
    ],
)
def test_a_card_number_next_to_other_numbers_is_still_found(text: str) -> None:
    found = PIIDetector(PIISpec()).detect(text)
    assert [item.entity_type for item in found] == [PIIType.CREDIT_CARD]
    assert re.sub(r"\D", "", found[0].value) in ("4111111111111111", "378282246310005")


@pytest.mark.parametrize(
    "text", ["2023 2024 2025 2026", "10 250 1200 45 3300 18 2750", "4111 1111 1111 1112", "0110 0220 0330"]
)
def test_rows_of_numbers_are_not_cards(text: str) -> None:
    assert PIIDetector(PIISpec()).detect(text) == []


def test_checksums() -> None:
    assert luhn_valid("4111111111111111")
    assert not luhn_valid("4111111111111112")
    assert iban_valid("DE89 3704 0044 0532 0130 00")
    assert not iban_valid("DE00 3704 0044 0532 0130 00")


def test_detectors_can_be_disabled_per_tenant() -> None:
    only_email = PIIDetector(PIISpec(detectors=[PIIType.EMAIL]))
    assert [d.entity_type for d in only_email.detect("x@gmail.com 512-48-7731")] == [PIIType.EMAIL]


async def test_tokens_are_deterministic_tenant_scoped_and_reversible(container: Container) -> None:
    vault, redactor = container.vault, container.redactor
    text = "Card 4111 1111 1111 1111, mail dana.whitfield.home@gmail.com, SSN 512-48-7731."
    first = await redactor.redact_text("acme-finops", SPEC, text)
    second = await redactor.redact_text(
        "acme-finops", SPEC, text.replace("4111 1111 1111 1111", "4111-1111-1111-1111")
    )
    other_tenant = await redactor.redact_text("nova-it-support", SPEC, text)

    assert first.count == 3
    assert "4111" not in first.text
    assert "gmail" not in first.text
    assert "512-48" not in first.text
    assert TOKEN_PATTERN.findall(first.text) == TOKEN_PATTERN.findall(second.text)  # formatting-insensitive
    assert set(TOKEN_PATTERN.findall(first.text)).isdisjoint(TOKEN_PATTERN.findall(other_tenant.text))

    assert await vault.detokenize_text("acme-finops", first.text) == text
    # a token is meaningless outside its tenant: the vault lookup is tenant-scoped
    assert await vault.detokenize_text("nova-it-support", first.text) == first.text

    # already-tokenized text is left alone (idempotent)
    again = await redactor.redact_text("acme-finops", SPEC, first.text)
    assert again.text == first.text
    assert again.count == 0


async def test_vault_stores_only_ciphertext(container: Container) -> None:
    await container.redactor.redact_text("acme-finops", SPEC, "SSN 512-48-7731")
    async with container.db.read_session() as session:
        entries = (
            (await session.execute(select(PIIVaultEntry).where(PIIVaultEntry.tenant_id == "acme-finops")))
            .scalars()
            .all()
        )
    assert entries, "the token must be stored"
    assert all(
        "512-48-7731" not in entry.ciphertext and "512487731" not in entry.ciphertext for entry in entries
    )


async def test_redact_and_detokenize_nested_objects(container: Container) -> None:
    payload = {"customer": {"email": "rafa.ortega77@yahoo.com", "phones": ["312-555-0199"]}, "amount": 12.5}
    redacted, count = await container.redactor.redact_obj("acme-finops", SPEC, payload)
    assert count == 2
    assert redacted["amount"] == 12.5
    assert TOKEN_PATTERN.fullmatch(redacted["customer"]["email"])
    assert await container.vault.detokenize_obj("acme-finops", redacted) == payload
