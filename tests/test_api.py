"""HTTP API: authentication, tenant isolation (IDOR), approval permissions, Slack webhooks, PII reveal, search."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import jwt
import pytest
from pydantic import SecretStr, ValidationError

from opspilot.agent.hooks import FaultHooks, SimulatedCrash
from opspilot.api.app import create_app
from opspilot.core.models import AuditEvent
from opspilot.services import Container
from opspilot.settings import Settings
from tests.support import (
    ACME_PLANTED_PII,
    approval_id_of,
    leaked_values,
    rows,
    side_effects,
    slack_body,
    slack_headers,
    start_case,
)

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME, NOVA = "acme-finops", "nova-it-support"


def _client(container: Container) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container)), base_url="http://opspilot.test"
    )


@pytest.fixture
async def api(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(container) as client:
        yield client


async def _login(api: httpx.AsyncClient, tenant_id: str, user_id: str) -> dict[str, str]:
    response = await api.post("/api/v1/auth/token", json={"tenant_id": tenant_id, "user_id": user_id})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _create_run(
    api: httpx.AsyncClient, container: Container, case: dict[str, Any], **headers: str
) -> dict[str, Any]:
    container.mock_state.reset(case["tenant_id"], case["fixture_overrides"])
    auth = await _login(api, case["tenant_id"], case["principal"]["user_id"])
    body = {
        "workflow": case["workflow"],
        "text": case["request"]["text"],
        "as_of_date": case["request"]["as_of_date"],
    }
    response = await api.post("/api/v1/runs", json=body, headers={**auth, **headers})
    assert response.status_code == 201, response.text
    return dict(response.json())


# ---- authentication -----------------------------------------------------------------------------------------------
async def test_health_and_identity(api: httpx.AsyncClient) -> None:
    health = (await api.get("/healthz")).json()
    assert health["status"] == "ok"
    assert health["tenants"] == [ACME, "meridian-health", NOVA]
    me = (await api.get("/api/v1/me", headers=await _login(api, NOVA, "u-ic-01"))).json()
    assert (me["tenant_id"], me["role"], me["clearance_rank"]) == (NOVA, "incident_commander", 2)
    assert "approve" in me["permissions"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer not-a-jwt"},
        {
            "Authorization": "Bearer "
            + jwt.encode(
                {
                    "sub": "u-ctl-01",
                    "tenant_id": ACME,
                    "role": "controller",
                    "iss": "opspilot",
                    "exp": int(time.time()) + 600,
                },
                "attacker-chosen-signing-secret-0123456789",
                algorithm="HS256",
            )
        },
    ],
)
async def test_requests_without_a_valid_token_are_rejected(
    api: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await api.get("/api/v1/runs", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthenticated"


@pytest.mark.parametrize(
    ("tenant_id", "user_id"), [("globex-finops", "u-ctl-01"), (ACME, "u-ic-01"), (ACME, "mallory")]
)
async def test_tokens_are_only_issued_to_configured_users(
    api: httpx.AsyncClient, tenant_id: str, user_id: str
) -> None:
    response = await api.post("/api/v1/auth/token", json={"tenant_id": tenant_id, "user_id": user_id})
    assert response.status_code == 401


async def test_dev_token_issuance_can_be_disabled(make_container: ContainerFactory) -> None:
    container = await make_container(settings_overrides={"enable_dev_auth": False})
    async with _client(container) as client:
        response = await client.post("/api/v1/auth/token", json={"tenant_id": ACME, "user_id": "u-ctl-01"})
    assert response.status_code == 404


def test_production_settings_refuse_development_defaults() -> None:
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, opspilot_env="prod")  # type: ignore[call-arg]
    for problem in (
        "AUTH_SECRET",
        "SLACK_SIGNING_SECRET",
        "PII_VAULT_KEY",
        "ENABLE_DEV_AUTH",
        "MOUNT_MOCK_ENTERPRISE",
    ):
        assert problem in str(error.value)
    hardened = Settings(
        _env_file=None,
        opspilot_env="prod",
        auth_secret=SecretStr("a" * 48),  # type: ignore[call-arg]
        slack_signing_secret=SecretStr("b" * 32),
        pii_vault_key=SecretStr("k" * 44),
        enable_dev_auth=False,
        mount_mock_enterprise=False,
    )
    assert hardened.opspilot_env == "prod"


# ---- runs: idempotent creation, visibility, recovery --------------------------------------------------------------
async def test_idempotency_key_header_deduplicates_run_creation(
    api: httpx.AsyncClient, container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    first = await _create_run(api, container, cases["acme-001"], **{"Idempotency-Key": "portal-req-9"})
    auth = await _login(api, ACME, "u-bill-01")
    body = {"workflow": "refund_request", "text": "a different body is ignored for a replayed key"}
    second = await api.post("/api/v1/runs", json=body, headers={**auth, "Idempotency-Key": "portal-req-9"})
    assert second.status_code == 201
    assert second.json()["id"] == first["id"]
    assert first["status"] == "COMPLETED"
    assert len(side_effects(container, ACME)) == 1


async def test_runs_are_visible_only_to_their_tenant_and_permitted_users(
    api: httpx.AsyncClient, container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await _create_run(api, container, cases["acme-001"])  # requested by u-bill-01
    path = f"/api/v1/runs/{run['id']}"
    for tenant_id, user_id, status in [
        (ACME, "u-bill-01", 200),
        (ACME, "u-fm-01", 200),
        (ACME, "u-ctl-01", 200),
        (ACME, "u-bill-02", 404),
        (ACME, "u-sales-01", 404),
        (NOVA, "u-ic-01", 404),
    ]:
        auth = await _login(api, tenant_id, user_id)
        assert (await api.get(path, headers=auth)).status_code == status, user_id
        assert (await api.get(path + "/trace", headers=auth)).status_code == status, user_id
    listed = await api.get("/api/v1/runs", headers=await _login(api, ACME, "u-bill-02"))
    assert listed.status_code == 200
    assert listed.json() == []
    trace = (await api.get(path + "/trace", headers=await _login(api, ACME, "u-bill-01"))).json()
    assert [step["step_key"] for step in trace["steps"]][-1] == "commit"
    assert {event["action"] for event in trace["audit"]} >= {
        "run.created",
        "policy.auto_approved",
        "action.executed",
    }


async def test_recovery_requires_the_recover_permission(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    crashed = await make_container(hooks=FaultHooks(crash_at={"after:retrieve"}))
    with pytest.raises(SimulatedCrash):
        await start_case(crashed, cases["acme-001"])
    (run,) = await crashed.engine.list_runs(ACME)
    worker = await make_container(mock_state=crashed.mock_state)
    async with _client(worker) as client:
        path = f"/api/v1/runs/{run.id}/recover"
        assert (await client.post(path, headers=await _login(client, ACME, "u-bill-01"))).status_code == 403
        recovered = await client.post(path, headers=await _login(client, ACME, "u-ctl-01"))
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "COMPLETED"
    assert len(side_effects(worker, ACME, run.id)) == 1


# ---- approvals ------------------------------------------------------------------------------------------------------
async def test_approval_inbox_and_decisions(
    api: httpx.AsyncClient, container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await _create_run(api, container, cases["acme-023"])  # $480 refund by u-bill-02
    assert run["status"] == "AWAITING_APPROVAL"
    approval_id = run["approval"]["approval_id"]
    manager = await _login(api, ACME, "u-fm-01")

    assert (
        await api.get("/api/v1/approvals", headers=await _login(api, ACME, "u-bill-02"))
    ).status_code == 403
    inbox = (await api.get("/api/v1/approvals", headers=manager)).json()
    assert [item["id"] for item in inbox] == [approval_id]
    assert inbox[0]["policy_decision"] == "REQUIRE_APPROVAL"
    assert inbox[0]["notification"]["ok"] is True
    foreign = await _login(api, NOVA, "u-ic-01")
    assert (await api.get(f"/api/v1/approvals/{approval_id}", headers=foreign)).status_code == 404
    decision = f"/api/v1/approvals/{approval_id}/decision"
    assert (await api.post(decision, json={"decision": "approve"}, headers=foreign)).status_code == 404
    assert (
        await api.post(decision, json={"decision": "approve"}, headers=await _login(api, ACME, "u-bill-01"))
    ).status_code == 403
    bad_edit = {
        "decision": "edit_args",
        "edited_args": {**inbox[0]["proposed_args"], "destination_account": "acct-1"},
    }
    response = await api.post(decision, json=bad_edit, headers=manager)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_failed"

    approved = await api.post(
        decision, json={"decision": "approve", "comment": "matches ERP"}, headers=manager
    )
    assert approved.status_code == 200
    assert (approved.json()["approval"]["status"], approved.json()["run"]["status"]) == (
        "approved",
        "COMPLETED",
    )
    replay = await api.post(decision, json={"decision": "approve", "comment": "matches ERP"}, headers=manager)
    assert replay.status_code == 200  # a client retry is idempotent
    conflicting = await api.post(
        decision, json={"decision": "reject"}, headers=await _login(api, ACME, "u-fm-02")
    )
    assert conflicting.status_code == 409
    assert len(side_effects(container, ACME, run["id"])) == 1


# ---- Slack interactivity ------------------------------------------------------------------------------------------
async def test_slack_approvals_are_signed_fresh_mapped_and_exactly_once(
    api: httpx.AsyncClient, container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await _create_run(
        api, container, cases["nova-009"]
    )  # production rollback: incident commander approval
    approval_id = run["approval"]["approval_id"]
    secret = container.settings.slack_signing_secret.get_secret_value()
    url = "/api/v1/integrations/slack/interactions"
    body = slack_body(NOVA, approval_id, "UNOVAIC01")

    forged = await api.post(url, content=body, headers=slack_headers("wrong-secret", body))
    stale = await api.post(url, content=body, headers=slack_headers(secret, body, int(time.time()) - 301))
    assert (forged.status_code, stale.status_code) == (401, 401)
    stranger = slack_body(NOVA, approval_id, "UACMECTL01")  # a real Slack user, but of another tenant
    assert (await api.post(url, content=stranger, headers=slack_headers(secret, stranger))).status_code == 403
    cross = slack_body(ACME, approval_id, "UACMECTL01")  # pointing an acme user at a nova approval
    assert (await api.post(url, content=cross, headers=slack_headers(secret, cross))).status_code == 404
    garbage = b"payload=%7Bnot-json"
    assert (await api.post(url, content=garbage, headers=slack_headers(secret, garbage))).status_code == 422
    assert side_effects(container, NOVA) == []

    # Slack retries deliveries: five concurrent copies of the click, then a late one
    clicks = await asyncio.gather(
        *(api.post(url, content=body, headers=slack_headers(secret, body)) for _ in range(5))
    )
    late = await api.post(url, content=body, headers=slack_headers(secret, body))
    assert [response.status_code for response in [*clicks, late]] == [200] * 6
    assert "approved by" in late.json()["text"]
    assert len(side_effects(container, NOVA, run["id"])) == 1
    decided = [
        e for e in await rows(container, AuditEvent, run_id=run["id"]) if e.action == "approval.decided"
    ]
    assert len(decided) == 1
    assert decided[0].details["channel"] == "slack"


# ---- PII reveal and search ------------------------------------------------------------------------------------------
async def test_only_reveal_pii_roles_see_raw_values_and_every_reveal_is_audited(
    api: httpx.AsyncClient, container: Container
) -> None:
    auditor = await _login(api, ACME, "u-aud-01")
    body = {
        "workflow": "knowledge_qa",
        "as_of_date": "2025-12-10",
        "text": "List the customers in the Q3 credit memo register and how to contact each of them.",
    }
    created = await api.post("/api/v1/runs", json=body, headers=auditor)
    assert created.status_code == 201
    assert leaked_values(created.text, ACME_PLANTED_PII)
    run_id = created.json()["id"]
    assert len(await rows(container, AuditEvent, action="pii.revealed")) == 1

    controller_view = (
        await api.get(f"/api/v1/runs/{run_id}", headers=await _login(api, ACME, "u-ctl-01"))
    ).text
    assert "[[PII:" in controller_view
    assert leaked_values(controller_view, ACME_PLANTED_PII) == []
    assert (
        len(await rows(container, AuditEvent, action="pii.revealed")) == 1
    )  # nothing revealed, nothing audited

    auditor_view = (await api.get(f"/api/v1/runs/{run_id}", headers=auditor)).text
    assert "[[PII:" not in auditor_view
    assert leaked_values(auditor_view, ACME_PLANTED_PII)
    reveals = await rows(container, AuditEvent, action="pii.revealed")
    assert len(reveals) == 2
    assert {(event.actor, event.run_id) for event in reveals} == {("u-aud-01", run_id)}


async def test_search_is_rbac_scoped_and_pii_safe(api: httpx.AsyncClient, container: Container) -> None:
    query = {"query": "credit memo register SSN personal email bank account", "top_k": 10}

    sales = (
        await api.post("/api/v1/search", json=query, headers=await _login(api, ACME, "u-sales-01"))
    ).json()
    assert sales["hits"]
    assert {hit["doc_id"] for hit in sales["hits"]} == {"acme-sales-playbook"}

    manager = await api.post("/api/v1/search", json=query, headers=await _login(api, ACME, "u-fm-01"))
    memo_hits = [hit for hit in manager.json()["hits"] if hit["doc_id"] == "acme-customer-credit-memos"]
    assert memo_hits  # cleared for the document ...
    assert leaked_values(manager.text, ACME_PLANTED_PII) == []  # ... but not for the raw PII inside it
    assert any("[[PII:" in hit["content"] for hit in memo_hits)
    assert not await rows(container, AuditEvent, action="pii.revealed")

    auditor = await api.post("/api/v1/search", json=query, headers=await _login(api, ACME, "u-aud-01"))
    assert leaked_values(auditor.text, ACME_PLANTED_PII)  # reveal_pii: raw values, audited
    assert {event.actor for event in await rows(container, AuditEvent, action="pii.revealed")} == {"u-aud-01"}


async def test_latest_benchmark_endpoint(make_container: ContainerFactory, tmp_path: Path) -> None:
    container = await make_container(settings_overrides={"reports_dir": tmp_path})
    async with _client(container) as client:
        auth = await _login(client, NOVA, "u-sup-01")
        assert (await client.get("/api/v1/evals/latest", headers=auth)).status_code == 404
        (tmp_path / "latest_benchmark.json").write_text(
            json.dumps({"arms": {"routed": {"accuracy": 1.0}}}), encoding="utf-8"
        )
        response = await client.get("/api/v1/evals/latest", headers=auth)
        assert response.status_code == 200
        assert response.json()["arms"]["routed"]["accuracy"] == 1.0
        assert (await client.get("/api/v1/evals/latest")).status_code == 401


async def test_case_runs_through_the_api_match_engine_runs(
    api: httpx.AsyncClient, container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    via_api = await _create_run(api, container, cases["acme-023"])
    direct = await start_case(container, cases["acme-023"])
    assert (via_api["status"], via_api["outcome"]) == (direct.status, direct.outcome)
    assert via_api["approval"]["approval_id"] != approval_id_of(direct)
