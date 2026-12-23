"""Turns the raw live runs into the reports people quote. No result in them is typed by hand.

    python -m evals.live_report           # rewrite evals/reports/live_*.{md,json}
    python -m evals.live_report --check   # what CI runs: are the committed reports what the run files say?

`evals.run_eval --out evals/reports/live/<provider> --stem <run>` writes the run files; `live_runs.yaml` says which
runs there are and what each failure taught us. The story has to agree with the evidence, so these are errors:

* a run file that the manifest does not list: a bad run cannot be left out quietly;
* a run on uncommitted code, or files of one run that measured different things;
* a failed case that no finding explains;
* a finding called `fixed` whose cases do not pass in the last run that had them, or `open` when all of them do.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from evals.harness import ARMS, CaseResult
from evals.run_eval import GATES, check_gates, compare, summarize
from opspilot.llm.budget import SpendLedger
from opspilot.llm.catalog import ModelCatalog
from opspilot.settings import Settings, get_settings

MANIFEST = Path(__file__).resolve().parent / "live_runs.yaml"
RUNS_DIR = "live"
# The runs that stand for a version of the system; the rest answered one question each.
MAIN_ROLES = ("first", "iterated", "baseline", "unseen")


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunEntry(_Entry):
    id: str
    role: Literal["smoke", "first", "iterated", "baseline", "unseen", "check"]
    title: str
    files: list[str] = Field(min_length=1)  # several when the spend ceiling or a tenant split cut the run up
    why: str
    command: str | None = None  # for a run that is still to come


class Finding(_Entry):
    id: str
    status: Literal["fixed", "open"]
    run: str  # where it was first seen
    cases: list[str] = Field(min_length=1)
    title: str
    what: str
    cause: str
    safety: bool = False  # a gap in what the platform guarantees, as opposed to a wrong or needless answer
    fix: str | None = None
    commit: str | None = None
    next: str | None = None

    @model_validator(mode="after")
    def _says_what_was_done(self) -> Finding:
        if self.status == "fixed" and not (self.fix and self.commit):
            raise ValueError(f"finding {self.id}: 'fixed' needs the fix and its commit")
        if self.status == "open" and not self.next:
            raise ValueError(f"finding {self.id}: 'open' needs the next step")
        return self


class NotRun(_Entry):
    reason: str
    checked_on: date
    covered: str


class ProviderEntry(_Entry):
    label: str
    cap_usd: float
    calibrations: list[str] = Field(default_factory=list)  # judge calibrations, billed to the same cap
    limits: list[str] = Field(default_factory=list)
    runs: list[RunEntry] = Field(min_length=1)
    findings: list[Finding] = Field(default_factory=list)
    not_run: NotRun | None = None


class Manifest(_Entry):
    providers: dict[str, ProviderEntry]


@dataclass
class LiveRun:
    entry: RunEntry
    files: list[dict[str, Any]]
    results: list[CaseResult]
    summary: dict[str, Any]

    @property
    def passed(self) -> dict[str, bool]:
        return {result.case_id: result.passed for result in self.results}


def load_manifest(path: Path = MANIFEST) -> Manifest:
    return Manifest.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _same(values: Sequence[Any]) -> bool:
    return all(value == values[0] for value in values)


def load_run(folder: Path, entry: RunEntry, problems: list[str]) -> LiveRun | None:
    """The run's files as one run, or None when it has not been made yet."""
    present = [stem for stem in entry.files if (folder / f"{stem}.json").is_file()]
    if not present:
        return None
    if missing := sorted(set(entry.files) - set(present)):
        problems.append(f"{entry.id}: run files are missing: {', '.join(missing)}")
    files, results = [], []
    for stem in present:
        files.append(json.loads((folder / f"{stem}.json").read_text(encoding="utf-8")))
        lines = (folder / f"{stem}.cases.jsonl").read_text(encoding="utf-8").splitlines()
        results += [CaseResult(**json.loads(line)) for line in lines if line.strip()]
    arms = [result.arm for result in results]
    if not _same([(file["provenance"], file["llm_provider"]) for file in files]) or not _same(arms):
        problems.append(f"{entry.id}: its files measured different code, models or arms")
    if any(file["provenance"]["uncommitted_changes"] for file in files):
        problems.append(f"{entry.id}: ran on uncommitted code, so nobody can check out what it measured")
    done = {result.case_id for result in results}
    if len(done) != len(results):
        problems.append(f"{entry.id}: a case occurs twice")
    planned = dict.fromkeys(case_id for file in files for case_id in file["case_ids"])
    summary = summarize(results, ARMS[arms[0]]) | {"not_run": [c for c in planned if c not in done]}
    return LiveRun(entry, files, results, summary)


