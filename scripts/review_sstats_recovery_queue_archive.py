"""Read-only post-run SStats result recovery queue accounting, not settlement.

Use archived explicit source IDs and the existing overdue/mismatch/due helpers.
Never bind IDs, request results, alter priority, settle or void a record. Status
text and matching check timestamps are archived diagnostics, not final results.
"""
from __future__ import annotations

import argparse
import json
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services.daily_match_registry import parse_time
from app.services.research_result_recovery import (
    archived_sstats_kickoff_mismatches,
    due,
    overdue_forecasts,
    selected_filter_pick,
)
from scripts.review_feature_coverage_archive import mapping, timestamp

NONFINAL = {"Postponed", "Not Started", "Abandoned", "Interrupted", "Time To Be Defined"}


def status(row: dict[str, Any]) -> str:
    value = row.get("provider_result_status")
    if isinstance(value, str) and value in NONFINAL:
        return value
    return "other_status" if isinstance(value, str) and value.strip() else "unrecorded"


def creation_scope(row: dict[str, Any], floor: datetime, as_of: datetime) -> str:
    created, kickoff = timestamp(row.get("created_at")), timestamp(row.get("kickoff"))
    if created is None or kickoff is None or not created < kickoff <= as_of:
        return "unproven_creation_time"
    return "since" if created >= floor else "earlier"


def check_status_link(row: dict[str, Any], check: dict[str, Any], as_of: datetime) -> bool:
    checked = timestamp(row.get("provider_result_checked_at"))
    at = timestamp(check.get("at"))
    kickoff = timestamp(row.get("kickoff"))
    return bool(
        status(row) in NONFINAL and check.get("parser_version") == 2
        and check.get("status") == "checked" and type(check.get("rows")) is int
        and check["rows"] == 0 and checked is not None and checked == at
        and kickoff is not None and kickoff <= checked <= as_of
    )


