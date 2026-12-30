"""Read-only replay of a predeclared future probability experiment."""
from __future__ import annotations

import argparse
import json
import zipfile
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from app.services.prospective_validation import evaluate


def review(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        def read(name: str) -> Any:
            return json.loads(archive.read(name))

        run = read(".data/exports/latest-run-summary.json")
        if run.get("dry_run") is not True:
            raise ValueError("Expected explicit dry-run archive")
        frozen = read(".data/exports/latest-prospective-validation.json")
        history = read(".data/daily_quality/goal-history.json")
        if not history.get("prospective_validation"):
            raise ValueError("Missing frozen declaration")
        clv = read(".data/daily_quality/priced-totals-clv.json")
        replay = evaluate(
            SimpleNamespace(data=history), datetime.fromisoformat(frozen["generated_at"]),
            rules=frozen["rules"], code_hash=frozen["code_hash"], clv=clv,
            future_probability_experiment=True,
        )
        result = replay.pop("future_probability_experiment", None)
        if replay != frozen or result is None:
            raise ValueError("Original frozen report replay did not exactly match archive")
        return {"original_frozen_report_unchanged": True, **result}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    args = parser.parse_args()
    print(json.dumps(review(args.archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
