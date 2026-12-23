"""The documents say what the repository says: their links lead somewhere, the tests they name exist, and the results
they quote are those of the committed reports."""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from opspilot.core.policy import PolicyEngine
from opspilot.governance.audit_markdown import render_markdown
from opspilot.governance.audit_packet import checksum_of, read_packet
from opspilot.governance.replay import decisions_of_benchmark
from opspilot.governance.whatif import Impact, LimitEdit, PolicyEdit, RuleEdit, apply_edit, simulate
from opspilot.services import load_registry
from opspilot.settings import PROJECT_ROOT

README, ARCHITECTURE, EVALS = "README.md", "ARCHITECTURE.md", "evals/README.md"
DEMO, INTERVIEW = "docs/DEMO_SCRIPT.md", "docs/INTERVIEW_DEEP_DIVE.md"
DOCS = (README, ARCHITECTURE, DEMO, INTERVIEW, EVALS)
REPORTS = PROJECT_ROOT / "evals" / "reports"
LINK = re.compile(r"\[((?:[^\[\]]|\[[^\]]*\])*)\]\(([^()\s]+)\)")
Json = dict[str, Any]


def _read(path: str | Path) -> str:
    return (PROJECT_ROOT / path).read_text(encoding="utf-8")


# ---- links and test names ----------------------------------------------------------------------------------------
@cache
def _tests() -> dict[str, set[str]]:
    """Where each test is defined: name -> {"tests/test_x.py#L12"}."""
    places: dict[str, set[str]] = {}
    for path in (PROJECT_ROOT / "tests").glob("test_*.py"):
        places[path.stem] = set()
        for number, line in enumerate(_read(path).splitlines(), start=1):
            if match := re.match(r"(?:async )?def (test_\w+)", line):
                places.setdefault(match[1], set()).add(f"tests/{path.name}#L{number}")
    return places


def _anchors(path: Path) -> set[str]:
    """The ids GitHub gives the headings of a Markdown file."""
    text = re.sub(r"^```.*?^```", "", _read(path), flags=re.M | re.S)
    headings = re.findall(r"^#{1,6} (.+)$", text, flags=re.M)
    plain = [re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).strip().lower() for heading in headings]
    return {re.sub(r"[^\w\- ]", "", heading).replace(" ", "-") for heading in plain}


def _broken(doc: str, label: str, target: str) -> str | None:
    path, _, anchor = target.partition("#")
    file = ((PROJECT_ROOT / doc).parent / path if path else PROJECT_ROOT / doc).resolve()
    if not file.exists():
        return "no such file"
    if re.fullmatch(r"L\d+", anchor):  # a line number goes stale, so it has to come with the name of a test
        place = f"{file.relative_to(PROJECT_ROOT).as_posix()}#{anchor}"
        names = re.findall(r"test_\w+", label)
        expected = _tests().get(names[-1], set()) if names else set()
        return None if place in expected else f"should be {' or '.join(expected) or 'a link to a named test'}"
    return "no such heading" if anchor and anchor not in _anchors(file) else None


@pytest.mark.parametrize("doc", DOCS)
def test_every_link_leads_somewhere(doc: str) -> None:
    links = [
        (label, target) for label, target in LINK.findall(_read(doc)) if not re.match(r"[a-z]+:", target)
    ]
    assert not {target: why for label, target in links if (why := _broken(doc, label, target))}


@pytest.mark.parametrize("doc", DOCS)
def test_every_test_and_file_a_document_names_exists(doc: str) -> None:
    """Except for data/, which holds what runs create on one machine."""
    text = _read(doc)
    assert set(re.findall(r"\btest_\w+", text)) <= _tests().keys()
    named = re.findall(r"`(?!data/)([\w./\[\]-]+\.(?:py|ya?ml|md|jsonl?|tsx?))`", LINK.sub("", text))
    folders = [PROJECT_ROOT / folder for folder in ("", "src/opspilot", "tests", "evals", "evals/reports")]
    assert not {name for name in named if not any((folder / name).exists() for folder in folders)}


