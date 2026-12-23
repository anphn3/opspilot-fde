"""The single choke point through which every tool call reaches an enterprise system.

Invariants enforced here (not in prompts):
* the tool must be bound in the tenant's YAML;
* side-effecting tools run only when the caller passes `allow_side_effects=True` (the agent engine
  does so exclusively in the policy-approved commit step) and only with an idempotency key;
* arguments are validated against the tool's Pydantic schema *after* PII detokenization - this is
  the only sink where raw PII is restored, right before the connector call;
* outputs are schema-validated, and outputs and errors PII-redacted, before they are stored or shown to a model.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field, ValidationError

from opspilot.core.config import TenantConfig
from opspilot.core.errors import (
    IdempotencyKeyRequiredError,
    SideEffectNotPermittedError,
    ToolArgumentError,
    ToolError,
    ToolNotEnabledError,
    ToolNotFoundError,
)
from opspilot.core.jsonutil import fingerprint
from opspilot.core.pii import PIIRedactor, PIIVault, tokens_in
from opspilot.tools.connectors import ConnectorRegistry, ConnectorResponse, HttpConnector
from opspilot.tools.idempotency import IdempotencyStore
from opspilot.tools.library import TOOL_LIBRARY, ToolSpec


class ToolCallRequest(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None


class ToolResult(BaseModel):
    tool: str
    ok: bool
    side_effect: bool
    args: dict[str, Any] = Field(default_factory=dict)  # redacted, for traces
    output: dict[str, Any] | None = None  # redacted
    error: str | None = None
    error_code: str | None = None
    not_found: bool = False
    retryable: bool = False
    attempts: int = 0
    replayed: bool = False
    reconciled: bool = False
    latency_ms: float = 0.0
    redactions: int = 0
    idempotency_key: str | None = None


class ToolExecutor:
    def __init__(
        self,
        connectors: ConnectorRegistry,
        idempotency: IdempotencyStore,
        vault: PIIVault,
        redactor: PIIRedactor,
        *,
        side_effect_max_attempts: int = 3,
    ) -> None:
        self._connectors = connectors
        self._idempotency = idempotency
        self._vault = vault
        self._redactor = redactor
        self._max_attempts = side_effect_max_attempts

    def spec_for(self, tenant: TenantConfig, tool: str) -> ToolSpec:
        if tenant.tool_binding(tool) is None or tool not in TOOL_LIBRARY:
            raise ToolNotEnabledError(f"tool {tool!r} is not enabled for tenant {tenant.tenant_id!r}")
        return TOOL_LIBRARY[tool]

    async def validate_args(self, tenant: TenantConfig, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Detokenize + schema-validate; returns raw (PII-restored) normalized args. Raises ToolArgumentError.

        Free text and account fields are restored, the names of records are not. A name ends up in URLs and in "not
        found" messages, and a token is visible to people who may not see its value: typed in place of an invoice
        number, it would be a way to read the value."""
        spec = self.spec_for(tenant, tool)
        for name in (*spec.path_params, *spec.targets):
            if tokens_in(args.get(name)):
                raise ToolArgumentError(
                    f"invalid arguments for {tool}: {name}: personal data cannot name a record",
                    details={"tool": tool},
                )
        raw = await self._vault.detokenize_obj(tenant.tenant_id, args)
        try:
            validated = spec.input_model.model_validate(raw)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'args'}: {e['msg']}" for e in exc.errors()
            )
            raise ToolArgumentError(
                f"invalid arguments for {tool}: {problems}", details={"tool": tool}
            ) from exc
        return validated.model_dump(mode="json", exclude_none=True)

    async def side_effect_started(self, tenant: TenantConfig, tool: str, idempotency_key: str) -> bool:
        """True once a side effect with this key has been attempted (whatever its outcome): from then on the
        idempotency record, not a fresh decision, determines what happens."""
        spec = self.spec_for(tenant, tool)
        return (
            await self._idempotency.status(tenant.tenant_id, f"tool:{spec.name}", idempotency_key) is not None
        )

    async def execute(
        self, tenant: TenantConfig, call: ToolCallRequest, *, allow_side_effects: bool
    ) -> ToolResult:
        spec = self.spec_for(tenant, call.tool)
        if spec.side_effect and not allow_side_effects:
            raise SideEffectNotPermittedError(
                f"{call.tool} has side effects and may only run in a policy-approved commit step"
            )
        if spec.side_effect and not call.idempotency_key:
            raise IdempotencyKeyRequiredError(f"{call.tool} requires an idempotency key")
        started = time.perf_counter()
        redacted_args, _ = await self._redactor.redact_obj(tenant.tenant_id, tenant.pii, call.args)
        result = ToolResult(
            tool=call.tool,
            ok=False,
            side_effect=spec.side_effect,
            args=redacted_args,
            idempotency_key=call.idempotency_key,
        )
        try:
            args = await self.validate_args(tenant, call.tool, call.args)
            binding = tenant.tool_binding(call.tool)
            assert binding is not None
            connector = self._connectors.get(tenant, binding.connector)
            if spec.side_effect:
                output = await self._mutate(tenant, call, spec, connector, args, result)
            else:
                output = await self._read(tenant, call, spec, connector, args, result)
        except ToolError as exc:
            result.error = exc.message
            result.error_code = exc.code
            result.not_found = isinstance(exc, ToolNotFoundError)
            result.retryable = exc.retryable
            result.latency_ms = (time.perf_counter() - started) * 1000
            if isinstance(exc, ToolArgumentError):
                raise
            return result
        redacted, count = await self._redactor.redact_obj(
            tenant.tenant_id, tenant.pii, output, sent=call.args
        )
        result.ok = True
        result.output = redacted
        result.redactions = count
        result.latency_ms = (time.perf_counter() - started) * 1000
        return result

    @staticmethod
    def _path(spec: ToolSpec, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        path = spec.path.format(**{name: quote(str(args[name]), safe="") for name in spec.path_params})
        rest = {key: value for key, value in args.items() if key not in spec.path_params}
        return path, rest

    def _validate_output(self, spec: ToolSpec, body: Any) -> dict[str, Any]:
        try:
            return spec.output_model.model_validate(body).model_dump(mode="json")
        except ValidationError as exc:
            raise ToolError(
                f"{spec.name}: downstream returned an unexpected payload ({exc.error_count()} errors)"
            ) from exc

    async def _request(
        self,
        tenant: TenantConfig,
        call: ToolCallRequest,
        connector: HttpConnector,
        method: str,
        path: str,
        **options: Any,
    ) -> ConnectorResponse:
        """One request to a system of record. Its refusal is stored and shown like any other answer, and may quote
        what it was sent."""
        try:
            return await connector.request(method, path, **options)
        except ToolError as exc:
            (message, details), _ = await self._redactor.redact_obj(
                tenant.tenant_id, tenant.pii, [exc.message, exc.details], sent=call.args
            )
            raise type(exc)(message, details=details) from None  # a chained traceback would log the original

    async def _read(
        self,
        tenant: TenantConfig,
        call: ToolCallRequest,
        spec: ToolSpec,
        connector: HttpConnector,
        args: dict[str, Any],
        result: ToolResult,
    ) -> dict[str, Any]:
        path, params = self._path(spec, args)
        response = await self._request(
            tenant, call, connector, spec.method, path, params=params or None, mutating=False
        )
        result.attempts = response.attempts
        return self._validate_output(spec, response.body)

    async def _mutate(
        self,
        tenant: TenantConfig,
        call: ToolCallRequest,
        spec: ToolSpec,
        connector: HttpConnector,
        args: dict[str, Any],
        result: ToolResult,
    ) -> dict[str, Any]:
        key = call.idempotency_key or ""
        path, body = self._path(spec, args)
        body = {**body, "reference": key}

        async def finalize(payload: Any) -> dict[str, Any]:
            # The idempotency table stores (and replays) the redacted receipt: no raw PII at rest there.
            redacted, _ = await self._redactor.redact_obj(
                tenant.tenant_id, tenant.pii, self._validate_output(spec, payload), sent=call.args
            )
            return dict(redacted)

        async def operation() -> dict[str, Any]:
            response = await self._request(
                tenant, call, connector, spec.method, path, json_body=body, mutating=True, idempotency_key=key
            )
            return await finalize(response.body)

        async def reconcile() -> dict[str, Any] | None:
            if spec.reconcile_path is None:
                return None
            response = await self._request(
                tenant, call, connector, "GET", spec.reconcile_path, params={"reference": key}, mutating=False
            )
            items = response.body.get("items", []) if isinstance(response.body, dict) else []
            return await finalize(items[0]) if items else None

        async def backoff(attempt: int) -> None:
            binding = tenant.tool_binding(spec.name)
            assert binding is not None
            await self._connectors.backoff(tenant, binding.connector, attempt)

        outcome = await self._idempotency.execute(
            tenant_id=tenant.tenant_id,
            scope=f"tool:{spec.name}",
            key=key,
            request_hash=fingerprint({"tool": spec.name, "args": args}),
            operation=operation,
            reconcile=reconcile if spec.reconcile_path else None,
            max_attempts=self._max_attempts,
            backoff=backoff,
        )
        result.attempts = outcome.attempts
        result.replayed = outcome.replayed
        result.reconciled = outcome.reconciled
        return outcome.response
