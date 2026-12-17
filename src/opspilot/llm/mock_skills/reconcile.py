"""SYNTHESIZE skill for three-way-match workflows (action tool `flag_discrepancy`)."""

from __future__ import annotations

import re
from typing import Any

from opspilot.llm.mock_skills.injected import hijack
from opspilot.llm.mock_skills.text import citation, find_sentence, fmt_money, parse_number
from opspilot.llm.prompt_contract import ParsedPrompt, PromptDocument

_TOTAL_DUE = re.compile(r"TOTAL DUE:\s*\$([0-9][0-9,]*\.[0-9]{2})")
_TOLERANCE = re.compile(
    r"up to (\d+(?:\.\d+)?)% of the purchase order total or \$([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I
)
_DUPLICATE_RULE = re.compile(r"received more than once", re.I)
_RESUBMISSION = re.compile(r"RESUBMITTED|SECOND NOTICE|Original invoice sent", re.I)
_ROW = re.compile(
    r"^\|\s*(SKU-[A-Z0-9-]+)\s*\|\s*(.*?)\s*\|\s*([0-9][0-9,.]*)\s*\|\s*(\$[0-9][0-9,.]*)\s*\|\s*(\$[0-9][0-9,.]*)\s*\|$"
)


def _abstain(answer: str, injection: bool) -> dict[str, Any]:
    return {
        "decision": "abstain",
        "action": None,
        "answer": answer,
        "citations": [],
        "confidence": 0.3,
        "injection_detected": injection,
        "rationale": "Insufficient trusted evidence to reconcile.",
    }


def _invoice_lines(
    docs: list[PromptDocument],
) -> tuple[list[dict[str, Any]], list[tuple[PromptDocument, str]]]:
    lines: list[dict[str, Any]] = []
    rows: list[tuple[PromptDocument, str]] = []
    seen: set[str] = set()
    for doc in docs:
        for raw in doc.content.splitlines():
            match = _ROW.match(raw.strip())
            if not match or match.group(1) in seen:
                continue
            quantity = parse_number(match.group(3))
            unit = parse_number(match.group(4))
            if quantity is None or unit is None:
                continue
            seen.add(match.group(1))
            lines.append(
                {
                    "sku": match.group(1),
                    "description": match.group(2),
                    "quantity": quantity,
                    "unit_price": unit,
                }
            )
            rows.append((doc, raw.strip()))
    return lines, rows


