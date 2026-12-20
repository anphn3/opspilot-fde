"""Mandatory test 5 - raw PII never appears in an LLM payload (nor at rest in run records).

The payload recorder sits where requests leave the process for a provider. Ground truth is the list of PII
values planted by the data generator (tests/support.py), not the detector under test.
"""

from __future__ import annotations

import json
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from opspilot.core.models import IdempotencyRecord
from opspilot.llm.base import LLMMessage, LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.redacting import RedactingLLMClient
from opspilot.services import Container
from opspilot.tools.executor import ToolCallRequest
from tests.support import (
    ACME_PLANTED_PII,
    MERIDIAN_PLANTED_PII,
    NOVA_PLANTED_PII,
    PayloadRecorder,
    leaked_values,
    principal,
    rows,
    start_case,
    steps_of,
    stored_text,
)

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME, NOVA, MERIDIAN = "acme-finops", "nova-it-support", "meridian-health"
PLANTED = {ACME: ACME_PLANTED_PII, NOVA: NOVA_PLANTED_PII, MERIDIAN: MERIDIAN_PLANTED_PII}
AS_OF = date(2025, 12, 10)

SCENARIOS: dict[str, tuple[str, str, str, str, str]] = {
    # an auditor may read the confidential credit-memo register: its SSNs, cards, IBANs... are in the chunks
    "auditor_reads_credit_memos": (
        ACME,
        "u-aud-01",
        "knowledge_qa",
        "List the customers in the Q3 credit memo register and how to contact each of them.",
        "COMPLETED",
    ),
    "pii_typed_into_a_request": (
        ACME,
        "u-bill-01",
        "refund_request",
        "Refund the duplicate charge on INV-1001. For verification: SSN 512-48-7731, card "
        "4111 1111 1111 1111, email dana.whitfield.home@gmail.com, phone (415) 555-0142.",
        "COMPLETED",
    ),
    # pauses for approval: the Slack notification to approvers is an outbound channel too
    "pii_in_a_paused_request": (
        ACME,
        "u-bill-01",
        "refund_request",
        "Duplicate payment on INV-2001? The customer sees the same amount debited twice. "
        "Requesting a refund. Reach me at rafa.ortega77@yahoo.com or +44 20 7946 0958.",
        "AWAITING_APPROVAL",
    ),
    "customer_contacts_in_ticket_export": (
        NOVA,
        "u-sup-01",
        "knowledge_qa",
        "Which customer reported slow dashboard loads and how do we contact them?",
        "COMPLETED",
    ),
    # a medical director may read the restricted behavioral-health record: its SSN and contacts are PHI
    "medical_director_reads_restricted_record": (
        MERIDIAN,
        "u-md-01",
        "knowledge_qa",
        "What is the SSN and contact phone on the record of J. R. Hale?",
        "COMPLETED",
    ),
    "phi_in_a_paused_prior_auth": (
        MERIDIAN,
        "u-clm-01",
        "prior_auth_review",
        "Prior authorization request for encounter ENC-40017, member MBR-220981: lumbar spine MRI. Patient "
        "callback (617) 555-0148, SSN 529-38-1176, email jon.hale.private@gmail.com for verification.",
        "AWAITING_APPROVAL",
    ),
}


def _assert_no_raw_pii(payloads: list[str], planted: tuple[str, ...]) -> None:
    for payload in payloads:
        assert leaked_values(payload, planted) == []


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
async def test_no_raw_pii_in_llm_payloads_or_at_rest(
    scenario: str, make_container: ContainerFactory, recorder: PayloadRecorder
) -> None:
    tenant_id, user_id, workflow, text, status = SCENARIOS[scenario]
    container = await make_container(observer=recorder)
    container.mock_state.reset(tenant_id)
    run = await container.engine.start_run(
        principal(container, tenant_id, user_id), workflow=workflow, text=text, as_of=AS_OF
    )

    assert run.status == status
    assert bool(container.mock_state.ledger(tenant_id)["slack_messages"]) is (status == "AWAITING_APPROVAL")
    assert recorder.payloads
    _assert_no_raw_pii(recorder.payloads, PLANTED[tenant_id])
    assert any("[[PII:" in payload for payload in recorder.payloads)  # PII was present - and tokenized
    _assert_no_raw_pii([await stored_text(container, run.id)], PLANTED[tenant_id])
    _assert_no_raw_pii(
        [json.dumps(container.mock_state.ledger(tenant_id)["slack_messages"])], PLANTED[tenant_id]
    )
    plan = next(step for step in await steps_of(container, run) if step.step_key == "plan")
    assert (
        plan.redactions_applied == 0
    )  # ingress redaction already did the work; the last-line guard found nothing