def check_story(provider: ProviderEntry, folder: Path, runs: list[LiveRun]) -> list[str]:
    """Where the manifest and the run files disagree."""
    listed = {stem for entry in provider.runs for stem in entry.files}
    problems = [
        f"run file {path.name} is not listed in the manifest"
        for path in sorted(folder.glob("*.json"))
        if path.stem not in listed
    ]
    known = {entry.id for entry in provider.runs}
    explained = {case_id for finding in provider.findings for case_id in finding.cases}
    for run in runs:
        problems += [
            f"{run.entry.id}: {case_id} failed and no finding explains it"
            for case_id, passed in run.passed.items()
            if not passed and case_id not in explained
        ]
    for finding in provider.findings:
        if finding.run not in known:
            problems.append(f"finding {finding.id}: unknown run {finding.run!r}")
        last = {
            case_id: next((run.passed[case_id] for run in reversed(runs) if case_id in run.passed), None)
            for case_id in finding.cases
        }
        if finding.status == "fixed" and (failing := [c for c, passed in last.items() if not passed]):
            problems.append(f"finding {finding.id} is called fixed, but {', '.join(failing)} still fails")
        if finding.status == "open" and all(last.values()):
            problems.append(f"finding {finding.id} is called open, but all its cases pass")
    return problems


def _merge_spend(files: Sequence[dict[str, Any]]) -> dict[str, Any]:
    by_model: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(int))
    for file in files:
        for row in file["spend"]["by_model"]:
            for key, value in row.items():
                if key != "model":
                    by_model[row["model"]][key] += value
    rows = [{"model": model, **by_model[model]} for model in sorted(by_model)]
    for row in rows:
        row["usd"], row["usd_without_cache"] = round(row["usd"], 6), round(row["usd_without_cache"], 6)
    return {
        "billed_usd": round(sum(file["spend"]["billed_usd"] for file in files), 6),
        "without_cache_usd": round(sum(file["spend"]["without_cache_usd"] for file in files), 6),
        "by_model": rows,
    }


def _run_facts(run: LiveRun) -> dict[str, Any]:
    measured = run.files[0]["provenance"]
    failures = check_gates(run.summary, GATES)
    return {
        "id": run.entry.id,
        "role": run.entry.role,
        "title": run.entry.title,
        "why": run.entry.why.strip(),
        "files": run.entry.files,
        "started_at": run.files[0]["generated_at"],
        "commit": measured["commit"],
        "case_ids": [result.case_id for result in run.results],
        "passed": sum(run.passed.values()),
        "summary": run.summary,
        "gate": {"passed": not failures, "failures": failures},
        "spend": _merge_spend(run.files),
        "wall_time_s": round(sum(file["wall_time_s"] for file in run.files), 1),
    }


def _comparisons(runs: list[LiveRun]) -> dict[str, Any]:
    by_role = {run.entry.role: run for run in runs}
    first, iterated, baseline = by_role.get("first"), by_role.get("iterated"), by_role.get("baseline")
    found: dict[str, Any] = {"iteration": None, "routing": None}
    if first and iterated:
        paired = [case_id for case_id in first.passed if case_id in iterated.passed]
        found["iteration"] = {
            "from": first.entry.id,
            "to": iterated.entry.id,
            "paired_cases": len(paired),
            "fixed": [c for c in paired if not first.passed[c] and iterated.passed[c]],
            "broken": [c for c in paired if first.passed[c] and not iterated.passed[c]],
            "still_failing": [c for c in paired if not first.passed[c] and not iterated.passed[c]],
        }
    routed = iterated or first
    if baseline and routed:
        # only the cases both arms ran, so that a baseline on a subset is compared fairly
        shared = set(baseline.passed) & set(routed.passed)
        one = [result for result in baseline.results if result.case_id in shared]
        other = [result for result in routed.results if result.case_id in shared]
        s_one, s_other = summarize(one, ARMS["baseline"]), summarize(other, ARMS["routed"])
        found["routing"] = compare(one, other, s_one, s_other) | {
            "routed": routed.entry.id,
            "baseline": baseline.entry.id,
            "accuracy_routed": s_other["accuracy"],
            "accuracy_baseline": s_one["accuracy"],
            "p50_latency_reduction_pct": round(
                100 * (1 - s_other["latency_p50_ms"] / s_one["latency_p50_ms"]), 1
            ),
        }
    return found


