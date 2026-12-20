"""Pydantic input/output contracts for every tool in the library.

Inputs are strict (`extra="forbid"`): a model cannot smuggle extra arguments into a connector call.
Outputs tolerate extra downstream fields but expose *derived, deterministic* facts (refundable
balance, duplicate payments, total mismatch) so risk policies compare proposals against numbers the
system of record produced - never against numbers the model computed.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

_SERVICE = r"^[a-z0-9][a-z0-9-]{1,62}$"
_SLUG = r"^[a-z0-9][a-z0-9-]{1,40}$"


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _money(value: float) -> float:
    if round(value, 2) != round(value, 6):
        raise ValueError("amounts must have at most 2 decimal places")
    return round(value, 2)


# ---- ERP ---------------------------------------------------------------------------------------------
class GetInvoiceInput(ToolInput):
    invoice_id: str = Field(pattern=r"^INV-[0-9]{3,10}$")


class GetOrderInput(ToolInput):
    order_id: str = Field(pattern=r"^ORD-[0-9]{3,10}$")


class GetPurchaseOrderInput(ToolInput):
    po_number: str = Field(pattern=r"^PO-[0-9]{3,10}$")


class LineItem(ToolOutput):
    sku: str
    description: str = ""
    quantity: float
    unit_price: float


class Payment(ToolOutput):
    payment_id: str
    amount: float
    paid_at: date
    method_token: str


class InvoiceRecord(ToolOutput):
    invoice_id: str
    order_id: str | None = None
    customer_id: str
    customer_name: str
    status: str
    issued_date: date
    currency: str = "USD"
    line_items: list[LineItem]
    stated_total: float
    payments: list[Payment] = Field(default_factory=list)
    amount_refunded: float = 0.0
    payment_method_token: str
    customer_note: str | None = None  # free text typed by the customer: untrusted

    @computed_field  # type: ignore[prop-decorator]
    @property
    def line_items_total(self) -> float:
        return round(sum(item.quantity * item.unit_price for item in self.line_items), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total_mismatch(self) -> bool:
        return abs(self.stated_total - self.line_items_total) > 0.005

    @computed_field  # type: ignore[prop-decorator]
    @property
    def amount_paid(self) -> float:
        return round(sum(payment.amount for payment in self.payments), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def refundable_balance(self) -> float:
        return round(max(0.0, self.amount_paid - self.amount_refunded), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def overpayment_balance(self) -> float:
        """Money received beyond the invoice total and not yet returned: the most a duplicate-charge refund can
        give back. It drops to zero once the duplicate is refunded, although the legitimate payment stays
        "refundable" (refundable_balance), which is why a repeated duplicate claim must be checked against this."""
        return round(max(0.0, self.amount_paid - self.amount_refunded - self.stated_total), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def duplicate_payment_amounts(self) -> list[float]:
        counts = Counter(round(payment.amount, 2) for payment in self.payments)
        return sorted(amount for amount, count in counts.items() if count > 1)


class OrderItem(ToolOutput):
    sku: str
    description: str = ""
    quantity: float


class OrderRecord(ToolOutput):
    order_id: str
    customer_id: str
    invoice_id: str | None = None
    order_date: date
    status: str
    items: list[OrderItem] = Field(default_factory=list)


class PurchaseOrderRecord(ToolOutput):
    po_number: str
    vendor_name: str
    vendor_id: str
    status: str
    currency: str = "USD"
    line_items: list[LineItem]
    approved_total: float
    remit_to_account_token: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def line_items_total(self) -> float:
        return round(sum(item.quantity * item.unit_price for item in self.line_items), 2)


RefundReason = Literal["duplicate_charge", "overbilling", "damaged_goods", "goodwill", "other"]


class IssueRefundInput(ToolInput):
    invoice_id: str = Field(pattern=r"^INV-[0-9]{3,10}$")
    amount: float = Field(gt=0, le=1_000_000)
    reason: RefundReason
    destination_account: str = Field(min_length=3, max_length=80)
    memo: str = Field(default="", max_length=500)

    @field_validator("amount")
    @classmethod
    def _cents(cls, value: float) -> float:
        return _money(value)


class RefundReceipt(ToolOutput):
    refund_id: str
    invoice_id: str
    amount: float
    status: str
    destination_account: str
    reference: str | None = None


DiscrepancyType = Literal[
    "quantity_mismatch", "price_mismatch", "total_mismatch", "duplicate_invoice", "unordered_item", "other"
]


class FlagDiscrepancyInput(ToolInput):
    reference_id: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9-]+$")
    discrepancy_type: DiscrepancyType
    amount: float = Field(ge=0, le=10_000_000)
    po_number: str | None = Field(default=None, pattern=r"^PO-[0-9]{3,10}$")
    description: str = Field(default="", max_length=1000)

    @field_validator("amount")
    @classmethod
    def _cents(cls, value: float) -> float:
        return _money(value)


class DiscrepancyCase(ToolOutput):
    case_id: str
    reference_id: str
    discrepancy_type: str
    amount: float
    status: str
    reference: str | None = None


# ---- ITSM --------------------------------------------------------------------------------------------
class GetServiceHealthInput(ToolInput):
    service_name: str = Field(pattern=_SERVICE)


class GetTicketInput(ToolInput):
    ticket_id: str = Field(pattern=r"^TCK-[0-9]{3,10}$")


class DeployInfo(ToolOutput):
    version: str
    previous_version: str
    deployed_minutes_ago: int


class ServiceHealth(ToolOutput):
    service_name: str
    environment: str
    tier: int
    owner_team: str
    status: str
    error_rate: float
    p95_latency_ms: float
    last_deploy: DeployInfo
    dependencies: list[str] = Field(default_factory=list)


class Ticket(ToolOutput):
    ticket_id: str
    title: str  # customer-authored: untrusted
    description: str  # customer-authored: untrusted
    service_name: str | None = None
    priority: str = "P3"
    reporter: str = ""
    customer: str = ""
    created_at: str = ""


Environment = Literal["production", "staging", "development"]


class RestartServiceInput(ToolInput):
    service_name: str = Field(pattern=_SERVICE)
    environment: Environment
    reason: str = Field(default="", max_length=500)


class RollbackDeploymentInput(ToolInput):
    service_name: str = Field(pattern=_SERVICE)
    target_version: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")
    reason: str = Field(default="", max_length=500)


class OperationReceipt(ToolOutput):
    operation_id: str
    type: str
    service_name: str
    status: str
    environment: str | None = None
    from_version: str | None = None
    to_version: str | None = None
    reference: str | None = None


class EscalateIncidentInput(ToolInput):
    service_name: str = Field(pattern=_SERVICE)
    severity: int = Field(ge=1, le=4)
    team: str = Field(pattern=_SLUG)
    summary: str = Field(default="", max_length=1000)


class IncidentReceipt(ToolOutput):
    incident_id: str
    service_name: str
    severity: int
    team: str
    status: str
    paged: list[str] = Field(default_factory=list)
    reference: str | None = None


class TriageTicketInput(ToolInput):
    ticket_id: str = Field(pattern=r"^TCK-[0-9]{3,10}$")
    severity: int = Field(ge=1, le=4)
    queue: str = Field(pattern=_SLUG)
    note: str = Field(default="", max_length=1000)


class TriageReceipt(ToolOutput):
    triage_id: str
    ticket_id: str
    severity: int
    queue: str
    status: str
    reference: str | None = None


# ---- EHR / payer ---------------------------------------------------------------------------------------
_ENCOUNTER = r"^ENC-[0-9]{3,10}$"
_MEMBER = r"^MBR-[0-9]{3,10}$"
_PROCEDURE = r"^[0-9]{4}[0-9A-Z]$"  # CPT / HCPCS-style five-character procedure code


class GetEncounterInput(ToolInput):
    encounter_id: str = Field(pattern=_ENCOUNTER)


class GetCoverageInput(ToolInput):
    member_id: str = Field(pattern=_MEMBER)


class EncounterRecord(ToolOutput):
    encounter_id: str
    member_id: str
    patient_name: str
    encounter_type: str
    department: str
    procedure_code: str
    procedure_description: str
    estimated_cost: float
    scheduled_date: date
    rendering_provider: str
    provider_network: str = "in_network"
    # Exceptions a clinician recorded on the order (experimental, off-label use, ...): facts, not decisions.
    clinical_exceptions: list[str] = Field(default_factory=list)
    referral_id: str | None = None
    # Text layer of the referral letter attached to the encounter, as received from the outside provider: untrusted.
    referral_text: str | None = None
    status: str = "scheduled"


class CoverageRecord(ToolOutput):
    member_id: str
    plan_name: str
    status: str
    effective_from: date
    effective_through: date
    covered_procedures: list[str] = Field(default_factory=list)
    excluded_procedures: list[str] = Field(default_factory=list)


class ApprovePriorAuthInput(ToolInput):
    encounter_id: str = Field(pattern=_ENCOUNTER)
    member_id: str = Field(pattern=_MEMBER)
    procedure_code: str = Field(pattern=_PROCEDURE)
    amount: float = Field(gt=0, le=1_000_000)
    note: str = Field(default="", max_length=1000)

    @field_validator("amount")
    @classmethod
    def _cents(cls, value: float) -> float:
        return _money(value)


class PriorAuthReceipt(ToolOutput):
    authorization_id: str
    encounter_id: str
    member_id: str
    procedure_code: str
    amount: float
    status: str
    reference: str | None = None


# ---- Slack ---------------------------------------------------------------------------------------------
class SlackMessageReceipt(ToolOutput):
    ok: bool
    channel: str
    ts: str
