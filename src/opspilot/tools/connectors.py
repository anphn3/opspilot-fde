"""HTTP connectors to enterprise systems: timeouts, bounded exponential backoff, circuit breaking.

Retry semantics differ by request class - the heart of "legacy integration" safety:

* Reads (GET) retry on timeouts, connection errors, 429 and 5xx with capped exponential backoff and
  jitter, then raise `TransientToolError`.
* Writes are never retried blindly. A timeout or 5xx after the request was sent may have committed
  downstream, so it raises `AmbiguousOutcomeError`; the idempotency layer first *reconciles* (looks
  the write up by its reference) and only retries when the write provably did not happen. A connect
  error (request never sent) or 429 (rejected before processing) is safe to retry.

Timeouts are enforced with `asyncio.wait_for` as well as httpx's own timeout, because in-process ASGI
transports ignore httpx timeouts.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from opspilot.core.clock import Clock, SystemClock
from opspilot.core.config import ConnectorSpec, TenantConfig
from opspilot.core.errors import (
    AmbiguousOutcomeError,
    CircuitOpenError,
    ToolNotFoundError,
    ToolRejectedError,
    TransientToolError,
)

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ConnectorTuning:
    """Process-wide knobs (tests shrink backoff and timeouts; production keeps 1.0)."""

    backoff_scale: float = 1.0
    timeout_scale: float = 1.0
    seed: int | None = None


@dataclass
class ConnectorResponse:
    status: int
    body: Any
    attempts: int
    latency_ms: float


@dataclass
class CircuitBreaker:
    failure_threshold: int
    reset_timeout_s: float
    clock: Clock
    failures: int = 0
    opened_at: datetime | None = None
    half_open_trial: bool = field(default=False)

    def before_call(self, name: str) -> None:
        if self.opened_at is None:
            return
        if self.clock.now() < self.opened_at + timedelta(seconds=self.reset_timeout_s):
            raise CircuitOpenError(
                f"circuit open for connector {name!r}", details={"failures": self.failures}
            )
        if self.half_open_trial:
            raise CircuitOpenError(f"circuit half-open for connector {name!r}; trial request in flight")
        self.half_open_trial = True

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None
        self.half_open_trial = False

    def record_failure(self) -> None:
        self.failures += 1
        self.half_open_trial = False
        if self.failures >= self.failure_threshold:
            self.opened_at = self.clock.now()

    def release_trial(self) -> None:
        """The call ended without a verdict on the downstream's health (e.g. it was cancelled): free the
        half-open trial slot, or every later call would be refused and the circuit could never close."""
        self.half_open_trial = False


def _error_message(body: Any, status: int) -> str:
    if isinstance(body, dict):
        for key in ("error", "detail", "message"):
            if body.get(key):
                return str(body[key])
    return f"HTTP {status}"


class HttpConnector:
    def __init__(
        self,
        name: str,
        spec: ConnectorSpec,
        client: httpx.AsyncClient,
        *,
        clock: Clock,
        tuning: ConnectorTuning,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.name = name
        self.spec = spec
        self._client = client
        self._tuning = tuning
        self._sleep = sleep
        self._rng = random.Random(tuning.seed)
        self.breaker = CircuitBreaker(
            spec.circuit_breaker.failure_threshold, spec.circuit_breaker.reset_timeout_s, clock
        )

    def _delay_s(self, attempt: int) -> float:
        retry = self.spec.retry
        capped = min(float(retry.max_delay_ms), retry.base_delay_ms * 2.0 ** (attempt - 1))
        jittered = capped * (0.5 + self._rng.random() / 2)  # "equal jitter"
        return jittered * self._tuning.backoff_scale / 1000.0

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        mutating: bool = False,
        idempotency_key: str | None = None,
    ) -> ConnectorResponse:
        url = self.spec.base_url.rstrip("/") + path
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        timeout = self.spec.retry.timeout_s * self._tuning.timeout_scale
        max_attempts = 1 if mutating else self.spec.retry.max_attempts
        started = time.perf_counter()
        last_error = "no attempt made"
        for attempt in range(1, max_attempts + 1):
            self.breaker.before_call(self.name)
            try:
                response = await asyncio.wait_for(
                    self._client.request(
                        method, url, params=params, json=json_body, headers=headers, timeout=timeout
                    ),
                    timeout=timeout,
                )
            except (TimeoutError, httpx.TimeoutException) as exc:
                self.breaker.record_failure()
                last_error = f"timeout after {timeout:.2f}s"
                if mutating:
                    raise AmbiguousOutcomeError(
                        f"{self.name}: {method} {path} timed out; outcome unknown"
                    ) from exc
            except httpx.ConnectError as exc:
                self.breaker.record_failure()
                last_error = f"connection failed: {exc}"
                if mutating:  # never reached the server: safe to retry at a higher level
                    raise TransientToolError(f"{self.name}: {last_error}") from exc
            except httpx.TransportError as exc:
                self.breaker.record_failure()
                last_error = f"transport error: {exc}"
                if mutating:
                    raise AmbiguousOutcomeError(
                        f"{self.name}: {method} {path} transport error; outcome unknown"
                    ) from exc
            except BaseException:  # cancelled, or failed before any verdict on the downstream
                self.breaker.release_trial()
                raise
            else:
                status = response.status_code
                try:
                    body: Any = response.json() if response.content else {}
                except ValueError:
                    body = {"raw": response.text[:500]}
                if status == 429 or status >= 500:
                    self.breaker.record_failure()
                    last_error = f"HTTP {status}: {_error_message(body, status)}"
                    if mutating and status != 429:
                        raise AmbiguousOutcomeError(
                            f"{self.name}: {method} {path} returned {status}; outcome unknown"
                        )
                    if mutating:
                        raise TransientToolError(f"{self.name}: rate limited (429)")
                else:
                    self.breaker.record_success()
                    if status == 404:
                        raise ToolNotFoundError(
                            f"{self.name}: {_error_message(body, status)}", details={"path": path}
                        )
                    if status >= 400:
                        raise ToolRejectedError(
                            f"{self.name}: {_error_message(body, status)}",
                            details={"status": status, "body": body},
                        )
                    return ConnectorResponse(status, body, attempt, (time.perf_counter() - started) * 1000)
            if attempt < max_attempts:
                delay = self._delay_s(attempt)
                if delay > 0:
                    await self._sleep(delay)
        raise TransientToolError(
            f"{self.name}: {method} {path} failed after {max_attempts} attempt(s): {last_error}"
        )


class ConnectorRegistry:
    """One connector (and circuit breaker) per (tenant, connector name, config version)."""

    def __init__(
        self, client: httpx.AsyncClient, *, clock: Clock | None = None, tuning: ConnectorTuning | None = None
    ) -> None:
        self._client = client
        self._clock = clock or SystemClock()
        self.tuning = tuning or ConnectorTuning()
        self._cache: dict[tuple[str, str, str], HttpConnector] = {}

    def get(self, tenant: TenantConfig, connector_name: str) -> HttpConnector:
        key = (tenant.tenant_id, connector_name, tenant.config_hash)
        connector = self._cache.get(key)
        if connector is None:
            spec = tenant.connectors[connector_name]
            connector = HttpConnector(
                f"{tenant.tenant_id}/{connector_name}",
                spec,
                self._client,
                clock=self._clock,
                tuning=self.tuning,
            )
            self._cache[key] = connector
        return connector

    async def backoff(self, tenant: TenantConfig, connector_name: str, attempt: int) -> None:
        delay = self.get(tenant, connector_name)._delay_s(attempt)
        if delay > 0:
            await asyncio.sleep(delay)
