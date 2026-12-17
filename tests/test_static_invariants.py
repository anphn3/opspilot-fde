"""Engineering invariants from CLAUDE.md, enforced mechanically on every test run."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from opspilot.services import load_registry
from opspilot.settings import PROJECT_ROOT
from opspilot.tools.library import TOOL_LIBRARY

SRC = PROJECT_ROOT / "src" / "opspilot"
TENANTS_DIR = PROJECT_ROOT / "configs" / "tenants"
CORE_PACKAGES = (
    "core",
    "agent",
    "retrieval",
)  # named by CLAUDE.md invariant 3; the check below covers all of src
THIS_FILE = Path(__file__).resolve()


def _python_files(*roots: Path) -> list[Path]:
    return sorted(path for root in roots for path in root.rglob("*.py") if path.resolve() != THIS_FILE)


def _tenant_identifiers() -> list[str]:
    names: set[str] = set()
    for path in TENANTS_DIR.glob("*.yaml"):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        names.add(raw["tenant_id"])
        names.add(raw["display_name"].split()[0])  # the company name ("Acme", "Nova")
    return sorted(names)


def test_core_never_names_a_tenant() -> None:
    identifiers = _tenant_identifiers()
    assert len(identifiers) >= 4
    pattern = re.compile(r"\b(" + "|".join(re.escape(name) for name in identifiers) + r")\b", re.I)
    offenders = [
        f"{path.relative_to(PROJECT_ROOT)}:{number}: {line.strip()}"
        for path in _python_files(SRC)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if pattern.search(line)
    ]
    assert offenders == []
    assert all((SRC / package).is_dir() for package in CORE_PACKAGES)


TENANT_BRANCH = re.compile(
    r"tenant(_id)?\s*(==|!=|\bis\b|\bin\b|not\s+in)\s*[(\[{]?\s*[\"']"  # tenant_id == "x" / in ("x", ...)
    r"|[\"']\s*(==|!=)\s*[\w.]*tenant(_id)?\b"  # "x" == tenant_id
    r"|match\s+[\w.]*tenant_id\s*:"  # match tenant_id:
)


@pytest.mark.parametrize(
    ("line", "is_branch"),
    [
        ('if tenant_id == "some-tenant":', True),
        ("if tenant.tenant_id != 'x':", True),
        ('elif principal.tenant_id in ("a", "b"):', True),
        ('if "some-tenant" == run.tenant_id:', True),
        ("match tenant.tenant_id:", True),
        ("if row.tenant_id != self.tenant_id:", False),  # comparing two tenant ids is isolation, not a branch
        ("tenant = self.s.registry.get(tenant_id)", False),
    ],
)
def test_tenant_branch_detector(line: str, is_branch: bool) -> None:
    assert bool(TENANT_BRANCH.search(line)) is is_branch


def test_core_never_branches_on_a_tenant_literal() -> None:
    offenders = [
        f"{path.relative_to(PROJECT_ROOT)}:{number}"
        for path in _python_files(SRC)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if TENANT_BRANCH.search(line)
    ]
    assert offenders == []


def test_no_stub_markers_in_shipped_code() -> None:
    markers = re.compile(r"\b(" + "|".join(["TO" + "DO", "FIX" + "ME", "X" + "XX", "HA" + "CK"]) + r")\b")
    not_implemented = re.compile(r"raise\s+NotImplemented(Error)?\b")
    roots = [SRC, PROJECT_ROOT / "evals", PROJECT_ROOT / "scripts", PROJECT_ROOT / "tests"]
    offenders = [
        f"{path.relative_to(PROJECT_ROOT)}:{number}"
        for path in _python_files(*roots)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if markers.search(line) or not_implemented.search(line)
    ]
    assert offenders == []


def test_no_skipped_or_expected_failure_tests() -> None:
    weakening = re.compile(r"mark\.(skip|skipif|xfail)\b|pytest\.(skip|xfail)\(|unittest\.skip|importorskip")
    offenders = [
        f"{path.relative_to(PROJECT_ROOT)}:{number}"
        for path in _python_files(PROJECT_ROOT / "tests")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if weakening.search(line)
    ]
    assert offenders == []


@pytest.mark.parametrize("name", sorted(TOOL_LIBRARY))
def test_every_tool_is_safe_by_construction(name: str) -> None:
    spec = TOOL_LIBRARY[name]
    if spec.side_effect:
        assert spec.method == "POST"
        assert spec.reconcile_path, f"{name} cannot be reconciled after an ambiguous outcome"
    else:
        assert spec.method == "GET"
        assert spec.reconcile_path is None


def test_workflows_separate_read_only_evidence_from_actions() -> None:
    registry = load_registry(TENANTS_DIR)
    assert len(registry.ids()) >= 2
    for tenant in registry.all():
        for name, workflow in tenant.workflows.items():
            assert all(not TOOL_LIBRARY[tool].side_effect for tool in workflow.evidence_tools), (
                tenant.tenant_id,
                name,
            )
            assert all(TOOL_LIBRARY[tool].side_effect for tool in workflow.action_tools), (
                tenant.tenant_id,
                name,
            )
            assert set(workflow.action_tools) <= tenant.enabled_tools()
