"""A tiny, sandboxed expression language for tenant YAML (policy rules, router rules, approval limits).

Expressions look like Python (`args.amount > 100 and not signals.injection_detected`) but are parsed
with `ast` and evaluated by a whitelist interpreter - never `eval`. Every expression is compiled and
validated when the tenant config loads, so a typo fails at startup rather than at decision time.

Semantics worth knowing:
* `a.b` on a mapping is key lookup. Missing keys raise `MissingValueError`; the policy engine turns
  that into a fail-closed decision (never auto-approve on unknown data).
* Only dict/list/scalar values are reachable. There is no attribute access on Python objects, no
  dunder names, no lambdas/comprehensions/f-strings, and no exponentiation (DoS guard).
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from opspilot.core.errors import ConfigError

MAX_SOURCE_LENGTH = 600
MAX_NODES = 250

_CONSTANT_NAMES: dict[str, Any] = {
    "true": True,
    "false": False,
    "none": None,
    "True": True,
    "False": False,
    "None": None,
}


def _contains(container: Any, item: Any) -> bool:
    if container is None:
        return False
    return item in container


def _lower(value: Any) -> str:
    return str(value).lower()


def _upper(value: Any) -> str:
    return str(value).upper()


def _startswith(value: Any, prefix: Any) -> bool:
    return str(value).startswith(str(prefix))


def _endswith(value: Any, suffix: Any) -> bool:
    return str(value).endswith(str(suffix))


def _coalesce(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "len": len,
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "float": float,
    "int": int,
    "str": str,
    "lower": _lower,
    "upper": _upper,
    "contains": _contains,
    "startswith": _startswith,
    "endswith": _endswith,
    "coalesce": _coalesce,
}

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_CMP_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: _contains(b, a),
    ast.NotIn: lambda a, b: not _contains(b, a),
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_ALLOWED_NODES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.BinOp,
    ast.Compare,
    ast.Name,
    ast.Load,
    ast.Attribute,
    ast.Subscript,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Call,
    ast.IfExp,
    *_BIN_OPS.keys(),
    *_CMP_OPS.keys(),
)


class ExpressionError(Exception):
    """Raised when an expression cannot be evaluated (type error, bad index, ...)."""


class MissingValueError(ExpressionError):
    """A referenced path does not exist in the evaluation context."""

    def __init__(self, path: str) -> None:
        super().__init__(f"missing value: {path}")
        self.path = path


@dataclass(frozen=True)
class CompiledExpression:
    source: str
    tree: ast.Expression
    roots: frozenset[str]

    def evaluate(self, context: Mapping[str, Any]) -> Any:
        return _Evaluator(context).visit(self.tree.body)

    def evaluate_bool(self, context: Mapping[str, Any]) -> bool:
        return bool(self.evaluate(context))


def compile_expression(source: str, allowed_roots: Iterable[str]) -> CompiledExpression:
    return _compile_cached(source.strip(), frozenset(allowed_roots))


@lru_cache(maxsize=4096)
def _compile_cached(source: str, allowed_roots: frozenset[str]) -> CompiledExpression:
    if not source:
        raise ConfigError("expression must not be empty")
    if len(source) > MAX_SOURCE_LENGTH:
        raise ConfigError(f"expression longer than {MAX_SOURCE_LENGTH} chars: {source[:60]}...")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ConfigError(f"invalid expression syntax in {source!r}: {exc.msg}") from exc
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        raise ConfigError(f"expression too complex ({len(nodes)} nodes): {source[:60]}...")
    call_func_ids = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    roots: set[str] = set()
    for node in nodes:
        if not isinstance(node, _ALLOWED_NODES):
            raise ConfigError(f"disallowed syntax {type(node).__name__} in expression {source!r}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
                raise ConfigError(f"only whitelisted functions may be called in {source!r}")
            if node.keywords:
                raise ConfigError(f"keyword arguments are not supported in {source!r}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ConfigError(f"private attribute access is not allowed in {source!r}")
        if isinstance(node, ast.Constant) and not isinstance(
            node.value, int | float | str | bool | type(None)
        ):
            raise ConfigError(f"unsupported constant in {source!r}")
        if isinstance(node, ast.Name) and id(node) not in call_func_ids:
            if node.id in _CONSTANT_NAMES:
                continue
            if node.id not in allowed_roots:
                allowed = ", ".join(sorted(allowed_roots))
                raise ConfigError(f"unknown name {node.id!r} in {source!r} (allowed roots: {allowed})")
            roots.add(node.id)
    return CompiledExpression(source=source, tree=tree, roots=frozenset(roots))


def _type(value: Any) -> str:
    return type(value).__name__


class _Evaluator:
    """Errors name types and never values: they are stored with the run and shown in its trace, and the context holds
    personal data that was restored for the rules to compare."""

    def __init__(self, context: Mapping[str, Any]) -> None:
        self._context = context

    def visit(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in _CONSTANT_NAMES:
                return _CONSTANT_NAMES[node.id]
            if node.id not in self._context:
                raise MissingValueError(node.id)
            return self._context[node.id]
        if isinstance(node, ast.Attribute):
            return self._lookup(self.visit(node.value), node.attr, _path_of(node))
        if isinstance(node, ast.Subscript):
            container = self.visit(node.value)
            key = self.visit(node.slice)
            return self._lookup(container, key, _path_of(node))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(self.visit(value)) for value in node.values)
            return any(bool(self.visit(value)) for value in node.values)
        if isinstance(node, ast.UnaryOp):
            operand = self.visit(node.operand)
            if isinstance(node.op, ast.Not):
                return not operand
            if isinstance(node.op, ast.USub):
                return -self._number(operand)
            return +self._number(operand)
        if isinstance(node, ast.BinOp):
            left, right = self.visit(node.left), self.visit(node.right)
            try:
                return _BIN_OPS[type(node.op)](left, right)
            except (TypeError, ZeroDivisionError) as exc:
                raise ExpressionError(f"cannot evaluate {type(node.op).__name__}: {exc}") from exc
        if isinstance(node, ast.Compare):
            left = self.visit(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self.visit(comparator)
                try:
                    if not _CMP_OPS[type(op)](left, right):
                        return False
                except TypeError as exc:
                    raise ExpressionError(f"cannot compare {_type(left)} with {_type(right)}") from exc
                left = right
            return True
        if isinstance(node, ast.Call):
            assert isinstance(node.func, ast.Name)
            args = [self.visit(arg) for arg in node.args]
            try:
                return _FUNCTIONS[node.func.id](*args)
            except (TypeError, ValueError) as exc:
                given = ", ".join(_type(arg) for arg in args)
                raise ExpressionError(f"{node.func.id}() cannot take ({given})") from exc
        if isinstance(node, ast.List | ast.Tuple):
            return [self.visit(element) for element in node.elts]
        if isinstance(node, ast.IfExp):
            return self.visit(node.body) if self.visit(node.test) else self.visit(node.orelse)
        raise ExpressionError(f"unsupported node {type(node).__name__}")

    @staticmethod
    def _lookup(container: Any, key: Any, path: str) -> Any:
        if isinstance(container, Mapping):
            if key not in container:
                raise MissingValueError(path)
            return container[key]
        if isinstance(container, Sequence) and not isinstance(container, str) and isinstance(key, int):
            try:
                return container[key]
            except IndexError as exc:
                raise MissingValueError(path) from exc
        if container is None:
            raise MissingValueError(path)
        raise ExpressionError(f"cannot look up {path} on {_type(container)}")

    @staticmethod
    def _number(value: Any) -> float | int:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ExpressionError(f"expected a number, got {_type(value)}")
        return value


@dataclass(frozen=True)
class NumericLimit:
    """A field compared with a number: `args.amount > 100` holds the limit 100 on `args.amount`."""

    path: str
    op: str
    value: float
    start: int  # where the number stands in the source
    end: int


_OP_TEXT: dict[type[ast.cmpop], str] = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}


def numeric_limits(source: str, allowed_roots: Iterable[str]) -> list[NumericLimit]:
    """Every `<field> <op> <number>` in an expression, in reading order. Comparisons with zero test for presence or
    sign, not for a limit someone chose, and are left out."""
    limits: list[NumericLimit] = []
    for node in ast.walk(compile_expression(source, allowed_roots).tree):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1 or type(node.ops[0]) not in _OP_TEXT:
            continue
        field, number = node.left, node.comparators[0]
        if not isinstance(field, ast.Attribute) or not isinstance(number, ast.Constant):
            continue
        if isinstance(number.value, bool) or not isinstance(number.value, int | float) or number.value == 0:
            continue
        start, end = number.col_offset, number.end_col_offset
        if end is None:  # pragma: no cover - always set for parsed source
            continue
        limits.append(
            NumericLimit(_path_of(field), _OP_TEXT[type(node.ops[0])], float(number.value), start, end)
        )
    return sorted(limits, key=lambda limit: limit.start)


def move_limit(
    source: str, allowed_roots: Iterable[str], *, path: str, value: float, new_value: float
) -> str:
    """`source` with the limit `value` on `path` replaced by `new_value`; everything else keeps its spelling."""
    stripped = source.strip()
    moved = stripped.encode()  # `ast` counts columns in UTF-8 bytes
    for limit in reversed(numeric_limits(stripped, allowed_roots)):
        if limit.path == path and limit.value == value:
            moved = moved[: limit.start] + f"{new_value:g}".encode() + moved[limit.end :]
    return moved.decode()


def _path_of(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_path_of(node.value)}.{node.attr}"
    if isinstance(node, ast.Subscript):
        inner = node.slice.value if isinstance(node.slice, ast.Constant) else "?"
        return f"{_path_of(node.value)}[{inner!r}]"
    return "<expr>"


POLICY_ROOTS = frozenset({"args", "tool", "evidence", "signals", "principal", "run"})
ROUTER_ROOTS = frozenset({"step", "features", "signals", "run"})
APPROVAL_LIMIT_ROOTS = frozenset({"args", "approver"})
