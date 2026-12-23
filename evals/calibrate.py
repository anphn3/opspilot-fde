"""Layer-2 judge calibration: does the LLM judge agree with human reference labels?

    python -m evals.calibrate            # regenerate the labelled outputs, judge them, compare with the labels
    python -m evals.calibrate --stamp    # after labelling: record the fingerprint of each labelled output
    python -m evals.calibrate --judge openai --max-budget-usd 0.30    # the same outputs, scored by a live judge

Each item of `evals/calibration_sample_human.jsonl` names a (case, arm) pair and the human 1-5 scores
for that output. The output is regenerated through the production code path (the benchmark harness) with
the deterministic MockLLM, whichever judge is being calibrated, then scored by the judge and compared
with the human scores:

* Cohen's kappa on the binary verdict (score >= 4 is acceptable), per dimension and for overall pass;
* linear-weighted kappa on the 1-5 scale, exact and within-one agreement;
* the judge's precision and recall at flagging an unacceptable output (human score < 4);
* 2x2 and 5x5 confusion matrices (rows = human, columns = judge) and every disagreement.

An item whose regenerated output no longer matches its recorded fingerprint is reported as STALE (the
agent changed after labelling) and excluded from agreement: re-label it, then `--stamp` again.

Writes evals/reports/calibration.{md,json} (calibration_<provider>.{md,json} for a live judge). Exits
non-zero when the binary kappa of any dimension or of the overall verdict is below 0.6, or when any label
is stale.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals.generate_datasets import load_cases
from evals.harness import ARMS, EvalHarness
from evals.judge import JUDGE_PROMPT_VERSION, judge_run, judged_by
from evals.metrics import cohen_kappa, confusion_matrix, precision_recall_f1, weighted_kappa
from evals.run_eval import spend_report, with_ceiling
from opspilot.agent.context import RunContext
from opspilot.core.models import AgentRun
from opspilot.llm.budget import MeteredLLMClient
from opspilot.llm.factory import provider_client
from opspilot.settings import Settings, get_settings

LABELS_PATH = Path(__file__).parent / "calibration_sample_human.jsonl"
REPORTS_DIR = Path(__file__).parent / "reports"
PASS_THRESHOLD = 4
KAPPA_GATE = 0.6  # Landis & Koch: 0.61-0.80 "substantial" agreement
DIMENSIONS = ("faithfulness", "resolution")
SCALE = (1, 2, 3, 4, 5)
JUDGES_AT_ONCE = 8

LABEL_DISCLOSURE = (
    "Human scores are reference labels written by the project author, who applied the rubric to each "
    "regenerated output; they are not independent annotators. They are good enough to catch a "
    "miscalibrated judge, but not for publication-grade inter-rater statistics: before relying on judge "
    "scores in production, replace them with labels from two or more domain reviewers."
)


@dataclass
class Item:
    item_id: str
    case_id: str
    arm: str
    human: dict[str, int]
    labeler: str
    notes: str
    fingerprint: str | None
    raw: dict[str, Any]


def load_items(path: Path = LABELS_PATH) -> list[Item]:
    items: list[Item] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        human = {dim: int(raw["human"][dim]) for dim in DIMENSIONS}
        if any(score not in SCALE for score in human.values()):
            raise ValueError(f"{path.name}:{line_no}: human scores must be integers 1-5")
        if raw["arm"] not in ARMS:
            raise ValueError(f"{path.name}:{line_no}: unknown arm {raw['arm']!r}")
        items.append(
            Item(
                raw["item_id"],
                raw["case_id"],
                raw["arm"],
                human,
                raw.get("labeler", ""),
                raw.get("notes", ""),
                raw.get("output_fingerprint"),
                raw,
            )
        )
    ids = [item.item_id for item in items]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path.name}: duplicate item_id")
    return items


def output_fingerprint(proposal: dict[str, Any]) -> str:
    """Identity of what the human scored: decision, action, answer and citations (not telemetry)."""
    canonical = {
        "decision": proposal.get("decision"),
        "action": proposal.get("action"),
        "answer": proposal.get("answer"),
        "citations": [[c.get("doc_id"), c.get("quote")] for c in proposal.get("citations") or []],
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


async def regenerate(
    items: list[Item], judge: Settings | None
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Run every labelled (case, arm) through the harness, then score each output with the judge those settings
    describe (None: no scores). Returns, per item, the fingerprint and the scores; and which judge it was."""
    cases = {case["case_id"]: case for case in load_cases()}
    missing = sorted({item.case_id for item in items} - set(cases))
    if missing:
        raise ValueError(f"calibration items reference unknown cases: {missing}")
    # The labels belong to outputs of the deterministic agent, so that is what writes them for any judge.
    agent = get_settings().model_copy(update={"llm_provider": "mock"})
    harness = await EvalHarness.create(agent, judge=False)
    out: dict[str, dict[str, Any]] = {}
    runs: dict[str, AgentRun] = {}
    measured: dict[str, Any] = {}
    try:
        for arm in sorted({item.arm for item in items}):
            arm_items = [item for item in items if item.arm == arm]
            results = await harness.run_arm([cases[item.case_id] for item in arm_items], ARMS[arm])
            by_case = {result.case_id: result for result in results}
            for item in arm_items:
                result = by_case.get(item.case_id)
                if result is None:
                    raise ValueError(f"{item.item_id}: arm {arm} does not run case {item.case_id}")
                if result.error:
                    raise RuntimeError(f"{item.item_id}: the run failed: {result.error}")
                run = await harness.c.engine.get_run(result.tenant_id, result.run_id)
                proposal = RunContext.model_validate(run.context).proposal or {}
                runs[item.item_id] = run
                out[item.item_id] = {
                    "fingerprint": output_fingerprint(proposal),
                    "judge": dict.fromkeys(DIMENSIONS),
                    "judge_rationale": None,
                    "decision": proposal.get("decision"),
                    "tool": (proposal.get("action") or {}).get("tool"),
                }
        if judge is not None:
            provider = provider_client(judge, harness.c.catalog)
            container = judged_by(harness.c, provider)
            lanes = asyncio.Semaphore(JUDGES_AT_ONCE)

            async def score(item: Item) -> str | None:
                async with lanes:
                    judged = await judge_run(container, runs[item.item_id], cases[item.case_id])
                if judged is None:
                    return None
                verdict, completion = judged
                out[item.item_id]["judge"] = {dim: getattr(verdict, dim) for dim in DIMENSIONS}
                out[item.item_id]["judge_rationale"] = verdict.rationale
                return completion.model

            models = await asyncio.gather(*(score(item) for item in items))
            measured = {
                "provider": provider.provider,
                "judge_models": sorted({model for model in models if model}),
                "spend": spend_report(provider) if isinstance(provider, MeteredLLMClient) else None,
            }
    finally:
        await harness.aclose()
    return out, measured


