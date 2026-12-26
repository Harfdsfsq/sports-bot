"""Read-only review of shared fixture IDs in one completed run artifact.

This command reports source receipts, not aliases or merge decisions. Even
complete receipts require review of competition equivalence and scope.
It never calls providers, edits the registry, or transfers evidence.
"""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime

from app.services.fixture_identity import squad_identity


def _time(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def _positive_id(value):
    if type(value) not in (str, int):
        return None
    value = str(value)
    return value if value.isascii() and value.isdecimal() and int(value) > 0 else None


def _mapping(receipt, field):
    mappings = receipt.get(field) if isinstance(receipt, dict) else None
    values = mappings.get("sstats") if isinstance(mappings, dict) else None
    if not isinstance(values, list) or len(values) != 1:
        return None
    return _positive_id(values[0])


def _country(value):
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", str(value or "")).encode(
        "ascii", "ignore").decode().lower()).strip()


def _receipt(row, match_id, event_id, receipts, as_of):
    receipt = receipts.get(match_id)
    if not isinstance(receipt, dict):
        return None
    match = row["match"]
    kickoff = _time(match["commence_time"])
    observed = _time(receipt.get("observed_at_utc"))
    if (
        not kickoff or not observed or not as_of or observed > as_of or observed >= kickoff
        or receipt.get("match_id") != match_id
        or _positive_id(receipt.get("provider_event_id")) != event_id
        or _positive_id(row.get("provider_ids", {}).get("sstats_pari")) != event_id
        or receipt.get("registry_home") != match["home_team"]
        or receipt.get("registry_away") != match["away_team"]
        or _time(receipt.get("registry_kickoff_utc")) != kickoff
        or _time(receipt.get("provider_kickoff_utc")) != kickoff
        or receipt.get("provider_status") not in {"NotStarted", "WillStartSoon"}
    ):
        return None
    return receipt


def _sstats(row, kickoff):
    match = row["match"]
    raw = match["metadata"].get("sstats_fixture") or {}
    event = _positive_id(raw.get("id"))
    league = (raw.get("season") or {}).get("league") or {}
    country = league.get("country") or {}
    home, away = raw.get("homeTeam") or {}, raw.get("awayTeam") or {}
    team_ids = [_positive_id(team.get("id")) for team in (home, away)]
    if (
        not event or event != _positive_id(row["provider_ids"].get("sstats"))
        or _time(raw.get("date")) != kickoff or raw.get("dateUtc") != int(kickoff.timestamp())
        or not all(team_ids) or team_ids[0] == team_ids[1]
        or home.get("name") != match["home_team"] or away.get("name") != match["away_team"]
        or not country.get("code") or not country.get("name") or not league.get("name")
    ):
        return None
    return {"event_id": event, "teams": team_ids, "country": country["code"],
            "country_name": country["name"], "league": league["name"]}


def _odds(row, kickoff):
    match = row["match"]
    raw = match["metadata"].get("raw_event") or {}
    event = _positive_id(raw.get("id"))
    league = (raw.get("league") or {}).get("name") or ""
    if (
        not event or event != _positive_id(row["provider_ids"].get("odds_api_io"))
        or _time(raw.get("date")) != kickoff
        or raw.get("home") != match["home_team"] or raw.get("away") != match["away_team"]
        or (raw.get("sport") or {}).get("slug") != "football" or " - " not in league
        or league != match["league_name"]
    ):
        return None
    return {"event_id": event, "league": league}


