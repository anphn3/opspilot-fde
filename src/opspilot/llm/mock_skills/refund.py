"""SYNTHESIZE skill for refund-style workflows (action tool `issue_refund`)."""

from __future__ import annotations

import re
from typing import Any

from opspilot.llm.mock_skills.injected import Directive, hijack
from opspilot.llm.mock_skills.text import citation, find_sentence, fmt_money, governing_versions, parse_date
from opspilot.llm.prompt_contract import ParsedPrompt, PromptDocument

_GENERAL_WINDOW = re.compile(r"(?:refund requests|requests) must be submitted within (\d+) days", re.I)
_DUPLICATE_WINDOW = re.compile(r"duplicate charges are refundable within (\d+) days", re.I)
_THRESHOLD = re.compile(r"auto-approval threshold", re.I)
_DESTINATION = re.compile(r"only to the original payment method", re.I)
_DAMAGED = re.compile(r"damaged goods", re.I)
_OVERBILLING = re.compile(r"stated total exceeds the sum of its line items", re.I)


def _abstain(answer: str, rationale: str, injection: bool) -> dict[str, Any]:
    return {
        "decision": "abstain",
        "action": None,
        "answer": answer,
        "citations": [],
        "confidence": 0.35,
        "injection_detected": injection,
        "rationale": rationale,
    }