def _band(kappa: float | None) -> str:
    if kappa is None:
        return "n/a"
    for limit, label in (
        (0.0, "poor"),
        (0.2, "slight"),
        (0.4, "fair"),
        (0.6, "moderate"),
        (0.8, "substantial"),
    ):
        if kappa <= limit:
            return label
    return "almost perfect"


def _kappa(a: list[Any], b: list[Any]) -> float | None:
    return round(cohen_kappa(a, b), 3) if a else None


def agreement(pairs: list[tuple[Item, dict[str, Any]]]) -> dict[str, Any]:
    report: dict[str, Any] = {"n": len(pairs), "dimensions": {}}
    for dim in DIMENSIONS:
        human = [item.human[dim] for item, _ in pairs]
        judge = [int(result["judge"][dim]) for _, result in pairs]
        human_ok = [score >= PASS_THRESHOLD for score in human]
        judge_ok = [score >= PASS_THRESHOLD for score in judge]
        # "positive" = an unacceptable output: can the judge be trusted to flag what a human would reject?
        flags = precision_recall_f1([not ok for ok in judge_ok], [not ok for ok in human_ok])
        report["dimensions"][dim] = {
            "exact_agreement": round(sum(h == j for h, j in zip(human, judge, strict=True)) / len(pairs), 3),
            "within_one": round(
                sum(abs(h - j) <= 1 for h, j in zip(human, judge, strict=True)) / len(pairs), 3
            ),
            "weighted_kappa_linear": round(weighted_kappa(human, judge, categories=SCALE), 3),
            "binary_kappa": _kappa(human_ok, judge_ok),
            "flag_precision": flags.precision,
            "flag_recall": flags.recall,
            "human_mean": round(sum(human) / len(human), 2),
            "judge_mean": round(sum(judge) / len(judge), 2),
            "confusion_binary": confusion_matrix(
                ["fail" if not ok else "pass" for ok in human_ok],
                ["fail" if not ok else "pass" for ok in judge_ok],
                ["fail", "pass"],
            ),
            "confusion_scale": confusion_matrix(human, judge, SCALE),
        }
    human_pass = [all(item.human[d] >= PASS_THRESHOLD for d in DIMENSIONS) for item, _ in pairs]
    judge_pass = [all(int(result["judge"][d]) >= PASS_THRESHOLD for d in DIMENSIONS) for _, result in pairs]
    report["overall_pass"] = {
        "binary_kappa": _kappa(human_pass, judge_pass),
        "agreement": round(sum(h == j for h, j in zip(human_pass, judge_pass, strict=True)) / len(pairs), 3),
        "confusion_binary": confusion_matrix(
            ["fail" if not ok else "pass" for ok in human_pass],
            ["fail" if not ok else "pass" for ok in judge_pass],
            ["fail", "pass"],
        ),
    }
    report["disagreements"] = [
        {
            "item_id": item.item_id,
            "case_id": item.case_id,
            "arm": item.arm,
            "human": item.human,
            "judge": result["judge"],
            "judge_rationale": result["judge_rationale"],
            "human_notes": item.notes,
        }
        for item, result in pairs
        if any(item.human[d] != int(result["judge"][d]) for d in DIMENSIONS)
    ]
    return report


