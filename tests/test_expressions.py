"""The YAML expression language is a whitelist interpreter: it evaluates policy logic and nothing else."""

from __future__ import annotations

from typing import Any

import pytest

from opspilot.core.errors import ConfigError
from opspilot.core.expressions import (
    POLICY_ROOTS,
    ROUTER_ROOTS,
    ExpressionError,
    MissingValueError,
    compile_expression,
)

CONTEXT: dict[str, Any] = {
    "args": {"amount": 150.0, "reason": "duplicate_charge", "tags": ["vip"], "destination_account": "pm_1"},
    "evidence": {"get_invoice": {"duplicate_payment_amounts": [45.0, 150.0], "payment_method_token": "pm_1"}},
    "signals": {"injection_detected": False},
    "principal": {"role": "billing_specialist"},
    "run": {"workflow": "refund_request"},
    "tool": "issue_refund",
}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("args.amount > 100", True),
        ("args.amount <= 100", False),
        (
            "args.reason == 'duplicate_charge' and args.amount in evidence.get_invoice.duplicate_payment_amounts",
            True,
        ),
        ("args.destination_account != evidence.get_invoice.payment_method_token", False),
        ("not signals.injection_detected", True),
        ("len(args.tags) == 1 and contains(args.tags, 'vip')", True),
        ("args['amount'] * 2 >= 300", True),
        ("lower('ABC') == 'abc' and startswith(tool, 'issue_')", True),
        ("coalesce(none, 3) == 3", True),
        ("100 if args.amount > 1 else 0", 100),
        ("run.workflow in ['refund_request', 'knowledge_qa']", True),
        ("round(args.amount / 7, 2) == 21.43", True),
    ],
)
def test_expressions_evaluate_against_mappings(source: str, expected: Any) -> None:
    assert compile_expression(source, POLICY_ROOTS).evaluate(CONTEXT) == expected


@pytest.mark.parametrize(
    "source",
    [
        "__import__('os').system('echo pwned')",
        "args.__class__.__mro__",
        "[x for x in args]",
        "lambda: 1",
        "args.amount ** 99999999",
        "open('/etc/passwd')",
        "getattr(args, 'amount')",
        "f'{args}'",
        "min(args.amount, key=1)",
        "unknown_root.value > 1",
        "args.amount := 5",
        "",
        "x" * 700,
        "1+" * 150 + "1",
    ],
)
def test_unsafe_or_invalid_expressions_are_rejected_at_compile_time(source: str) -> None:
    with pytest.raises(ConfigError):
        compile_expression(source, POLICY_ROOTS)


def test_roots_are_scoped_per_use() -> None:
    compile_expression("features.policy_conflict", ROUTER_ROOTS)
    with pytest.raises(ConfigError, match="unknown name 'args'"):
        compile_expression("args.amount > 1", ROUTER_ROOTS)  # routing can never see action arguments


def test_missing_values_raise_instead_of_defaulting() -> None:
    expression = compile_expression("evidence.get_invoice.refundable_balance >= args.amount", POLICY_ROOTS)
    with pytest.raises(MissingValueError) as excinfo:
        expression.evaluate({"evidence": {}, "args": {"amount": 1}})
    assert excinfo.value.path == "evidence.get_invoice"


def test_type_errors_are_expression_errors() -> None:
    with pytest.raises(ExpressionError):
        compile_expression("args.amount > 'lots'", POLICY_ROOTS).evaluate(CONTEXT)
    with pytest.raises(ExpressionError):
        compile_expression("args.amount / 0 > 1", POLICY_ROOTS).evaluate(CONTEXT)


@pytest.mark.parametrize(
    "source",
    [
        "args.memo > 5",
        "-args.memo > 5",
        "float(args.memo) > 5",
        "args.memo * args.memo == 5",
        "args[args.memo] == 5",
    ],
)
def test_errors_name_types_and_not_values(source: str) -> None:
    """They are stored with the run and shown in its trace, and the policy engine sees personal data restored."""
    with pytest.raises(ExpressionError) as excinfo:
        compile_expression(source, POLICY_ROOTS).evaluate({"args": {"memo": "512-48-7731"}})
    assert "512" not in str(excinfo.value)


def test_compilation_is_cached() -> None:
    assert compile_expression("args.amount > 1", POLICY_ROOTS) is compile_expression(
        "  args.amount > 1 ", POLICY_ROOTS
    )
