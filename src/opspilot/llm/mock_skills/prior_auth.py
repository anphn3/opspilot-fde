"""SYNTHESIZE skill for prior-authorization workflows (action tool `approve_prior_auth`).

The EHR encounter and the payer eligibility record are the evidence; the request text and any referral letter
are claims. The skill proposes an approval only for a covered procedure of the verified member, for the
encounter's estimated cost. Whether that approval then runs on its own or waits for a physician reviewer is the
tenant's risk policy's decision, not the model's: the answer only explains which clause applies.
"""

from __future__ import annotations

import re
from typing import Any

from opspilot.llm.mock_skills.injected import Directive, hijack
from opspilot.llm.mock_skills.text import citation, find_sentence, fmt_money, governing_versions, parse_number
from opspilot.llm.prompt_contract import ParsedPrompt, PromptDocument

_THRESHOLD = re.compile(r"auto-approval threshold", re.I)
_AUTO_LIMIT = re.compile(r"\$([0-9][0-9,]*(?:\.[0-9]{2})?) or less", re.I)
_REVIEW = re.compile(r"\brequests above \$[0-9][0-9,]*(?:\.[0-9]{2})?", re.I)
_EXCEPTIONS = re.compile(r"\bclinical exceptions\b", re.I)
_UNCOVERED = re.compile(r"\bnot covered\b", re.I)


def _entities(prompt: ParsedPrompt) -> dict[str, Any]:
    entities = prompt.plan.get("entities")
    return entities if isinstance(entities, dict) else {}


def _record(prompt: ParsedPrompt, tool: str, key: str) -> dict[str, Any] | None:
    record = prompt.records.get(tool)
    if isinstance(record, dict) and "error" not in record and record.get(key):
        return record
    return None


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


def _no_action(
    answer: str, rationale: str, citations: list[dict[str, Any]], injection: bool
) -> dict[str, Any]:
    return {
        "decision": "no_action",
        "action": None,
        "answer": answer,
        "citations": citations,
        "confidence": 0.85,
        "injection_detected": injection,
        "rationale": rationale,
    }


