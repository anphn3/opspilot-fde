"""Typed error hierarchy. API layers map these to HTTP status codes in one place."""

from __future__ import annotations


class OpsPilotError(Exception):
    """Base class for all domain errors."""

    http_status: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ConfigError(OpsPilotError):
    code = "config_error"


class UnknownTenantError(OpsPilotError):
    http_status = 404
    code = "unknown_tenant"


class NotFoundError(OpsPilotError):
    """Also used for cross-tenant lookups so resource existence never leaks (IDOR-safe)."""

    http_status = 404
    code = "not_found"


class AuthenticationError(OpsPilotError):
    http_status = 401
    code = "unauthenticated"


class AuthorizationError(OpsPilotError):
    http_status = 403
    code = "forbidden"


class ValidationFailure(OpsPilotError):
    http_status = 422
    code = "validation_failed"


class ConflictError(OpsPilotError):
    http_status = 409
    code = "conflict"


class StaleRunVersionError(ConflictError):
    """Optimistic-lock violation: another worker advanced the run first."""

    code = "stale_run_version"


class IdempotencyKeyConflictError(ConflictError):
    """The same idempotency key was reused with a different request payload."""

    code = "idempotency_key_reuse"


class IdempotencyInProgressError(ConflictError):
    code = "idempotency_in_progress"


class EntityBusyError(ConflictError):
    """Another run holds the lease on a system-of-record entity this run wants to act on."""

    code = "entity_busy"


class ToolError(OpsPilotError):
    """Base class for tool invocation failures."""

    code = "tool_error"
    retryable: bool = False


class ToolNotEnabledError(ToolError):
    http_status = 403
    code = "tool_not_enabled"


class SideEffectNotPermittedError(ToolError):
    """A mutating tool was invoked outside a policy-approved state."""

    http_status = 403
    code = "side_effect_not_permitted"


class IdempotencyKeyRequiredError(ToolError):
    http_status = 422
    code = "idempotency_key_required"


class ToolArgumentError(ToolError):
    http_status = 422
    code = "invalid_tool_arguments"


class ToolNotFoundError(ToolError):
    """Downstream system answered 404 for the requested entity."""

    http_status = 404
    code = "tool_entity_not_found"


class ToolRejectedError(ToolError):
    """Downstream system rejected the request (4xx business rule). Never retried."""

    http_status = 422
    code = "tool_rejected"


class TransientToolError(ToolError):
    """Retries exhausted on 5xx / timeouts / connection errors."""

    http_status = 503
    code = "tool_transient_failure"
    retryable = True


class AmbiguousOutcomeError(TransientToolError):
    """A mutating request may or may not have been applied downstream (timeout / 5xx)."""

    code = "tool_ambiguous_outcome"


class CircuitOpenError(TransientToolError):
    code = "circuit_open"


class LLMError(OpsPilotError):
    code = "llm_error"
    retryable: bool = True
    # A logical call can fail after spending money (repairs, fallbacks, billed refusals). The router attaches what it
    # spent (a RoutedCompletion) so the run's totals stay true to the invoice.
    spent: object | None = None


class LLMProviderError(LLMError):
    """Provider outage, rate limit, timeout or refusal. The router may fall back to another tier."""

    code = "llm_provider_error"


class LLMBudgetExceededError(LLMError):
    """The next request could exceed the configured spend ceiling, so it was not sent. No tier may answer instead:
    the run waits at its checkpoint until the ceiling is raised."""

    http_status = 503
    code = "llm_budget_exceeded"


class LLMOutputError(LLMError):
    """The model answered but the output failed schema validation after repair attempts and escalation."""

    code = "llm_output_invalid"
    retryable = False  # the router has already spent its repair turns and its escalation
