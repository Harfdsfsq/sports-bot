"""Prospective paired sporting form estimates, never used for serving or selection."""
from __future__ import annotations

import math
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from app.services.daily_match_registry import parse_time
from app.services.sstats_history_list_evidence import _positive_id

SPEC = {
    "id": "future-played-completion-form-means-v1",
    "starts_at_utc": "2027-01-03T00:00:00+00:00",
    "scope": "affected_comparable_initial_form_stage_contexts_only",
    "first_receipt": "first_qualified_pre_kickoff_receipt_per_exact_provider_fixture",
    "primary_metric": "paired_mean_squared_goal_error_per_fixture",
    "secondary_metric": "paired_mean_absolute_goal_error_per_fixture",
    "min_resolved_fixtures": 300,
    "min_utc_fixture_days": 30,
    "min_lead_minutes": 30,
    "automatic_promotion": False,
}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _label(value: Any) -> str:
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _fixture(match: Any) -> tuple[dict[str, Any], int | None]:
    raw = _mapping(_mapping(match.metadata).get("sstats_fixture"))
    return raw, _positive_id(raw.get("id"))


def _samples(context: Any, teams: dict[str, dict[str, Any]], source_stamp: datetime,
             observed: datetime) -> dict[str, int] | None:
    result = {"sample_rows": 0, "rows_with_explicit_stamp": 0, "rows_without_explicit_stamp": 0}
    if context.source != "sstats_form":
        return None
    for side in ("home", "away"):
        rows = _mapping(context.payload).get(side + "_recent")
        team = teams[side]
        if not isinstance(rows, list) or not rows:
            return None
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                return None
            start = row.get("start")
            if not isinstance(start, datetime) or start.utcoffset() is None or start >= source_stamp or start in seen:
                return None
            seen.add(start)
            if (_positive_id(row.get("team_id")) != team["id"]
                    or _label(row.get("team")) != _label(team["name"])
                    or row.get("team_country") != team["country"]
                    or type(row.get("home")) is not bool
                    or not _label(row.get("opponent"))):
                return None
            if any(type(n) not in (int, float) or not math.isfinite(n) or not 0 <= n <= 2**31 - 1
                   or n != int(n) for n in (row.get("goals_for"), row.get("goals_against"))):
                return None
            if "history_observed_at" in row:
                stamp = parse_time(row["history_observed_at"])
                if stamp is None or not start < stamp <= observed:
                    return None
                result["rows_with_explicit_stamp"] += 1
            else:
                result["rows_without_explicit_stamp"] += 1
            result["sample_rows"] += 1
    return result


def collect_receipts(matches: list[Any], baseline: dict[str, Any], candidate: dict[str, Any],
                     affected: set[str], source_stamp: Any, observed: datetime) -> dict[str, Any]:
    """Record both means at the same actual time; no result reference or requests."""
    report: dict[str, Any] = {"spec": dict(SPEC), "research_only": True, "receipts": [], "excluded": {}}
    start = parse_time(SPEC["starts_at_utc"])
    stamp = parse_time(source_stamp)
    if start is None or not start <= observed:
        report["status"] = "before_declared_start"
        return report
    if stamp is None or stamp > observed:
        report["status"] = "source_timestamp_unproven"
        return report
    counts = Counter(sid for m in matches if (sid := _fixture(m)[1]) is not None)
    excluded: Counter[str] = Counter()
    for m in sorted(matches, key=lambda x: x.match_key):
        key = m.match_key
        if key not in affected:
            continue
        if key not in candidate or key not in baseline:
            excluded["unpaired_estimate"] += 1
            continue
        raw, sid = _fixture(m)
        kickoff = parse_time(raw.get("date"))
        metadata = _mapping(m.metadata)
        bindings = [_mapping(metadata.get(k)).get("sstats") for k in ("provider_source_ids", "day_inventory_source_ids")]
        if (sid is None or counts[sid] != 1 or str(sid) not in [str(v) for v in bindings]
                or any(v is not None and str(v) != str(sid) for v in bindings)
                or m.sport_key != "soccer" or kickoff is None or kickoff != m.commence_time
                or ("dateUtc" in raw and (type(raw["dateUtc"]) is not int or raw["dateUtc"] != kickoff.timestamp()))
                or kickoff - observed < timedelta(minutes=30)):
            excluded["fixture_id_time_or_lead_unproven"] += 1
            continue
        league = _mapping(_mapping(raw.get("season")).get("league"))
        country = _mapping(league.get("country"))
        lid = _positive_id(league.get("id"))
        lname, cname, ccode = map(_label, (league.get("name"), country.get("name"), country.get("code")))
        if (lid is None or not all((lname, cname, ccode))
                or _label(m.league_name) not in {f"{cname} - {lname}", f"{ccode} - {lname}"}):
            excluded["country_qualified_league_unproven"] += 1
            continue
        teams = {}
        for side in ("home", "away"):
            t = _mapping(raw.get(side + "Team"))
            tid, name, tc = _positive_id(t.get("id")), t.get("name"), _mapping(t.get("country")).get("code")
            if tid is None or not _label(name) or not _label(tc) or _label(name) != _label(getattr(m, side + "_team")):
                break
            teams[side] = {"id": tid, "name": name, "country": tc}
        if len(teams) != 2 or teams["home"]["id"] == teams["away"]["id"]:
            excluded["exact_ordered_teams_unproven"] += 1
            continue
        old, new = baseline[key], candidate[key]
        old_sample, new_sample = _samples(old, teams, stamp, observed), _samples(new, teams, stamp, observed)
        if old_sample is None or new_sample is None:
            excluded["history_identity_or_time_unproven"] += 1
            continue
        means = {label: [context.expected_home, context.expected_away] for label, context in (("baseline", old), ("strict", new))}
        if any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 2**31 - 1
               for pair in means.values() for v in pair):
            excluded["nonfinite_or_invalid_mean"] += 1
            continue
        report["receipts"].append({
            "match_key": key, "sstats_id": sid, "league_id": lid, "league_country": country["code"],
            "league": league["name"], "home": teams["home"], "away": teams["away"],
            "kickoff_utc": kickoff.isoformat(), "recorded_at_utc": observed.isoformat(),
            "batch_source_stamp_utc": stamp.isoformat(), "means": means,
            "baseline_sample": old_sample, "strict_sample": new_sample,
        })
    report.update(status="collecting", excluded=dict(excluded))
    return report