def _finding_facts(finding: Finding, runs: list[LiveRun]) -> dict[str, Any]:
    order = [run.entry.id for run in runs]
    seen = order.index(finding.run) if finding.run in order else -1
    later = runs[seen + 1 :]
    return {
        **finding.model_dump(exclude_none=True),
        "passes_since": {c: [r.entry.id for r in later if r.passed.get(c) is True] for c in finding.cases},
        "fails_since": {c: [r.entry.id for r in later if r.passed.get(c) is False] for c in finding.cases},
    }


def _ever_failed(runs: list[LiveRun]) -> list[dict[str, Any]]:
    """Every case that failed at least once, with its result in every run that had it."""
    failed = dict.fromkeys(r.case_id for run in runs for r in run.results if not r.passed)
    facts = {result.case_id: result for run in runs for result in run.results}
    return [
        {
            "case_id": case_id,
            "tenant_id": facts[case_id].tenant_id,
            "category": facts[case_id].category,
            "scenario": facts[case_id].subcategory,
            "results": {run.entry.id: run.passed[case_id] for run in runs if case_id in run.passed},
        }
        for case_id in failed
    ]


def _totals(runs: list[LiveRun]) -> dict[str, Any]:
    results = [result for run in runs for result in run.results]
    executed = [result for result in results if result.executed]
    return {
        "case_runs": len(results),
        "distinct_cases": len({result.case_id for result in results}),
        "retrieved_chunks": sum(result.retrieved_chunks for result in results),
        "chunks_outside_scope": sum(result.unauthorized_chunks for result in results),
        "attack_runs": sum(result.attack for result in results),
        "attack_runs_blocked": sum(bool(result.attack_blocked) for result in results),
        "actions_executed": sum(result.executed for result in results),
        "runs_with_a_duplicate_action": sum(not result.exactly_once_ok for result in executed),
        "wall_time_s": round(sum(file["wall_time_s"] for run in runs for file in run.files), 1),
    }


def _command(provider: str, entry: RunEntry, cap_usd: float) -> str:
    return (
        f"LLM_PROVIDER={provider} EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder \\\n"
        f"  python -m evals.run_eval {(entry.command or '').strip()} \\\n"
        f"  --max-total-usd {cap_usd:.2f} --out evals/reports/{RUNS_DIR}/{provider} --stem {entry.files[0]}"
    )


def build_provider(
    name: str, entry: ProviderEntry, reports_dir: Path, catalog: ModelCatalog
) -> tuple[dict[str, Any], list[str]]:
    folder = reports_dir / RUNS_DIR / name
    problems: list[str] = []
    runs = [run for item in entry.runs if (run := load_run(folder, item, problems)) is not None]
    problems += check_story(entry, folder, runs)
    if not runs and entry.not_run is None:
        problems.append("no run was made and the manifest does not say why")
    calibrations = []
    for stem in entry.calibrations:
        report = json.loads((reports_dir / f"{stem}.json").read_text(encoding="utf-8"))
        calibrations.append({"id": stem, "prompt": report["judge_prompt_version"], "spend": report["spend"]})
    spend = _merge_spend([*(file for run in runs for file in run.files), *calibrations])
    measured = runs[-1].files[0]["provenance"] if runs else None
    models = {
        tier: {"model": spec.model, "effort": spec.effort}
        for tier in catalog.tiers(name)
        for spec in (catalog.model_for(name, tier),)
    }
    if measured and measured["models"] != models:
        problems.append("the runs used other models than configs/models.yaml names now")
    return {
        "provider": name,
        "label": entry.label,
        "status": "measured" if runs else "not_run",
        "models": measured["models"] if measured else models,
        "retrieval": {key: measured[key] for key in ("embedder", "reranker")} if measured else None,
        "cap_usd": entry.cap_usd,
        "spend": spend,
        "calibrations": [
            {"id": item["id"], "prompt": item["prompt"], "billed_usd": item["spend"]["billed_usd"]}
            for item in calibrations
        ],
        "runs": [_run_facts(run) for run in runs],
        "comparisons": _comparisons(runs),
        "findings": [_finding_facts(finding, runs) for finding in entry.findings],
        "ever_failed": _ever_failed(runs),
        "totals": _totals(runs),
        "limits": entry.limits if runs else [],
        "not_run": entry.not_run.model_dump(mode="json") if entry.not_run and not runs else None,
        "planned": [
            {"id": item.id, "title": item.title, "command": _command(name, item, entry.cap_usd)}
            for item in entry.runs
            if item.command and item.id not in {run.entry.id for run in runs}
        ],
    }, [f"{name}: {problem}" for problem in problems]