def summarize(data: dict[str, Any], as_of: datetime, floor: datetime) -> dict[str, Any]:
    if as_of.utcoffset() is None or floor.utcoffset() is None or floor > as_of:
        raise ValueError("Expected aware ordered creation cutoff and coverage time")
    forecasts = data.get("forecasts")
    trials = data.get("priced_totals_trials")
    checks = data.get("result_endpoint_checks")
    if not (
        isinstance(forecasts, dict) and all(isinstance(r, dict) for r in forecasts.values())
        and isinstance(trials, list) and all(isinstance(r, dict) for r in trials)
        and isinstance(checks, dict) and all(isinstance(r, dict) for r in checks.values())
        and isinstance(data.get("results"), dict) and isinstance(data.get("fixture_ids"), dict)
    ):
        raise ValueError("Unexpected archived research history shape")

    # unique_forecasts annotates duplicate_of in memory. Give it row copies,
    # even though this CLI never writes any archive or history.
    history = SimpleNamespace(data={
        **data, "forecasts": {k: dict(r) for k, r in forecasts.items()},
        "priced_totals_trials": [dict(r) for r in trials],
    })
    overdue = overdue_forecasts(history, as_of)
    all_scopes = Counter(creation_scope(r, floor, as_of) for r in overdue)
    all_statuses = Counter(status(r) for r in overdue)
    since_statuses = Counter(status(r) for r in overdue if creation_scope(r, floor, as_of) == "since")
    targets: dict[str, list[dict[str, Any]]] = {}
    excluded: Counter[str] = Counter()
    for row in overdue:
        sid = str((row.get("source_ids") or {}).get("sstats") or "")
        if not sid.isdecimal() or int(sid) <= 0:
            excluded["no_explicit_sstats_id"] += 1
        elif row.get("resolution_reason") == "conflicting_result":
            excluded["conflicting_result"] += 1
        else:
            targets.setdefault(sid, []).append(row)
    before_ids, before_rows = len(targets), sum(map(len, targets.values()))
    mismatch = archived_sstats_kickoff_mismatches(history, targets, as_of)
    skipped_ids = 0
    for sid, stale in mismatch.items():
        stale_objects = {id(row) for row in stale}
        remaining = [row for row in targets[sid] if id(row) not in stale_objects]
        if remaining:
            targets[sid] = remaining
        else:
            del targets[sid]
            skipped_ids += 1

    counts: Counter[str] = Counter()
    group_status: Counter[str] = Counter()
    due_status: Counter[str] = Counter()
    due_age_rows: Counter[str] = Counter()
    due_scope_rows: Counter[str] = Counter()
    linked_status_rows: Counter[str] = Counter()
    since_linked_status_rows: Counter[str] = Counter()
    for sid, rows in targets.items():
        check = checks.get("sstats:" + sid, {})
        ordinary_due = due(checks, "sstats:" + sid, as_of)
        recent_filtered = any(
            selected_filter_pick(history, row)
            and as_of - parse_time(row["kickoff"]) <= timedelta(hours=24)
            for row in rows
        )
        priority_due = recent_filtered and due(checks, "sstats:" + sid, as_of, hours=2)
        scopes = [creation_scope(row, floor, as_of) for row in rows]
        counts["remaining_ids"] += 1
        counts["remaining_rows"] += len(rows)
        counts["ordinary_due_ids" if ordinary_due else "ordinary_not_due_ids"] += 1
        if priority_due:
            counts["recent_filtered_priority_due_ids"] += 1
            if not ordinary_due:
                counts["priority_due_only_ids"] += 1
        if "since" in scopes:
            counts["ids_with_since_row"] += 1
            if ordinary_due:
                counts["ordinary_due_ids_with_since_row"] += 1
        states = {status(row) for row in rows}
        label = next(iter(states)) if len(states) == 1 else "mixed_status"
        group_status[label] += 1
        if ordinary_due:
            due_status[label] += 1
        for row, scope in zip(rows, scopes, strict=True):
            linked = check_status_link(row, check, as_of)
            label = status(row) if linked else "not_linked_to_latest_zero_row_check"
            linked_status_rows[label] += 1
            if scope == "since":
                since_linked_status_rows[label] += 1
            if ordinary_due:
                days = (as_of - parse_time(row["kickoff"])).days
                low = days // 7 * 7
                due_age_rows[f"{low}-{low+6}d"] += 1
                due_scope_rows[scope] += 1
    return {
        "basis": "post_run_archived_explicit_ids_not_actual_request_plan",
        "research_only": True, "as_of_utc": as_of.isoformat(), "since_utc": floor.isoformat(),
        "overdue_rows": len(overdue), "creation_scopes": dict(all_scopes),
        "recorded_status_rows": dict(all_statuses), "since_recorded_status_rows": dict(since_statuses),
        "excluded_rows": dict(excluded), "explicit_targets_before_mismatch": before_ids,
        "explicit_rows_before_mismatch": before_rows,
        "mismatch_rows": sum(map(len, mismatch.values())), "fully_mismatch_skipped_ids": skipped_ids,
        "remaining": dict(counts), "remaining_id_recorded_status": dict(group_status),
        "ordinary_due_id_recorded_status": dict(due_status), "ordinary_due_age_rows": dict(due_age_rows),
        "ordinary_due_creation_scope_rows": dict(due_scope_rows),
        "remaining_rows_status_link": dict(linked_status_rows),
        "since_rows_status_link": dict(since_linked_status_rows),
        "note": (
            "Scope is the post-run research queue, including older observations; since is a "
            "creation-time diagnostic, not paper performance or an independent validation cohort. "
            "Ordinary due uses existing 24h successful / 6h failed / parser-version retry behavior; "
            "recent filtered priority uses the existing 2h window, not a reconstruction of actual "
            "request order or quota. Stored status text linked to the latest zero-row check is not "
            "proof of current status or final result and cannot settle or void a forecast."
        ),
    }


def review_archive(path: str, since: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        summary = mapping(json.loads(archive.read(".data/exports/latest-run-summary.json")))
        if summary.get("dry_run") is not True:
            raise ValueError("Expected explicitly dry-run archive")
        coverage = mapping(mapping(summary.get("daily_quality")).get("coverage"))
        at, floor = timestamp(coverage.get("as_of_utc")), timestamp(since)
        if at is None or floor is None:
            raise ValueError("Expected aware coverage and creation cutoff")
        data = json.loads(archive.read(".data/daily_quality/goal-history.json"))
        if not isinstance(data, dict):
            raise ValueError("Expected research history object")
        return summarize(data, at, floor)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--since-utc", required=True, help="Explicit creation cutoff for diagnostic scope")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive, args.since_utc), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
