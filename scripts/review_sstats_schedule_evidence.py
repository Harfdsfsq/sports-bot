"""Audit sampled historical kickoff spacing in existing dry-run SStats evidence.

This is not a full schedule, time since final whistle, or a predictive feature.
Only exact provider-bound ordered team IDs and pre-kickoff receipt times are
accepted. Missing individual timestamps remain visible, never synthesized.
No requests, state writes, forecast changes, or model fitting.
"""
from __future__ import annotations

import argparse
import json
import statistics
import zipfile
from collections import Counter
from datetime import datetime
from typing import Any

from scripts.review_feature_coverage_archive import mapping, number, timestamp


def positive_id(value: Any) -> bool:
    return type(value) is int and value > 0


def sampled_side(
    value: Any, team_id: int, source_stamp: datetime, kickoff: datetime,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(value, list) or not value:
        return None, "empty_or_invalid_sample"
    seen: dict[datetime, tuple[str, float, float, bool]] = {}
    stamped = 0
    for raw in value:
        row = mapping(raw)
        start = timestamp(row.get("start"))
        if start is None or start >= source_stamp:
            return None, "history_start_unproven"
        if not positive_id(row.get("team_id")) or row["team_id"] != team_id:
            return None, "history_team_id_unproven"
        if not all(number(row.get(k)) and float(row[k]).is_integer()
                   for k in ("goals_for", "goals_against")):
            return None, "history_score_invalid"
        opponent = row.get("opponent_key")
        is_home = row.get("home")
        if not isinstance(opponent, str) or not opponent.strip() or type(is_home) is not bool:
            return None, "history_opponent_or_orientation_unproven"
        if "history_observed_at" in row:
            stamp = timestamp(row["history_observed_at"])
            if stamp is None or not start < stamp <= source_stamp:
                return None, "history_row_stamp_unproven"
            stamped += 1
        signature = (opponent, float(row["goals_for"]), float(row["goals_against"]), is_home)
        if start in seen and seen[start] != signature:
            return None, "conflicting_same_start_rows"
        seen[start] = signature
    gaps = [(kickoff - start).total_seconds() / 3600 for start in seen]
    return {
        "sample_rows": len(value),
        "distinct_sampled_kickoffs": len(seen),
        "rows_with_explicit_stamp": stamped,
        "rows_without_explicit_stamp": len(value) - stamped,
        "sampled_nearest_kickoff_gap_hours": min(gaps),
        "sampled_kickoffs_within_168_hours": sum(gap <= 168 for gap in gaps),
    }, None


def schedule_report(registry: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    entries = mapping(registry.get("matches"))
    counts: Counter[str] = Counter()
    side_counts: Counter[str] = Counter()
    provider_ids = Counter(
        str(mapping(mapping(entry).get("provider_ids")).get("sstats"))
        for entry in entries.values()
        if mapping(mapping(entry).get("provider_ids")).get("sstats") is not None
    )
    pairs: list[dict[str, Any]] = []
    for match_id, raw in entries.items():
        entry = mapping(raw)
        match = mapping(entry.get("match"))
        kickoff = timestamp(match.get("commence_time"))
        if match.get("sport_key") != "soccer" or kickoff is None or kickoff <= as_of:
            continue
        counts["future_raw_registry_cards"] += 1
        receipt = mapping(mapping(entry.get("evidence")).get("sstats:context"))
        if not receipt:
            counts["no_sstats_context_receipt"] += 1
            continue
        counts["with_sstats_context_receipt"] += 1
        observed = timestamp(receipt.get("observed_at"))
        context = mapping(receipt.get("payload"))
        details, payload = mapping(context.get("details")), mapping(context.get("payload"))
        source_stamp = timestamp(details.get("daily_source_observed_at"))
        if observed is None or source_stamp is None or not source_stamp <= observed <= as_of < kickoff:
            counts["unproven_context_time"] += 1
            continue
        if (context.get("source") != "sstats_form" or payload.get("mode") != "team_form"
                or details.get("sstats_score_basis") != "regulation-preferred-v2"):
            counts["unproven_form_basis"] += 1
            continue
        fixture = mapping(mapping(match.get("metadata")).get("sstats_fixture"))
        fixture_id = fixture.get("id")
        home_id = mapping(fixture.get("homeTeam")).get("id")
        away_id = mapping(fixture.get("awayTeam")).get("id")
        bound = mapping(entry.get("provider_ids")).get("sstats")
        if (not positive_id(fixture_id) or str(fixture_id) != str(bound)
                or provider_ids[str(bound)] != 1 or timestamp(fixture.get("date")) != kickoff
                or ("dateUtc" in fixture and
                    (type(fixture["dateUtc"]) is not int or fixture["dateUtc"] != kickoff.timestamp()))
                or not positive_id(home_id) or not positive_id(away_id) or home_id == away_id):
            counts["unproven_unique_exact_fixture_binding"] += 1
            continue
        counts["exact_fixture_time_and_id"] += 1
        home, home_error = sampled_side(payload.get("home_recent"), home_id, source_stamp, kickoff)
        away, away_error = sampled_side(payload.get("away_recent"), away_id, source_stamp, kickoff)
        for side, error in ((home, home_error), (away, away_error)):
            side_counts["qualified_sample" if side is not None else str(error)] += 1
        if home is None or away is None:
            counts["one_or_both_samples_unqualified"] += 1
            continue
        counts["both_samples_qualified"] += 1
        pairs.append({"registry_match_id": match_id, "fixture_id": fixture_id,
                      "context_observed_at": observed.isoformat(),
                      "kickoff": kickoff.isoformat(), "home_sample": home, "away_sample": away})
    all_sides = [pair[f"{side}_sample"] for pair in pairs for side in ("home", "away")]
    gaps = [side["sampled_nearest_kickoff_gap_hours"] for side in all_sides]
    return {
        "basis": "existing_raw_future_registry_sstats_form_receipts_not_full_schedule",
        "as_of_utc": as_of.isoformat(), "research_only": True, "counts": dict(counts),
        "side_counts": dict(side_counts),
        "qualified_paired_sides": len(all_sides),
        "sampled_gap_at_most_72_hours": sum(gap <= 72 for gap in gaps),
        "median_sampled_gap_hours": statistics.median(gaps) if gaps else None,
        "explicit_row_stamps": sum(side["rows_with_explicit_stamp"] for side in all_sides),
        "missing_row_stamps": sum(side["rows_without_explicit_stamp"] for side in all_sides),
        "pairs": pairs,
        "note": "The sampled latest kickoff may omit a more recent match. Counts are only "
                "sampled distinct starts, not complete schedule coverage or verified rest time.",
    }


def review_archive(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        summary = mapping(json.loads(archive.read(".data/exports/latest-run-summary.json")))
        if summary.get("dry_run") is not True:
            raise ValueError("Expected explicitly dry-run archive")
        coverage = mapping(mapping(summary.get("daily_quality")).get("coverage"))
        as_of = timestamp(coverage.get("as_of_utc"))
        registry = json.loads(archive.read(".data/daily_quality/registry.json"))
        if as_of is None or not isinstance(registry, dict) or not isinstance(registry.get("matches"), dict):
            raise ValueError("Expected timed registry snapshot")
        return schedule_report(registry, as_of)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