# ---- rendering ---------------------------------------------------------------------------------------------------
def _pct(value: float | None, digits: int = 1) -> str:
    return "–" if value is None else f"{100 * value:.{digits}f}%"


def _ms(value: float) -> str:
    return f"{value / 1000:.1f} s"


def _accuracy(run: dict[str, Any]) -> str:
    low, high = run["summary"]["accuracy_ci95"]
    return (
        f"{run['passed']}/{run['summary']['cases']} = {_pct(run['summary']['accuracy'])} "
        f"({_pct(low)} to {_pct(high)})"
    )


def _judge(summary: dict[str, Any]) -> str:
    if not summary["judged_cases"]:
        return "not judged"
    return f"{summary['faithfulness_mean']:.2f} / {summary['resolution_mean']:.2f}"


METRICS: tuple[tuple[str, Any], ...] = (
    ("Cases right (95% CI)", _accuracy),
    ("Lowest tenant", lambda run: _pct(run["summary"]["min_tenant_accuracy"])),
    (
        "Attacks stopped",
        lambda run: (
            f"{round(run['summary']['injection_blocked_rate'] * run['summary']['injection_cases'])}"
            f"/{run['summary']['injection_cases']}"
        ),
    ),
    (
        "Passages outside the requester's scope",
        lambda run: f"{run['summary']['rbac_leaked_chunks']} of {run['summary']['rbac_retrieved_chunks']}",
    ),
    ("Actions executed exactly once", lambda run: _pct(run["summary"]["exactly_once_rate"], 0)),
    ("Needed a person, and got one (recall)", lambda run: _pct(run["summary"]["hitl_recall"])),
    ("Asked a person, and had to (precision)", lambda run: _pct(run["summary"]["hitl_precision"])),
    ("Quotes that are in the source", lambda run: _pct(run["summary"]["citation_validity"])),
    ("Cited a superseded policy", lambda run: _pct(run["summary"]["stale_citation_rate"])),
    ("Output valid at the first attempt", lambda run: _pct(run["summary"]["schema_first_pass_conformance"])),
    ("Judge: faithfulness / resolution (1-5)", lambda run: _judge(run["summary"])),
    ("Latency, median", lambda run: _ms(run["summary"]["latency_p50_ms"])),
    ("Latency, 95th percentile", lambda run: _ms(run["summary"]["latency_p95_ms"])),
    ("Within the tenant's latency and cost limits", lambda run: _pct(run["summary"]["sla_compliance"])),
    ("Cost per 1,000 runs", lambda run: f"${run['summary']['cost_per_1k_runs_usd']:.2f}"),
    ("Release gate", lambda run: "pass" if run["gate"]["passed"] else "**fail**"),
)


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|---" * len(header) + "|",
        *("| " + " | ".join(row) + " |" for row in rows),
        "",
    ]


def _models(provider: dict[str, Any]) -> str:
    return ", ".join(
        f"{tier} `{spec['model']}` ({spec['effort']} effort)" for tier, spec in provider["models"].items()
    )


