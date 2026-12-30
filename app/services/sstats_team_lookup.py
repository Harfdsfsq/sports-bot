"""Country-scoped exact team catalogue discovery; a team ID is not context."""

from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.services.api_budget import BudgetedAsyncClient
from app.services.daily_match_registry import parse_time, read_json, write_json
from app.services.fixture_identity import (
    history_team_name,
    reviewed_team_alias_match,
    same_history_team_identity,
    squad_identity,
)
from app.utils import canonicalize_league_name, canonicalize_team_name

COUNTRIES = {
    "india": "IN", "thailand": "TH", "myanmar": "MM", "montenegro": "ME",
    "ethiopia": "ET", "turkmenistan": "TM", "singapore": "SG", "vietnam": "VN",
    "ukraine": "UA", "germany": "DE", "brazil": "BR", "colombia": "CO",
    "mexico": "MX", "usa": "US", "united states": "US", "el salvador": "SV",
    "panama": "PA", "suriname": "SR", "algeria": "DZ", "congo dr": "CD",
    "dr congo": "CD", "republic of korea": "KR", "south korea": "KR",
    # Country codes witnessed in SStats fixture league.country fields.
    "cambodia": "KH", "malaysia": "MY", "egypt": "EG", "jordan": "JO",
    "iraq": "IQ", "cameroon": "CM", "spain": "ES", "israel": "IL", "morocco": "MA",
}


def country_for(match):
    league = canonicalize_league_name(match.league_name)
    for name in sorted(COUNTRIES, key=len, reverse=True):
        if league == name or league.startswith(name + " "):
            return COUNTRIES[name]
    return None


def verified_lookup(match, side, receipt):
    country = country_for(match)
    if not country or not isinstance(receipt, dict) or receipt.get("country") != country:
        return False
    team = receipt.get("team") or {}
    if not isinstance(team, dict) or not isinstance(team.get("country"), dict):
        return False
    return (receipt.get("unique_exact") is True and str(team.get("id", "")).isdecimal()
            and int(team["id"]) > 0 and (team.get("country") or {}).get("code") == receipt.get("country")
            and catalogue_name_matches(history_team_name(match, side), team.get("name")))


def catalogue_name_matches(target, name):
    return (bool(name) and bool(canonicalize_team_name(target)) and squad_identity(target) == squad_identity(name)
            and (canonicalize_team_name(target) == canonicalize_team_name(name)
                 or reviewed_team_alias_match(target, name)))


def catalogue_count(value):
    """SStats OpenAPI ApiResponseOfArrayOfApiSaTeam permits int32 or string."""
    if type(value) is int:
        return value if 0 <= value <= 2147483647 else None
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,9})", value):
        parsed = int(value)
        return parsed if parsed <= 2147483647 else None
    return None


