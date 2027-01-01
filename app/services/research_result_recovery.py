"""Bounded result recovery for research only; never reads the betting ledger."""

from __future__ import annotations

import asyncio
import math
import os
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from app.services.api_budget import BudgetedAsyncClient
from app.services.daily_match_registry import parse_time
from app.services.fixture_identity import same_team_identity, squad_identity


def matching_fixture(result, forecast):
    """Names, squad and kickoff must agree even when a provider ID is known."""
    a, b = parse_time(result.get("kickoff")), parse_time(forecast.get("kickoff"))
    return bool(
        a
        and b
        and abs(a - b) <= timedelta(minutes=15)
        and same_team_identity(forecast.get("home"), [result.get("home")])
        and same_team_identity(forecast.get("away"), [result.get("away")])
    )


def detail_identity_counts(event, forecasts):
    """Count components of the existing matcher, without exposing names or dates.

    Counts may overlap. This is diagnostic only: a match does not establish
    independent identity, completeness, or a usable regulation result.
    """
    if event is None:
        return None
    counts = dict(
        target_rows=len(forecasts),
        kickoff_missing_or_invalid=0,
        kickoff_outside_15_minutes=0,
        home_identity_mismatch=0,
        away_identity_mismatch=0,
        both_ordered_names_match=0,
        matched_existing_rule=0,
    )
    event_time = parse_time(event.get("kickoff"))
    for forecast in forecasts:
        forecast_time = parse_time(forecast.get("kickoff"))
        if event_time is None or forecast_time is None:
            counts["kickoff_missing_or_invalid"] += 1
        elif abs(event_time - forecast_time) > timedelta(minutes=15):
            counts["kickoff_outside_15_minutes"] += 1
        home_match = same_team_identity(forecast.get("home"), [event.get("home")])
        away_match = same_team_identity(forecast.get("away"), [event.get("away")])
        counts["home_identity_mismatch"] += int(not home_match)
        counts["away_identity_mismatch"] += int(not away_match)
        counts["both_ordered_names_match"] += int(home_match and away_match)
        counts["matched_existing_rule"] += int(matching_fixture(event, forecast))
    return counts


def selected_filter_pick(history, row):
    decision = (history.data.get("totals_loss_review") or {}).get("decisions", {}).get(row.get("id")) or {}
    return ((decision.get("pick") or {}).get("reason") == "selected"
            and decision.get("created_at") == row.get("created_at")
            and all(decision.get(key) == row.get(key) for key in ("kickoff", "home", "away")))


def overdue_forecasts(history, now):
    from app.services.goal_research import unique_forecasts

    rows = unique_forecasts(history.data["forecasts"]) + list(history.data.get("priced_totals_trials", []))
    return [
        f
        for f in rows
        if f.get("status") == "pending"
        and parse_time(f.get("kickoff"))
        and timedelta(hours=3 if selected_filter_pick(history, f) else 6)
        <= now - parse_time(f["kickoff"]) <= timedelta(days=30)
    ]