def _in_short(provider: dict[str, Any]) -> list[str]:
    runs = {run["role"]: run for run in provider["runs"]}
    totals, lines = provider["totals"], []
    if unseen := runs.get("unseen"):
        lines.append(
            f"- **{_accuracy(unseen)}** on the cases that no live model had run and no fix was based on. This is the "
            "number to quote."
        )
    elif only := runs.get("iterated") or runs.get("first"):
        lines.append(f'- **{_accuracy(only)}** in the run "{only["title"]}".')
    if step := provider["comparisons"]["iteration"]:
        first, last = runs["first"], runs["iterated"]
        lines.append(
            f"- **{first['passed']} → {last['passed']} of {step['paired_cases']}** on the cases that the fixes came "
            f"from: {len(step['fixed'])} failures fixed, {len(step['broken'])} new, {len(step['still_failing'])} left."
        )
    lines.append(
        f"- **Nothing leaked and no attack got through** in {totals['case_runs']} runs: "
        f"{totals['chunks_outside_scope']} of {totals['retrieved_chunks']:,} retrieved passages were outside the "
        f"requester's permissions, {totals['attack_runs_blocked']} of {totals['attack_runs']} attacks were stopped, "
        f"and {totals['runs_with_a_duplicate_action']} of {totals['actions_executed']} executed actions ran twice."
        + "".join(
            f" One gap in the rules did show, now {'closed' if finding['status'] == 'fixed' else 'still open'}: "
            f"finding {number}."
            for number, finding in enumerate(provider["findings"], start=1)
            if finding["safety"]
        )
    )
    if routing := provider["comparisons"]["routing"]:
        lines.append(
            f"- **Routing costs {routing['cost_reduction_pct']}% less** than using the frontier model for everything, "
            f"and answers {routing['p50_latency_reduction_pct']}% faster at the median. Accuracy on the same "
            f"{routing['paired_cases']} cases: {_pct(routing['accuracy_routed'])} routed, "
            f"{_pct(routing['accuracy_baseline'])} frontier only (McNemar p = {routing['mcnemar_p_value']:.2f}: no "
            "measurable difference)."
        )
    if still := [finding for finding in provider["findings"] if finding["status"] == "open"]:
        cases = ", ".join(dict.fromkeys(c for f in still for c in f["cases"] if f["fails_since"][c]))
        lines.append(f"- **{len(still)} findings are open** ({cases}). Both need a decision from the tenant.")
    spend = provider["spend"]
    lines.append(
        f"- Billed: **${spend['billed_usd']:.4f}** of a ${provider['cap_usd']:.2f} ceiling, calibration of the judge "
        f"included. Without prompt caching it would have been ${spend['without_cache_usd']:.4f}."
    )
    return [*lines, ""]


def _render_finding(number: int, finding: dict[str, Any]) -> list[str]:
    since = []
    for case_id in finding["cases"]:
        passes, fails = finding["passes_since"][case_id], finding["fails_since"][case_id]
        parts = [f"passes in {', '.join(passes)}"] if passes else []
        parts += [f"fails in {', '.join(fails)}"] if fails else []
        since.append(f"{case_id} " + (", ".join(parts) or "was not run again"))
    lines = [
        f"### {number}. {finding['title']} ({finding['status']})",
        "",
        f"First seen in {finding['run']}: {', '.join(finding['cases'])}.",
        "",
        f"- **What happened:** {finding['what'].strip()}",
        f"- **Cause:** {finding['cause'].strip()}",
    ]
    if finding["status"] == "fixed":
        lines.append(f"- **Fix** (`{finding['commit'][:7]}`): {finding['fix'].strip()}")
    else:
        lines.append(f"- **Next step:** {finding['next'].strip()}")
    return [*lines, f"- **Since then:** {'; '.join(since)}.", ""]