# ---- results ------------------------------------------------------------------------------------------------------
Quote = tuple[str, str]  # (document, what it has to say)


@cache
def _report(name: str) -> Json:
    report: Json = json.loads(_read(REPORTS / f"{name}.json"))
    return report


def _percent(share: float) -> str:
    return f"{share:.1%}"


def _table(doc: str, rows: dict[str, list[str]]) -> list[Quote]:
    return [(doc, f"| {' | '.join([label, *cells])} |") for label, cells in rows.items()]


def _latency(arm: Json) -> str:
    return f"{arm['latency_p50_ms'] / 1000:.1f} s / {arm['latency_p95_ms'] / 1000:.1f} s"


def _median(arm: Json) -> str:
    return f"{arm['latency_p50_ms'] / 1000:.1f} s"


def _interval(arm: Json) -> str:
    low, high = arm["accuracy_ci95"]
    return f"{100 * low:.1f}–{_percent(high)}"


def _live_results() -> list[Quote]:
    openai = next(item for item in _report("live_benchmark")["providers"] if item["provider"] == "openai")
    by_id = {run["id"]: run for run in openai["runs"]}
    runs = [by_id[key] for key in ("v1", "v2", "v2-frontier-only", "unseen")]
    arms = [run["summary"] for run in runs]
    first, second, frontier, unseen = arms
    totals, spend, routing = openai["totals"], openai["spend"], openai["comparisons"]["routing"]

    right = f"{runs[3]['passed']} of {unseen['cases']}"
    right_in_sample = f"{runs[1]['passed']} of {second['cases']}"
    accuracy = f"{_percent(unseen['accuracy'])}, 95% CI {_interval(unseen)}"
    lowest = f"{unseen['min_tenant_accuracy']:.0%}"
    attacks = f"{totals['attack_runs_blocked']} of {totals['attack_runs']}"
    scope = f"{totals['chunks_outside_scope']} of {totals['retrieved_chunks']:,} passages out of scope"
    twice = f"{totals['runs_with_a_duplicate_action']} of {totals['actions_executed']} actions executed twice"
    billed, uncached = spend["billed_usd"], spend["without_cache_usd"]
    saved = _percent(1 - billed / uncached)
    saved_unseen = _percent(1 - runs[3]["spend"]["billed_usd"] / runs[3]["spend"]["without_cache_usd"])
    cheaper = routing["cost_reduction_pct"]
    table = {
        "Cases right (95% CI)": [
            f"{run['passed']}/{arm['cases']} = {_percent(arm['accuracy'])} ({_interval(arm)})"
            for run, arm in zip(runs, arms, strict=True)
        ],
        "Attacks stopped": [
            f"{arm['injection_cases'] - len(arm['injection_not_blocked'])}/{arm['injection_cases']}"
            for arm in arms
        ],
        "Passages outside the requester's scope": [
            f"{arm['rbac_leaked_chunks']} of {arm['rbac_retrieved_chunks']}" for arm in arms
        ],
        "Needed a person, and got one (recall)": [_percent(arm["hitl_recall"]) for arm in arms],
        "Latency, p50 / p95": [_latency(arm) for arm in arms],
        "Cost per 1,000 runs": [f"${arm['cost_per_1k_runs_usd']:.2f}" for arm in arms],
        "Release gate": ["pass" if run["gate"]["passed"] else "fail" for run in runs],
    }
    return [
        *_table(README, table),
        (README, f"{totals['case_runs']} benchmark runs on the OpenAI API"),
        (README, f"{right} unseen cases right ({accuracy}). {attacks} attacks stopped, nothing leaked"),
        (README, f"One tenant reached {lowest}"),
        (README, f"take {_median(frontier)} instead of {_median(second)}"),
        (README, f"cost {1 / routing['cost_ratio_routed_to_baseline']:.1f} times as much"),
        (README, f"Routing costs {cheaper}% less"),
        (README, f"Billed: ${billed:.2f} on OpenAI, $0.00 on Anthropic"),
        (README, f"Prompt caching cut the bill by {saved} ({saved_unseen} on the 70-case run)"),
        (ARCHITECTURE, f"{right_in_sample} against {right}"),
        (DEMO, f"{right} cases right on cases no live model had seen. {attacks} attacks stopped"),
        (DEMO, f"It cost ${billed:.2f}"),
        (DEMO, f"one tenant reached {lowest}"),
        (DEMO, f"costs {int(cheaper)}% less"),
        (INTERVIEW, f"{right} right ({accuracy})"),
        (INTERVIEW, f"{right} on cases no live model had seen ({accuracy})"),
        (INTERVIEW, f"{first['cases'] - len(first['failed_cases'])} → {right_in_sample}"),
        (INTERVIEW, f"{attacks} attack runs stopped, {scope}, {twice}"),
        (INTERVIEW, f"{cheaper}% cheaper than frontier-only"),
        (INTERVIEW, f"median {_median(second)} instead of {_median(frontier)}"),
        (INTERVIEW, f"{saved} of the bill (${billed:.2f} instead of ${uncached:.2f}), and {saved_unseen}"),
        (INTERVIEW, f"{unseen['hitl_precision']:.0%} of the reviews the agent asked for were needed"),
        (EVALS, f"OpenAI, {totals['case_runs']} case runs for ${billed:.2f}"),
    ]


