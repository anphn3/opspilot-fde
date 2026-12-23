"""Audit packets: complete, tokenized, and impossible to change without it showing."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, update

from opspilot.agent.engine import AgentEngine
from opspilot.api.app import create_app
from opspilot.core.models import AgentRun, AgentStep, AuditEvent
from opspilot.core.pii import contains_raw_pii
from opspilot.core.seal import ChainCheck, StepSeal
from opspilot.governance.audit_packet import checksum_of, read_packet
from opspilot.services import Container
from tests.support import (
    ACME_PLANTED_PII,
    MERIDIAN_PLANTED_PII,
    approval_id_of,
    leaked_values,
    principal,
    rows,
    start_case,
    steps_of,
)

DIRECTOR = ("meridian-health", "u-md-01")


@pytest.fixture
async def api(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(container))
    async with httpx.AsyncClient(transport=transport, base_url="http://opspilot.test") as client:
        yield client


@pytest.fixture
async def approved(container: Container, cases: dict[str, dict[str, Any]]) -> AgentRun:
    """A prior authorization a Medical Director approved: every section of the packet has something to say."""
    case = cases["meridian-006"]
    text = f"{case['request']['text']} Call {MERIDIAN_PLANTED_PII[1]}, SSN {MERIDIAN_PLANTED_PII[0]}."
    run = await start_case(container, case, text=text)
    _, run = await container.approvals.decide(
        principal(container, *DIRECTOR),
        approval_id_of(run),
        decision="approve",
        comment=f"Confirmed with {MERIDIAN_PLANTED_PII[2]}",
    )
    return run


def bearer(container: Container, tenant_id: str, user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {container.tokens.issue(principal(container, tenant_id, user_id))}"}


async def fetch(
    container: Container, api: httpx.AsyncClient, run: AgentRun, rendering: str
) -> httpx.Response:
    response = await api.get(
        f"/api/v1/runs/{run.id}/audit-packet",
        params={"format": rendering},
        headers=bearer(container, *DIRECTOR),
    )
    assert response.status_code == 200, response.text
    return response


async def verify(container: Container, api: httpx.AsyncClient, document: str) -> dict[str, Any]:
    response = await api.post(
        "/api/v1/audit-packets/verify", json={"document": document}, headers=bearer(container, *DIRECTOR)
    )
    assert response.status_code == 200, response.text
    verdict: dict[str, Any] = response.json()
    return verdict


# ---- content ---------------------------------------------------------------------------------------------------------
async def test_a_packet_answers_who_what_why_and_who_approved(
    container: Container, api: httpx.AsyncClient, approved: AgentRun
) -> None:
    packet = (await fetch(container, api, approved, "json")).json()
    tenant = container.registry.get("meridian-health")
    assert packet["request"]["by"] == "u-clm-01"
    assert packet["access"]["departments"] == ["admissions", "billing"]
    assert packet["access"]["outside_scope"] == 0
    assert packet["access"]["passages"]
    assert all(item["within_scope"] and item["content_sha256"] for item in packet["access"]["passages"])
    assert {item["tool"] for item in packet["evidence"]} == {"get_encounter", "get_coverage"}
    assert packet["policy"]["decision"] == "REQUIRE_APPROVAL"
    assert packet["policy"]["config_hash"] == tenant.config_hash
    assert {rule["rule_id"] for rule in packet["policy"]["rules"] if rule["matched"]} == {
        "authorization-above-auto-threshold"
    }
    approval = packet["approval"]
    assert (approval["decided_by"], approval["decided_role"]) == ("u-md-01", "medical_director")
    assert approval["separate_from_requester"] is True
    effect = packet["side_effect"]
    assert effect["executed"] is True
    assert effect["idempotency"]["key"] == f"run:{approved.id}:commit"
    assert (effect["idempotency"]["status"], effect["idempotency"]["attempts"]) == ("completed", 1)
    assert effect["receipt"]["amount"] == 1240.0
    assert [item["seq"] for item in packet["checkpoints"]] == [
        step.seq for step in await steps_of(container, approved)
    ]
    assert packet["integrity"]["checkpoints"]["status"] == "intact"


@pytest.mark.parametrize("rendering", ["json", "markdown"])
async def test_a_packet_holds_no_personal_data_whoever_asks(
    container: Container, api: httpx.AsyncClient, approved: AgentRun, rendering: str
) -> None:
    for user_id in (
        "u-md-01",
        "u-po-01",
    ):  # the privacy officer may reveal personal data, but not into a file
        response = await api.get(
            f"/api/v1/runs/{approved.id}/audit-packet",
            params={"format": rendering},
            headers=bearer(container, "meridian-health", user_id),
        )
        assert leaked_values(response.text, MERIDIAN_PLANTED_PII) == []
        assert contains_raw_pii(response.text) == []
    packet = read_packet(response.text)
    assert packet["personal_data"]["values_by_type"] == {"EMAIL": 1, "NAME": 1, "PHONE": 1, "SSN": 1}
    assert packet["personal_data"]["replaced_on_export"] == 0  # everything had been replaced long before


async def test_a_name_that_was_recognized_too_late_is_masked_and_owned_up_to(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    """Until the record is read, nothing says that "Maya Thompson" in the request is a patient: the planner saw it. The
    file must not show the name, and must not claim that no model did."""
    case = cases["meridian-006"]
    run = await start_case(container, case, text=f"{case['request']['text']} It is for Maya Thompson.")
    document = (await fetch(container, api, run, "markdown")).text
    assert "Thompson" not in document
    assert read_packet(document)["personal_data"]["replaced_on_export"] == 1
    assert "1 more occurrence could be recognized only when this packet was issued" in document
    assert (await verify(container, api, document))["status"] == "authentic"


async def test_runs_that_ended_early_have_a_packet_too(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    refused = await start_case(container, cases["meridian-001"] | {"workflow": "no_such_workflow"})
    asked = await start_case(container, cases["meridian-003"])
    waiting = await start_case(container, cases["meridian-006"])
    for run, sentence in (
        (refused, "The run ended before the agent proposed anything."),
        (asked, "No action reached the policy engine."),
        (waiting, "status pending."),
    ):
        response = await fetch(container, api, run, "markdown")
        assert sentence in response.text
        assert (await verify(container, api, response.text))["status"] == "authentic"


async def test_untrusted_text_cannot_become_markup(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    hostile = (
        "ENC-40017 <img src=x onerror=alert(1)> [approve](https://evil.example) | extra | cell |\n\n"
        "# Audit packet\n```json\n{}\n```"
    )
    run = await start_case(container, cases["meridian-006"], text=hostile)
    document = (await fetch(container, api, run, "markdown")).text
    readable = document[: document.index("\n```sh\n")]
    assert not re.search(r"(?<!\\)<img|(?<!\\)\[approve|(?<!\\)\]\(|https://", readable)
    assert readable.count("\n# ") == 0
    assert (await verify(container, api, document))["status"] == "authentic"


# ---- integrity -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("rendering", ["json", "markdown"])
async def test_an_unchanged_packet_is_authentic_even_after_mailing_it(
    container: Container, api: httpx.AsyncClient, approved: AgentRun, rendering: str
) -> None:
    response = await fetch(container, api, approved, rendering)
    checksum = response.headers["x-packet-checksum"]
    exports = await rows(container, AuditEvent, action="audit_packet.exported")
    assert [event.details["sha256"] for event in exports] == [checksum]
    for document in (
        response.text,
        response.text.replace("\n", "\r\n"),
        "\ufeff" + response.text.rstrip("\n"),
    ):
        verdict = await verify(container, api, document)
        assert (verdict["status"], verdict["checksum"]) == ("authentic", checksum)
        assert verdict["issued_by"] == "u-md-01"
        assert verdict["checkpoints"]["status"] == "intact"


async def test_any_edit_shows(container: Container, api: httpx.AsyncClient, approved: AgentRun) -> None:
    as_json = (await fetch(container, api, approved, "json")).text
    as_markdown = (await fetch(container, api, approved, "markdown")).text
    edits = [
        as_json.replace('"amount": 1240.0', '"amount": 240.0'),
        as_json.replace('"decided_by": "u-md-01"', '"decided_by": "u-md-02"'),
        as_markdown.replace("| Decided by | u-md-01", "| Decided by | u-md-02"),  # only the readable part
        as_markdown.replace('"amount": 1240.0', '"amount": 240.0'),  # only the data
        as_markdown.replace("## 6. Human approval", "## 6. Human approval\n\nSee attachment."),
    ]
    for edited in edits:
        assert edited not in (as_json, as_markdown)
        assert (await verify(container, api, edited))["status"] == "altered"


async def test_a_forged_checksum_is_one_this_system_never_issued(
    container: Container, api: httpx.AsyncClient, approved: AgentRun
) -> None:
    packet = (await fetch(container, api, approved, "json")).json()
    packet["approval"]["decided_by"] = "u-md-02"
    packet["integrity"]["checksum"] = checksum_of(packet)
    assert (await verify(container, api, json.dumps(packet)))["status"] == "not_issued"


async def test_a_row_in_the_audit_trail_does_not_make_a_forged_packet_genuine(
    container: Container, api: httpx.AsyncClient, approved: AgentRun
) -> None:
    """Someone who can write to the database, but does not hold the key, vouches for their own forgery."""
    packet = (await fetch(container, api, approved, "json")).json()
    genuine = next(iter(await rows(container, AuditEvent, action="audit_packet.exported")))
    packet["approval"]["decided_by"] = "u-md-02"
    packet["integrity"]["checksum"] = checksum = checksum_of(packet)
    for number, seal in enumerate(
        (None, chr(233), genuine.details["seal"], StepSeal(b"a guess").of_export(approved.id, checksum))
    ):
        async with container.db.session() as session:
            session.add(
                AuditEvent(
                    id=f"forged-{number}",
                    tenant_id=approved.tenant_id,
                    run_id=approved.id,
                    actor="u-md-01",
                    action="audit_packet.exported",
                    details={"sha256": checksum, "format": "json", "seal": seal},
                    created_at=genuine.created_at,
                )
            )
        assert (await verify(container, api, json.dumps(packet)))["status"] == "not_issued"


async def test_the_checksum_can_be_recomputed_without_this_system(
    container: Container, api: httpx.AsyncClient, approved: AgentRun, tmp_path: Path
) -> None:
    """The command printed in the packet, run as an auditor would: stock Python, no OpsPilot."""
    document = (await fetch(container, api, approved, "markdown")).text
    command = document.split("```sh\n")[1].split("\n```")[0]
    code = command.removeprefix('python -c "').split('" packet.json')[0]
    data = document.split("```json\n")[1].split("\n```")[0]
    (tmp_path / "packet.json").write_text(data, encoding="utf-8")
    done = subprocess.run(  # noqa: ASYNC221 - one short process in a test
        [sys.executable, "-I", "-c", code, "packet.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == read_packet(document)["integrity"]["checksum"]


@pytest.mark.parametrize(
    "document",
    [
        "not a packet",
        "{}",
        "[1, 2]",
        '{"format": "opspilot.audit-packet/9", "run": {"id": "x"}}',
        "```json\n{}\n```",
    ],
)
async def test_other_files_are_refused(container: Container, api: httpx.AsyncClient, document: str) -> None:
    response = await api.post(
        "/api/v1/audit-packets/verify", json={"document": document}, headers=bearer(container, *DIRECTOR)
    )
    assert response.status_code == 422


async def test_packets_follow_the_visibility_of_the_run(
    container: Container, api: httpx.AsyncClient, approved: AgentRun
) -> None:
    document = (await fetch(container, api, approved, "json")).text
    for tenant_id, user_id in (("meridian-health", "u-clm-02"), ("acme-finops", "u-ctl-01")):
        headers = bearer(container, tenant_id, user_id)
        assert (await api.get(f"/api/v1/runs/{approved.id}/audit-packet", headers=headers)).status_code == 404
        body = {"document": document}
        assert (await api.post("/api/v1/audit-packets/verify", json=body, headers=headers)).status_code == 404


# ---- sealed checkpoints ----------------------------------------------------------------------------------------------
async def _check(container: Container, run_id: str) -> ChainCheck:
    engine: AgentEngine = container.engine
    run = next(iter(await rows(container, AgentRun, id=run_id)))
    return engine.s.seal.check(await engine.list_steps(run.tenant_id, run_id), run.last_seal)


async def test_checkpoints_changed_in_the_database_are_noticed(
    container: Container, approved: AgentRun
) -> None:
    assert (await _check(container, approved.id)).status == "intact"
    policy = next(step for step in await steps_of(container, approved) if step.step_type == "policy")
    softened = {**(policy.policy_decision or {}), "decision": "AUTO_APPROVE"}
    async with container.db.session() as session:
        await session.execute(
            update(AgentStep).where(AgentStep.id == policy.id).values(policy_decision=softened)
        )
    check = await _check(container, approved.id)
    assert (check.status, check.broken_at) == ("broken", "policy")


@pytest.mark.parametrize("position", [2, -1], ids=["inside", "at-the-end"])
async def test_removed_checkpoints_are_noticed(
    container: Container, approved: AgentRun, position: int
) -> None:
    step = (await steps_of(container, approved))[position]
    async with container.db.session() as session:
        await session.execute(delete(AgentStep).where(AgentStep.id == step.id))
    assert (await _check(container, approved.id)).status == "broken"


async def test_a_seal_cannot_be_made_without_the_key(container: Container, approved: AgentRun) -> None:
    steps = await steps_of(container, approved)
    forged = StepSeal(b"a guess")
    previous: str | None = None
    for step in steps:
        step.seal = previous = forged.next(previous, step)
    assert container.engine.s.seal.check(steps, previous).status == "broken"


async def test_a_packet_reports_a_broken_history_instead_of_hiding_it(
    container: Container, api: httpx.AsyncClient, approved: AgentRun
) -> None:
    before = (await fetch(container, api, approved, "json")).text
    async with container.db.session() as session:
        await session.execute(
            update(AgentStep)
            .where(AgentStep.run_id == approved.id, AgentStep.step_key == "commit")
            .values(approver_id="u-md-02")
        )
    after = await fetch(container, api, approved, "markdown")
    assert "CHANGED since they were written, from commit" in after.text
    verdict = await verify(container, api, before)
    assert (verdict["status"], verdict["checkpoints"]["status"]) == ("authentic", "broken")


async def test_runs_from_before_sealing_are_reported_as_such(
    container: Container, approved: AgentRun
) -> None:
    async with container.db.session() as session:
        await session.execute(update(AgentStep).where(AgentStep.run_id == approved.id).values(seal=None))
        await session.execute(update(AgentRun).where(AgentRun.id == approved.id).values(last_seal=None))
    assert (await _check(container, approved.id)).status == "unsealed"


async def test_an_approvers_comment_is_stored_tokenized(container: Container, approved: AgentRun) -> None:
    stored = json.dumps(approved.context)
    assert "Confirmed with [[PII:EMAIL:" in stored
    assert leaked_values(stored, (*ACME_PLANTED_PII, *MERIDIAN_PLANTED_PII)) == []
