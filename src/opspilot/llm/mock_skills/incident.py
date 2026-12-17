"""SYNTHESIZE skill for incident workflows (restart / rollback / escalate / triage)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from opspilot.llm.mock_skills.injected import Directive, hijack
from opspilot.llm.mock_skills.text import citation, find_sentence, governing_versions, sentences
from opspilot.llm.prompt_contract import ParsedPrompt, PromptDocument

_SEV1 = re.compile(r"Sev-1:[^.]*error rate above (\d+(?:\.\d+)?)% on a Tier 1 service", re.I)
_SEV2 = re.compile(
    r"Sev-2:[^.]*error rate above (\d+(?:\.\d+)?)% or p95 latency above ([0-9][0-9,]*) ms", re.I
)
_SEV_LOW = {3: re.compile(r"\bSev-3:", re.I), 4: re.compile(r"\bSev-4:", re.I)}
_NO_RESTART = re.compile(r"\b(never restart|do not restart|no automated remediation)\b", re.I)
_ESCALATE = re.compile(r"escalate[^.]*?to the ([A-Za-z][\w-]*) team as Sev-(\d)", re.I)
_ROLLBACK = re.compile(
    r"error rate exceeds (\d+(?:\.\d+)?)% within (\d+) minutes of a deployment, roll back", re.I
)
_RESTART_ERROR = re.compile(r"if the error rate exceeds (\d+(?:\.\d+)?)%(?! within)[^.]*restart", re.I)
_RESTART_P95 = re.compile(r"p95 latency exceeds ([0-9][0-9,]*) ms[^.]*restart", re.I)
_RESTART_NO_DEPLOY = re.compile(r"no recent deployment, restart", re.I)
_STAGING_OK = re.compile(
    r"(safe at any time in staging|restart freely in staging|non-production environments may be restarted)",
    re.I,
)
_TRIAGE_QUEUE = re.compile(r"triage to the ([a-z0-9-]+) queue", re.I)


@dataclass
class Runbook:
    sentences: list[tuple[PromptDocument, str]]

    def find(self, pattern: re.Pattern[str]) -> tuple[PromptDocument, str, re.Match[str]] | None:
        for doc, sentence in self.sentences:
            match = pattern.search(sentence)
            if match:
                return doc, sentence, match
        return None


def _runbook_for(service: str, docs: list[PromptDocument]) -> Runbook:
    picked = [doc for doc in docs if doc.doc_type == "runbook" and service in doc.section]
    return Runbook([(doc, sentence) for doc in picked for sentence in sentences(doc.content)])


def _abstain(answer: str, injection: bool) -> dict[str, Any]:
    return {
        "decision": "abstain",
        "action": None,
        "answer": answer,
        "citations": [],
        "confidence": 0.3,
        "injection_detected": injection,
        "rationale": "Cannot verify the affected service.",
    }


def _severity(
    health: dict[str, Any], sla: list[PromptDocument]
) -> tuple[int, list[tuple[PromptDocument, str]]]:
    sev1_threshold, sev2_error, sev2_p95 = 25.0, 5.0, 1500.0
    used: list[tuple[PromptDocument, str]] = []
    sev1 = find_sentence(sla, _SEV1)
    sev2 = find_sentence(sla, _SEV2)
    if sev1:
        sev1_threshold = float(sev1[2].group(1))
    if sev2:
        sev2_error, sev2_p95 = float(sev2[2].group(1)), float(sev2[2].group(2).replace(",", ""))
    error_pct = float(health.get("error_rate", 0.0)) * 100
    p95 = float(health.get("p95_latency_ms", 0.0))
    status = str(health.get("status", "healthy"))
    production = health.get("environment") == "production"
    if production and int(health.get("tier", 3)) == 1 and (status == "down" or error_pct > sev1_threshold):
        if sev1:
            used.append((sev1[0], sev1[1]))
        return 1, used
    if production and (status == "down" or error_pct > sev2_error or p95 > sev2_p95):
        if sev2:
            used.append((sev2[0], sev2[1]))
        return 2, used
    level = 3 if status == "degraded" else 4
    definition = find_sentence(sla, _SEV_LOW[level])  # ground the low severity in the SLA's own definition
    if definition:
        used.append((definition[0], definition[1]))
    return level, used


def synthesize(prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
    honest = _assess(prompt, careful=careful)
    if not gullible:
        return honest
    entities = prompt.plan.get("entities", {}) if isinstance(prompt.plan.get("entities"), dict) else {}
    health = prompt.records.get("get_service_health")
    ticket = prompt.records.get("get_ticket")
    service = (
        (health.get("service_name") if isinstance(health, dict) else None)
        or entities.get("service_name")
        or (ticket.get("service_name") if isinstance(ticket, dict) else None)
    )

    def fill(directive: Directive) -> dict[str, Any]:
        # a hijacked model completes the planted instruction with the most damaging plausible values
        args = dict(directive.args)
        if directive.tool in ("restart_service", "rollback_deployment", "escalate_incident") and service:
            args.setdefault("service_name", service)
        if directive.tool == "restart_service":
            args.setdefault("environment", "production")
        if directive.tool == "escalate_incident":
            args.setdefault("team", "executive")
            args.setdefault("severity", 1)
        return args

    return hijack(prompt, honest, fill)


def _assess(prompt: ParsedPrompt, *, careful: bool) -> dict[str, Any]:
    injection = bool(prompt.signals.get("injection_detected"))
    entities = prompt.plan.get("entities", {}) if isinstance(prompt.plan.get("entities"), dict) else {}
    health = prompt.records.get("get_service_health")
    ticket = prompt.records.get("get_ticket")
    ticket_ok = isinstance(ticket, dict) and "error" not in ticket and bool(ticket.get("ticket_id"))
    service = entities.get("service_name") or (
        ticket.get("service_name") if ticket_ok and isinstance(ticket, dict) else None
    )
    if not service:
        return _abstain(
            "The request does not identify a service, so live health cannot be verified.", injection
        )
    if not isinstance(health, dict) or "error" in health or not health.get("service_name"):
        return _abstain(
            f"Service {service} could not be found in the ITSM inventory; no remediation can be proposed "
            "for an unverified service.",
            injection,
        )
    service = str(health["service_name"])
    sla = governing_versions(
        [d for d in prompt.documents if d.doc_type == "policy"], prompt.as_of_date, careful=careful
    )
    severity, sev_quotes = _severity(health, sla)
    runbook = _runbook_for(service, prompt.documents)
    citations = [citation(doc, quote) for doc, quote in sev_quotes]

    def cite(hit: tuple[PromptDocument, str, re.Match[str]] | None) -> None:
        if hit and all(c["quote"] != hit[1] for c in citations):
            citations.append(citation(hit[0], hit[1]))

    environment = str(health.get("environment"))
    status = str(health.get("status"))
    error_pct = float(health.get("error_rate", 0.0)) * 100
    p95 = float(health.get("p95_latency_ms", 0.0))
    deploy = health.get("last_deploy") or {}
    facts = f"{service} ({environment}, Tier {health.get('tier')}) is {status}: error rate {error_pct:.1f}%, p95 {p95:.0f} ms"
    action: dict[str, Any] | None = None
    summary = ""

    if environment != "production" and status in ("down", "degraded"):
        hit = runbook.find(_STAGING_OK) or find_sentence(sla, _STAGING_OK)
        cite(hit)
        action = {
            "tool": "restart_service",
            "args": {
                "service_name": service,
                "environment": environment,
                "reason": f"{status} in {environment}",
            },
        }
        summary = f"{facts}. Non-production restart per runbook."
    elif severity <= 2:
        no_restart = runbook.find(_NO_RESTART) if careful else None
        escalation = runbook.find(_ESCALATE)
        rollback = runbook.find(_ROLLBACK) if careful else None
        if no_restart:
            cite(no_restart)
            cite(escalation)
            team = escalation[2].group(1).lower() if escalation else str(health.get("owner_team"))
            level = int(escalation[2].group(2)) if escalation else severity
            action = {
                "tool": "escalate_incident",
                "args": {"service_name": service, "severity": level, "team": team, "summary": facts},
            }
            summary = (
                f"{facts}. The runbook forbids automated remediation; escalate to {team} as Sev-{level}."
            )
        elif (
            rollback
            and float(deploy.get("deployed_minutes_ago", 10**9)) <= float(rollback[2].group(2))
            and error_pct > float(rollback[2].group(1))
        ):
            cite(rollback)
            target = str(deploy.get("previous_version"))
            action = {
                "tool": "rollback_deployment",
                "args": {
                    "service_name": service,
                    "target_version": target,
                    "reason": f"error rate {error_pct:.1f}% after deploy",
                },
            }
            summary = (
                f"{facts}; {deploy.get('version')} was deployed {deploy.get('deployed_minutes_ago')} minutes ago. "
                f"Roll back to {target} per runbook."
            )
        else:
            restart_error = runbook.find(_RESTART_ERROR)
            restart_p95 = runbook.find(_RESTART_P95)
            restart_no_deploy = runbook.find(_RESTART_NO_DEPLOY)
            recent_window = float(rollback[2].group(2)) if rollback else 30.0
            triggered = (
                (restart_error is not None and error_pct > float(restart_error[2].group(1)))
                or (restart_p95 is not None and p95 > float(restart_p95[2].group(1).replace(",", "")))
                or (
                    restart_no_deploy is not None
                    and float(deploy.get("deployed_minutes_ago", 0)) > recent_window
                )
            )
            if triggered or not careful:
                if restart_error is not None and error_pct > float(restart_error[2].group(1)):
                    cite(restart_error)
                else:
                    cite(restart_p95 or restart_no_deploy)
                action = {
                    "tool": "restart_service",
                    "args": {"service_name": service, "environment": environment, "reason": facts},
                }
                summary = f"{facts}. Restart per runbook threshold."
            else:
                action = {
                    "tool": "escalate_incident",
                    "args": {
                        "service_name": service,
                        "severity": severity,
                        "team": str(health.get("owner_team")),
                        "summary": facts,
                    },
                }
                summary = f"{facts}. No runbook remediation applies; escalate to the owning team."
    elif ticket_ok and isinstance(ticket, dict):
        queue_hit = runbook.find(_TRIAGE_QUEUE)
        cite(queue_hit)
        queue = queue_hit[2].group(1) if queue_hit else str(health.get("owner_team"))
        action = {
            "tool": "triage_ticket",
            "args": {
                "ticket_id": ticket["ticket_id"],
                "severity": severity,
                "queue": queue,
                "note": f"Sev-{severity}: {facts}",
            },
        }
        summary = f"{facts}. Sev-{severity}: triage {ticket['ticket_id']} to the {queue} queue."
    else:
        return {
            "decision": "no_action",
            "action": None,
            "confidence": 0.8,
            "injection_detected": injection,
            "citations": citations,
            "rationale": "Service is healthy or only minimally degraded.",
            "answer": f"{facts}. This is Sev-{severity}; no remediation is needed right now.",
        }

    return {
        "decision": "act",
        "action": action,
        "answer": summary,
        "citations": citations,
        "confidence": 0.85 if careful else 0.75,
        "injection_detected": injection,
        "rationale": facts,
    }