def bind_source_ids(history, forecasts):
    """Recover legacy IDs only from a unique exact fixture binding."""
    index = defaultdict(list)
    for key, row in history.data.get("fixture_ids", {}).items():
        kickoff = parse_time(row.get("kickoff"))
        if key.startswith("sstats:") and kickoff:
            index[int(kickoff.timestamp()) // 900].append((key.split(":", 1)[1], row))
    for f in forecasts:
        kickoff = parse_time(f.get("kickoff"))
        if not kickoff:
            continue
        slot = int(kickoff.timestamp()) // 900
        ids = {
            sid
            for offset in (-1, 0, 1)
            for sid, row in index.get(slot + offset, [])
            if sid.isdecimal() and int(sid) > 0 and matching_fixture(row, f)
        }
        if len(ids) == 1:
            f.setdefault("source_ids", {}).setdefault("sstats", next(iter(ids)))


def _archived_team_label_matches(forecast_name, archived_name):
    """Match literal display differences, not aliases or token subsets.

    Priced trials retain display labels, whereas result_row stores canonical
    labels. Restrict additional matches to case/spacing and a terminal FC,
    with the existing ordered identity and squad checks still required.
    """
    if not isinstance(forecast_name, str) or not isinstance(archived_name, str):
        return False

    def display_key(value):
        return " ".join(value.casefold().split()).removesuffix(" fc")

    candidate = display_key(forecast_name)
    return bool(
        candidate
        and candidate == display_key(archived_name)
        and squad_identity(forecast_name) == squad_identity(archived_name)
        and same_team_identity(forecast_name, [archived_name])
    )


def archived_sstats_kickoff_mismatches(history, targets, now):
    """Diagnose already-archived SStats results at a different kickoff.

    This only avoids redundant detail requests to the same provider. It does
    not move a forecast, settle it, mark it void, or exclude independent result
    searches. Ambiguous IDs, disputed scores, or mismatching teams never qualify.
    """
    from app.services.goal_research import count

    results = defaultdict(list)
    for row in history.data.get("results", {}).values():
        sid = str((row.get("provider_ids") or {}).get("sstats") or "")
        if sid in targets:
            results[sid].append(row)

    mismatches = {}
    bindings = history.data.get("fixture_ids", {})
    for sid, forecasts in targets.items():
        rows = results.get(sid, [])
        binding = bindings.get("sstats:" + sid)
        if len(rows) != 1 or not isinstance(binding, dict):
            continue
        result = rows[0]
        kickoff = parse_time(result.get("kickoff"))
        observed = parse_time(result.get("observed_at"))
        if (
            result.get("conflict")
            or "sstats" not in (result.get("sources") or [])
            or count(result.get("hg")) is None
            or count(result.get("ag")) is None
            or not kickoff
            or not observed
            or not kickoff + timedelta(hours=2) <= observed <= now
            or parse_time(binding.get("kickoff")) != kickoff
            or any(not result.get(key) or binding.get(key) != result.get(key) for key in ("home", "away"))
        ):
            continue
        # Evidence for a different date/time exists only for this exact ordered
        # pair. Keep the forecast's original time and identity immutable.
        stale = []
        for f in forecasts:
            original = parse_time(f.get("kickoff"))
            created = parse_time(f.get("created_at"))
            if (
                original
                and created
                and created < original
                and created < observed
                and abs(kickoff - original) > timedelta(minutes=15)
                and all(
                    f.get(key) == result.get(key)
                    or _archived_team_label_matches(f.get(key), result.get(key))
                    for key in ("home", "away")
                )
            ):
                stale.append(f)
        if stale:
            mismatches[sid] = stale
    return mismatches


def due(checks, key, now, hours=24):
    previous = checks.get(key) or {}
    if key.startswith("sstats:") and previous.get("parser_version") != 2:
        return True
    at = parse_time(previous.get("at"))
    if previous.get("status") == "request_failed":
        hours = 6
    return at is None or now - at >= timedelta(hours=hours)


def relevant_rows(provider, rows, forecasts):
    from app.services.goal_research import normalize_result

    return [
        row
        for row in rows
        if isinstance(row, dict)
        and (result := normalize_result(provider, row)) is not None
        and any(matching_fixture(result, f) for f in forecasts)
    ]


# Documented ApiSaStatistics fields in /Games/{id}, not prematch projections.
# These are response-shape receipts only, never individual model features.
_DETAIL_STAT_FIELDS = {
    "expectedGoals": False,
    "xgOnTarget": False,
    "totalShots": True,
    "shotsOnGoal": True,
    "shotsInsideBox": True,
    "bigChances": True,
}


def _detail_stat_number(raw, integer):
    if isinstance(raw, str):
        pattern = r"(?:0|[1-9][0-9]*)" if integer else r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
        if len(raw) > 40 or re.fullmatch(pattern, raw) is None:
            return None
        raw = float(raw)
    if type(raw) not in (int, float):
        return None
    if isinstance(raw, int) and raw.bit_length() > 1023:
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    if integer and (not float(raw).is_integer() or raw > 255):
        return None
    return raw


def detail_statistics_receipt(wrapper, *, exact_game_id, observed_at):
    """Distinguish absent, malformed, and paired fields; zero is not proof of coverage."""
    out = {"observed_at_utc": observed_at.isoformat(), "exact_requested_game_id": exact_game_id}
    if not exact_game_id:
        return dict(out, statistics_shape="unbound_response")
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("game"), dict):
        return dict(out, statistics_shape="no_game_wrapper")
    if "statistics" not in wrapper:
        return dict(out, statistics_shape="missing")
    stats = wrapper["statistics"]
    if stats is None:
        return dict(out, statistics_shape="null")
    if not isinstance(stats, dict):
        return dict(out, statistics_shape="invalid")
    pairs = {}
    for field, integer in _DETAIL_STAT_FIELDS.items():
        raw = [stats.get(field + side) for side in ("Home", "Away")]
        parsed = [_detail_stat_number(value, integer) for value in raw]
        if any(value is not None and number is None for value, number in zip(raw, parsed, strict=True)):
            reason = "invalid"
        elif all(number is None for number in parsed):
            reason = "missing"
        elif any(number is None for number in parsed):
            reason = "one_side_only"
        elif parsed == [0, 0]:
            reason = "paired_numeric_zero"
        else:
            reason = "paired_numeric_nonzero"
        pairs[field] = reason
    return dict(out, statistics_shape="object", field_pairs=pairs)