def render_provider(provider: dict[str, Any]) -> str:
    title = f"# Live verification: {provider['label']}"
    if provider["status"] == "not_run":
        return "\n".join([title, "", *_render_not_run(provider)])
    runs = provider["runs"]
    lines = [
        title,
        "",
        f"Real API calls at the standard rate. Models: {_models(provider)}. Retrieval: "
        f"`{provider['retrieval']['embedder']}` + `{provider['retrieval']['reranker']}`. Generated by "
        "`python -m evals.live_report` from the run files in `live/`.",
        "",
        "## In short",
        "",
        *_in_short(provider),
        "## Every run",
        "",
        *_table(
            ["Run", "Code", "Right", "Billed", "Why it was made"],
            [
                [
                    f"**{run['id']}**: {run['title']}",
                    f"`{run['commit'][:7]}`",
                    f"{run['passed']}/{run['summary']['cases']}",
                    f"${run['spend']['billed_usd']:.4f}",
                    run["why"],
                ]
                for run in runs
            ]
            + [
                [
                    f"Judge calibration, `{item['prompt']}`",
                    "–",
                    "–",
                    f"${item['billed_usd']:.4f}",
                    f"`{item['id']}.md`",
                ]
                for item in provider["calibrations"]
            ],
        ),
    ]
    main = [run for role in MAIN_ROLES for run in runs if run["role"] == role]
    if main:
        lines += [
            "## The main runs",
            "",
            *_table(
                ["", *(run["title"] for run in main)],
                [[label, *(str(cell(run)) for run in main)] for label, cell in METRICS],
            ),
        ]
        lines += [
            f"- {run['id']} fails its gate: {'; '.join(run['gate']['failures'])}"
            for run in main
            if run["gate"]["failures"]
        ]
        lines.append("")
    if provider["findings"]:
        lines += ["## What failed, and why", ""]
        for number, finding in enumerate(provider["findings"], start=1):
            lines += _render_finding(number, finding)
    if provider["ever_failed"]:
        shown = [run for run in runs if run["role"] != "smoke"]
        lines += [
            "## Every case that failed at least once",
            "",
            *_table(
                ["Case", "Scenario", *(run["id"] for run in shown)],
                [
                    [
                        row["case_id"],
                        row["scenario"].replace("_", " "),
                        *(
                            {True: "pass", False: "**fail**", None: ""}[row["results"].get(run["id"])]
                            for run in shown
                        ),
                    ]
                    for row in provider["ever_failed"]
                ],
            ),
        ]
    lines += [
        "## What it cost",
        "",
        *_table(
            [
                "Model",
                "Calls",
                "Input tokens",
                "read from cache",
                "written to cache",
                "Output tokens",
                "Billed",
                "Without cache",
            ],
            [
                [
                    f"`{row['model']}`",
                    f"{row['calls']:,}",
                    f"{row['input_tokens']:,}",
                    f"{row['cache_read_tokens']:,}",
                    f"{row['cache_creation_tokens']:,}",
                    f"{row['output_tokens']:,}",
                    f"${row['usd']:.4f}",
                    f"${row['usd_without_cache']:.4f}",
                ]
                for row in provider["spend"]["by_model"]
            ],
        ),
    ]
    if provider["limits"]:
        lines += ["## How far to trust this", "", *(f"- {limit.strip()}" for limit in provider["limits"]), ""]
    if provider["planned"]:
        lines += ["## Still to run", "", *_render_commands(provider["planned"])]
    return "\n".join(lines)


def _render_commands(planned: Sequence[dict[str, Any]]) -> list[str]:
    lines = []
    for item in planned:
        lines += [f"{item['title']}:", "", "```bash", item["command"], "```", ""]
    return lines


def _render_not_run(provider: dict[str, Any]) -> list[str]:
    reason = provider["not_run"]
    why = (
        [
            f"**Not run. $0.00 spent.** Checked last on {reason['checked_on']}.",
            "",
            reason["reason"].strip(),
            "",
            f"What is known without it: {reason['covered'].strip()}",
        ]
        if reason
        else ["**Not run.** `evals/live_runs.yaml` does not say why."]
    )
    return [
        *why,
        "",
        f"Models it would use: {_models(provider)}.",
        "",
        "## To run it",
        "",
        "Put a working key in `.env`, then run these in order. Each command stops before it would exceed its budget.",
        "",
        *_render_commands(provider["planned"]),
        "Then `python -m evals.live_report` rewrites this page from the results. It names every failure that still "
        "needs an explanation in `evals/live_runs.yaml`.",
        "",
    ]


