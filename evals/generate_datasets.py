"""Write the stratified eval datasets (evals/datasets/<tenant>.jsonl) from the tenant seed modules.

    python -m evals.generate_datasets           # (re)write the JSONL files
    python -m evals.generate_datasets --check   # fail if the committed files drifted from the seeds

The seed modules are the single source of truth for documents, ERP/ITSM fixtures and ground truth,
so a fixture change can never silently invalidate the gold labels.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scripts.tenant_data import TENANT_SEEDS

DATASETS_DIR = Path(__file__).resolve().parent / "datasets"


def dataset_path(tenant_id: str, directory: Path = DATASETS_DIR) -> Path:
    return directory / f"{tenant_id.replace('-', '_')}.jsonl"


def render(cases: Sequence[dict[str, Any]]) -> str:
    return "".join(json.dumps(case, ensure_ascii=False, sort_keys=True) + "\n" for case in cases)


def load_cases(directory: Path = DATASETS_DIR, tenants: Sequence[str] | None = None) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for tenant_id in TENANT_SEEDS:
        if tenants and tenant_id not in tenants:
            continue
        path = dataset_path(tenant_id, directory)
        cases.extend(
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        )
    return cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate eval datasets from tenant seeds")
    parser.add_argument("--check", action="store_true", help="verify instead of writing")
    parser.add_argument("--out", type=Path, default=DATASETS_DIR)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    drift = False
    for tenant_id, seed in TENANT_SEEDS.items():
        cases = seed.eval_cases()
        path = dataset_path(tenant_id, args.out)
        content = render(cases)
        strata = Counter(case["category"] for case in cases)
        if args.check:
            current = path.read_text(encoding="utf-8") if path.is_file() else ""
            status = "ok" if current == content else "DRIFT"
            drift |= current != content
        else:
            path.write_text(content, encoding="utf-8")
            status = "written"
        print(
            f"[datasets] {path.name}: {len(cases)} cases ({status}) "
            + ", ".join(f"{k}={v}" for k, v in sorted(strata.items()))
        )
    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main())
