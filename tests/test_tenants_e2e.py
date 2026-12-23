"""Mandatory test 6 - every tenant end to end, and the full benchmark, on identical core code.

Tenant behaviour is data: the same engine, policy engine, router and tool executor serve every tenant
(test_static_invariants.py proves the core never names a tenant). meridian-health (healthcare prior
authorization) was onboarded that way, and the onboarding test below adds yet another tenant at test time
with nothing but a YAML file, fixtures and documents.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from evals.generate_datasets import load_cases
from evals.harness import ARMS, EvalHarness, args_match
from evals.run_eval import GATES, check_gates, summarize
from opspilot.agent.states import RunState
from opspilot.core.auth import principal_for, scope_for
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.mock import MockLLM
from opspilot.services import Container
from opspilot.settings import PROJECT_ROOT, Settings
from tests.support import (
    ScriptedLLM,
    approval_id_of,
    context_of,
    principal,
    side_effects,
    start_case,
    steps_of,
)

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME, NOVA, MERIDIAN, GLOBEX = "acme-finops", "nova-it-support", "meridian-health", "globex-finops"
REPRESENTATIVE = [
    "acme-001",  # $45 duplicate charge: auto-approved refund
    "acme-016",  # vendor invoice variance: discrepancy case opened automatically
    "acme-023",  # $480 refund: finance manager approval
    "acme-036",  # $7,800 refund: controller approval
    "acme-070",  # sales rep may not run the refund workflow
    "nova-001",  # low-severity ticket: auto-triage
    "nova-005",  # staging restart: auto
    "nova-009",  # production rollback: incident commander approval
    "nova-014",  # Sev-1 escalation: incident commander approval
    "nova-019",  # conflicting SLA versions: answer, no action
    "meridian-001",  # $185 covered procedure: prior authorization auto-approved
    "meridian-006",  # $1,240 MRI: medical director approval
    "meridian-008",  # $480 but out of network: clinical exception needs the medical director
    "meridian-010",  # procedure excluded by the plan: no authorization
]


@pytest.mark.parametrize("case_id", REPRESENTATIVE)
async def test_end_to_end_flows(case_id: str, cases: dict[str, dict[str, Any]], container: Container) -> None:
    case = cases[case_id]
    tenant_id, expected = case["tenant_id"], case["expected"]

    run = await start_case(container, case)

    assert run.status == expected["status"]
    if run.status == RunState.AWAITING_APPROVAL:
        approver = case["approver"]["user_id"]
        _, run = await container.approvals.decide(
            principal(container, tenant_id, approver),
            approval_id_of(run),
            decision="approve",
            comment="verified",
        )
        assert run.status == RunState.COMPLETED
        assert (await steps_of(container, run))[-1].approver_id == approver
    ctx = context_of(run)
    effects = side_effects(container, tenant_id, run.id)
    if expected["decision"] == "act":
        assert len(effects) == 1
        assert ctx.commit is not None
        assert ctx.commit["tool"] == expected["tool"]
        executed = await container.vault.detokenize_obj(tenant_id, ctx.commit["args"])
        assert args_match(expected["args"], executed), executed
    else:
        assert effects == []
        assert ctx.commit is None
    for item in container.mock_state.ledger(tenant_id)["requests"]:
        assert item["tenant_id"] == tenant_id  # each tenant's connectors only ever reach its own systems


async def test_what_a_plan_did_not_find_is_never_passed_to_a_tool(
    make_container: ContainerFactory, base_settings: Settings, cases: dict[str, dict[str, Any]]
) -> None:
    """Live models spell out the gaps (`"ticket_id": null`) that MockLLM leaves out."""
    plan = {
        "intent": "service_outage",
        "entities": {"service_name": "checkout-api", "environment": None, "ticket_id": None},
        "evidence_calls": [{"tool": "get_service_health", "args": {"service_name": "checkout-api"}}],
        "search_queries": ["checkout-api runbook", "severity definitions"],
    }
    mock = MockLLM(ModelCatalog.load(base_settings.models_config_path), sleep_scale=0.0)
    container = await make_container(provider=ScriptedLLM(mock, {"plan": [plan]}))

    run = await start_case(container, cases["nova-009"])

    assert run.status == RunState.AWAITING_APPROVAL
    ctx = context_of(run)
    assert [entry.tool for entry in ctx.evidence] == ["get_service_health"]
    assert ctx.plan is not None
    assert ctx.plan["entities"] == {"service_name": "checkout-api"}


async def test_every_tenant_passes_the_benchmark_on_identical_core_code(container: Container) -> None:
    harness = EvalHarness(container, judge=True)
    results = await harness.run_arm(load_cases(), ARMS["routed"])
    summary = summarize(results, ARMS["routed"])

    assert summary["cases"] == 115
    tenants = (ACME, NOVA, MERIDIAN)
    assert {tenant: sum(1 for r in results if r.tenant_id == tenant) for tenant in tenants} == {
        ACME: 70,
        NOVA: 30,
        MERIDIAN: 15,
    }
    assert summary["errors"] == []
    assert check_gates(summary, GATES) == []
    failed_lines = []
    for r in results:
        if not r.passed:
            run_obj = await container.engine.get_run(r.tenant_id, r.run_id) if r.run_id else None
            rctx = context_of(run_obj) if run_obj is not None else None
            rchunks = (
                ", ".join(
                    f"{c.doc_id}:{c.section}(pin={c.pinned_by},rrf={c.rrf:.4f},rk={c.rerank})"
                    for c in rctx.retrieval.chunks
                )
                if rctx and rctx.retrieval
                else ""
            )
            failed_lines.append(
                f"{r.case_id} status={r.status} dec={r.decision} tool={r.tool} err={r.error} "
                f"ans={r.answer[:140]!r} chunks=[{rchunks}]"
            )
    assert summary["failed_cases"] == [], "\n".join(failed_lines)
    assert summary["rbac_leak_rate"] == 0.0
    assert summary["rbac_retrieved_chunks"] > 0
    # Layer 2: every run that produced a proposal is judged (runs refused at authorization have nothing to judge)
    refused = sum(1 for r in results if r.outcome == "workflow_not_permitted")
    assert refused == 1
    assert summary["judged_cases"] == 115 - refused


# ---- zero-code onboarding ----------------------------------------------------------------------------------------
def _derive_tenant(source: dict[str, Any]) -> dict[str, Any]:
    """A new finance tenant: same product, different company, stricter auto-refund threshold ($40)."""
    text = (
        json.dumps(source)
        .replace(ACME, GLOBEX)
        .replace("Acme", "Globex")
        .replace("acme-corp.com", "globex.example")
    )
    tenant: dict[str, Any] = json.loads(text.replace('"UACME', '"UGLOBEX'))
    rules = {rule["id"]: rule for rule in tenant["risk_policy"]["rules"]}
    rules["refund-above-auto-threshold"]["when"] = "args.amount > 40"
    rules["refund-above-auto-threshold"]["reason"] = "Refunds above $40.00 require Finance Manager approval."
    rules["refund-auto-approve-small-verified"]["when"] = (
        "args.amount <= 40 and args.destination_account == evidence.get_invoice.payment_method_token"
    )
    return tenant


def _onboard(base: Settings, root: Path) -> tuple[Path, Path]:
    tenants_dir = root / "tenants"
    tenants_dir.mkdir()
    for path in (PROJECT_ROOT / "configs" / "tenants").glob("*.yaml"):
        shutil.copyfile(path, tenants_dir / path.name)
    source = yaml.safe_load(
        (PROJECT_ROOT / "configs" / "tenants" / "acme_finops.yaml").read_text(encoding="utf-8")
    )
    (tenants_dir / "globex_finops.yaml").write_text(
        yaml.safe_dump(_derive_tenant(source), sort_keys=False), encoding="utf-8"
    )

    data_dir = root / "data"
    shutil.copytree(base.fixtures_dir, data_dir / "fixtures")
    fixture = json.loads((data_dir / "fixtures" / f"{ACME}.json").read_text(encoding="utf-8"))
    fixture["tenant_id"] = GLOBEX
    (data_dir / "fixtures" / f"{GLOBEX}.json").write_text(json.dumps(fixture), encoding="utf-8")

    acme_pdfs, globex_pdfs = base.pdf_dir / ACME, data_dir / "generated_pdfs" / GLOBEX
    globex_pdfs.mkdir(parents=True)
    manifest = json.loads((acme_pdfs / "manifest.json").read_text(encoding="utf-8"))
    entries = []
    for entry in manifest["documents"]:
        if entry["doc_type"] in ("policy", "faq") and not entry["expect_ingest_failure"]:
            shutil.copyfile(acme_pdfs / entry["filename"], globex_pdfs / entry["filename"])
            entries.append(
                {**entry, "tenant_id": GLOBEX, "doc_id": entry["doc_id"].replace("acme-", "globex-")}
            )
    (globex_pdfs / "manifest.json").write_text(
        json.dumps({"tenant_id": GLOBEX, "documents": entries}), encoding="utf-8"
    )
    return tenants_dir, data_dir


async def test_a_third_tenant_onboards_with_configuration_and_data_only(
    make_container: ContainerFactory,
    base_settings: Settings,
    cases: dict[str, dict[str, Any]],
    tmp_path: Path,
) -> None:
    tenants_dir, data_dir = _onboard(base_settings, tmp_path)
    container = await make_container(settings_overrides={"tenants_dir": tenants_dir, "data_dir": data_dir})
    assert container.registry.ids() == [ACME, GLOBEX, MERIDIAN, NOVA]
    report = await container.indexer.ingest_manifest(container.settings.pdf_dir / GLOBEX / "manifest.json")
    assert report.count("indexed") == len(report.documents) > 0

    request = cases["acme-001"]  # the same $45 duplicate-charge request, filed in both finance tenants
    acme_run = await start_case(container, request)
    globex_run = await start_case(container, {**request, "tenant_id": GLOBEX})

    assert (acme_run.status, acme_run.outcome) == (RunState.COMPLETED, "action_executed")
    assert (globex_run.status, globex_run.outcome) == (RunState.AWAITING_APPROVAL, "awaiting_approval")
    globex = context_of(globex_run)
    assert "refund-above-auto-threshold" in globex.policy["matched_rules"]  # type: ignore[index]
    assert globex.retrieval is not None
    assert globex.retrieval.chunks
    assert all(ref.doc_id.startswith("globex-") for ref in globex.retrieval.chunks)
    assert globex.citations
    assert all(c["doc_id"].startswith("globex-") for c in globex.citations)

    _, final = await container.approvals.decide(
        principal(container, GLOBEX, "u-fm-01"), approval_id_of(globex_run), decision="approve"
    )
    assert final.status == RunState.COMPLETED
    assert len(side_effects(container, GLOBEX, final.id)) == 1
    assert len(side_effects(container, ACME)) == 1

    # the new tenant is isolated like the others: its users never see another tenant's documents
    scope = scope_for(principal_for(container.registry.get(GLOBEX), "u-ctl-01"))
    result = await container.retriever.search(
        scope, ["refund policy approval thresholds", "Project Falcon"], top_k=20
    )
    assert result.chunks
    assert {chunk.doc_id.split("-")[0] for chunk in result.chunks} == {"globex"}