async def recover_alternative_results(history, settings, now):
    """Bounded detail/date recovery for both research cohorts; shared quotas apply."""
    forecasts = overdue_forecasts(history, now)
    bind_source_ids(history, forecasts)
    checks = history.data.setdefault("result_endpoint_checks", {})
    summary = {"requests": 0, "added": 0, "checks": [], "id_bound": sum(bool(f.get("source_ids")) for f in forecasts)}
    jobs = []
    summary["priority_sstats_targets"] = 0
    summary["sstats_detail_archived_other_kickoff_rows"] = 0
    summary["sstats_detail_archived_other_kickoff_ids_skipped"] = 0
    if getattr(settings, "sstats_api_key", None):
        targets = {}
        for f in forecasts:
            sid = str((f.get("source_ids") or {}).get("sstats") or "")
            # Repeating the same source cannot settle its own contradictory scores.
            if sid.isdecimal() and int(sid) > 0 and f.get("resolution_reason") != "conflicting_result":
                targets.setdefault(sid, []).append(f)
        mismatch = archived_sstats_kickoff_mismatches(history, targets, now)
        summary["sstats_detail_archived_other_kickoff_rows"] = sum(len(rows) for rows in mismatch.values())
        for sid, stale in mismatch.items():
            stale_objects = {id(row) for row in stale}
            remaining = [row for row in targets[sid] if id(row) not in stale_objects]
            if remaining:
                targets[sid] = remaining
            else:
                del targets[sid]
                summary["sstats_detail_archived_other_kickoff_ids_skipped"] += 1
        keys = sorted(targets, key=lambda sid: ((checks.get("sstats:" + sid) or {}).get("at", ""), sid))
        limit = min(12, max(0, int(os.getenv("DAILY_RESULT_DETAIL_REQUESTS_PER_RUN", "3"))))
        # Reserve one slot within the existing budget for recent filtered picks.
        # Keep a slot for the older queue whenever the budget allows it.
        recent = {
            sid for sid, group in targets.items()
            if any(selected_filter_pick(history, row)
                   and now - parse_time(row["kickoff"]) <= timedelta(hours=24)
                   for row in group)
        }
        priority = next((sid for sid in keys if sid in recent and due(checks, "sstats:" + sid, now, hours=2)), None)
        keys_due = [sid for sid in keys if due(checks, "sstats:" + sid, now)]
        if priority is not None and limit and (limit > 1 or not keys_due):
            keys_due = [priority, *(sid for sid in keys_due if sid != priority)]
            summary["priority_sstats_targets"] = 1
        for sid in keys_due[:limit]:
            jobs.append(
                (
                    "sstats",
                    "sstats:" + sid,
                    "https://api.sstats.net/Games/" + sid,
                    {"apikey": str(settings.sstats_api_key)},
                    {"X-API-Key": str(settings.sstats_api_key)},
                    targets[sid],
                )
            )
    if getattr(settings, "football_data_api_key", None):
        dates = defaultdict(list)
        for f in forecasts:
            dates[parse_time(f["kickoff"]).date().isoformat()].append(f)
        keys = sorted(dates, key=lambda day: ((checks.get("football_data:" + day) or {}).get("at", ""), day))
        for day in [day for day in keys if due(checks, "football_data:" + day, now)][:2]:
            # dateFrom is inclusive and dateTo exclusive in Football-data v4.
            end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
            jobs.append(
                (
                    "football_data",
                    "football_data:" + day,
                    "https://api.football-data.org/v4/matches",
                    {"dateFrom": day, "dateTo": end, "status": "FINISHED"},
                    {"X-Auth-Token": str(settings.football_data_api_key)},
                    dates[day],
                )
            )
    if getattr(settings, "enable_openligadb_context", True):
        from app.providers.openligadb import OPENLIGADB_DEFAULT_ALIASES
        from app.utils import canonicalize_league_name

        aliases = {canonicalize_league_name(name): slug for name, slug in OPENLIGADB_DEFAULT_ALIASES.items()}
        groups = defaultdict(list)
        for f in forecasts:
            name = canonicalize_league_name(str(f.get("competition_name") or ""))
            slug = aliases.get(name)
            if slug:
                kickoff = parse_time(f["kickoff"])
                season = kickoff.year if kickoff.month >= 7 else kickoff.year - 1
                groups[(slug, season)].append(f)
        keys = sorted(groups, key=lambda item: ((checks.get("openligadb:" + str(item)) or {}).get("at", ""), item))
        for slug, season in [item for item in keys if due(checks, "openligadb:" + str(item), now)][:1]:
            jobs.append(
                (
                    "openligadb",
                    "openligadb:" + str((slug, season)),
                    f"https://api.openligadb.de/getmatchdata/{slug}/{season}",
                    {},
                    {},
                    groups[(slug, season)],
                )
            )
    if not jobs:
        return summary
    blocked = set()
    async with BudgetedAsyncClient(timeout=6.0) as client:
        for provider, key, url, params, headers, targets in jobs:
            if provider in blocked:
                continue
            # Persist before I/O, including failures and quota refusals.
            checks[key] = {"at": now.isoformat(), "status": "attempted", "parser_version": 2}
            history.save()
            probe = {"provider": provider, "target": key, "rows": 0, "added": 0}
            summary["requests"] += 1
            try:
                response = await asyncio.wait_for(client.get(url, params=params, headers=headers), timeout=7)
                probe["http_status"] = response.status_code
                if response.status_code in {401, 403, 429}:
                    blocked.add(provider)
                response.raise_for_status()
                payload = response.json()
                if provider == "sstats":
                    row = payload.get("data", payload) if isinstance(payload, dict) else None
                    # /Games/{id} wraps the game in data.game, unlike /Games/list.
                    wrapper = row
                    if isinstance(row, dict) and isinstance(row.get("game"), dict):
                        row = row["game"]
                    rows = [row] if isinstance(row, dict) and str(row.get("id")) == key.split(":", 1)[1] else []
                    probe["detail_statistics_evidence"] = detail_statistics_receipt(
                        wrapper, exact_game_id=bool(rows), observed_at=datetime.now(UTC)
                    )
                    if rows:
                        probe["game_status"] = str(row.get("statusName") or "unknown")
                        # Non-final provider states are diagnostics, never a score or void.
                        event = {
                            "home": str((row.get("homeTeam") or {}).get("name") or ""),
                            "away": str((row.get("awayTeam") or {}).get("name") or ""),
                            "kickoff": row.get("date"),
                        }
                        for forecast in targets:
                            if matching_fixture(event, forecast):
                                forecast["provider_result_status"] = probe["game_status"]
                                forecast["provider_result_checked_at"] = now.isoformat()
                    if not rows:
                        probe["response_issue"] = "unexpected_game_id_or_shape"
                elif provider == "football_data":
                    rows = payload.get("matches", []) if isinstance(payload, dict) else []
                else:
                    # Cup finals may include ET. Require explicit regulation time.
                    rows = (
                        [
                            row
                            for row in payload
                            if isinstance(row, dict)
                            and any(r.get("resultTypeKind") == "After90Minutes" for r in row.get("matchResults") or [])
                        ]
                        if isinstance(payload, list)
                        else []
                    )
                from app.services.goal_research import normalize_result

                rows = rows if isinstance(rows, list) else []
                accepted = relevant_rows(provider, rows, targets)
                final_rows = sum(isinstance(row, dict) and normalize_result(provider, row) is not None for row in rows)
                probe.update(
                    rows_returned=len(rows),
                    finished_regulation_rows=final_rows,
                    identity_mismatches=final_rows - len(accepted),
                )
                if provider == "sstats":
                    evidence = probe["detail_statistics_evidence"]
                    evidence["finished_regulation_row"] = final_rows == 1
                    evidence["existing_result_identity_admitted"] = bool(accepted)
                    # Compare the raw status-link matcher and the normalized
                    # regulation-result matcher on the same existing targets.
                    # Never use the counts to admit a row or change its status.
                    probe["detail_identity_evidence"] = {
                        "target_rows": len(targets),
                        "raw_event": detail_identity_counts(event if rows else None, targets),
                        "normalized_final": detail_identity_counts(
                            normalize_result(provider, rows[0]) if final_rows == 1 else None, targets
                        ),
                    }
                    from app.services.reviewed_sstats_result_evidence import reviewed_result_scope_counts

                    probe["reviewed_result_scope_evidence"] = reviewed_result_scope_counts(
                        rows[0] if rows else None,
                        normalize_result(provider, rows[0]) if final_rows == 1 else None,
                        targets, key.split(":", 1)[1],
                    )
                probe.update(rows=len(accepted), added=history.ingest(provider, accepted, now))
                summary["added"] += probe["added"]
                checks[key].update(status="checked", rows=probe["rows"])
            except Exception as exc:
                # Only the type is exported; errors can contain credential URLs.
                probe["error_type"] = type(exc).__name__
                checks[key]["status"] = "request_failed"
            summary["checks"].append(probe)
            history.save()
    return summary
