"""The event stream of a run: durable checkpoints, in order, once, from any worker, to people who may see the run."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import Any

import httpx
import pytest

from opspilot.api import events
from opspilot.api.app import create_app
from opspilot.core.auth import Principal
from opspilot.core.models import AuditEvent
from opspilot.services import Container
from tests.conftest import ContainerFactory
from tests.support import approval_id_of, principal, rows, start_case, step_keys

Event = tuple[int | None, str, dict[str, Any]]


def parse(stream: str) -> list[Event]:
    """As an EventSource would read it: comments are skipped, fields end at the line, a blank line dispatches."""
    parsed: list[Event] = []
    for block in stream.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if fields:
            event_id = int(fields["id"]) if "id" in fields else None
            parsed.append((event_id, fields["event"], json.loads(fields["data"])))
    return parsed


async def collect(stream: AsyncIterator[str], into: list[Event]) -> None:
    async for chunk in stream:
        into.extend(parse(chunk))


async def until(condition: Callable[[], bool], timeout_s: float = 10.0) -> None:
    for _ in range(int(timeout_s / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise TimeoutError


async def pending_run(container: Container, case: dict[str, Any]) -> tuple[Principal, str]:
    container.mock_state.reset(case["tenant_id"], case.get("fixture_overrides") or {})
    who = principal(container, case["tenant_id"], case["principal"]["user_id"])
    run, _ = await container.engine.create_run(
        who,
        workflow=case["workflow"],
        text=case["request"]["text"],
        as_of=date.fromisoformat(case["request"]["as_of_date"]),
    )
    return who, run.id


@pytest.fixture
async def api(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(container))
    async with httpx.AsyncClient(transport=transport, base_url="http://opspilot.test") as client:
        yield client


def bearer(container: Container, tenant_id: str, user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {container.tokens.issue(principal(container, tenant_id, user_id))}"}


async def test_a_finished_run_is_replayed_as_its_checkpoints(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-001"])
    headers = bearer(container, "acme-finops", "u-bill-01")
    response = await api.get(f"/api/v1/runs/{run.id}/events", headers=headers)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    received = parse(response.text)
    trace = (await api.get(f"/api/v1/runs/{run.id}/trace", headers=headers)).json()
    assert [data for _, name, data in received if name == "step"] == trace["steps"]
    assert [event_id for event_id, name, _ in received if name == "step"] == [
        s["seq"] for s in trace["steps"]
    ]
    assert [name for _, name, _ in received][-2:] == ["run", "end"]
    assert received[-2][2] == trace["run"]


async def test_a_client_that_reconnects_gets_only_what_it_missed(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-001"])
    headers = bearer(container, "acme-finops", "u-bill-01") | {"Last-Event-ID": "3"}
    received = parse((await api.get(f"/api/v1/runs/{run.id}/events", headers=headers)).text)
    seqs = [event_id for event_id, name, _ in received if name == "step"]
    assert seqs == list(range(4, run.version + 1))
    assert [name for _, name, _ in received][-2:] == ["run", "end"]  # the state itself is always sent


async def test_steps_arrive_while_the_run_is_still_working(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    who, run_id = await pending_run(container, cases["acme-001"])
    received: list[Event] = []
    watching = asyncio.create_task(collect(events.run_events(container, who, run_id), received))
    await until(lambda: any(name == "run" for _, name, _ in received))
    assert received[0][2]["status"] == "PENDING"
    driving = asyncio.create_task(container.engine.resume("acme-finops", run_id))
    await until(lambda: any(name == "step" for _, name, _ in received))
    seen_midway = [data["status"] for _, name, data in received if name == "run"]
    assert "COMPLETED" not in seen_midway
    run = await driving
    await watching
    assert [data["step_key"] for _, name, data in received if name == "step"] == await step_keys(
        container, run
    )
    assert received[-1][1] == "end"
    assert container.engine.s.signal._waiting == {}  # nobody is left waiting


async def test_a_run_driven_by_another_worker_streams_too(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second container shares the database and nothing else, so only the version check can notice progress."""
    monkeypatch.setattr(events, "CHECK_EVERY_S", 0.02)
    serving = await make_container()
    working = await make_container(mock_state=serving.mock_state)
    who, run_id = await pending_run(serving, cases["nova-009"])
    received: list[Event] = []
    watching = asyncio.create_task(collect(events.run_events(serving, who, run_id), received))
    run = await working.engine.resume("nova-it-support", run_id)
    if run.status == "AWAITING_APPROVAL":
        approver = principal(working, "nova-it-support", "u-ic-01")
        await until(lambda: any(data.get("status") == run.status for _, _, data in received))
        await working.approvals.decide(approver, approval_id_of(run), decision="approve")
    async with asyncio.timeout(10):
        await watching
    delivered = [data["step_key"] for _, name, data in received if name == "step"]
    assert delivered == await step_keys(serving, run)
    assert len(delivered) == len(set(delivered))


