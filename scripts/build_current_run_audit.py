"""Build a read-only audit from the exact GitHub Actions run artifact.

Never fall back to checked-in runtime data: main and the source run may be on
entirely different branches. Only aggregate, validated evidence is exported.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

COVERAGE_KEYS = (
    "inventory", "collected_line", "collected_context", "collected_ready",
    "future_matches", "future_line", "future_context", "future_ready",
    "near", "near_line", "near_context", "near_ready", "near_two_book_lines",
    "near_two_context_sources", "near_two_book_and_context",
)


def read_object(path: Path) -> dict[str, Any]:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def nonnegative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def build_audit(source_dir: Path, metadata: dict[str, Any], repository: str) -> dict[str, Any]:
    start = timestamp(metadata.get("run_started_at"))
    end = timestamp(metadata.get("updated_at"))
    source = {
        "id": metadata.get("id"), "head_sha": metadata.get("head_sha"),
        "branch": metadata.get("head_branch"), "conclusion": metadata.get("conclusion"),
        "started_at": metadata.get("run_started_at"), "completed_at": metadata.get("updated_at"),
    }
    payload: dict[str, Any] = {
        "schema_version": 2, "created_at_utc": datetime.now(UTC).isoformat(),
        "source_run": source, "status": "unavailable", "ideal_score": None,
        "blockers": [], "recommended_actions": [],
    }

    def unavailable(reason: str) -> dict[str, Any]:
        payload["blockers"] = [reason]
        payload["recommended_actions"] = ["Inspect the source run and its current diagnostics artifact; do not reuse older reports."]
        return payload

    if (
        metadata.get("name") != "run-bot" or metadata.get("status") != "completed"
        or (metadata.get("repository") or {}).get("full_name") != repository
        or (metadata.get("head_repository") or {}).get("full_name") != repository
        or not nonnegative_int(source["id"]) or not source["head_sha"]
        or start is None or end is None or end < start
    ):
        return unavailable("invalid_source_run_metadata")
    if source["conclusion"] != "success":
        return unavailable("source_run_not_successful")
    exports = source_dir / ".data" / "exports"
    summary = read_object(exports / "latest-run-summary.json")
    report = read_object(exports / "latest-daily-quality-report.json")
    summary_started = timestamp(summary.get("started_time_utc"))
    report_created = timestamp(report.get("created_at_utc"))
    if not summary or not report:
        return unavailable("current_run_artifacts_missing")
    if (
        summary_started is None or report_created is None
        or not start <= summary_started <= report_created <= end
        or report.get("summary_valid") is not True
    ):
        return unavailable("current_run_artifacts_stale_or_invalid")
    if type(summary.get("dry_run")) is not bool or report.get("dry_run") is not summary["dry_run"]:
        return unavailable("run_mode_mismatch")
    daily = summary.get("daily_quality")
    coverage = daily.get("coverage") if isinstance(daily, dict) else None
    if not isinstance(coverage, dict) or any(not nonnegative_int(coverage.get(key)) for key in COVERAGE_KEYS):
        return unavailable("native_coverage_missing_or_invalid")
    c = {key: coverage[key] for key in COVERAGE_KEYS}
    if (
        any(c[key] > c["inventory"] for key in ("collected_line", "collected_context", "collected_ready", "future_matches"))
        or c["collected_ready"] > min(c["collected_line"], c["collected_context"])
        or c["future_ready"] > min(c["future_matches"], c["future_line"], c["future_context"])
        or max(c["future_line"], c["future_context"]) > c["future_matches"]
        or max(c["near_line"], c["near_context"], c["near_two_book_lines"], c["near_two_context_sources"]) > c["near"]
        or c["near_ready"] > min(c["near_line"], c["near_context"])
        or c["near_two_book_and_context"] > min(c["near_two_book_lines"], c["near_two_context_sources"])
    ):
        return unavailable("inconsistent_coverage_counts")
    near_pct = round(100 * c["near_ready"] / c["near"], 1) if c["near"] else None
    payload.update(status="ok", dry_run=summary["dry_run"], coverage=c, near_ready_pct=near_pct)
    if near_pct is not None and near_pct < 90:
        payload["blockers"].append("near_window_coverage_below_90pct")
    if c["near"] and c["near_two_book_and_context"] == 0:
        payload["blockers"].append("near_window_no_combined_two_source_evidence")
    payload["recommended_actions"] = ["Review data coverage and independent validation; this audit is not evidence of profitability."]
    return payload


def render(payload: dict[str, Any]) -> str:
    source = payload["source_run"]
    lines = ["HARIZON current-run audit", f"Run: {source['id']} | {source['branch']} | {source['head_sha']}"]
    if payload["status"] != "ok":
        return "\n".join(lines + ["Audit unavailable: " + ", ".join(payload["blockers"]), "No stale metrics reused."])
    c = payload["coverage"]
    lines.extend([
        f"Mode: {'dry-run' if payload['dry_run'] else 'live'}",
        f"Inventory: {c['inventory']}; collected line {c['collected_line']}, context {c['collected_context']}, both {c['collected_ready']}",
        f"Upcoming ready: {c['future_ready']}/{c['future_matches']}",
        f"Near 4h ready: {c['near_ready']}/{c['near']}",
        f"Near 4h two-book and two-context evidence: {c['near_two_book_and_context']}",
        "Blockers: " + (", ".join(payload["blockers"]) or "none measured"),
        "No legacy ideal score or profitability claim.",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--output-dir", type=Path, default=Path(".data/exports"))
    args = parser.parse_args()
    payload = build_audit(args.source_dir, read_object(args.metadata), args.repository)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "latest-harizon-ideal-runtime-audit.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    text = render(payload)
    (args.output_dir / "latest-harizon-ideal-runtime-audit.txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if payload["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
