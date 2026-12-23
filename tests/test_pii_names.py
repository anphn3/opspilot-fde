"""Names: personal data without a pattern, found by the field they stand in and masked wherever they are repeated."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from opspilot.core.config import PIISpec, PIIType
from opspilot.core.models import PIIVaultEntry
from opspilot.core.pii import TOKEN_PATTERN, PIIDetector, contains_raw_pii
from opspilot.llm.base import LLMMessage, LLMRequest
from opspilot.services import Container
from tests.conftest import ContainerFactory
from tests.support import PayloadRecorder, context_of, principal, rows, start_case, stored_text

NAME = "Maya Thompson"
SPEC = PIISpec(personal_fields={"patient_name": PIIType.NAME})


async def test_a_personal_field_is_replaced_whole_and_can_be_restored(container: Container) -> None:
    record = {"patient_name": NAME, "status": "scheduled", "contacts": [{"patient_name": "maya  thompson"}]}
    redacted, count = await container.redactor.redact_obj("t", SPEC, record)
    token = redacted["patient_name"]
    assert TOKEN_PATTERN.fullmatch(token)
    assert redacted["contacts"][0]["patient_name"] == token  # the same person, however it is typed
    assert (redacted["status"], count) == ("scheduled", 2)
    assert (await container.vault.detokenize_obj("t", redacted))["patient_name"] == NAME
    assert await container.redactor.redact_obj("t", SPEC, redacted) == (
        redacted,
        0,
    )  # a second pass changes nothing
    stored = await rows(container, PIIVaultEntry, tenant_id="t")
    assert all(NAME not in entry.ciphertext for entry in stored)


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Patient: Maya Thompson | DOB 1984-03-02", "Maya Thompson"),
        ("Patient name: Maya L. Thompson\nMember ID: MBR-1", "Maya L. Thompson"),
        ("PATIENT: Maria del Carmen Lopez, seen today", "Maria del Carmen Lopez"),
        ("Name on record: J. R. Hale (VIP alias in bed board: 'Patient 7')", "J. R. Hale"),
        ("Member name = José Núñez", "José Núñez"),
    ],
)
def test_a_labelled_name_is_found(text: str, name: str) -> None:
    assert [(d.entity_type, d.value) for d in PIIDetector(SPEC).detect(text)] == [(PIIType.NAME, name)]


@pytest.mark.parametrize(
    "text",
    [
        "Aligned with JCI International Patient Safety Goals",
        "Patient: reports chest pain since this morning",
        "Patient Access and Revenue Cycle staff",
        "Patient member ID: MBR-318840 | Meridian encounter: ENC-40291",
        "Customer: Brightline Dental Group",
    ],
)
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert PIIDetector(SPEC).detect(text) == []


async def test_a_name_known_from_a_record_is_masked_wherever_a_payload_repeats_it(
    make_container: ContainerFactory, recorder: PayloadRecorder
) -> None:
    container = await make_container(observer=recorder)
    record, _ = await container.redactor.redact_obj("meridian-health", SPEC, {"patient_name": NAME})
    letter = "Dear colleague, thank you for seeing Maya\nThompson. THOMPSON, MAYA is allergic to latex. Thompson St."
    request = LLMRequest(
        model="mock-fast",
        tier="fast",
        system="You review referrals.",
        messages=[LLMMessage(role="user", content=f"record: {record}\nletter: {letter}")],
        metadata={"tenant_id": "meridian-health"},
        task="judge",
    )
    await container.llm.complete(request)
    sent = recorder.payloads[-1]
    assert sent.count(record["patient_name"]) == 3
    assert "thompson" not in sent.casefold().replace("thompson st.", "")


async def test_no_model_and_no_checkpoint_sees_a_patients_name(
    make_container: ContainerFactory, recorder: PayloadRecorder, cases: dict[str, dict[str, Any]]
) -> None:
    container = await make_container(observer=recorder)
    run = await start_case(container, cases["meridian-006"])
    assert run.status == "AWAITING_APPROVAL"
    evidence = context_of(run).evidence_by_tool()["get_encounter"]
    assert TOKEN_PATTERN.fullmatch(evidence["patient_name"])
    assert (
        evidence["member_id"] == "MBR-220981"
    )  # needed to do the work, and means nothing outside the hospital
    assert recorder.payloads
    assert not any(NAME in payload for payload in recorder.payloads)
    assert NAME not in str(run.context)
    # the policy engine is a trusted sink: rules see the record as the EHR holds it
    seen = await container.engine.policy_context(
        container.registry.get(run.tenant_id), context_of(run), "approve_prior_auth", {}
    )
    assert seen["evidence"]["get_encounter"]["patient_name"] == NAME


async def test_a_letter_that_names_the_patient_is_stored_without_the_name(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    """The record says who the patient is, and the referral letter in it says so in a sentence. The model never saw
    that name; the trace and the checkpoints did."""
    letter = f"{NAME} has had back pain for six weeks. THOMPSON, MAYA is allergic to latex. See Thompson St."
    record = {"ehr": {"encounters": {"ENC-40017": {"referral_text": letter}}}}
    container.mock_state.reset("meridian-health", record)
    run = await start_case(container, cases["meridian-006"], reset=False)
    evidence = context_of(run).evidence_by_tool()["get_encounter"]
    token = evidence["patient_name"]
    assert evidence["referral_text"] == (
        f"{token} has had back pain for six weeks. {token} is allergic to latex. See Thompson St."
    )
    assert "maya" not in (await stored_text(container, run.id)).casefold()


async def test_other_tenants_keep_their_fields(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-001"])
    assert context_of(run).evidence_by_tool()["get_invoice"]["customer_name"] == "Brightline Dental Group"
    assert principal(container, "acme-finops", "u-bill-01").tenant_id == run.tenant_id


def test_digests_and_uuids_are_not_mistaken_for_card_numbers() -> None:
    digests = [hashlib.sha256(str(number).encode()).hexdigest() for number in range(3000)]
    assert [digest for digest in digests if contains_raw_pii(digest)] == []
    assert contains_raw_pii("run:12345678-1234-4123-8123-123456789015:commit") == []
    for text in ("4111 1111 1111 1111", "visa4111111111111111", f"{digests[0][:40]} 4111-1111-1111-1111"):
        assert [d.entity_type for d in contains_raw_pii(text)] == [PIIType.CREDIT_CARD]
