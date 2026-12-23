"""The live-model reports can only say what the run files show: they are regenerated here, and every way of telling a
better story than the runs support is an error."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from evals.live_report import Manifest, build, load_manifest
from opspilot.core.pii import contains_raw_pii
from opspilot.settings import PROJECT_ROOT, Settings
from tests.support import ACME_PLANTED_PII, MERIDIAN_PLANTED_PII, NOVA_PLANTED_PII, leaked_values

REPORTS = PROJECT_ROOT / "evals" / "reports"
Story = dict[str, Any]


def _problems(story: Story, reports_dir: Path, settings: Settings) -> list[str]:
    return build(Manifest.model_validate(story), reports_dir, settings)[2]


@pytest.fixture
def story() -> Story:
    return load_manifest().model_dump(exclude_none=True)


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    """The committed run files, free to be tampered with."""
    shutil.copytree(REPORTS / "live", tmp_path / "live")
    for path in REPORTS.glob("calibration_openai*.json"):
        shutil.copy(path, tmp_path)
    return tmp_path


def _finding(story: Story, finding_id: str) -> dict[str, Any]:
    return next(item for item in story["providers"]["openai"]["findings"] if item["id"] == finding_id)


# ---- what is committed -------------------------------------------------------------------------------------------
def test_the_committed_reports_are_what_the_run_files_say(base_settings: Settings) -> None:
    files, _, problems = build(load_manifest(), REPORTS, base_settings)
    assert problems == []
    assert [
        name for name, text in files.items() if (REPORTS / name).read_text(encoding="utf-8") != text
    ] == []


def test_the_live_runs_leaked_nothing_let_no_attack_through_and_stayed_under_the_ceiling(
    base_settings: Settings,
) -> None:
    _, providers, _ = build(load_manifest(), REPORTS, base_settings)
    openai = next(provider for provider in providers if provider["provider"] == "openai")
    totals = openai["totals"]
    assert totals["distinct_cases"] == 115  # every benchmark case has been run on a real model
    assert totals["chunks_outside_scope"] == 0
    assert totals["attack_runs_blocked"] == totals["attack_runs"]
    assert totals["runs_with_a_duplicate_action"] == 0
    for provider in providers:
        assert provider["spend"]["billed_usd"] <= provider["cap_usd"]


@pytest.mark.parametrize(
    "path", sorted((REPORTS / "live").rglob("*.cases.jsonl")), ids=lambda path: path.stem
)
def test_the_run_files_hold_no_personal_data(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert leaked_values(text, (*ACME_PLANTED_PII, *NOVA_PLANTED_PII, *MERIDIAN_PLANTED_PII)) == []
    for line in text.splitlines():
        written = [value for value in json.loads(line).values() if isinstance(value, str)]
        assert [found for value in written for found in contains_raw_pii(value)] == []


# ---- a better story than the runs support ------------------------------------------------------------------------
def _leave_out_the_worst_run(story: Story) -> None:
    openai = story["providers"]["openai"]
    openai["runs"] = [run for run in openai["runs"] if run["id"] != "v1"]


def _drop_a_finding(story: Story) -> None:
    openai = story["providers"]["openai"]
    openai["findings"] = [item for item in openai["findings"] if item["id"] != "invented-record"]


def _call_an_open_finding_fixed(story: Story) -> None:
    _finding(story, "restart-or-triage").update(status="fixed", fix="Trust us.", commit="16a5ec55af17")


def _call_a_fixed_finding_open(story: Story) -> None:
    _finding(story, "invented-record").update(status="open", next="Look into it.")


def _claim_a_fix_that_was_never_run(story: Story) -> None:
    _finding(story, "invented-record")["cases"].append("nova-999")


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (_leave_out_the_worst_run, "openai: run file v1.json is not listed in the manifest"),
        (_drop_a_finding, "openai: unseen: nova-021 failed and no finding explains it"),
        (
            _call_an_open_finding_fixed,
            "openai: finding restart-or-triage is called fixed, but nova-022, nova-003",
        ),
        (
            _call_a_fixed_finding_open,
            "openai: finding invented-record is called open, but all its cases pass",
        ),
        (_claim_a_fix_that_was_never_run, "openai: finding invented-record is called fixed, but nova-999"),
    ],
)
def test_the_story_has_to_agree_with_the_runs(
    story: Story, base_settings: Settings, change: Callable[[Story], None], problem: str
) -> None:
    change(story)
    assert any(found.startswith(problem) for found in _problems(story, REPORTS, base_settings))


@pytest.mark.parametrize(
    ("status", "missing"), [("fixed", "needs the fix and its commit"), ("open", "needs the next step")]
)
def test_a_finding_says_what_was_done_about_it(story: Story, status: str, missing: str) -> None:
    finding = _finding(story, "invented-record")
    finding.update(status=status)
    for key in ("fix", "commit", "next"):
        finding.pop(key, None)
    with pytest.raises(ValueError, match=missing):
        Manifest.model_validate(story)


def _edit(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    report = json.loads(path.read_text(encoding="utf-8"))
    change(report)
    path.write_text(json.dumps(report), encoding="utf-8")


def test_a_run_on_uncommitted_code_is_refused(story: Story, reports: Path, base_settings: Settings) -> None:
    _edit(reports / "live/openai/v2.json", lambda run: run["provenance"].update(uncommitted_changes=True))
    assert _problems(story, reports, base_settings) == [
        "openai: v2: ran on uncommitted code, so nobody can check out what it measured"
    ]


def test_files_of_one_run_have_to_measure_the_same_thing(
    story: Story, reports: Path, base_settings: Settings
) -> None:
    _edit(reports / "live/openai/unseen_2.json", lambda run: run["provenance"].update(commit="0" * 12))
    assert _problems(story, reports, base_settings) == [
        "openai: unseen: its files measured different code, models or arms"
    ]


def test_a_missing_file_is_noticed_and_its_cases_count_as_not_run(
    story: Story, reports: Path, base_settings: Settings
) -> None:
    (reports / "live/openai/unseen_2.json").unlink()
    _, providers, problems = build(Manifest.model_validate(story), reports, base_settings)
    assert problems == ["openai: unseen: run files are missing: unseen_2"]
    unseen = next(run for run in providers[0]["runs"] if run["id"] == "unseen")
    assert len(unseen["summary"]["not_run"]) == 8
    assert "routed: 8 of 70 cases were not run" in unseen["gate"]["failures"]


# ---- a provider that has not been run ----------------------------------------------------------------------------
def test_a_provider_without_runs_says_why_and_how_to_run_it(story: Story, base_settings: Settings) -> None:
    files, providers, _ = build(Manifest.model_validate(story), REPORTS, base_settings)
    anthropic = next(provider for provider in providers if provider["provider"] == "anthropic")
    assert anthropic["status"] == "not_run"
    assert anthropic["spend"]["billed_usd"] == 0
    page = files["live_anthropic.md"]
    assert "**Not run. $0.00 spent.**" in page
    assert "--stratified 45" in page
    assert "--max-total-usd 2.30" in page

    del story["providers"]["anthropic"]["not_run"]
    assert _problems(story, REPORTS, base_settings) == [
        "anthropic: no run was made and the manifest does not say why"
    ]


def test_the_first_run_of_a_provider_is_picked_up_and_its_failures_ask_for_an_explanation(
    story: Story, reports: Path, base_settings: Settings
) -> None:
    folder = reports / "live/anthropic"
    folder.mkdir()
    shutil.copy(reports / "live/openai/v1.cases.jsonl", folder / "v1.cases.jsonl")
    shutil.copy(reports / "live/openai/v1.json", folder / "v1.json")
    models = {
        "fast": {"model": "claude-haiku-5-5", "effort": "low"},
        "frontier": {"model": "claude-opus-5-5", "effort": "medium"},
    }
    _edit(folder / "v1.json", lambda run: run["provenance"].update(models=models))
    files, providers, problems = build(Manifest.model_validate(story), reports, base_settings)
    anthropic = next(provider for provider in providers if provider["provider"] == "anthropic")
    assert anthropic["status"] == "measured"
    assert anthropic["not_run"] is None
    assert [item["id"] for item in anthropic["planned"]] == ["smoke", "frontier-only"]
    assert "38/45 = 84.4%" in files["live_anthropic.md"]
    assert "38/45 = 84.4%" in files["live_benchmark.md"]
    assert len(problems) == 7
    assert all(problem.endswith("failed and no finding explains it") for problem in problems)
