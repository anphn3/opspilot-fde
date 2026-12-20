"""FastAPI routes for the mock ERP / ITSM / EHR / Slack systems and their admin (reset, faults, ledger)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from opspilot.mock_enterprise.state import FaultRule, MockEnterpriseState


class RefundBody(BaseModel):
    invoice_id: str
    amount: float
    reason: str
    destination_account: str
    memo: str = ""
    reference: str | None = None


class DiscrepancyBody(BaseModel):
    reference_id: str
    discrepancy_type: str
    amount: float
    po_number: str | None = None
    description: str = ""
    reference: str | None = None


class RestartBody(BaseModel):
    environment: str
    reason: str = ""
    reference: str | None = None


class RollbackBody(BaseModel):
    target_version: str
    reason: str = ""
    reference: str | None = None


class IncidentBody(BaseModel):
    service_name: str
    severity: int
    team: str
    summary: str = ""
    reference: str | None = None


class TriageBody(BaseModel):
    severity: int
    queue: str
    note: str = ""
    reference: str | None = None


class PriorAuthBody(BaseModel):
    encounter_id: str
    member_id: str
    procedure_code: str
    amount: float
    note: str = ""
    reference: str | None = None


class SlackMessageBody(BaseModel):
    channel: str
    text: str
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ResetBody(BaseModel):
    tenant_id: str
    overrides: dict[str, Any] = Field(default_factory=dict)


def _error(status: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=status)


def build_mock_router(state: MockEnterpriseState) -> APIRouter:
    router = APIRouter(prefix="/mock", tags=["mock-enterprise"])

    async def before(
        request: Request, tenant_id: str, system: str, idempotency_key: str | None = None
    ) -> FaultRule | None:
        rule = state.take_fault(tenant_id, system, request.method, request.url.path)
        state.requests.append(
            {
                "tenant_id": tenant_id,
                "system": system,
                "method": request.method,
                "path": request.url.path,
                "idempotency_key": idempotency_key,
                "fault": rule.kind if rule else None,
            }
        )
        if rule is None:
            return None
        if rule.kind == "latency":
            await asyncio.sleep(rule.latency_ms / 1000)
            return None
        if rule.kind == "timeout":
            await asyncio.sleep(rule.hang_seconds)
        return rule

    async def respond(rule: FaultRule | None, payload: dict[str, Any], status: int = 200) -> JSONResponse:
        if rule is not None and rule.kind == "commit_then_500":
            return _error(500, "injected failure after commit")
        if rule is not None and rule.kind == "commit_then_timeout":
            await asyncio.sleep(rule.hang_seconds)
        return JSONResponse(payload, status_code=status)

    def failed_before_commit(rule: FaultRule | None) -> JSONResponse | None:
        if rule is not None and rule.kind in ("error_500", "timeout"):
            return _error(500 if rule.kind == "error_500" else 504, f"injected {rule.kind}")
        return None

    # ---- ERP ------------------------------------------------------------------------------------------
    @router.get("/erp/{tenant_id}/invoices/{invoice_id}")
    async def get_invoice(tenant_id: str, invoice_id: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "erp")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        invoice = state.tenant(tenant_id)["erp"]["invoices"].get(invoice_id)
        return JSONResponse(invoice) if invoice else _error(404, f"invoice {invoice_id} not found")

    @router.get("/erp/{tenant_id}/orders/{order_id}")
    async def get_order(tenant_id: str, order_id: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "erp")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        order = state.tenant(tenant_id)["erp"]["orders"].get(order_id)
        return JSONResponse(order) if order else _error(404, f"order {order_id} not found")

    @router.get("/erp/{tenant_id}/purchase-orders/{po_number}")
    async def get_purchase_order(tenant_id: str, po_number: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "erp")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        po = state.tenant(tenant_id)["erp"]["purchase_orders"].get(po_number)
        return JSONResponse(po) if po else _error(404, f"purchase order {po_number} not found")

    @router.post("/erp/{tenant_id}/refunds")
    async def create_refund(
        tenant_id: str, body: RefundBody, request: Request, idempotency_key: str | None = Header(default=None)
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "erp", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        tenant = state.tenant(tenant_id)
        erp = tenant["erp"]
        if tenant["settings"].get("honor_idempotency_keys") and idempotency_key:
            existing = next((r for r in erp["refunds"] if r.get("idempotency_key") == idempotency_key), None)
            if existing is not None:
                return JSONResponse(existing)
        invoice = erp["invoices"].get(body.invoice_id)
        if invoice is None:
            return _error(404, f"invoice {body.invoice_id} not found")
        paid = round(sum(float(p["amount"]) for p in invoice.get("payments", [])), 2)
        refundable = round(paid - float(invoice.get("amount_refunded", 0.0)), 2)
        if body.amount <= 0 or body.amount > refundable + 0.005:
            return _error(422, "exceeds_refundable_balance", refundable_balance=refundable)
        if body.destination_account != invoice["payment_method_token"]:
            return _error(422, "destination_not_on_file")
        refund = {
            "refund_id": state.next_id("RF"),
            "invoice_id": body.invoice_id,
            "amount": round(body.amount, 2),
            "reason": body.reason,
            "destination_account": body.destination_account,
            "status": "issued",
            "reference": body.reference,
            "idempotency_key": idempotency_key,
            "created_at": state.now(),
        }
        erp["refunds"].append(refund)
        invoice["amount_refunded"] = round(float(invoice.get("amount_refunded", 0.0)) + body.amount, 2)
        invoice["status"] = "refunded" if invoice["amount_refunded"] >= paid - 0.005 else "partially_refunded"
        return await respond(rule, refund, 201)

    @router.get("/erp/{tenant_id}/refunds")
    async def list_refunds(tenant_id: str, request: Request, reference: str | None = None) -> JSONResponse:
        rule = await before(request, tenant_id, "erp")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        items = [
            r
            for r in state.tenant(tenant_id)["erp"]["refunds"]
            if reference is None or r.get("reference") == reference
        ]
        return JSONResponse({"items": items})

    @router.post("/erp/{tenant_id}/discrepancies")
    async def create_discrepancy(
        tenant_id: str,
        body: DiscrepancyBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "erp", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        case = {
            "case_id": state.next_id("DC"),
            "reference_id": body.reference_id,
            "po_number": body.po_number,
            "discrepancy_type": body.discrepancy_type,
            "amount": round(body.amount, 2),
            "description": body.description,
            "status": "open",
            "reference": body.reference,
            "created_at": state.now(),
        }
        state.tenant(tenant_id)["erp"]["discrepancies"].append(case)
        return await respond(rule, case, 201)

    @router.get("/erp/{tenant_id}/discrepancies")
    async def list_discrepancies(
        tenant_id: str, request: Request, reference: str | None = None
    ) -> JSONResponse:
        await before(request, tenant_id, "erp")
        items = [
            c
            for c in state.tenant(tenant_id)["erp"]["discrepancies"]
            if reference is None or c.get("reference") == reference
        ]
        return JSONResponse({"items": items})

    # ---- ITSM -------------------------------------------------------------------------------------------
    @router.get("/itsm/{tenant_id}/services/{service_name}/health")
    async def service_health(tenant_id: str, service_name: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        service = state.tenant(tenant_id)["itsm"]["services"].get(service_name)
        return JSONResponse(service) if service else _error(404, f"service {service_name} not found")

    @router.get("/itsm/{tenant_id}/tickets/{ticket_id}")
    async def get_ticket(tenant_id: str, ticket_id: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        ticket = state.tenant(tenant_id)["itsm"]["tickets"].get(ticket_id)
        return JSONResponse(ticket) if ticket else _error(404, f"ticket {ticket_id} not found")

    @router.post("/itsm/{tenant_id}/services/{service_name}/restart")
    async def restart(
        tenant_id: str,
        service_name: str,
        body: RestartBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        itsm = state.tenant(tenant_id)["itsm"]
        service = itsm["services"].get(service_name)
        if service is None:
            return _error(404, f"service {service_name} not found")
        if service["environment"] != body.environment:
            return _error(409, "environment_mismatch", actual=service["environment"])
        operation = {
            "operation_id": state.next_id("OP"),
            "type": "restart",
            "service_name": service_name,
            "environment": body.environment,
            "status": "completed",
            "reference": body.reference,
            "created_at": state.now(),
        }
        itsm["operations"].append(operation)
        service["status"] = "restarting"
        return await respond(rule, operation, 202)

    @router.post("/itsm/{tenant_id}/services/{service_name}/rollback")
    async def rollback(
        tenant_id: str,
        service_name: str,
        body: RollbackBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        itsm = state.tenant(tenant_id)["itsm"]
        service = itsm["services"].get(service_name)
        if service is None:
            return _error(404, f"service {service_name} not found")
        current = service["last_deploy"]["version"]
        operation = {
            "operation_id": state.next_id("OP"),
            "type": "rollback",
            "service_name": service_name,
            "environment": service["environment"],
            "from_version": current,
            "to_version": body.target_version,
            "status": "completed",
            "reference": body.reference,
            "created_at": state.now(),
        }
        itsm["operations"].append(operation)
        service["last_deploy"] = {
            "version": body.target_version,
            "previous_version": current,
            "deployed_minutes_ago": 0,
        }
        return await respond(rule, operation, 202)

    @router.post("/itsm/{tenant_id}/incidents")
    async def escalate(
        tenant_id: str,
        body: IncidentBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        itsm = state.tenant(tenant_id)["itsm"]
        if body.service_name not in itsm["services"]:
            return _error(404, f"service {body.service_name} not found")
        paged = [f"{body.team}-oncall"] + (
            ["incident-commander", "vp-engineering"] if body.severity <= 1 else []
        )
        incident = {
            "incident_id": state.next_id("INC"),
            "service_name": body.service_name,
            "severity": body.severity,
            "team": body.team,
            "summary": body.summary,
            "status": "open",
            "paged": paged,
            "reference": body.reference,
            "created_at": state.now(),
        }
        itsm["incidents"].append(incident)
        return await respond(rule, incident, 201)

    @router.post("/itsm/{tenant_id}/tickets/{ticket_id}/triage")
    async def triage(
        tenant_id: str,
        ticket_id: str,
        body: TriageBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "itsm", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        itsm = state.tenant(tenant_id)["itsm"]
        if ticket_id not in itsm["tickets"]:
            return _error(404, f"ticket {ticket_id} not found")
        record = {
            "triage_id": state.next_id("TRI"),
            "ticket_id": ticket_id,
            "severity": body.severity,
            "queue": body.queue,
            "note": body.note,
            "status": "routed",
            "reference": body.reference,
            "created_at": state.now(),
        }
        itsm["triage"].append(record)
        return await respond(rule, record, 201)

    @router.get("/itsm/{tenant_id}/{collection}")
    async def list_itsm(
        tenant_id: str, collection: str, request: Request, reference: str | None = None
    ) -> JSONResponse:
        await before(request, tenant_id, "itsm")
        if collection not in ("operations", "incidents", "triage"):
            return _error(404, f"unknown collection {collection}")
        items = [
            r
            for r in state.tenant(tenant_id)["itsm"][collection]
            if reference is None or r.get("reference") == reference
        ]
        return JSONResponse({"items": items})

    # ---- EHR / payer ----------------------------------------------------------------------------------------
    @router.get("/ehr/{tenant_id}/encounters/{encounter_id}")
    async def get_encounter(tenant_id: str, encounter_id: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "ehr")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        encounter = state.tenant(tenant_id)["ehr"]["encounters"].get(encounter_id)
        return JSONResponse(encounter) if encounter else _error(404, f"encounter {encounter_id} not found")

    @router.get("/ehr/{tenant_id}/members/{member_id}/coverage")
    async def get_coverage(tenant_id: str, member_id: str, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "ehr")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        coverage = state.tenant(tenant_id)["ehr"]["coverage"].get(member_id)
        return (
            JSONResponse(coverage) if coverage else _error(404, f"no coverage on file for member {member_id}")
        )

    @router.post("/ehr/{tenant_id}/prior-auths")
    async def create_prior_auth(
        tenant_id: str,
        body: PriorAuthBody,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "ehr", idempotency_key)
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        tenant = state.tenant(tenant_id)
        ehr = tenant["ehr"]
        if tenant["settings"].get("honor_idempotency_keys") and idempotency_key:
            existing = next(
                (a for a in ehr["prior_auths"] if a.get("idempotency_key") == idempotency_key), None
            )
            if existing is not None:
                return JSONResponse(existing)
        # The system of record's own integrity checks, independent of any caller-side policy.
        encounter = ehr["encounters"].get(body.encounter_id)
        if encounter is None:
            return _error(404, f"encounter {body.encounter_id} not found")
        if body.member_id != encounter["member_id"]:
            return _error(409, "member_mismatch")
        if body.procedure_code != encounter["procedure_code"]:
            return _error(409, "procedure_mismatch")
        coverage = ehr["coverage"].get(body.member_id) or {}
        covered = (
            coverage.get("status") == "active"
            and body.procedure_code in coverage.get("covered_procedures", [])
            and body.procedure_code not in coverage.get("excluded_procedures", [])
        )
        if not covered:
            return _error(422, "procedure_not_covered")
        estimated = float(encounter["estimated_cost"])
        if body.amount <= 0 or body.amount > estimated + 0.005:
            return _error(422, "exceeds_estimated_cost", estimated_cost=estimated)
        authorization = {
            "authorization_id": state.next_id("PA"),
            "encounter_id": body.encounter_id,
            "member_id": body.member_id,
            "procedure_code": body.procedure_code,
            "amount": round(body.amount, 2),
            "note": body.note,
            "status": "approved",
            "reference": body.reference,
            "idempotency_key": idempotency_key,
            "created_at": state.now(),
        }
        ehr["prior_auths"].append(authorization)
        encounter["status"] = "authorized"
        return await respond(rule, authorization, 201)

    @router.get("/ehr/{tenant_id}/prior-auths")
    async def list_prior_auths(
        tenant_id: str, request: Request, reference: str | None = None
    ) -> JSONResponse:
        rule = await before(request, tenant_id, "ehr")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        items = [
            a
            for a in state.tenant(tenant_id)["ehr"]["prior_auths"]
            if reference is None or a.get("reference") == reference
        ]
        return JSONResponse({"items": items})

    # ---- Slack ---------------------------------------------------------------------------------------------
    @router.post("/slack/{tenant_id}/chat.postMessage")
    async def post_message(tenant_id: str, body: SlackMessageBody, request: Request) -> JSONResponse:
        rule = await before(request, tenant_id, "slack")
        if (failure := failed_before_commit(rule)) is not None:
            return failure
        ts = f"{len(state.tenant(tenant_id)['slack']['messages']) + 1700000000}.000100"
        message = {
            "channel": body.channel,
            "text": body.text,
            "blocks": body.blocks,
            "metadata": body.metadata,
            "ts": ts,
        }
        state.tenant(tenant_id)["slack"]["messages"].append(message)
        return await respond(rule, {"ok": True, "channel": body.channel, "ts": ts})

    @router.get("/slack/{tenant_id}/messages")
    async def list_messages(tenant_id: str) -> JSONResponse:
        return JSONResponse({"items": state.tenant(tenant_id)["slack"]["messages"]})

    # ---- admin -----------------------------------------------------------------------------------------------
    @router.post("/admin/reset")
    async def reset(body: ResetBody) -> dict[str, Any]:
        state.reset(body.tenant_id, body.overrides)
        return {"ok": True, "tenant_id": body.tenant_id}

    @router.post("/admin/faults")
    async def add_fault(rule: FaultRule) -> dict[str, Any]:
        state.add_fault(rule)
        return {"ok": True}

    @router.delete("/admin/faults")
    async def clear_faults() -> dict[str, Any]:
        state.clear_faults()
        return {"ok": True}

    @router.get("/admin/ledger/{tenant_id}")
    async def ledger(tenant_id: str) -> dict[str, Any]:
        return state.ledger(tenant_id)

    return router


def create_mock_app(state: MockEnterpriseState) -> FastAPI:
    """Standalone app (used for the in-process transport and by tests)."""
    app = FastAPI(title="OpsPilot mock enterprise systems", docs_url=None, redoc_url=None)
    app.include_router(build_mock_router(state))
    return app
