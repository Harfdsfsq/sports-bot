"""Summarize archived feature evidence, not feature use or predictive skill.

Exports contain observations and serving rows, not a population of independent
fixtures. Numeric injury zeros and projected goals are not verified absences
or measured shot xG. No requests, model changes, or archive writes.
"""
from __future__ import annotations

import argparse
import json
import math
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any


def mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def rows(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.utcoffset() is not None else None
    except ValueError:
        return None


def key(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def context_report(observations: list[Any], as_of: datetime | None = None) -> dict[str, Any]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    matches: dict[str, set[str]] = defaultdict(set)
    keys_by_provider: dict[str, set[str]] = defaultdict(set)
    history_counts: Counter[str] = Counter()
    invalid = 0
    for raw in observations:
        if not isinstance(raw, dict):
            invalid += 1
            continue
        provider = key(raw.get("provider"))
        if provider is None:
            invalid += 1
            continue
        c = counts[provider]
        c["observation_rows"] += 1
        match_key = key(raw.get("match_key"))
        if match_key is not None:
            matches[match_key].add(provider)
            keys_by_provider[provider].add(match_key)
        else:
            c["rows_without_match_key"] += 1
        m, d, p = (mapping(raw.get(field)) for field in ("metrics", "details", "payload"))
        expected = number(m.get("expected_home")) and number(m.get("expected_away"))
        if not expected:
            c["expected_goal_pair_missing_or_invalid"] += 1
        elif m.get("shot_xg_verified") is True and d.get("shot_xg_verified") is True:
            c["expected_goal_pair_explicit_shot_xg_flag"] += 1
        elif provider == "sstats" and raw.get("kind") == "xg_form":
            c["expected_goal_pair_sstats_form_estimate"] += 1
        elif provider == "bzzoiro" and d.get("projection_basis") == "provider_model":
            c["expected_goal_pair_provider_projection"] += 1
        else:
            c["expected_goal_pair_unverified_basis"] += 1
        # These are numeric fields only; even positive counts are not independently verified.
        home, away = m.get("home_injuries"), m.get("away_injuries")
        if not (number(home) and number(away)):
            c["injury_count_pair_missing_or_invalid"] += 1
        elif home == 0 and away == 0:
            c["injury_count_pair_numeric_zero"] += 1
        else:
            c["injury_count_pair_numeric_nonzero"] += 1
        if provider == "sstats":
            home_history, away_history = rows(p.get("home_recent")), rows(p.get("away_recent"))
            minimum = min(len(home_history), len(away_history))
            c["history_both_8plus_rows" if minimum >= 8 else
              "history_both_5_to_7_rows" if minimum >= 5 else
              "history_both_1_to_4_rows" if minimum >= 1 else "history_one_or_both_empty"] += 1
            observed_at = timestamp(raw.get("observed_at"))
            # The current provider tags reused result-archive rows with
            # history_observed_at; current history fetches can instead carry a
            # context-level source timestamp. That is not per-row provenance.
            source_observed = timestamp(d.get("daily_source_observed_at"))
            if source_observed is None:
                c["context_source_stamp_missing_or_invalid"] += 1
            elif observed_at is not None and source_observed <= observed_at:
                c["context_source_stamp_by_export_observation"] += 1
            elif as_of is not None and source_observed <= as_of:
                c["context_source_stamp_after_export_observation_by_coverage"] += 1
            else:
                c["context_source_stamp_order_unproven"] += 1
            for entry in home_history + away_history:
                h = mapping(entry)
                history_counts["history_rows"] += 1
                start = timestamp(h.get("start"))
                observed = timestamp(h.get("history_observed_at"))
                if start is None or observed_at is None or start >= observed_at:
                    history_counts["start_not_proven_before_observation"] += 1
                else:
                    history_counts["start_before_context_observation"] += 1
                if observed is None:
                    history_counts["history_observed_at_missing_or_invalid"] += 1
                elif start is not None and observed_at is not None and start < observed <= observed_at:
                    history_counts["history_observed_after_start_by_context_time"] += 1
                else:
                    history_counts["history_observed_at_order_unproven"] += 1
            if mapping(p.get("verified_standings")):
                c["standings_payload_nonempty"] += 1
        if provider == "football_data" and d.get("football_data_standings_available") is True:
            c["standings_availability_flag_true"] += 1
        if provider == "bzzoiro":
            for field in ("bzzoiro_fixture_facts", "bzzoiro_available", "bzzoiro_h2h",
                          "bzzoiro_standings", "bzzoiro_confirmed_lineups"):
                if isinstance(d.get(field), (dict, list)) and d[field]:
                    c[field + "_nonempty"] += 1
    return {
        "export_rows": len(observations),
        "invalid_rows": invalid,
        "distinct_export_match_keys": len(matches),
        "multi_provider_match_keys": sum(len(v) > 1 for v in matches.values()),
        "providers": {p: dict(c, distinct_export_match_keys=len(keys_by_provider[p]))
                      for p, c in sorted(counts.items())},
        "sstats_history_rows": dict(history_counts),
        "sstats_history_timestamp_note": (
            "history_observed_at is an explicit row stamp, currently emitted for reused result-archive "
            "rows; other history rows may have a context-level source timestamp. Missing row stamps "
            "do not show when the source was fetched or prove future leakage."
        ),
    }



def observation_timing_report(
    observations: list[Any], started: datetime | None, as_of: datetime | None,
) -> dict[str, Any]:
    """Describe archived timestamp relationships, not when full features were available."""
    valid_window = started is not None and as_of is not None and started <= as_of
    by_provider: dict[str, Counter[str]] = defaultdict(Counter)

    def band(value: Any) -> str:
        stamp = timestamp(value)
        if stamp is None:
            return "missing_or_invalid"
        if not valid_window or started is None or as_of is None:
            return "run_window_unproven"
        if stamp < started:
            return "before_run_start"
        if stamp == started:
            return "at_run_start"
        if stamp <= as_of:
            return "after_run_start_by_coverage"
        return "after_coverage"

    invalid = 0
    for raw in observations:
        provider = key(mapping(raw).get("provider"))
        if provider is None:
            invalid += 1
            continue
        c = by_provider[provider]
        c["rows"] += 1
        c["export_observed_at_" + band(raw.get("observed_at"))] += 1
        # The weather context is a derivative of merged sporting evidence.
        # Its inherited fields are not an independent provider receipt.
        if provider == "weather":
            c["derived_weather_rows_not_independent_receipts"] += 1
            continue
        details = mapping(raw.get("details"))
        source = details.get("daily_source_observed_at")
        evidence = details.get("daily_evidence_observed_at")
        c["source_stamp_" + band(source)] += 1
        c["evidence_stamp_" + band(evidence)] += 1
        source_at, evidence_at = timestamp(source), timestamp(evidence)
        if source_at is not None and evidence_at is not None:
            c["paired_source_evidence_same" if source_at == evidence_at else
              "paired_source_evidence_different"] += 1
        # SStats standings have a separate observation stamp. A source
        # stamp for the form context does not date that extra payload.
        if provider == "sstats":
            standings = mapping(details.get("sstats_standings"))
            payload = mapping(mapping(raw.get("payload")).get("verified_standings"))
            if standings or payload:
                c["standings_rows"] += 1
                c["standings_stamp_" + band(standings.get("observed_at"))] += 1
                standings_at = timestamp(standings.get("observed_at"))
                if source_at is not None and standings_at is not None:
                    c["standings_stamp_after_source" if standings_at > source_at else
                      "standings_stamp_at_or_before_source"] += 1
    return {
        "basis": "archived_timestamp_relationships_not_full_feature_availability",
        "run_window_valid": valid_window,
        "invalid_rows": invalid,
        "providers": {provider: dict(counts) for provider, counts in sorted(by_provider.items())},
        "note": (
            "Current runner passes its nominal run start as export observed_at. "
            "Equal timestamps are not proof that a response or all features existed then. "
            "Source and registry evidence stamps may refer to a cached or partial context. "
            "A later standings stamp is a separate observation, not future leakage by itself. "
            "This report does not establish exact kickoff, trial-time availability, "
            "feature completeness or model use; weather rows may inherit sporting details."
        ),
    }


def serving_report(serving: list[Any]) -> dict[str, Any]:
    return {
        "export_rows": len(serving),
        "flags": {
            field: dict(Counter(
                "explicit_true" if mapping(row).get(field) is True else
                "explicit_false" if mapping(row).get(field) is False else "unknown"
                for row in serving
            ))
            for field in ("has_weather", "has_lineups", "has_injuries", "has_news")
        },
    }


def line_report(lines: list[Any]) -> dict[str, Any]:
    providers = Counter(key(mapping(row).get("provider")) or "unknown" for row in lines)
    families = Counter(key(mapping(row).get("family")) or "unknown" for row in lines)
    return {
        "export_rows": len(lines),
        "provider_rows": dict(providers),
        "family_rows": dict(families),
        "distinct_export_match_keys": len({
            k for row in lines if (k := key(mapping(row).get("match_key"))) is not None
        }),
    }


def review_archive(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        def read(name: str) -> Any:
            return json.loads(archive.read(".data/exports/latest-" + name + ".json"))

        summary = mapping(read("run-summary"))
        if summary.get("dry_run") is not True:
            raise ValueError("Expected an explicitly dry-run archive")
        exports = [read(name) for name in ("context-observations", "match-serving", "line-snapshots")]
        if not all(isinstance(value, list) for value in exports):
            raise ValueError("Expected three list exports")
        coverage = mapping(mapping(summary.get("daily_quality")).get("coverage"))
        return {
            "basis": "archived_export_rows_not_model_feature_usage",
            "started_time_utc": summary.get("started_time_utc"),
            "dry_run": True,
            "reported_registry_coverage": coverage,
            "context": context_report(exports[0], timestamp(coverage.get("as_of_utc"))),
            "observation_timing": observation_timing_report(
                exports[0], timestamp(summary.get("started_time_utc")), timestamp(coverage.get("as_of_utc")),
            ),
            "serving": serving_report(exports[1]),
            "line_snapshots": line_report(exports[2]),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