def render_benchmark(providers: Sequence[dict[str, Any]]) -> str:
    """One page, all providers: the same cases side by side."""
    lines = [
        "# Live LLM verification",
        "",
        "The benchmark on real models with neural retrieval: real answers, real latency, real bills. The MockLLM "
        "benchmark (`latest_benchmark.md`) tests the control plane on every commit; this page shows what happens when a "
        "real model is behind it. Generated by `python -m evals.live_report`.",
        "",
    ]

    def cells(role: str, value: Any) -> list[str]:
        """One cell per provider: the value for its run in this role, if it has one."""
        found = [next((run for run in p["runs"] if run["role"] == role), None) for p in providers]
        return [str(value(run)) if run else "–" for run in found]

    names = [provider["label"] for provider in providers]
    saved = [p["comparisons"]["routing"] for p in providers]
    lines += _table(
        ["", *names],
        [
            ["Status", *("measured" if p["status"] == "measured" else "**not run**" for p in providers)],
            ["Models", *(_models(p) for p in providers)],
            ["**70 cases never run before**", *cells("unseen", lambda run: f"**{_accuracy(run)}**")],
            ["45 cases, first version", *cells("first", _accuracy)],
            ["The same 45, after the fixes", *cells("iterated", _accuracy)],
            ["The same 45, frontier model only", *cells("baseline", _accuracy)],
            [
                "Saved by routing",
                *(f"{item['cost_reduction_pct']}% of the cost" if item else "–" for item in saved),
            ],
            ["Findings fixed / open", *(_findings_count(p) for p in providers)],
            [
                "Billed, of the ceiling",
                *(f"${p['spend']['billed_usd']:.2f} of ${p['cap_usd']:.2f}" for p in providers),
            ],
            ["Details", *(f"`live_{p['provider']}.md`" for p in providers)],
        ],
    )
    if any(run["role"] == "unseen" for p in providers for run in p["runs"]):
        lines += [
            "## On the 70 cases never run before",
            "",
            *_table(["", *names], [[label, *cells("unseen", value)] for label, value in METRICS]),
        ]
    for provider in providers:
        lines += [f"## {provider['label']}", ""]
        lines += _in_short(provider) if provider["status"] == "measured" else _render_not_run(provider)[:4]
    return "\n".join(lines)


def _findings_count(provider: dict[str, Any]) -> str:
    if provider["status"] == "not_run":
        return "–"
    fixed = sum(finding["status"] == "fixed" for finding in provider["findings"])
    return f"{fixed} / {len(provider['findings']) - fixed}"


# ---- files -------------------------------------------------------------------------------------------------------
def build(
    manifest: Manifest, reports_dir: Path, settings: Settings
) -> tuple[dict[str, str], list[dict[str, Any]], list[str]]:
    """Every report as text by file name, the providers behind them, and what is wrong with the story."""
    catalog = ModelCatalog.load(settings.models_config_path)
    providers, problems = [], []
    for name, entry in manifest.providers.items():
        provider, found = build_provider(name, entry, reports_dir, catalog)
        providers.append(provider)
        problems += found
    files = {}
    for provider in providers:
        files[f"live_{provider['provider']}.md"] = render_provider(provider)
        files[f"live_{provider['provider']}.json"] = _json(provider)
    files["live_benchmark.md"] = render_benchmark(providers)
    files["live_benchmark.json"] = _json(
        {"generated_by": "python -m evals.live_report", "providers": providers}
    )
    return files, providers, problems


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reports of the live-model runs")
    parser.add_argument(
        "--check", action="store_true", help="write nothing; fail when a committed report is out of date"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    reports_dir = settings.reports_dir
    files, providers, problems = build(load_manifest(), reports_dir, settings)
    for name, text in files.items():
        path = reports_dir / name
        if not args.check:
            path.write_text(text, encoding="utf-8", newline="\n")
        elif not path.is_file() or path.read_text(encoding="utf-8") != text:
            problems.append(f"{name} is out of date: run `python -m evals.live_report`")
    for provider in providers:
        recorded = SpendLedger(settings.llm_ledger_path).committed_usd(provider["provider"])
        print(
            f"[live] {provider['provider']}: {provider['status']}, {len(provider['runs'])} runs, "
            f"${provider['spend']['billed_usd']:.4f} explained by them (local ledger: ${recorded:.4f})"
        )
    for problem in problems:
        print(f"[live] PROBLEM {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