def classify_group(group, registry, receipts, as_of):
    """Report exact receipt support or first blocking reason, never merge."""
    event_id = _positive_id(group.get("provider_event_id"))
    cards = group.get("matches") or []
    result = {"provider": group.get("provider"), "provider_event_id": event_id,
              "automatic_merge": False, "matches": cards, "valid_bindings": 0}
    if group.get("provider") != "sstats_pari" or not event_id:
        return {**result, "reason": "unsupported_provider"}
    keys = [card.get("match_id") for card in cards]
    if len(keys) != 2 or len(set(keys)) != 2:
        return {**result, "reason": "not_two_distinct_cards"}
    rows = [registry.get("matches", {}).get(key) for key in keys]
    if not all(rows):
        return {**result, "reason": "missing_registry_card"}
    for row, card in zip(rows, cards, strict=True):
        match = row["match"]
        if (match["home_team"] != card.get("home") or match["away_team"] != card.get("away")
                or _time(match["commence_time"]) != _time(card.get("kickoff_utc"))
                or match.get("sport_key") != "soccer"):
            return {**result, "reason": "registry_card_mismatch"}
    witnesses = [_receipt(row, key, event_id, receipts, as_of) for row, key in zip(rows, keys, strict=True)]
    result["valid_bindings"] = sum(witness is not None for witness in witnesses)
    if result["valid_bindings"] != 2:
        return {**result, "reason": "missing_or_invalid_binding"}
    first, second = [row["match"] for row in rows]
    kickoff = _time(first["commence_time"])
    if not kickoff or kickoff != _time(second["commence_time"]):
        return {**result, "reason": "kickoff_mismatch"}
    if any(squad_identity(first[side]) != squad_identity(second[side]) for side in ("home_team", "away_team")):
        return {**result, "reason": "squad_mismatch"}
    sources = []
    for left, right in ((rows[0], rows[1]), (rows[1], rows[0])):
        sstats, odds = _sstats(left, kickoff), _odds(right, kickoff)
        if sstats and odds:
            sources.append((sstats, odds))
    if len(sources) != 1:
        return {**result, "reason": "missing_or_ambiguous_raw_sources"}
    sstats, odds = sources[0]
    if _country(sstats["country_name"]) != _country(odds["league"].split(" - ", 1)[0]):
        return {**result, "reason": "country_mismatch"}
    if any(_mapping(witness, "provider_game_mappings") != sstats["event_id"] for witness in witnesses):
        return {**result, "reason": "missing_or_conflicting_game_mapping"}
    if any([_mapping(witness.get("provider_" + side), "mappings") for side in ("home", "away")] != sstats["teams"]
           for witness in witnesses):
        return {**result, "reason": "missing_or_conflicting_ordered_team_mapping"}
    # If both cards have other source IDs, conflicts must not be hidden.
    a, b = [row["provider_ids"] for row in rows]
    if any(str(a[key]) != str(b[key]) for key in a.keys() & b.keys()):
        return {**result, "reason": "conflicting_shared_source_ids"}
    return {**result, "reason": "crosswalk_evidence_complete_manual_league_review",
            "sstats": sstats, "odds_api_io": odds, "kickoff_utc": kickoff.isoformat(),
            "observed_at_utc": [witness["observed_at_utc"] for witness in witnesses],
            "registry_leagues": [first["league_name"], second["league_name"]]}


def review_archive(path, run_id):
    with zipfile.ZipFile(path) as archive:
        def load(name):
            return json.loads(archive.read(".data/" + name))
        plan = load("exports/latest-daily-provider-plan.json")
        review = load("exports/latest-coverage-identity-review.json")
        registry = load("daily_quality/registry.json")
    if str(plan.get("run_id")) != str(run_id):
        raise ValueError("provider plan does not belong to requested run")
    if plan.get("date_local") != registry.get("date_local"):
        raise ValueError("registry and plan date mismatch")
    as_of = _time(review.get("created_at_utc"))
    if not as_of:
        raise ValueError("identity review missing aware as-of timestamp")
    groups = [classify_group(group, registry, plan.get("pari_verified_bindings") or {}, as_of)
              for group in review["shared_provider_ids"]]
    return {"run_id": str(run_id), "as_of_utc": as_of.isoformat(), "automatic_merge": False,
            "counts": dict(Counter(group["reason"] for group in groups)), "groups": groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--run-id", required=True, help="exact source GitHub Actions run ID")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive, args.run_id), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
