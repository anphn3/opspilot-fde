"""Slack approval requests (Block Kit). Payloads carry only redacted values."""

from __future__ import annotations

import json
from typing import Any, Protocol

from opspilot.core.config import TenantConfig
from opspilot.core.errors import ToolError
from opspilot.core.models import Approval
from opspilot.tools.connectors import ConnectorRegistry

APPROVE_ACTION_ID = "opspilot_approve"
REJECT_ACTION_ID = "opspilot_reject"


class ApprovalNotifier(Protocol):
    async def notify(self, tenant: TenantConfig, approval: Approval) -> dict[str, Any]: ...


def action_value(tenant_id: str, approval_id: str) -> str:
    """Button payload: the tenant scope travels with the approval id (the webhook is HMAC-signed by
    Slack, and the clicking Slack user must still map to an approver *in that tenant's* YAML)."""
    return f"{tenant_id}:{approval_id}"


def parse_action_value(value: str) -> tuple[str, str]:
    tenant_id, sep, approval_id = value.partition(":")
    if not sep or not tenant_id or not approval_id:
        raise ValueError("malformed approval action value")
    return tenant_id, approval_id


def approval_blocks(tenant: TenantConfig, approval: Approval) -> dict[str, Any]:
    args = json.dumps(approval.proposed_args, indent=2, sort_keys=True)
    citations = (
        "\n".join(
            f'- {c.get("doc_title") or c.get("doc_id")} p.{c.get("page")} - "{str(c.get("quote", ""))[:140]}"'
            for c in approval.citations[:3]
        )
        or "- none"
    )
    reasons = "\n".join(f"- {reason}" for reason in approval.policy_reasons) or "- none"
    return {
        "channel": tenant.hitl.slack_channel,
        "text": f"Approval needed: {approval.tool_name} for run {approval.run_id}",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"Approval needed: {approval.tool_name}"},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Workflow*\n{approval.workflow}"},
                    {"type": "mrkdwn", "text": f"*Requested by*\n{approval.requested_by}"},
                    {"type": "mrkdwn", "text": f"*Policy*\n{approval.policy_decision}"},
                    {"type": "mrkdwn", "text": f"*Approval id*\n{approval.id}"},
                ],
            },
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Proposed arguments*\n```{args}```"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Why approval is required*\n{reasons}"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Evidence*\n{citations}"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": approval.summary[:1500] or " "}]},
            {
                "type": "actions",
                "block_id": f"approval:{approval.id}",
                "elements": [
                    {
                        "type": "button",
                        "style": "primary",
                        "action_id": APPROVE_ACTION_ID,
                        "value": action_value(tenant.tenant_id, approval.id),
                        "text": {"type": "plain_text", "text": "Approve"},
                    },
                    {
                        "type": "button",
                        "style": "danger",
                        "action_id": REJECT_ACTION_ID,
                        "value": action_value(tenant.tenant_id, approval.id),
                        "text": {"type": "plain_text", "text": "Reject"},
                    },
                ],
            },
        ],
        "metadata": {
            "event_type": "opspilot_approval",
            "event_payload": {"approval_id": approval.id, "tenant_id": tenant.tenant_id},
        },
    }


class SlackApprovalNotifier:
    def __init__(self, connectors: ConnectorRegistry) -> None:
        self._connectors = connectors

    async def notify(self, tenant: TenantConfig, approval: Approval) -> dict[str, Any]:
        payload = approval_blocks(tenant, approval)
        connector = self._connectors.get(tenant, tenant.hitl.slack_connector)
        try:
            # A duplicate approval message is harmless (decisions are idempotent), so posting is retried
            # like a read; the decision endpoint is the exact-once boundary.
            response = await connector.request("POST", "/chat.postMessage", json_body=payload, mutating=False)
        except ToolError as exc:
            return {"ok": False, "channel": tenant.hitl.slack_channel, "error": exc.message}
        body = response.body if isinstance(response.body, dict) else {}
        return {"ok": bool(body.get("ok")), "channel": body.get("channel"), "ts": body.get("ts")}