def catalogue_complete_page(payload):
    """No partial page, missing count or malformed row can assert uniqueness."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return [], "invalid_data_shape"
    rows = payload["data"]
    if any(not isinstance(row, dict) for row in rows):
        return [], "invalid_data_row"
    total = catalogue_count(payload.get("TotalCount"))
    if total is None:
        return [], "total_count_missing_or_invalid"
    if total != len(rows):
        return [], "total_count_mismatch"
    # Optional pagination fields must agree when the provider supplies them.
    for field, expected in (("offset", 0), ("count", len(rows))):
        if payload.get(field) is not None and catalogue_count(payload[field]) != expected:
            return [], "pagination_metadata_mismatch"
    return rows, None


def catalogue_outcome(report, reason):
    outcomes = report.setdefault("response_outcomes", {})
    outcomes[reason] = outcomes.get(reason, 0) + 1


async def discover(provider, matches, bindings, stats):
    report = stats["team_catalogue"] = {"requests": 0, "cache_hits": 0, "bound": 0, "ambiguous": 0}
    found, provenance = {}, {}
    start_requests = int(stats.get("requests", 0))
    ceiling = start_requests + 6
    matches = [m for m in matches if country_for(m) and any(
        not any(same_history_team_identity(history_team_name(m, side), [n]) for n in bindings.values())
        for side in ("home", "away"))]
    if not matches:
        return found, provenance
    try:
        async with asyncio.timeout(18):
            async with BudgetedAsyncClient(timeout=4) as client:
                for match in matches:
                    country = country_for(match)
                    if not country:
                        continue
                    for side in ("home", "away"):
                        name = history_team_name(match, side)
                        if any(same_history_team_identity(name, [n]) for n in [*bindings.values(), *found.values()]):
                            continue
                        digest = hashlib.sha256((country + "|" + name).encode()).hexdigest()[:24]
                        path = Path(".data/provider_cache") / ("sstats-team-catalogue-v1-" + digest + ".json")
                        saved = read_json(path, {})
                        saved = saved if isinstance(saved, dict) else {}
                        observed = parse_time(saved.get("observed_at"))
                        receipt = saved.get("receipt")
                        if observed and timedelta(0) <= datetime.now(UTC) - observed < timedelta(hours=6) and saved.get("negative"):
                            report["negative_cache_hits"] = report.get("negative_cache_hits", 0) + 1
                            reason = saved.get("negative_reason")
                            known = ("invalid_data_shape", "invalid_data_row", "total_count_missing_or_invalid",
                                     "total_count_mismatch", "pagination_metadata_mismatch",
                                     "no_exact_team", "multiple_exact_ids")
                            bucket = reason if isinstance(reason, str) and reason in known else "legacy_unknown"
                            cache_outcomes = report.setdefault("negative_cache_outcomes", {})
                            cache_outcomes[bucket] = cache_outcomes.get(bucket, 0) + 1
                            continue
                        if observed and timedelta(0) <= datetime.now(UTC) - observed < timedelta(days=7) and verified_lookup(match, side, receipt):
                            report["cache_hits"] += 1
                        else:
                            if int(stats.get("requests", 0)) >= ceiling or provider._http_budget_exhausted(stats):
                                continue
                            response = await provider._request_with_retries(client, "https://api.sstats.net/Teams/list", params={
                                "Name": name, "Country": country, "Offset": 0, "Limit": 100,
                                "apikey": provider.settings.sstats_api_key,
                            }, stats=stats, request_ceiling=ceiling)
                            if response is None:
                                return found, provenance
                            payload = response.json()
                            rows, page_error = catalogue_complete_page(payload)
                            exact = {str(r.get("id")): r for r in rows
                                     if isinstance(r.get("country"), dict) and r["country"].get("code") == country
                                     and catalogue_name_matches(name, r.get("name"))}
                            if page_error or len(exact) != 1:
                                reason = page_error or ("no_exact_team" if not exact else "multiple_exact_ids")
                                catalogue_outcome(report, reason)
                                report["ambiguous"] += 1
                                write_json(path, {"observed_at": datetime.now(UTC).isoformat(), "negative": True,
                                                  "negative_reason": reason})
                                continue
                            receipt = {"country": country, "unique_exact": True, "team": next(iter(exact.values()))}
                            if not verified_lookup(match, side, receipt):
                                catalogue_outcome(report, "invalid_unique_receipt")
                                continue
                            catalogue_outcome(report, "complete_unique_exact")
                            write_json(path, {"observed_at": datetime.now(UTC).isoformat(), "receipt": receipt})
                        sid = str(receipt["team"]["id"])
                        if sid in bindings or sid in found:
                            continue
                        found[sid] = name
                        provenance.setdefault(match.match_key, {})[side] = receipt
                        report["bound"] += 1
    except (TimeoutError, OSError, ValueError, TypeError, KeyError):
        report["partial_or_unavailable"] = True
    finally:
        report["requests"] = max(0, int(stats.get("requests", 0)) - start_requests)
    return found, provenance
