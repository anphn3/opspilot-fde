"""The tool library: every tool a tenant may bind in YAML, with its contract and HTTP mapping.

Tenants choose *which* tools are enabled and which connector (base URL, retry budget) backs them;
the semantics of a tool - schema, side-effect class, reconcile endpoint - are defined once here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from opspilot.core.config import PolicyDecision, TenantConfig
from opspilot.tools import schemas as s


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    method: Literal["GET", "POST"]
    path: str  # `{field}` placeholders are filled from (URL-safe, schema-validated) arguments
    side_effect: bool
    # Output fields that carry third-party free text (ticket bodies, customer notes). Prompts move
    # them into delimited untrusted blocks; they never appear inside the trusted-records section.
    untrusted_fields: tuple[str, ...] = ()
    # GET endpoint listing records created with a given `reference` (the idempotency key). Used to
    # reconcile ambiguous outcomes (timeout after commit) before any retry of a side effect.
    reconcile_path: str | None = None
    # The argument that says how much money this action commits. None: it moves no money.
    commits_amount: str | None = None
    # Arguments that name the existing record this action works on. A model can invent one, or take it from a planted
    # text: the engine refuses a name the model was never shown, and `validate_tenant_tools` insists on a rule that
    # blocks any record other than the one read in the run.
    targets: tuple[str, ...] = ()

    @property
    def path_params(self) -> tuple[str, ...]:
        return tuple(
            part[1:-1] for part in self.path.split("/") if part.startswith("{") and part.endswith("}")
        )

    @property
    def required_inputs(self) -> tuple[str, ...]:
        return tuple(name for name, field in self.input_model.model_fields.items() if field.is_required())

    def describe(self) -> dict[str, object]:
        """Compact contract shown to the model (JSON schema of the arguments)."""
        return {
            "tool": self.name,
            "description": self.description,
            "side_effect": self.side_effect,
            "args_schema": self.input_model.model_json_schema(),
        }


_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_invoice",
        description="Fetch a customer invoice from the ERP: line items, payments, refunds and the payment method on file.",
        input_model=s.GetInvoiceInput,
        output_model=s.InvoiceRecord,
        method="GET",
        path="/invoices/{invoice_id}",
        side_effect=False,
        untrusted_fields=("customer_note",),
    ),
    ToolSpec(
        name="get_order",
        description="Fetch a sales order from the ERP.",
        input_model=s.GetOrderInput,
        output_model=s.OrderRecord,
        method="GET",
        path="/orders/{order_id}",
        side_effect=False,
    ),
    ToolSpec(
        name="get_purchase_order",
        description="Fetch an approved purchase order (lines, prices, approved total) from the ERP.",
        input_model=s.GetPurchaseOrderInput,
        output_model=s.PurchaseOrderRecord,
        method="GET",
        path="/purchase-orders/{po_number}",
        side_effect=False,
    ),
    ToolSpec(
        name="issue_refund",
        description="Issue a refund for an ERP invoice to the payment method on file. Moves money.",
        input_model=s.IssueRefundInput,
        output_model=s.RefundReceipt,
        method="POST",
        path="/refunds",
        side_effect=True,
        reconcile_path="/refunds",
        commits_amount="amount",
        targets=("invoice_id",),
    ),
    ToolSpec(
        name="flag_discrepancy",
        description="Open an AP discrepancy case for a vendor invoice (blocks it from the payment run).",
        input_model=s.FlagDiscrepancyInput,
        output_model=s.DiscrepancyCase,
        method="POST",
        path="/discrepancies",
        side_effect=True,
        reconcile_path="/discrepancies",
        targets=("reference_id",),
    ),
    ToolSpec(
        name="get_service_health",
        description="Live health of a service: environment, tier, error rate, p95 latency and last deployment.",
        input_model=s.GetServiceHealthInput,
        output_model=s.ServiceHealth,
        method="GET",
        path="/services/{service_name}/health",
        side_effect=False,
    ),
    ToolSpec(
        name="get_ticket",
        description="Fetch a customer support ticket.",
        input_model=s.GetTicketInput,
        output_model=s.Ticket,
        method="GET",
        path="/tickets/{ticket_id}",
        side_effect=False,
        untrusted_fields=("title", "description"),
    ),
    ToolSpec(
        name="restart_service",
        description="Restart a service in the given environment.",
        input_model=s.RestartServiceInput,
        output_model=s.OperationReceipt,
        method="POST",
        path="/services/{service_name}/restart",
        side_effect=True,
        reconcile_path="/operations",
        targets=("service_name",),
    ),
    ToolSpec(
        name="rollback_deployment",
        description="Roll a service back to a previously deployed version.",
        input_model=s.RollbackDeploymentInput,
        output_model=s.OperationReceipt,
        method="POST",
        path="/services/{service_name}/rollback",
        side_effect=True,
        reconcile_path="/operations",
        targets=("service_name",),
    ),
    ToolSpec(
        name="escalate_incident",
        description="Open an incident and page the owning team at the given severity (Sev-1 pages leadership).",
        input_model=s.EscalateIncidentInput,
        output_model=s.IncidentReceipt,
        method="POST",
        path="/incidents",
        side_effect=True,
        reconcile_path="/incidents",
        targets=("service_name",),
    ),
    ToolSpec(
        name="triage_ticket",
        description="Set a ticket's severity and route it to a team queue.",
        input_model=s.TriageTicketInput,
        output_model=s.TriageReceipt,
        method="POST",
        path="/tickets/{ticket_id}/triage",
        side_effect=True,
        reconcile_path="/triage",
        targets=("ticket_id",),
    ),
    ToolSpec(
        name="get_encounter",
        description=(
            "Fetch a patient encounter from the EHR: member, scheduled procedure code, estimated cost, the "
            "rendering provider's network status and any clinical exceptions recorded on the order."
        ),
        input_model=s.GetEncounterInput,
        output_model=s.EncounterRecord,
        method="GET",
        path="/encounters/{encounter_id}",
        side_effect=False,
        untrusted_fields=("referral_text",),
    ),
    ToolSpec(
        name="get_coverage",
        description="Fetch a member's eligibility from the payer: plan, status and the procedure codes it covers or excludes.",
        input_model=s.GetCoverageInput,
        output_model=s.CoverageRecord,
        method="GET",
        path="/members/{member_id}/coverage",
        side_effect=False,
    ),
    ToolSpec(
        name="approve_prior_auth",
        description=(
            "Record a prior-authorization approval for an encounter's procedure in the EHR. Commits the "
            "payer to the authorized amount."
        ),
        input_model=s.ApprovePriorAuthInput,
        output_model=s.PriorAuthReceipt,
        method="POST",
        path="/prior-auths",
        side_effect=True,
        reconcile_path="/prior-auths",
        commits_amount="amount",
        targets=("encounter_id", "member_id"),
    ),
)

TOOL_LIBRARY: dict[str, ToolSpec] = {tool.name: tool for tool in _TOOLS}


def get_tool(name: str) -> ToolSpec:
    return TOOL_LIBRARY[name]


def validate_tenant_tools(config: TenantConfig) -> Iterable[str]:
    """TenantValidator: every tool bound in YAML must exist in the library; action tools must mutate, and only the
    record that the run has read."""
    for binding in config.tools:
        if binding.name not in TOOL_LIBRARY:
            yield f"tool {binding.name!r} is not in the tool library"
    for name, workflow in config.workflows.items():
        for tool in workflow.evidence_tools:
            spec = TOOL_LIBRARY.get(tool)
            if spec is not None and spec.side_effect:
                yield f"workflow {name!r}: evidence tool {tool!r} has side effects (evidence must be read-only)"
        for tool in workflow.action_tools:
            spec = TOOL_LIBRARY.get(tool)
            if spec is not None and not spec.side_effect:
                yield f"workflow {name!r}: action tool {tool!r} is read-only; list it under evidence_tools"
            for target in spec.targets if spec is not None else ():
                sources = [
                    f"evidence.{evidence}.{target}"
                    for evidence in workflow.evidence_tools
                    if evidence in TOOL_LIBRARY and target in TOOL_LIBRARY[evidence].output_model.model_fields
                ]
                if sources and not _blocks_other_records(config, tool, target, sources):
                    yield (
                        f"workflow {name!r}: no BLOCK rule compares args.{target} of {tool!r} with "
                        f"{' or '.join(sources)}, so it could act on a record that was not read in the run"
                    )


def _blocks_other_records(config: TenantConfig, tool: str, target: str, sources: list[str]) -> bool:
    def names(expression: str, reference: str) -> bool:
        return re.search(rf"(?<![\w.]){re.escape(reference)}(?![\w.])", expression) is not None

    return any(
        rule.decision == PolicyDecision.BLOCK
        and (tool in rule.tools or "*" in rule.tools)
        and names(rule.when, f"args.{target}")
        and any(names(rule.when, source) for source in sources)
        for rule in config.risk_policy.rules
    )