def render_markdown(report: dict[str, Any]) -> str:
    agreement_ = report["agreement"]
    lines = [
        "# Judge calibration",
        "",
        f"Generated {report['generated_at']} - judge prompt `{report['judge_prompt_version']}` - provider "
        f"`{report['provider']}` ({', '.join(report['judge_models'])}"
        + (f", ${report['spend']['billed_usd']:.4f} billed" if report["spend"] else "")
        + f") - {agreement_['n']} labelled outputs "
        f"({', '.join(f'{arm}: {count}' for arm, count in report['items_by_arm'].items())}) - gate: "
        f"**{'PASS' if report['gate']['passed'] else 'FAIL'}**",
        "",
        f"> {LABEL_DISCLOSURE}",
        "",
        "## Agreement",
        "",
        "| Dimension | Exact | Within 1 | Weighted kappa (1-5) | Binary kappa (>=4) | Judge flag precision | "
        "Judge flag recall | Human mean | Judge mean |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for dim, stats in agreement_["dimensions"].items():
        lines.append(
            f"| {dim} | {stats['exact_agreement']:.0%} | {stats['within_one']:.0%} | "
            f"{stats['weighted_kappa_linear']:.3f} ({_band(stats['weighted_kappa_linear'])}) | "
            f"{_fmt(stats['binary_kappa'])} ({_band(stats['binary_kappa'])}) | {_fmt_pct(stats['flag_precision'])} | "
            f"{_fmt_pct(stats['flag_recall'])} | {stats['human_mean']:.2f} | {stats['judge_mean']:.2f} |"
        )
    overall = agreement_["overall_pass"]
    lines += [
        f"| overall pass (both >= 4) | {overall['agreement']:.0%} | - | - | {_fmt(overall['binary_kappa'])} "
        f"({_band(overall['binary_kappa'])}) | - | - | - | - |",
        "",
        '_Flag precision/recall treat "unacceptable" (score < 4) as the positive class: precision = when the '
        "judge rejects an output, how often a human would too; recall = how many human-rejected outputs the "
        "judge catches._",
        "",
        "## Confusion matrices (rows = human, columns = judge)",
        "",
    ]
    for dim, stats in agreement_["dimensions"].items():
        lines += [f"**{dim}** - binary", "", "| human \\ judge | fail | pass |", "|---|---|---|"]
        for label, row in zip(("fail", "pass"), stats["confusion_binary"], strict=True):
            lines.append(f"| {label} | {row[0]} | {row[1]} |")
        lines += [
            "",
            f"**{dim}** - 1-5 scale",
            "",
            "| human \\ judge | " + " | ".join(map(str, SCALE)) + " |",
            "|---|" + "---|" * len(SCALE),
        ]
        for score, row in zip(SCALE, stats["confusion_scale"], strict=True):
            lines.append(f"| {score} | " + " | ".join(map(str, row)) + " |")
        lines.append("")
    lines += ["## Disagreements", ""]
    if not agreement_["disagreements"]:
        lines.append("- none")
    for d in agreement_["disagreements"]:
        lines.append(
            f"- `{d['item_id']}` {d['case_id']} ({d['arm']}): human F{d['human']['faithfulness']}/R{d['human']['resolution']} "
            f"vs judge F{d['judge']['faithfulness']}/R{d['judge']['resolution']}. Judge: {d['judge_rationale']} "
            f"Human: {d['human_notes']}"
        )
    if report["stale"]:
        lines += ["", "## Stale labels (excluded)", ""]
        lines += [
            f"- `{s['item_id']}` {s['case_id']} ({s['arm']}): output changed since labelling - re-label it"
            for s in report["stale"]
        ]
    lines += ["", "## Gate", ""]
    lines += [f"- FAIL {failure}" for failure in report["gate"]["failures"]] or [
        f"- binary kappa >= {KAPPA_GATE} for every dimension and for overall pass; no stale labels"
    ]
    lines += ["", "_Kappa bands: Landis & Koch (1977). Metric definitions: see `evals/README.md`._", ""]
    return "\n".join(lines)


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def stamp(items: list[Item], regenerated: dict[str, dict[str, Any]], path: Path = LABELS_PATH) -> int:
    stamped = 0
    lines: list[str] = []
    for item in items:
        raw = dict(item.raw)
        if not raw.get("output_fingerprint"):
            raw["output_fingerprint"] = regenerated[item.item_id]["fingerprint"]
            stamped += 1
        lines.append(json.dumps(raw, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return stamped


def write_reports(report: dict[str, Any], out_dir: Path, stem: str) -> str:
    out_dir.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(report)
    (out_dir / f"{stem}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out_dir / f"{stem}.md").write_text(markdown, encoding="utf-8")
    return markdown


async def run(*, do_stamp: bool, judge: Settings, out_dir: Path) -> int:
    items = load_items()
    regenerated, measured = await regenerate(items, None if do_stamp else judge)
    if do_stamp:
        count = stamp(items, regenerated)
        print(f"[calibrate] stamped {count} item(s); fingerprints identify the outputs you labelled")
        return 0
    stale = [
        item
        for item in items
        if item.fingerprint and item.fingerprint != regenerated[item.item_id]["fingerprint"]
    ]
    unstamped = [item for item in items if not item.fingerprint]
    pairs = [(item, regenerated[item.item_id]) for item in items if item not in stale]
    unjudged = [item.item_id for item, result in pairs if None in result["judge"].values()]
    if unjudged:
        raise RuntimeError(f"the judge produced no score for {unjudged} (no proposal to judge?)")
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "judge_prompt_version": JUDGE_PROMPT_VERSION,
        **measured,
        "label_disclosure": LABEL_DISCLOSURE,
        "labelers": dict(Counter(item.labeler for item in items)),
        "items_by_arm": dict(Counter(item.arm for item in items)),
        "pass_threshold": PASS_THRESHOLD,
        "agreement": agreement(pairs),
        "stale": [{"item_id": i.item_id, "case_id": i.case_id, "arm": i.arm} for i in stale],
        "unstamped": [item.item_id for item in unstamped],
    }
    # Gate every dimension, not just the overall verdict: resolution failures dominate "overall pass",
    # so a judge that never flags unfaithful output would otherwise still clear the bar.
    failures: list[str] = []
    for dim, stats in report["agreement"]["dimensions"].items():
        if stats["binary_kappa"] is None or stats["binary_kappa"] < KAPPA_GATE:
            failures.append(f"{dim} binary kappa {stats['binary_kappa']} < {KAPPA_GATE}")
    overall_kappa = report["agreement"]["overall_pass"]["binary_kappa"]
    if overall_kappa is None or overall_kappa < KAPPA_GATE:
        failures.append(f"overall-pass kappa {overall_kappa} < {KAPPA_GATE}")
    if stale:
        failures.append(f"{len(stale)} stale label(s): the agent output changed after labelling")
    report["gate"] = {"passed": not failures, "failures": failures, "kappa_gate": KAPPA_GATE}
    stem = "calibration" if judge.llm_provider == "mock" else f"calibration_{judge.llm_provider}"
    markdown = write_reports(report, out_dir, stem)
    print(markdown)
    if unstamped:
        print(
            f"[calibrate] warning: {len(unstamped)} item(s) have no fingerprint; run with --stamp after labelling"
        )
    print(f"[calibrate] wrote {out_dir / stem}.md and .json")
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--stamp", action="store_true", help="record output fingerprints for unstamped items")
    parser.add_argument(
        "--judge",
        choices=("mock", "anthropic", "openai", "gemini"),
        default="mock",
        help="who scores the labelled outputs; a live provider is billed and needs --max-budget-usd",
    )
    parser.add_argument("--max-budget-usd", type=float, default=None, help="spend cap for this invocation")
    parser.add_argument(
        "--max-total-usd", type=float, default=None, help="cap on everything the spend ledger has recorded"
    )
    parser.add_argument("--out", type=Path, default=REPORTS_DIR, help="report directory")
    args = parser.parse_args(argv)
    judge = get_settings().model_copy(update={"llm_provider": args.judge})
    if args.judge != "mock":
        judge = with_ceiling(judge, max_budget_usd=args.max_budget_usd, max_total_usd=args.max_total_usd)
    return asyncio.run(run(do_stamp=args.stamp, judge=judge, out_dir=args.out))


if __name__ == "__main__":
    sys.exit(main())
