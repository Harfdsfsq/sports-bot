"""Preserve real unselected discovery fixtures for bounded, conservative refill.

A reserve is not part of the selected inventory or evidence of current offers
or context. It can fill a current-day registry vacancy using the existing
collection budgets, but must never override a known card or source identity.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from datetime import timedelta

from app.schemas import Match
from app.services.daily_match_registry import TZ, match_identity, parse_time
from app.services.fixture_identity import same_team_identity
from app.services.reviewed_fixture_aliases import fixture_view, scoped_fixture_alias_match

RESERVE_LIMIT = 100
CORE_SOURCES = {"sstats", "odds_api_io", "bzzoiro", "sportlogic"}


def _source_ids(match):
    raw = match.metadata.get("provider_source_ids") or {}
    if not isinstance(raw, dict):
        return {}
    ids = {key: str(value).strip() for key, value in raw.items()
           if key in CORE_SOURCES and type(value) in (str, int) and str(value).strip()}
    if match.source in CORE_SOURCES and match.source_event_id:
        observed = str(match.source_event_id).strip()
        if match.source in ids and ids[match.source] != observed:
            return {}
        ids[match.source] = observed
    return ids


def build_reserve(ranked, selected, local_date, generated_at):
    """Serialize unused source rows in rank order, separately from main counts."""
    selected_keys = {match.match_key for match in selected}
    rows, seen = [], set()
    for match in ranked:
        if len(rows) >= RESERVE_LIMIT:
            break
        if (
            match.match_key in selected_keys or match.match_key in seen
            or match.sport_key != "soccer" or match.commence_time.tzinfo is None
            or match.commence_time.astimezone(TZ).date().isoformat() != local_date
            or not match.home_team or not match.away_team or not match.league_name
            or match.commence_time <= generated_at
        ):
            continue
        ids = _source_ids(match)
        if not ids:
            continue
        row = asdict(match)
        row["commence_time"] = match.commence_time.isoformat()
        row["metadata"]["provider_source_ids"] = ids
        rows.append(row)
        seen.add(match.match_key)
    return {"version": 1, "date_local": local_date, "generated_at_utc": generated_at.isoformat(), "matches": rows}


def _candidate(raw, now, date, horizon, generated):
    if not isinstance(raw, dict):
        return None
    row = dict(raw)
    kickoff = parse_time(row.get("commence_time"))
    if (
        not kickoff or kickoff.astimezone(TZ).date().isoformat() != date
        or kickoff < now + timedelta(minutes=30) or kickoff > now + horizon
        or kickoff <= generated
    ):
        return None
    row["commence_time"] = kickoff
    try:
        match = Match(**row)
        if (match.sport_key != "soccer" or not all(isinstance(value, str) and value.strip()
                for value in (match.home_team, match.away_team, match.league_name))
                or not isinstance(match.metadata, dict) or not _source_ids(match)):
            return None
        ids = _source_ids(match)
        return replace(match, source="day_inventory", metadata={
            **match.metadata, "provider_source_ids": ids, "day_inventory_source_ids": ids,
            "day_inventory": True, "reserve_discovery_built_at_utc": generated.isoformat(),
            "day_inventory_refresh": {"last_fixture_refresh_utc": generated.isoformat(),
                                      "last_odds_refresh_utc": None, "last_context_refresh_utc": None},
            "day_inventory_coverage": {"fixture_core": True, "odds": False, "context": False,
                                       "ready_for_model": False, "ready_for_publish": False,
                                       "evidence_basis": "fixture_discovery_only"},
        })
    except (TypeError, ValueError, AttributeError):
        return None


def _potential_duplicate(a, b):
    if a.sport_key != b.sport_key or a.commence_time.astimezone(TZ).date() != b.commence_time.astimezone(TZ).date():
        return False
    if a.match_key == b.match_key:
        return True
    if scoped_fixture_alias_match(a, fixture_view(b)):
        return True
    return ((same_team_identity(a.home_team, [b.home_team]) and same_team_identity(a.away_team, [b.away_team]))
            or (same_team_identity(a.home_team, [b.away_team]) and same_team_identity(a.away_team, [b.home_team])))


def refill_registry(registry, payload, horizon, target=300):
    """Admit only genuine future rows into vacant registry slots, then normal sync.

    Compare against all stored cards (including suppressed/conflicted records).
    Reject shared IDs even when names differ. Never merge from reserve evidence.
    """
    stats = {"available": 0, "accepted": 0, "skipped": {}}
    if not isinstance(payload, dict):
        return stats
    reserve = payload.get("discovery_reserve") or {}
    if not isinstance(reserve, dict) or reserve.get("version") != 1:
        return stats
    generated = parse_time(reserve.get("generated_at_utc"))
    if (payload.get("date_local") != registry.date or reserve.get("date_local") != registry.date
            or not generated or generated > registry.now
            or registry.now - generated > timedelta(hours=48)):
        return stats
    rows = reserve.get("matches")
    if not isinstance(rows, list):
        return stats
    rows = rows[:RESERVE_LIMIT]
    stats["available"] = len(rows)
    existing = [registry._match_from_entry(entry) for entry in registry.data["matches"].values()]
    count = sum(match.commence_time.astimezone(TZ).date().isoformat() == registry.date for match in existing)
    declared_target = (payload.get("counts") or {}).get("target_matches")
    if type(declared_target) is int and declared_target > 0:
        target = min(target, declared_target)
    slots = max(0, min(300, target) - count)
    if not slots:
        return stats
    seen_keys = set(registry.data["matches"]) | set(registry.data.get("aliases", {}))
    seen_ids = {(key, str(value)) for entry in registry.data["matches"].values()
                for key, value in entry.get("provider_ids", {}).items() if str(value).strip()}
    accepted = []
    skipped: Counter[str] = Counter()
    for row in rows:
        if len(accepted) >= slots:
            break
        match = _candidate(row, registry.now, registry.date, horizon, generated)
        if match is None:
            skipped["invalid_or_outside_window"] += 1
            continue
        key = match_identity(match)
        ids = set(_source_ids(match).items())
        if key in seen_keys or ids & seen_ids or any(_potential_duplicate(match, other) for other in existing + accepted):
            skipped["duplicate_or_shared_identity"] += 1
            continue
        seen_keys.add(key)
        seen_ids.update(ids)
        accepted.append(match)
    if accepted:
        registry.sync(accepted)
    stats["accepted"] = sum(match_identity(match) in registry.data["matches"] for match in accepted)
    stats["skipped"] = dict(skipped)
    return stats
