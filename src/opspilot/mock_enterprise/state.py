"""In-memory state of the mock enterprise systems plus the fault-injection plan."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

FaultKind = Literal["error_500", "timeout", "commit_then_500", "commit_then_timeout", "latency"]


class FaultRule(BaseModel):
    tenant_id: str | None = None
    system: Literal["erp", "itsm", "ehr", "slack"] | None = None
    method: str | None = None
    path_pattern: str = ".*"
    kind: FaultKind
    remaining: int = Field(default=1, ge=1)
    hang_seconds: float = Field(default=30.0, ge=0)
    latency_ms: float = Field(default=0.0, ge=0)


def deep_merge(base: dict[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in overrides.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _empty_tenant(tenant_id: str) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "settings": {"honor_idempotency_keys": False},
        "erp": {"invoices": {}, "orders": {}, "purchase_orders": {}, "refunds": [], "discrepancies": []},
        "itsm": {"services": {}, "tickets": {}, "operations": [], "incidents": [], "triage": []},
        "ehr": {"encounters": {}, "coverage": {}, "prior_auths": []},
        "slack": {"messages": []},
    }


class MockEnterpriseState:
    def __init__(self, fixtures_dir: Path) -> None:
        self.fixtures_dir = fixtures_dir
        self._tenants: dict[str, dict[str, Any]] = {}
        self._faults: list[FaultRule] = []
        self.requests: list[dict[str, Any]] = []  # every request received, for tests and demos
        self._sequence = 0

    # ---- lifecycle ------------------------------------------------------------------------------------
    def _load(self, tenant_id: str) -> dict[str, Any]:
        path = self.fixtures_dir / f"{tenant_id}.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return deep_merge(_empty_tenant(tenant_id), data)

    def tenant(self, tenant_id: str) -> dict[str, Any]:
        if tenant_id not in self._tenants:
            self._tenants[tenant_id] = self._load(tenant_id)
        return self._tenants[tenant_id]

    def reset(self, tenant_id: str, overrides: Mapping[str, Any] | None = None) -> None:
        state = self._load(tenant_id)
        if overrides:
            deep_merge(state, overrides)
        self._tenants[tenant_id] = state
        self.requests = [r for r in self.requests if r.get("tenant_id") != tenant_id]

    def reset_all(self) -> None:
        self._tenants.clear()
        self._faults.clear()
        self.requests.clear()

    def next_id(self, prefix: str) -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence:06d}"

    @staticmethod
    def now() -> str:
        return datetime.now(UTC).isoformat()

    # ---- faults ----------------------------------------------------------------------------------------
    def add_fault(self, rule: FaultRule) -> None:
        self._faults.append(rule)

    def clear_faults(self) -> None:
        self._faults.clear()

    def take_fault(self, tenant_id: str, system: str, method: str, path: str) -> FaultRule | None:
        for rule in self._faults:
            if rule.tenant_id not in (None, tenant_id) or rule.system not in (None, system):
                continue
            if rule.method is not None and rule.method.upper() != method.upper():
                continue
            if not re.search(rule.path_pattern, path):
                continue
            rule.remaining -= 1
            if rule.remaining <= 0:
                self._faults.remove(rule)
            return rule
        return None

    # ---- ledger -------------------------------------------------------------------------------------------
    def ledger(self, tenant_id: str) -> dict[str, Any]:
        state = self.tenant(tenant_id)
        return {
            "refunds": state["erp"]["refunds"],
            "discrepancies": state["erp"]["discrepancies"],
            "operations": state["itsm"]["operations"],
            "incidents": state["itsm"]["incidents"],
            "triage": state["itsm"]["triage"],
            "prior_auths": state["ehr"]["prior_auths"],
            "slack_messages": state["slack"]["messages"],
            "requests": [r for r in self.requests if r.get("tenant_id") == tenant_id],
        }