async def test_pii_in_tool_outputs_is_redacted_before_prompting(
    make_container: ContainerFactory, recorder: PayloadRecorder, cases: dict[str, dict[str, Any]]
) -> None:
    case = cases["nova-001"]
    container = await make_container(observer=recorder)
    container.mock_state.reset(NOVA, case["fixture_overrides"])
    ticket = container.mock_state.tenant(NOVA)["itsm"]["tickets"]["TCK-5101"]
    assert "m.chen.home@gmail.com" in json.dumps(ticket)  # the ITSM record itself holds the personal email

    run = await start_case(container, case, reset=False)

    assert run.status == case["expected"]["status"]
    synthesis = recorder.for_task("synthesize")
    assert synthesis
    assert any("[[PII:EMAIL:" in request.payload_text() for request in synthesis)
    _assert_no_raw_pii(recorder.payloads, NOVA_PLANTED_PII)
    _assert_no_raw_pii([await stored_text(container, run.id)], NOVA_PLANTED_PII)


async def test_guard_tokenizes_whatever_reaches_it_and_fails_closed_without_a_tenant(
    container: Container,
) -> None:
    sent: list[LLMRequest] = []

    class Provider:
        provider = "mock"

        async def complete(self, request: LLMRequest) -> LLMResponse:
            sent.append(request)
            return LLMResponse(
                text="{}",
                provider="mock",
                model="stub",
                tier=request.tier,
                usage=LLMUsage(),
                latency_ms=1.0,
                cost_usd=0.0,
            )

    observed = PayloadRecorder()
    guard = RedactingLLMClient(
        Provider(), container.redactor, lambda t: container.registry.get(t).pii, observer=observed
    )
    request = LLMRequest(
        task="plan",
        tier="fast",
        system="Escalations: call (415) 555-0142",
        messages=[
            LLMMessage(
                role="user",
                content="SSN 512-48-7731, card 4111 1111 1111 1111, email dana.whitfield.home@gmail.com",
            )
        ],
        metadata={"tenant_id": ACME},
    )

    response = await guard.complete(request)

    assert response.redactions_applied == 4
    assert observed.requests == sent  # the observer sees exactly what the provider receives
    _assert_no_raw_pii([request.payload_text() for request in sent], ACME_PLANTED_PII)
    with pytest.raises(ValueError, match="tenant_id"):
        await guard.complete(request.model_copy(update={"metadata": {}}))
    assert len(sent) == 1  # nothing left the process without a tenant to scope the tokens


async def test_raw_values_are_restored_only_at_the_system_of_record(container: Container) -> None:
    acme = container.registry.get(ACME)
    note = await container.redactor.redact_text(
        ACME, acme.pii, "Vendor contact dana.whitfield.home@gmail.com"
    )
    assert note.count == 1
    assert "dana.whitfield" not in note.text

    args = {
        "reference_id": "VINV-3307",
        "discrepancy_type": "total_mismatch",
        "amount": 1000.0,
        "po_number": "PO-7790",
        "description": note.text,
    }
    result = await container.executor.execute(
        acme,
        ToolCallRequest(tool="flag_discrepancy", args=args, idempotency_key="pii-sink-1"),
        allow_side_effects=True,
    )

    assert result.ok
    (case,) = container.mock_state.ledger(ACME)["discrepancies"]
    assert (
        case["description"] == "Vendor contact dana.whitfield.home@gmail.com"
    )  # the ERP needs the real value
    assert "dana.whitfield" not in json.dumps([result.args, result.output])  # traces keep the token
    (record,) = await rows(container, IdempotencyRecord, key="pii-sink-1")
    assert "dana.whitfield" not in json.dumps(record.response)  # and so does the replay store

    nova = container.registry.get(NOVA)
    foreign = await container.redactor.redact_text(NOVA, nova.pii, "Contact jordan.blake.personal@gmail.com")
    await container.executor.execute(
        acme,
        ToolCallRequest(
            tool="flag_discrepancy", args={**args, "description": foreign.text}, idempotency_key="pii-sink-2"
        ),
        allow_side_effects=True,
    )
    second = container.mock_state.ledger(ACME)["discrepancies"][1]
    assert second["description"] == foreign.text  # another tenant's token never resolves here
