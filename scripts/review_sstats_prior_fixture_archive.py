"""Count candidate previous-fixture IDs from retained dry-run score history.

The selected form samples do not retain their original fixture IDs. A match
to the archive by ordered normalized labels, exact kickoff and scores is a
candidate cross-reference, not an independently verified provider binding.
Recovery detail receipts concern overdue forecasts, not representative past
fixtures. An ID overlap alone never establishes timely shot-stat coverage.
No requests, state writes, forecast changes or model fitting.
"""
from __future__ import annotations

import argparse
import json
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from scripts.review_feature_coverage_archive import key, mapping, timestamp
from scripts.review_sstats_schedule_evidence import schedule_report

Signature = tuple[str, str, datetime]


def signature(home: Any, away: Any, kickoff: Any) -> Signature | None:
    h, a, dt = key(home), key(away), timestamp(kickoff)
    if h is None or a is None or h == a or dt is None:
        return None
    return h, a, dt


def positive_id(value: Any) -> str | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith("0"):
        return value
    return None


def prior_fixture_report(
    registry: dict[str, Any], history: dict[str, Any], recovery: dict[str, Any], as_of: datetime,
) -> dict[str, Any]:
    schedule = schedule_report(registry, as_of)
    results: dict[Signature, list[dict[str, Any]]] = defaultdict(list)
    result_id_counts: Counter[str] = Counter()
    fixture_ids: dict[Signature, list[tuple[str, str | None]]] = defaultdict(list)
    for raw in mapping(history.get("results")).values():
        r = mapping(raw)
        sources = r.get("sources")
        if not isinstance(sources, list) or "sstats" not in sources:
            continue
        pid = positive_id(mapping(r.get("provider_ids")).get("sstats"))
        if pid is not None:
            result_id_counts[pid] += 1
        sig = signature(r.get("home"), r.get("away"), r.get("kickoff"))
        if sig is not None:
            results[sig].append(r)
    for raw_id, raw in mapping(history.get("fixture_ids")).items():
        if not isinstance(raw_id, str) or not raw_id.startswith("sstats:"):
            continue
        r = mapping(raw)
        sig = signature(r.get("home"), r.get("away"), r.get("kickoff"))
        pid = positive_id(raw_id.removeprefix("sstats:"))
        if sig is not None and pid is not None:
            fixture_ids[sig].append((pid, key(r.get("league"))))

    row_counts: Counter[str] = Counter()
    statuses: dict[Signature, set[str]] = defaultdict(set)
    scores: dict[Signature, set[tuple[float, float]]] = defaultdict(set)
    candidates: dict[Signature, tuple[str, str | None]] = {}
    candidate_timing: dict[str, list[datetime]] = defaultdict(list)
    registry_entries = mapping(registry.get("matches"))
    for pair in schedule["pairs"]:
        entry = mapping(registry_entries[pair["registry_match_id"]])
        receipt = mapping(mapping(entry.get("evidence")).get("sstats:context"))
        context = mapping(receipt.get("payload"))
        source = timestamp(mapping(context.get("details")).get("daily_source_observed_at"))
        assert source is not None  # qualified by schedule_report
        for side in ("home_recent", "away_recent"):
            for raw in mapping(context.get("payload"))[side]:
                row = mapping(raw)
                home, away = row.get("team_key"), row.get("opponent_key")
                hg, ag = row["goals_for"], row["goals_against"]
                if not row["home"]:
                    home, away, hg, ag = away, home, ag, hg
                sig = signature(home, away, row.get("start"))
                if sig is None:
                    row_counts["invalid_ordered_history_signature"] += 1
                    continue
                scores[sig].add((hg, ag))
                matches, bindings = results[sig], fixture_ids[sig]
                reason = "candidate_result_and_fixture_id"
                if not matches:
                    reason = "no_exact_ordered_result"
                elif len(matches) != 1:
                    reason = "multiple_exact_ordered_results"
                else:
                    result = matches[0]
                    pid = positive_id(mapping(result.get("provider_ids")).get("sstats"))
                    observed = timestamp(result.get("observed_at"))
                    if result.get("conflict") or result.get("conflicting_sources"):
                        reason = "archived_result_conflict"
                    elif not all(type(result.get(k)) in (int, float) for k in ("hg", "ag")) or (
                        result["hg"], result["ag"]
                    ) != (hg, ag):
                        reason = "archived_regulation_score_mismatch"
                    elif pid is None or len(bindings) != 1 or bindings[0][0] != pid:
                        reason = "no_unique_agreeing_archived_fixture_id"
                    elif result_id_counts[pid] != 1:
                        reason = "archived_result_provider_id_reused"
                    elif observed is None or not sig[2] < observed <= source:
                        reason = "archived_result_time_not_proven_by_context_source"
                    else:
                        candidates[sig] = bindings[0]
                        candidate_timing[pid].append(source)
                row_counts[reason] += 1
                statuses[sig].add(reason)

    distinct_counts: Counter[str] = Counter()
    candidate_ids: dict[str, str | None] = {}
    for sig, reasons in statuses.items():
        if len(scores[sig]) != 1:
            distinct_counts["conflicting_sample_scores"] += 1
        elif len(reasons) != 1:
            distinct_counts["mixed_sample_link_status"] += 1
        else:
            reason = next(iter(reasons))
            distinct_counts[reason] += 1
            if reason == "candidate_result_and_fixture_id":
                pid, league = candidates[sig]
                candidate_ids[pid] = league
    receipts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    checks = recovery.get("checks")
    if not isinstance(checks, list):
        raise ValueError("Expected recovery checks list")
    for raw in checks:
        check = mapping(raw)
        target = check.get("target")
        if check.get("provider") != "sstats" or not isinstance(target, str) or not target.startswith("sstats:"):
            continue
        pid = positive_id(target.removeprefix("sstats:"))
        detail = mapping(check.get("detail_statistics_evidence"))
        if pid in candidate_ids and detail.get("exact_requested_game_id") is True:
            observed = timestamp(detail.get("observed_at_utc"))
            if observed is not None and observed <= as_of:
                receipts[pid].append(detail)
    timely_id_only = {
        pid for pid, values in receipts.items()
        if any(timestamp(v.get("observed_at_utc")) <= min(candidate_timing[pid]) for v in values)
    }
    # Count distinct candidate IDs that overlap with any exact-ID receipt; a
    # recovery target's ordered identity and prior sample are not proven equal.
    pairs = {field: sum(
        any(mapping(v.get("field_pairs")).get(field) in ("paired_numeric_zero", "paired_numeric_nonzero")
            for v in values) for values in receipts.values()
    ) for field in ("expectedGoals", "totalShots", "shotsOnGoal", "shotsInsideBox", "bigChances", "xgOnTarget")}
    return {
        "research_only": True, "as_of_utc": as_of.isoformat(),
        "basis": "qualified_future_sstats_form_samples_candidate_archive_cross_reference",
        "qualified_future_target_cards": len(schedule["pairs"]),
        "qualified_sample_sides": schedule["qualified_paired_sides"],
        "sample_row_counts": dict(row_counts),
        "distinct_ordered_label_kickoff_status": dict(distinct_counts),
        "distinct_candidate_archive_provider_ids": len(candidate_ids),
        "candidate_ids_by_archived_league": dict(Counter(v or "unknown" for v in candidate_ids.values())),
        "candidate_ids_without_observed_exact_id_recovery_receipt": len(candidate_ids) - len(receipts),
        "candidate_ids_with_observed_exact_id_recovery_receipt": len(receipts),
        "candidate_ids_with_receipt_no_later_than_all_linked_context_source_stamps": len(timely_id_only),
        "candidate_ids_with_any_recovery_paired_numeric_field": pairs,
        "note": "Cross-references are not original sample fixture-ID bindings. The result archive's "
                "observation time is not per-source or original forecast-anchor proof. Recovery-only "
                "ID overlap and numeric fields are not verified prior fixture statistics or coverage.",
    }


def review_archive(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        def read(name: str) -> dict[str, Any]:
            value = json.loads(archive.read(name))
            if not isinstance(value, dict):
                raise ValueError("Expected archive object: " + name)
            return value
        summary = read(".data/exports/latest-run-summary.json")
        if summary.get("dry_run") is not True:
            raise ValueError("Expected explicitly dry-run archive")
        as_of = timestamp(mapping(mapping(summary.get("daily_quality")).get("coverage")).get("as_of_utc"))
        if as_of is None:
            raise ValueError("Expected timed registry snapshot")
        registry = read(".data/daily_quality/registry.json")
        history = read(".data/daily_quality/goal-history.json")
        research = read(".data/exports/latest-goal-research.json")
        if not all(isinstance(value, dict) for value in (registry.get("matches"), history.get("results"),
                                                        history.get("fixture_ids"))):
            raise ValueError("Expected registry and archived result and fixture ID mappings")
        return prior_fixture_report(registry, history, mapping(mapping(research.get("result_refresh")).get("alternative")),
                                    as_of)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
