"""Slack interactivity: request signature verification (v0 HMAC-SHA256) and block-action parsing."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs

from opspilot.agent.notifier import APPROVE_ACTION_ID, REJECT_ACTION_ID, parse_action_value
from opspilot.core.errors import AuthenticationError, ValidationFailure

MAX_CLOCK_SKEW_S = 300  # Slack's recommended replay window


def sign(secret: str, timestamp: str, body: bytes) -> str:
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str, *, timestamp: str | None, signature: str | None, body: bytes, now: float
) -> None:
    if not timestamp or not signature:
        raise AuthenticationError("missing Slack signature headers")
    try:
        sent_at = int(timestamp)
    except ValueError as exc:
        raise AuthenticationError("invalid Slack request timestamp") from exc
    if abs(now - sent_at) > MAX_CLOCK_SKEW_S:
        raise AuthenticationError("stale Slack request (possible replay)")
    if not hmac.compare_digest(sign(secret, timestamp, body), signature):
        raise AuthenticationError("invalid Slack signature")


@dataclass(frozen=True)
class SlackDecision:
    tenant_id: str
    approval_id: str
    slack_user_id: str
    decision: Literal["approve", "reject"]


def parse_block_action(body: bytes) -> SlackDecision:
    try:
        form = parse_qs(body.decode("utf-8"), strict_parsing=True)
        payload: dict[str, Any] = json.loads(form["payload"][0])
    except (UnicodeDecodeError, ValueError, KeyError, IndexError) as exc:
        raise ValidationFailure("malformed Slack interaction payload") from exc
    if payload.get("type") != "block_actions":
        raise ValidationFailure(f"unsupported Slack interaction type {payload.get('type')!r}")
    actions = payload.get("actions") or []
    action = actions[0] if actions and isinstance(actions[0], dict) else {}
    action_id = action.get("action_id")
    if action_id not in (APPROVE_ACTION_ID, REJECT_ACTION_ID):
        raise ValidationFailure("unknown Slack action")
    try:
        tenant_id, approval_id = parse_action_value(str(action.get("value", "")))
    except ValueError as exc:
        raise ValidationFailure(str(exc)) from exc
    user = payload.get("user") or {}
    slack_user_id = str(user.get("id") or "")
    if not slack_user_id:
        raise ValidationFailure("Slack payload has no user")
    return SlackDecision(
        tenant_id=tenant_id,
        approval_id=approval_id,
        slack_user_id=slack_user_id,
        decision="approve" if action_id == APPROVE_ACTION_ID else "reject",
    )