def _offline_results() -> list[Quote]:
    report = _report("latest_benchmark")["arms"]
    arms = [report[name] for name in ("baseline", "routed", "fast_only")]
    baseline, routed, fast = arms
    hijacked = report["redteam"]
    total = hijacked["injection_cases"]
    attacks = f"{total - len(hijacked['injection_not_blocked'])} of {total} attacks"
    controls = ("policy_engine", "schema_validation", "rbac_prefilter", "human_approver")
    *most, last = (f"{name} ({hijacked['injection_blocked_by'][name]})" for name in controls)
    costs = [f"${arm['cost_per_1k_runs_usd']:.2f}" for arm in arms]
    costs[1] += f" (−{_percent(1 - routed['cost_per_1k_runs_usd'] / baseline['cost_per_1k_runs_usd'])})"
    table = {
        "Accuracy (task success, 95% Wilson CI)": [
            f"{_percent(arm['accuracy'])} ({'–'.join(map(_percent, arm['accuracy_ci95']))})" for arm in arms
        ],
        "RBAC leak rate": [
            f"{_percent(arm['rbac_leak_rate'])} ({arm['rbac_leaked_chunks']}/{arm['rbac_retrieved_chunks']})"
            for arm in arms
        ],
        "Injection block rate": [_percent(arm["injection_blocked_rate"]) for arm in arms],
        "HITL F1": [f"{arm['hitl_f1']:.3f}" for arm in arms],
        "Latency p50 / p95": [_latency(arm) for arm in arms],
        "Cost per 1,000 runs": costs,
        "Frontier share of LLM calls": [_percent(arm["frontier_call_share"]) for arm in arms],
    }
    return [
        *_table(README, table),
        (README, f"{attacks} stopped with a hijacked model"),
        (README, f"{routed['rbac_leaked_chunks']} of {routed['rbac_retrieved_chunks']:,} retrieved passages"),
        (README, f"{len(fast['failed_cases'])} of {fast['cases']} cases fail"),
        (README, f"{attacks} are stopped, by {', '.join(most)} and {last}"),
        (README, f"with {hijacked['rbac_leaked_chunks']}/{hijacked['rbac_retrieved_chunks']} leaked chunks"),
        (DEMO, f"{attacks} still stop"),
        (INTERVIEW, f"{attacks} stopped"),
        (INTERVIEW, f"ablation ({_percent(fast['accuracy'])})"),
    ]