async def test_a_paused_run_shows_the_decision_when_it_is_made(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    case = cases["meridian-006"]
    run = await start_case(container, case)
    who = principal(container, "meridian-health", case["principal"]["user_id"])
    received: list[Event] = []
    watching = asyncio.create_task(collect(events.run_events(container, who, run.id), received))
    await until(lambda: any(data.get("status") == "AWAITING_APPROVAL" for _, _, data in received))
    assert not watching.done()  # paused is not finished
    director = principal(container, "meridian-health", "u-md-01")
    await container.approvals.decide(director, approval_id_of(run), decision="approve")
    async with asyncio.timeout(10):
        await watching
    assert [data["step_key"] for _, name, data in received if name == "step"][-2:] == [
        "approval_decision",
        "commit",
    ]
    assert received[-1][1] == "end"


async def test_an_idle_stream_shows_it_is_alive_and_ends_so_that_clients_reauthenticate(
    container: Container, cases: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events, "HEARTBEAT_S", 0.0)
    monkeypatch.setattr(events, "CHECK_EVERY_PAUSED_S", 0.02)
    monkeypatch.setattr(events, "MAX_STREAM_S", 0.5)
    run = await start_case(container, cases["meridian-006"])
    who = principal(container, "meridian-health", "u-clm-01")
    async with asyncio.timeout(10):
        chunks = [chunk async for chunk in events.run_events(container, who, run.id)]
    assert ": still here\n\n" in chunks
    assert "end" not in {name for chunk in chunks for _, name, _ in parse(chunk)}


@pytest.mark.parametrize(
    ("tenant_id", "user_id"),
    [("acme-finops", "u-bill-02"), ("acme-finops", "u-sales-01"), ("nova-it-support", "u-ic-01")],
)
async def test_other_peoples_runs_do_not_exist(
    container: Container,
    api: httpx.AsyncClient,
    cases: dict[str, dict[str, Any]],
    tenant_id: str,
    user_id: str,
) -> None:
    run = await start_case(container, cases["acme-001"])
    response = await api.get(f"/api/v1/runs/{run.id}/events", headers=bearer(container, tenant_id, user_id))
    assert response.status_code == 404
    assert (await api.get(f"/api/v1/runs/{run.id}/events")).status_code == 401


async def test_streamed_personal_data_is_tokenized_or_revealed_and_audited(
    container: Container, api: httpx.AsyncClient, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["meridian-006"])
    await container.approvals.decide(
        principal(container, "meridian-health", "u-md-01"), approval_id_of(run), decision="approve"
    )
    url = f"/api/v1/runs/{run.id}/events"
    clerk = await api.get(url, headers=bearer(container, "meridian-health", "u-clm-01"))
    assert "Maya Thompson" not in clerk.text
    assert "[[PII:NAME:" in clerk.text
    assert not await rows(container, AuditEvent, action="pii.revealed")
    officer = await api.get(url, headers=bearer(container, "meridian-health", "u-po-01"))
    assert "Maya Thompson" in officer.text
    assert {event.actor for event in await rows(container, AuditEvent, action="pii.revealed")} == {"u-po-01"}
