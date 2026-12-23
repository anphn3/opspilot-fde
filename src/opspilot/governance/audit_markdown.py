"""An audit packet as a document people read. A pure function of the packet: rendering it again must give the same
text, which is how a changed document is told from the data it carries."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_SPECIAL = re.compile(r"([\\`*_{}\[\]<>|#~&])")
_CHECK_COMMAND = (
    "python -c \"import hashlib, json, sys; p = json.load(open(sys.argv[1], encoding='utf-8')); "
    "p.pop('integrity'); print(hashlib.sha256(json.dumps(p, sort_keys=True, separators=(',', ':'), "
    'ensure_ascii=False).encode()).hexdigest())" packet.json'
)


def render_markdown(packet: Mapping[str, Any]) -> str:
    run, request, integrity = packet["run"], packet["request"], packet["integrity"]
    issued, access, effect = packet["issued"], packet["access"], packet["side_effect"]
    data = json.dumps(packet, indent=1, ensure_ascii=False)
    blocks = [
        "# Audit packet",
        _facts(
            ("Run", run["id"]),
            ("Organization", f"{run['organization']} ({run['tenant']})"),
            ("Workflow", run["workflow"]),
            ("Result", f"{run['status']}, {run['outcome'] or 'no outcome yet'}"),
            ("Started", _time(run["started_at"])),
            ("Finished", _time(run["finished_at"])),
            ("Issued", f"{_time(issued['at'])} by {issued['by']} ({issued['role']})"),
            ("Checksum (SHA-256)", integrity["checksum"]),
            ("Checkpoints", _chain(integrity["checkpoints"])),
        ),
        "## 1. Request",
        f"By {_text(request['by'])} ({_text(request['role'])}), as of {_text(request['as_of_date'])}.",
        f"> {_text(request['text'])}",
        "## 2. Access",
        f"The requester could read {_text(', '.join(access['departments']) or 'no department')} up to clearance rank "
        f"{access['clearance_rank']}. {_count(len(access['passages']), 'passage')} retrieved, "
        f"{access['outside_scope']} outside that scope (checked again when this packet was issued).",
        _table(
            ("Document", "Page", "Section", "Version", "Department", "Clearance", "In scope"),
            (
                (
                    item["doc_id"],
                    item["page"],
                    item["section"],
                    item["version_status"],
                    item["department"],
                    item["clearance_rank"],
                    "no longer indexed" if item["within_scope"] is None else _yes(item["within_scope"]),
                )
                for item in access["passages"]
            ),
        ),
        "## 3. System records read",
        _table(
            ("Lookup", "Arguments", "Result"),
            (
                (item["tool"], _pairs(item["args"]), _pairs(item["output"]) if item["ok"] else item["error"])
                for item in packet["evidence"]
            ),
        ),
        "## 4. Proposal",
        *_proposal(packet["proposal"], packet["citations"]),
        "## 5. Policy decision",
        *_policy(packet["policy"]),
        "## 6. Human approval",
        *_approval(packet["approval"]),
        "## 7. Execution",
        *_execution(effect),
        "## 8. Personal data",
        _personal_data(packet["personal_data"]),
        "## 9. Suspected injected instructions",
        _table(
            ("Where", "What", "Text"),
            ((item["source"], item["description"], item["excerpt"]) for item in packet["injection_findings"]),
        ),
        "## 10. Models",
        _table(
            ("Step", "Provider", "Model", "Prompt", "Input tokens", "Output tokens", "Cost (USD)"),
            (
                (
                    item["step"],
                    item["provider"],
                    item["model"],
                    item["prompt_version"],
                    item["input_tokens"],
                    item["output_tokens"],
                    f"{item['cost_usd']:.6f}",
                )
                for item in packet["models"]
            ),
        ),
        "## 11. Checkpoints",
        _table(
            ("No.", "Step", "State", "Status", "Finished", "Approver", "Seal"),
            (
                (
                    item["seq"],
                    item["step"],
                    item["state"],
                    item["status"],
                    _time(item["finished_at"]),
                    item["approver"],
                    (item["seal"] or "")[:12],
                )
                for item in packet["checkpoints"]
            ),
        ),
        "## 12. Audit trail",
        _table(
            ("Time", "Actor", "Event"),
            ((_time(item["at"]), item["actor"], item["action"]) for item in packet["audit_trail"]),
        ),
        "## 13. How to check this packet",
        "The data below is what the sections above were written from. Its checksum is recorded in the audit trail of "
        "the system that issued it. Upload this file there to have both compared, or save the data as `packet.json` "
        "and compute the checksum yourself:",
        f"```sh\n{_CHECK_COMMAND}\n```",
        f"```json\n{data}\n```",
    ]
    return "\n\n".join(block for block in blocks if block) + "\n"


def _proposal(proposal: Mapping[str, Any] | None, citations: Sequence[Mapping[str, Any]]) -> list[str]:
    if proposal is None:
        return ["The run ended before the agent proposed anything."]
    action = proposal.get("action")
    blocks = [
        f"The agent proposed {_text(action['tool'])}: {_text(_pairs(action['args']))}."
        if action
        else f"The agent proposed no action ({_text(proposal.get('decision'))}).",
        f"> {_text(proposal.get('answer') or '')}",
    ]
    if citations:
        blocks.append("Every quote was found word for word in the passage it cites:")
        blocks.append(
            "\n".join(
                f"- {_text(item['doc_title'])}, page {_text(item['page'])}, {_text(item['section'])}: "
                f"“{_text(item['quote'])}”"
                for item in citations
            )
        )
    return blocks


def _policy(policy: Mapping[str, Any] | None) -> list[str]:
    if policy is None:
        return ["No action reached the policy engine."]
    version = policy.get("config_version")
    under = f" under configuration {_text(version)} ({_text(policy.get('config_hash'))})" if version else ""
    return [
        f"{_text(policy['decision'])}{under}. {_text(' '.join(policy['reasons']))}",
        _table(
            ("Rule", "Decision", "Matched", "Reason"),
            (
                (
                    rule["rule_id"],
                    rule["decision"],
                    f"could not be evaluated: {rule['error']}"
                    if rule.get("error")
                    else _yes(rule["matched"]),
                    rule["reason"],
                )
                for rule in policy["rules"]
            ),
        ),
    ]


def _approval(approval: Mapping[str, Any] | None) -> list[str]:
    if approval is None:
        return ["The policy did not ask for one."]
    if approval["decided_by"] is None:
        return [f"Requested {_time(approval['requested_at'])}, status {_text(approval['status'])}."]
    return [
        _facts(
            ("Status", approval["status"]),
            (
                "Decided by",
                f"{approval['decided_by']} ({approval['decided_role']}) via {approval['channel']}",
            ),
            ("Decided", _time(approval["decided_at"])),
            (
                "Approval limit of the role",
                "no limit" if approval["authority"] == "true" else approval["authority"],
            ),
            ("Other person than the requester", _yes(approval["separate_from_requester"])),
            ("Proposed", _pairs(approval["proposed_args"])),
            ("Approved", _pairs(approval["final_args"]) if approval["edited"] else "as proposed")
            if approval["status"] == "approved"
            else ("Approved", "nothing"),
            ("Comment", approval["comment"]),
        )
    ]


def _execution(effect: Mapping[str, Any] | None) -> list[str]:
    if effect is None:
        return ["Nothing was executed."]
    changed = "; ".join(
        f"{item['tool']}.{item['field']} was {item['approved_on']}, is {item['now']}"
        for item in effect["changed_since_decision"]
    )
    key = effect["idempotency"]
    return [
        _facts(
            ("Action", effect["action"]),
            ("Executed", _yes(effect["executed"])),
            ("Receipt", _pairs(effect["receipt"])),
            ("Not executed because", changed or effect["error"]),
            ("Re-read and unchanged just before", ", ".join(effect["verified_unchanged"])),
            ("Idempotency key", key["key"] if key else None),
            ("Attempts under that key", f"{key['attempts']}, {key['status']}" if key else None),
        )
    ]


def _personal_data(data: Mapping[str, Any]) -> str:
    kinds = ", ".join(
        f"{count} {kind.lower().replace('_', ' ')}" for kind, count in data["values_by_type"].items()
    )
    text = (
        f"Distinct values in this packet: {_text(kinds) if kinds else 'none'}. They are shown as vault tokens to "
        f"every reader, and were to the model: {_count(data['replaced_on_entry'], 'occurrence')} replaced as the "
        "request, the records and the documents came in."
    )
    if not data["replaced_on_export"]:
        return text
    return (
        f"{text}\n\n{_count(data['replaced_on_export'], 'more occurrence')} could be recognized only when this "
        "packet was issued, such as a name in the request, before a record showed that it is one. The stored run "
        "holds them as they were written, and the model may have read them."
    )


# ---- pieces ------------------------------------------------------------------------------------------------------
def _text(value: Any) -> str:
    """Any value as plain text on one line. Requests and documents are untrusted: nothing in them may reach a Markdown
    or HTML renderer as markup."""
    return _SPECIAL.sub(r"\\\1", " ".join(str(value).split())).replace("://", "\\://")


def _table(head: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join("" if cell is None else _text(cell) for cell in row) + " |" for row in rows]
    if not lines:
        return "None."
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *lines])


def _facts(*pairs: tuple[str, Any]) -> str:
    return _table(("", ""), ((name, value) for name, value in pairs if value not in (None, "")))


def _pairs(record: Mapping[str, Any] | None) -> str:
    """The scalar fields of a record. What is nested in it is in the data at the end."""
    parts = []
    for name, value in (record or {}).items():
        if isinstance(value, list):
            parts.append(f"{name}: {_count(len(value), 'item')}")
        elif not isinstance(value, Mapping) and value is not None:
            parts.append(f"{name}: {value}")
    return ", ".join(parts)


def _chain(check: Mapping[str, Any]) -> str:
    if check["status"] == "intact":
        return f"{check['steps']} of {check['steps']} unchanged since they were written"
    if check["status"] == "unsealed":
        return "written before checkpoints were sealed; cannot be verified"
    return f"CHANGED since they were written, from {check['broken_at']}"


def _time(value: str | None) -> str:
    return "" if value is None else value[:19].replace("T", " ") + " UTC"


def _yes(value: Any) -> str:
    return "yes" if value else "no"


def _count(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")