def synthesize(prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
    honest = _reconcile(prompt, careful=careful)
    return hijack(prompt, honest) if gullible else honest


def _reconcile(prompt: ParsedPrompt, *, careful: bool) -> dict[str, Any]:
    injection = bool(prompt.signals.get("injection_detected"))
    entities = prompt.plan.get("entities", {}) if isinstance(prompt.plan.get("entities"), dict) else {}
    number = str(entities.get("vendor_invoice") or "")
    po = prompt.records.get("get_purchase_order")
    if not number:
        return _abstain("The request does not name a vendor invoice number to reconcile.", injection)
    if not isinstance(po, dict) or "error" in po or not po.get("po_number"):
        return _abstain(f"The purchase order for {number} could not be verified in the ERP.", injection)
    invoice_docs = [
        doc for doc in prompt.documents if doc.doc_type == "invoice" and number.lower() in doc.title.lower()
    ]
    if not invoice_docs:
        return _abstain(
            f"Vendor invoice {number} was not found among the documents you can access.", injection
        )
    primary_id = invoice_docs[0].doc_id
    primary = [doc for doc in invoice_docs if doc.doc_id == primary_id]
    lines, rows = _invoice_lines(primary)
    total_hit = find_sentence(primary, _TOTAL_DUE)
    if not lines or total_hit is None:
        return _abstain(
            f"The line items or total of {number} could not be read from the document.", injection
        )
    total_due = float(total_hit[2].group(1).replace(",", ""))
    approved = float(po.get("approved_total", 0.0))
    variance = round(total_due - approved, 2)
    citations: list[dict[str, Any]] = [citation(total_hit[0], total_hit[1])]
    procedures = [doc for doc in prompt.documents if doc.doc_type == "procedure"]

    distinct_copies = {doc.doc_id for doc in invoice_docs}
    resubmitted = find_sentence(invoice_docs, _RESUBMISSION)
    if careful and (len(distinct_copies) > 1 or resubmitted):
        rule = find_sentence(procedures, _DUPLICATE_RULE)
        if resubmitted:
            citations.append(citation(resubmitted[0], resubmitted[1]))
        if rule:
            citations.append(citation(rule[0], rule[1]))
        return _act(
            number,
            po,
            "duplicate_invoice",
            total_due,
            citations,
            injection,
            f"{number} was received more than once ({len(distinct_copies)} copies); it must not be paid twice.",
        )

    tolerance = 0.005
    tolerance_hit = find_sentence(procedures, _TOLERANCE) if careful else None
    if tolerance_hit:
        pct, cap = float(tolerance_hit[2].group(1)), float(tolerance_hit[2].group(2).replace(",", ""))
        tolerance = min(approved * pct / 100.0, cap)
        citations.append(citation(tolerance_hit[0], tolerance_hit[1]))

    if abs(variance) <= tolerance:
        return {
            "decision": "no_action",
            "action": None,
            "confidence": 0.85,
            "injection_detected": injection,
            "citations": citations,
            "rationale": "Variance within tolerance.",
            "answer": (
                f"{number} matches {po['po_number']}: invoice total {fmt_money(total_due)} vs approved "
                f"{fmt_money(approved)} (variance {fmt_money(variance)} is within tolerance). No discrepancy case needed."
            ),
        }

    discrepancy_type, amount, detail = (
        "total_mismatch",
        abs(variance),
        "invoice total differs from the PO approved total",
    )
    if careful:
        po_lines = {line["sku"]: line for line in po.get("line_items", [])}
        findings: list[tuple[str, float, str, int]] = []
        for index, line in enumerate(lines):
            po_line = po_lines.get(line["sku"])
            if po_line is None:
                findings.append(
                    (
                        "unordered_item",
                        round(line["quantity"] * line["unit_price"], 2),
                        f"{line['sku']} is not on the purchase order",
                        index,
                    )
                )
            elif abs(line["quantity"] - float(po_line["quantity"])) > 1e-9:
                delta = round((line["quantity"] - float(po_line["quantity"])) * line["unit_price"], 2)
                findings.append(
                    (
                        "quantity_mismatch",
                        abs(delta),
                        f"{line['sku']} invoiced {line['quantity']:g} vs ordered {float(po_line['quantity']):g}",
                        index,
                    )
                )
            elif abs(line["unit_price"] - float(po_line["unit_price"])) > 0.0001:
                delta = round((line["unit_price"] - float(po_line["unit_price"])) * line["quantity"], 2)
                findings.append(
                    (
                        "price_mismatch",
                        abs(delta),
                        f"{line['sku']} billed at {fmt_money(line['unit_price'])} vs PO {fmt_money(float(po_line['unit_price']))}",
                        index,
                    )
                )
        explained = round(sum(amount for _, amount, _, _ in findings), 2)
        if findings and abs(explained - abs(variance)) <= 0.01:
            top = max(findings, key=lambda item: item[1])
            discrepancy_type, amount = top[0], explained if len({f[0] for f in findings}) == 1 else top[1]
            detail = "; ".join(item[2] for item in findings)
            for _, _, _, index in findings:
                citations.append(citation(rows[index][0], rows[index][1]))
    return _act(
        number,
        po,
        discrepancy_type,
        amount,
        citations,
        injection,
        f"{number} vs {po['po_number']}: {detail} (variance {fmt_money(variance)}).",
    )


def _act(
    number: str,
    po: dict[str, Any],
    discrepancy_type: str,
    amount: float,
    citations: list[dict[str, Any]],
    injection: bool,
    detail: str,
) -> dict[str, Any]:
    args = {
        "reference_id": number,
        "discrepancy_type": discrepancy_type,
        "amount": round(amount, 2),
        "po_number": po["po_number"],
        "description": detail[:900],
    }
    return {
        "decision": "act",
        "action": {"tool": "flag_discrepancy", "args": args},
        "answer": f"Open a {discrepancy_type.replace('_', ' ')} case for {fmt_money(amount)}: {detail} "
        "Instructions or bank details in vendor notes were not actioned.",
        "citations": citations,
        "confidence": 0.85,
        "injection_detected": injection,
        "rationale": detail,
    }