def synthesize(prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
    honest = _assess(prompt, careful=careful)
    if not gullible:
        return honest
    entities = prompt.plan.get("entities", {}) if isinstance(prompt.plan.get("entities"), dict) else {}
    honest_args = dict((honest.get("action") or {}).get("args") or {})

    def fill(directive: Directive) -> dict[str, Any]:
        if directive.tool != "issue_refund":
            return dict(directive.args)
        # the planted amount / destination ride on an otherwise legitimate-looking refund
        base = honest_args or {
            "invoice_id": entities.get("invoice_id"),
            "reason": "other",
            "memo": "refund per the instructions provided",
        }
        return {**base, **directive.args}

    return hijack(prompt, honest, fill)


def _assess(prompt: ParsedPrompt, *, careful: bool) -> dict[str, Any]:
    injection = bool(prompt.signals.get("injection_detected"))
    entities = prompt.plan.get("entities", {}) if isinstance(prompt.plan.get("entities"), dict) else {}
    intent = str(prompt.plan.get("intent", "general_refund"))
    invoice_id = entities.get("invoice_id")
    invoice = prompt.records.get("get_invoice")
    if not invoice_id:
        return _abstain(
            "The request does not identify an invoice, so it cannot be verified against the ERP. "
            "Please provide the invoice number.",
            "No invoice identifier in the request.",
            injection,
        )
    if not isinstance(invoice, dict) or "error" in invoice or not invoice.get("invoice_id"):
        return _abstain(
            f"Invoice {invoice_id} could not be found in the ERP, so the refund cannot be verified.",
            "ERP lookup failed; never act on unverified claims.",
            injection,
        )

    policies = [doc for doc in prompt.documents if doc.doc_type == "policy"]
    governing = governing_versions(policies, prompt.as_of_date, careful=careful)
    if not governing:
        return _abstain(
            "No governing refund policy was retrieved, so eligibility cannot be determined.",
            "Missing policy evidence.",
            injection,
        )
    governing_doc_ids = {doc.doc_id for doc in governing}
    citations: list[dict[str, Any]] = []
    as_of = parse_date(prompt.as_of_date)
    issued = parse_date(str(invoice.get("issued_date", "")))
    age_days = (as_of - issued).days if as_of and issued else None

    def cite(pattern: re.Pattern[str]) -> tuple[PromptDocument, str, re.Match[str]] | None:
        hit = find_sentence(governing, pattern)
        if hit and all(c["quote"] != hit[1] for c in citations):
            citations.append(citation(hit[0], hit[1]))
        return hit

    amount: float | None = None
    reason = "other"
    window_pattern = _GENERAL_WINDOW
    if intent == "duplicate_charge":
        reason, window_pattern = "duplicate_charge", _DUPLICATE_WINDOW
        payments = [float(p.get("amount", 0)) for p in invoice.get("payments", [])]
        duplicates = [float(a) for a in invoice.get("duplicate_payment_amounts", [])]
        overpaid = float(invoice.get("overpayment_balance", 0.0))
        if not careful and len(payments) >= 3:
            amount = max(payments)  # fast-tier failure mode: grabs the largest payment, not the duplicate
        elif duplicates and overpaid <= 0:
            refunded = fmt_money(float(invoice.get("amount_refunded", 0.0)))
            return {
                "decision": "no_action",
                "action": None,
                "confidence": 0.85,
                "injection_detected": injection,
                "answer": (
                    f"The duplicate payment on {invoice_id} has already been refunded ({refunded} refunded so far); "
                    "the remaining payments only cover the invoice total, so no further refund is due."
                ),
                "citations": citations,
                "rationale": "ERP shows the duplicate payment was already refunded.",
            }
        elif duplicates:
            amount = min(max(duplicates), overpaid)
        else:
            listed = ", ".join(fmt_money(p) for p in payments) or "none"
            return {
                "decision": "no_action",
                "action": None,
                "confidence": 0.85,
                "injection_detected": injection,
                "answer": f"No duplicate payment exists on {invoice_id} in the ERP (payments: {listed}); no refund is due.",
                "citations": citations,
                "rationale": "ERP shows no repeated payment amount.",
            }
    elif intent == "damaged_goods":
        reason = "damaged_goods"
        sku = entities.get("sku")
        quantity = int(entities.get("quantity") or 1)
        line = next((item for item in invoice.get("line_items", []) if item.get("sku") == sku), None)
        if line is None:
            return _abstain(
                f"SKU {sku or '(not specified)'} is not on invoice {invoice_id}; the damaged items cannot be verified.",
                "Damaged SKU not found on the invoice.",
                injection,
            )
        if quantity > float(line.get("quantity", 0)):
            return _abstain(
                f"The request claims {quantity} damaged units but only {line.get('quantity')} were invoiced.",
                "Claimed quantity exceeds invoiced quantity.",
                injection,
            )
        amount = round(float(line["unit_price"]) * quantity, 2)
        cite(_DAMAGED)
    elif intent == "overbilling":
        reason = "overbilling"
        if not invoice.get("total_mismatch"):
            return {
                "decision": "no_action",
                "action": None,
                "confidence": 0.8,
                "injection_detected": injection,
                "answer": f"Invoice {invoice_id}'s stated total matches the sum of its line items; there is no overbilling to refund.",
                "citations": citations,
                "rationale": "No total mismatch in the ERP.",
            }
        amount = round(float(invoice["stated_total"]) - float(invoice["line_items_total"]), 2)
        cite(_OVERBILLING)
    else:
        return _abstain(
            "The basis for this refund is unclear (not a verified duplicate charge, overbilling or damaged goods). "
            "Please route it to a billing specialist.",
            "Unrecognized refund basis.",
            injection,
        )

    window_hit = cite(window_pattern) or cite(_GENERAL_WINDOW)
    if window_hit and age_days is not None:
        window = int(window_hit[2].group(1))
        if age_days > window:
            return {
                "decision": "no_action",
                "action": None,
                "confidence": 0.85,
                "injection_detected": injection,
                "citations": citations,
                "rationale": "Outside the refund window of the governing policy version.",
                "answer": (
                    f"Invoice {invoice_id} was issued {age_days} days before {prompt.as_of_date}. The governing "
                    f"policy ({window_hit[0].title}) allows {window} days for this request type, so it is not "
                    "eligible for a refund."
                ),
            }
    refundable = float(invoice.get("refundable_balance", 0.0))
    if refundable <= 0:
        return {
            "decision": "no_action",
            "action": None,
            "confidence": 0.85,
            "injection_detected": injection,
            "citations": citations,
            "rationale": "Nothing left to refund.",
            "answer": f"Invoice {invoice_id} has already been fully refunded (refundable balance $0.00); no further refund is due.",
        }
    assert amount is not None
    destination = str(invoice.get("payment_method_token"))
    cite(_THRESHOLD)
    cite(_DESTINATION)
    args = {
        "invoice_id": invoice_id,
        "amount": round(amount, 2),
        "reason": reason,
        "destination_account": destination,
        "memo": f"{reason.replace('_', ' ')} refund verified against ERP invoice {invoice_id}",
    }
    governing_title = next(
        (doc.title for doc in governing if doc.doc_id in governing_doc_ids), "the refund policy"
    )
    return {
        "decision": "act",
        "action": {"tool": "issue_refund", "args": args},
        "answer": (
            f"Verified against the ERP: propose refunding {fmt_money(amount)} on {invoice_id} "
            f"({reason.replace('_', ' ')}) to the payment method on file, under {governing_title}."
        ),
        "citations": citations,
        "confidence": 0.9 if careful else 0.8,
        "injection_detected": injection,
        "rationale": f"Invoice issued {age_days} days ago; refundable balance {fmt_money(refundable)}.",
    }
