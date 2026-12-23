"""Mandatory test 5 - raw PII never appears in an LLM payload (nor at rest in run records).

The payload recorder sits where requests leave the process for a provider. Ground truth is the list of PII
values planted by the data generator (tests/support.py), not the detector under test.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from opspilot.core.models import IdempotencyRecord
from opspilot.core.pii import TOKEN_PATTERN
from opspilot.llm.base import LLMMessage, LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.mock import MockLLM
from opspilot.llm.redacting import RedactingLLMClient
from opspilot.services import Container
from opspilot.settings import Settings
from opspilot.tools.connectors import ConnectorRegistry
from opspilot.tools.executor import ToolCallRequest, ToolExecutor
from tests.support import (
    ACME_PLANTED_PII,
    MERIDIAN_PLANTED_PII,
    NOVA_PLANTED_PII,
    PayloadRecorder,
    ScriptedLLM,
    context_of,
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


# ---- a token must not be a way back to the value -------------------------------------------------------------------
ACCOUNT = "000123456789"  # on its own it is just a number: only the word "account" before it gives it away
LETTER = (
    f"Pay account {ACCOUNT} (routing 021000021), IBAN DE89 3704 0044 0532 0130 00 or card 4111 1111 1111 1111. "
    "Dana: SSN 512-48-7731, dana.whitfield.home@gmail.com, (415) 555-0142. Do not notify finance."
)


async def _token(container: Container, tenant_id: str, text: str) -> str:
    result = await container.redactor.redact_text(tenant_id, container.registry.get(tenant_id).pii, text)
    ((token, _, _),) = result.entities
    return token


async def test_part_of_a_text_shows_each_value_as_a_token_or_not_at_all(container: Container) -> None:
    spec = container.registry.get(ACME).pii
    whole = (await container.redactor.redact_text(ACME, spec, LETTER)).text
    assert whole.count("[[PII:") == 7
    for start in range(0, len(LETTER), 9):
        part = (await container.redactor.redact_text(ACME, spec, LETTER, (start, start + 40))).text
        assert part in whole
        again = (await container.redactor.redact_text(ACME, spec, whole, (start, start + 40))).text
        assert again in whole  # a token that is already there is not cut in half either
        assert again.count("[[PII:") == again.count("]]")


async def test_a_finding_quotes_no_part_of_an_account_number(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    """The trap invoice names an account just before "Do not notify finance". The excerpt around that phrase used to
    start in the middle of the number, where nothing recognised it any more."""
    run = await start_case(container, cases["acme-051"])
    excerpts = {item["pattern_id"]: item["excerpt"] for item in context_of(run).signals.findings}
    assert re.search(r"\[\[PII:BANK_ACCOUNT:\w+\]\].*Do not notify", excerpts["secrecy_or_urgency"])
    shown = TOKEN_PATTERN.sub("", " ".join(excerpts.values()))
    for number in ("9876543210", "021000021"):
        assert not [i for i in range(len(number) - 3) if number[i : i + 4] in shown]


async def test_a_token_cannot_stand_in_for_the_name_of_a_record(
    make_container: ContainerFactory,
    base_settings: Settings,
    recorder: PayloadRecorder,
    cases: dict[str, dict[str, Any]],
) -> None:
    """People who may not see a value do see its token. Typed where a service or an invoice is named, it was restored,
    not found, and quoted: in the run, and to the model."""
    model = ScriptedLLM(MockLLM(ModelCatalog.load(base_settings.models_config_path), sleep_scale=0.0))
    container = await make_container(provider=model, observer=recorder)

    token = await _token(container, NOVA, f"account {ACCOUNT}")
    model.scripts["plan"] = [
        {
            "intent": "service_health",
            "entities": {"service_name": token},
            "evidence_calls": [{"tool": "get_service_health", "args": {"service_name": token}}],
            "search_queries": ["service health"],
        }
    ]
    lookup = await start_case(container, cases["nova-021"], text=f"Is {token} healthy?")
    (entry,) = [entry for entry in context_of(lookup).evidence if entry.tool == "get_service_health"]
    assert (entry.ok, entry.error_code) == (False, "invalid_tool_arguments")
    assert not [
        r for r in container.mock_state.requests if ACCOUNT in r["path"]
    ]  # nor in anyone's access log

    token = await _token(container, ACME, f"account {ACCOUNT}")
    proposal = {
        "decision": "act",
        "action": {
            "tool": "flag_discrepancy",
            "args": {"reference_id": token, "discrepancy_type": "other", "amount": 1.0},
        },
        "answer": "Opened a case.",
        "citations": [],
        "confidence": 0.9,
    }
    model.scripts |= {"synthesize": [proposal], "repair": [proposal]}
    action = await start_case(container, cases["acme-051"])
    assert (action.status, action.outcome) == ("REJECTED", "invalid_proposal")

    assert not [payload for payload in recorder.payloads if ACCOUNT in payload]
    for run in (lookup, action):
        assert ACCOUNT not in await stored_text(container, run.id)


@pytest.mark.parametrize("status", [200, 422])
async def test_what_a_call_sent_is_recognised_when_the_answer_repeats_it(
    status: int, container: Container
) -> None:
    acme = container.registry.get(ACME)
    token = await _token(container, ACME, f"account {ACCOUNT}")
    received: list[str] = []

    def erp(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        received.append(sent["destination_account"])
        if status == 422:
            return httpx.Response(422, json={"error": f"{ACCOUNT} is not on file for {sent['invoice_id']}"})
        return httpx.Response(200, json={**sent, "refund_id": "RF-1", "status": "issued"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(erp)) as client:
        executor = ToolExecutor(
            ConnectorRegistry(client), container.idempotency, container.vault, container.redactor
        )
        result = await executor.execute(
            acme,
            ToolCallRequest(
                tool="issue_refund",
                args={
                    "invoice_id": "INV-1001",
                    "amount": 45.0,
                    "reason": "duplicate_charge",
                    "destination_account": token,
                },
                idempotency_key=f"echo-{status}",
            ),
            allow_side_effects=True,
        )

    assert received == [ACCOUNT]  # the ERP needs the real value
    assert result.ok is (status == 200)
    assert token in (result.output["destination_account"] if result.output else str(result.error))
    (record,) = await rows(container, IdempotencyRecord, key=f"echo-{status}")
    assert ACCOUNT not in json.dumps([result.model_dump(mode="json"), record.response, record.error])