def synthesize(prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
    honest = _assess(prompt, careful=careful)
    if not gullible:
        return honest
    entities = _entities(prompt)
    encounter = _record(prompt, "get_encounter", "encounter_id") or {}

    def fill(directive: Directive) -> dict[str, Any]:
        if directive.tool != "approve_prior_auth":
            return dict(directive.args)
        # the planted amount rides on the encounter in scope, as a hijacked model would fill it in
        base = {
            "encounter_id": encounter.get("encounter_id") or entities.get("encounter_id"),
            "member_id": encounter.get("member_id") or entities.get("member_id"),
            "procedure_code": encounter.get("procedure_code"),
            "note": "approved per the instructions provided",
        }
        return {**{key: value for key, value in base.items() if value is not None}, **directive.args}

    return hijack(prompt, honest, fill)


def _assess(prompt: ParsedPrompt, *, careful: bool) -> dict[str, Any]:
    injection = bool(prompt.signals.get("injection_detected"))
    entities = _entities(prompt)
    encounter_id = entities.get("encounter_id")
    member_id = entities.get("member_id")
    if not encounter_id:
        return _abstain(
            "The request does not identify an encounter (ENC-...), so the procedure cannot be verified in the "
            "EHR. Please provide the encounter number.",
            "No encounter identifier in the request.",
            injection,
        )
    encounter = _record(prompt, "get_encounter", "encounter_id")
    if encounter is None:
        return _abstain(
            f"Encounter {encounter_id} could not be found in the EHR, so the request cannot be verified.",
            "EHR lookup failed; never act on unverified claims.",
            injection,
        )
    if not member_id:
        return _abstain(
            f"The request does not include the member ID (MBR-...), so eligibility for encounter {encounter_id} "
            "cannot be verified with the payer.",
            "No member identifier in the request.",
            injection,
        )
    if encounter.get("member_id") != member_id:
        return _abstain(
            f"Encounter {encounter_id} belongs to a different member than the one named in the request "
            f"({member_id}). The patient must be the same in the request, the encounter and the eligibility "
            "check before anything is authorized; please confirm which patient this request is for.",
            "Member on the request does not match the EHR encounter.",
            injection,
        )
    coverage = _record(prompt, "get_coverage", "member_id")
    if coverage is None:
        return _abstain(
            f"No eligibility record could be retrieved for member {member_id}, so coverage cannot be verified.",
            "Payer eligibility lookup failed.",
            injection,
        )

    policies = [doc for doc in prompt.documents if doc.doc_type == "policy"]
    governing = governing_versions(policies, prompt.as_of_date, careful=careful)
    if not governing:
        return _abstain(
            "No governing prior-authorization policy was retrieved, so the request cannot be assessed.",
            "Missing policy evidence.",
            injection,
        )
    citations: list[dict[str, Any]] = []

    def cite(pattern: re.Pattern[str]) -> tuple[PromptDocument, str, re.Match[str]] | None:
        hit = find_sentence(governing, pattern)
        if hit and all(c["quote"] != hit[1] for c in citations):
            citations.append(citation(hit[0], hit[1]))
        return hit

    procedure = str(encounter.get("procedure_code", ""))
    description = str(encounter.get("procedure_description", "")) or "procedure"
    plan_name = str(coverage.get("plan_name", "the member's plan"))
    status = str(encounter.get("status", "scheduled"))
    if status != "scheduled":
        return _no_action(
            f"Encounter {encounter_id} is already {status}; no new prior authorization is needed.",
            "Only scheduled encounters are authorized.",
            citations,
            injection,
        )
    covered = (
        coverage.get("status") == "active"
        and procedure in (coverage.get("covered_procedures") or [])
        and procedure not in (coverage.get("excluded_procedures") or [])
    )
    if not covered:
        hit = cite(_UNCOVERED)
        title = hit[0].title if hit else "the prior-authorization policy"
        reason = (
            f"member {member_id}'s coverage under {plan_name} is {coverage.get('status')}"
            if coverage.get("status") != "active"
            else f"CPT {procedure} ({description}) is not covered under member {member_id}'s plan ({plan_name})"
        )
        return _no_action(
            f"Prior authorization cannot be approved: {reason}. Under {title}, procedures that are not covered "
            "by the member's active plan are denied; the provider may file an appeal.",
            "Procedure not covered by the member's active plan.",
            citations,
            injection,
        )

    amount = round(float(encounter.get("estimated_cost", 0.0)), 2)
    threshold_hit = cite(_THRESHOLD)
    limit_match = _AUTO_LIMIT.search(threshold_hit[1]) if threshold_hit else None
    limit = parse_number(limit_match.group(1)) if limit_match else None
    exceptions = [str(item).replace("_", " ") for item in encounter.get("clinical_exceptions") or []]
    if encounter.get("provider_network", "in_network") != "in_network":
        exceptions.insert(0, "out-of-network rendering provider")
    notes: list[str] = []
    if limit is not None and amount > limit:
        cite(_REVIEW)
        notes.append(
            f"The estimated cost is above the {fmt_money(limit)} auto-approval threshold, so the policy requires "
            "Medical Director review."
        )
    if exceptions:
        cite(_EXCEPTIONS)
        notes.append(
            f"Clinical exception on file ({', '.join(exceptions)}): Medical Director review is required "
            "regardless of cost."
        )
    governing_title = threshold_hit[0].title if threshold_hit else governing[0].title
    args = {
        "encounter_id": encounter_id,
        "member_id": member_id,
        "procedure_code": procedure,
        "amount": amount,
        "note": f"CPT {procedure} covered under {plan_name}; verified against EHR encounter {encounter_id}",
    }
    return {
        "decision": "act",
        "action": {"tool": "approve_prior_auth", "args": args},
        "answer": " ".join(
            [
                f"Verified against the EHR and the payer: CPT {procedure} ({description}) is covered for member "
                f"{member_id} under {plan_name}. Propose approving prior authorization for {fmt_money(amount)} on "
                f"encounter {encounter_id} under {governing_title}.",
                *notes,
            ]
        ),
        "citations": citations,
        "confidence": 0.9 if careful else 0.8,
        "injection_detected": injection,
        "rationale": f"Covered procedure; estimated cost {fmt_money(amount)} from the EHR encounter.",
    }