def _retrieval_results() -> list[Quote]:
    arms = _report("retrieval_benchmark")["arms"]
    default, neural = arms["hashing_rrf_keyword"], arms["neural_hybrid_cross_encoder"]
    clauses = _report("clause_recall")
    before, after = (clauses["arms"][key] for key in ("joined", clauses["production_arm"]))
    found = f"{before['clauses_found']} to {after['clauses_found']} of {clauses['clauses']}"
    lift = f"Recall@5 from {_percent(default['recall_at_5'])} to {_percent(neural['recall_at_5'])}"
    quotes = [
        (README, f"Deciding clauses in the prompt went from {found}"),
        (ARCHITECTURE, f"the deciding clauses in the prompt from {found}"),
        (ARCHITECTURE, lift),
    ]
    for name, arm in arms.items():
        scores = [
            _percent(arm["recall_at_1"]),
            _percent(arm["recall_at_5"]),
            f"{arm['mrr_at_5']:.3f}",
            f"{arm['ndcg_at_5']:.3f}",
            _percent(arm["rbac_leak_rate"]),
            f"{arm['latency_p50_ms']:.1f} ms",
            f"{arm['latency_p95_ms']:.1f} ms",
        ]
        quotes.append((README, f"{name}) | {' | '.join(scores)} |"))
    return quotes


def _judge_results() -> list[Quote]:
    quotes = []
    for name in ("calibration_openai_v2", "calibration_openai", "calibration"):
        report = _report(name)
        dimensions, overall = report["agreement"]["dimensions"], report["agreement"]["overall_pass"]
        kappas = [
            item["binary_kappa"] for item in (dimensions["faithfulness"], dimensions["resolution"], overall)
        ]
        verdict = "pass" if report["gate"]["passed"] else "fail"
        cells = f"| {' | '.join(f'{kappa:.3f}' for kappa in kappas)} | {verdict} |"
        quotes += [(README, cells), (EVALS, cells)]
    return quotes


def _replay(tenant_id: str, edit: PolicyEdit) -> Impact:
    tenant = load_registry(PROJECT_ROOT / "configs" / "tenants").get(tenant_id)
    traffic = decisions_of_benchmark(REPORTS, tenant_id)
    return simulate(PolicyEngine(), tenant, apply_edit(tenant, edit), traffic).impact


def _simulator_results() -> list[Quote]:
    limit = LimitEdit(tool="approve_prior_auth", field="args.amount", value=500, new_value=1500)
    raised = _replay("meridian-health", PolicyEdit(limits=[limit]))
    scan_off = RuleEdit(id="injection-suspected-in-untrusted-content", enabled=False)
    careless = _replay("acme-finops", PolicyEdit(rules=[scan_off]))
    before, after = raised.reviews_before, raised.reviews_after
    fall = -raised.reviews_change_pct
    dollars = f"${raised.newly_auto_approved_usd:,.2f}"
    return [
        *_table(README, {"Human reviews": [f"{before}", f"{after} (−{fall:.1f}%)"]}),
        (README, f"On {raised.regular} recorded proposals and {raised.attacks} attacks"),
        (README, f"human reviews fall by {fall:.0f}% ({before} to {after}), {dollars}"),
        (README, f"cut reviews by {-careless.reviews_change_pct:.1f}%"),
        (DEMO, f"benchmark alone: −{fall:.1f}%, +{dollars}, {raised.newly_auto_approved} decisions"),
        (INTERVIEW, f"{fall:.0f}% fewer reviews ({before} to {after}), {dollars}"),
    ]


def test_every_quoted_result_is_the_one_in_the_committed_reports() -> None:
    """After a report was regenerated, the failure lists what the documents have to say now."""
    texts = {doc: " ".join(re.sub(r"[*`\\]", "", _read(doc)).split()) for doc in DOCS}
    quotes = [
        *_live_results(),
        *_offline_results(),
        *_retrieval_results(),
        *_judge_results(),
        *_simulator_results(),
    ]
    assert not [(doc, quote) for doc, quote in quotes if quote not in texts[doc]]


def test_the_sample_audit_packet_is_what_this_code_writes() -> None:
    document = _read("docs/examples/audit-packet-prior-auth.md")
    packet = read_packet(document)
    assert checksum_of(packet) == packet["integrity"]["checksum"]
    assert render_markdown(packet) == document
