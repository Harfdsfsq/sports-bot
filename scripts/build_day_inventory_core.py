"""Build canonical daily inventory from core fixture providers.

Core fixture providers:
- odds_api_io: primary fixture + current odds event ids through existing runner bootstrap;
- bzzoiro: v2 event discovery with source ids and lightweight context hints;
- sstats: Games/list fixture discovery plus lightweight context ids;
- sportlogic: quota-governed fixture discovery and later independent odds source.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections import Counter
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402 - direct script execution requires the repository path above
from app.schemas import Match  # noqa: E402 - direct script execution requires the repository path above
from app.services.api_budget import BudgetedAsyncClient  # noqa: E402 - direct script execution requires the repository path above
from app.services.day_inventory import DayInventoryStore  # noqa: E402 - direct script execution requires the repository path above
from app.services.runner import PredictionRunner  # noqa: E402 - direct script execution requires the repository path above
from app.utils import (  # noqa: E402 - direct script execution requires the repository path above
    canonicalize_league_name,
    canonicalize_team_name,
    is_low_tier_league,
    is_simulated_or_esports_event,
    parse_datetime,
    score_event_match_variants,
)

EXPORT_DIR = Path(".data/exports")
SUMMARY_PATH = EXPORT_DIR / "latest-day-inventory-summary.json"
CORE_REPORT_PATH = EXPORT_DIR / "latest-day-inventory-core-build-report.json"
CROSSWALK_PATH = EXPORT_DIR / "latest-day-inventory-core-crosswalk.json"

CORE_PROVIDERS = ("odds_api_io", "bzzoiro", "sstats", "sportlogic")


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "force"}


def env_int(name: str, default: int) -> int:
    try:
        raw = os.getenv(name)
        return int(float(str(raw))) if raw not in (None, "") else default
    except Exception:
        return default


def app_tz(settings: Settings) -> ZoneInfo | timezone:
    name = str(getattr(settings, "app_timezone", "") or os.getenv("APP_TIMEZONE") or os.getenv("TZ") or "Europe/Moscow")
    try:
        return ZoneInfo(name)
    except Exception:
        return UTC


def target_local_date(settings: Settings) -> str:
    explicit = str(os.getenv("DAY_INVENTORY_TARGET_DATE") or "").strip()
    if explicit:
        return explicit
    return datetime.now(UTC).astimezone(app_tz(settings)).date().isoformat()


def to_utc(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        dt = (
            datetime.fromtimestamp(value, UTC)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 946684800 <= value <= 4102444800
            else parse_datetime(str(value))
        )
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def local_date_for(settings: Settings, dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(app_tz(settings)).date().isoformat()


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def event_id(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    for key in ("id", "Id", "event_id", "gameId", "GameId", "GameID", "game_id", "flashId", "source_event_id"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def iter_dicts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        for key in ("results", "data", "events", "items", "matches", "games"):
            rows = value.get(key)
            if isinstance(rows, list):
                return [x for x in rows if isinstance(x, dict)]
    return []


def nested(row: dict[str, Any], *paths: str) -> Any:
    for path in paths:
        cur: Any = row
        ok = True
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                ok = False
                break
            cur = cur.get(part)
        if ok and cur not in (None, ""):
            return cur
    return None


LOW_QUALITY_TEAM_PATTERNS = [
    r"\bu[- ]?17\b",
    r"\bu[- ]?18\b",
    r"\bu[- ]?19\b",
    r"\bu[- ]?20\b",
    r"\bu[- ]?21\b",
    r"\bu[- ]?23\b",
    r"\bunder[- ]?17\b",
    r"\bunder[- ]?18\b",
    r"\bunder[- ]?19\b",
    r"\bunder[- ]?20\b",
    r"\bunder[- ]?21\b",
    r"\bunder[- ]?23\b",
    r"\breserves?\b",
    r"\breserve team\b",
    r"\byouth\b",
    r"\bacademy\b",
    r"\bwomen(?:s)?\b",
    r"\bii\b",
    r"\biii\b",
    r"\b2nd\b",
    r"\bsecond team\b",
    r"\bb team\b",
    r"\bvtoraya\s+liga\b",
    r"\bsecond\s+league\b",
    r"\bthird\s+league\b",
]


def is_low_quality_team_name(name: str) -> bool:
    text = str(name or "").strip().lower()
    if not text:
        return False
    if re.search(
        r"\b(?:u[- ]?17|u[- ]?18|u[- ]?19|u[- ]?20|u[- ]?21|u[- ]?23|under[- ]?17|under[- ]?18|under[- ]?19|under[- ]?20|under[- ]?21|under[- ]?23|reserves?|youth|academy|development|women(?:s)?|2nd|second team|b team)\b",
        text,
    ):
        return True
    # Many providers encode reserve squads as "Team 2", "Team-2", "Team II" or "Team III".
    # Do this check only on team names, never on league names, so good leagues like LaLiga 2 are not penalized.
    return bool(re.search(r"(?:^|[\s\-_.])(?:2|ii|iii)$", text))


def is_low_quality_inventory_match(league: str, home: str, away: str) -> bool:
    if is_low_tier_league(league):
        return True
    haystack = " ".join([str(league or ""), str(home or ""), str(away or "")]).lower()
    if "unknown" in haystack:
        return True
    if is_low_quality_team_name(home) or is_low_quality_team_name(away):
        return True
    return any(re.search(pattern, haystack) for pattern in LOW_QUALITY_TEAM_PATTERNS)


def make_match(
    *,
    source: str,
    source_event_id: str,
    league_name: str,
    home_team: str,
    away_team: str,
    commence_time: datetime,
    metadata: dict[str, Any] | None = None,
    rejection_counts: dict[str, int] | None = None,
) -> Match | None:
    def reject(reason: str) -> None:
        if rejection_counts is not None:
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    home = clean_text(home_team)
    away = clean_text(away_team)
    league = clean_text(league_name) or "Unknown"
    if not home or not away or not commence_time:
        reject("missing_normalized_fixture_fields")
        return None
    if os.getenv("PUBLICATION_PROFILE") == "daily_quality":
        if "unknown" in league.casefold():
            reject("unknown_league")
            return None
        if is_simulated_or_esports_event(home, away, league):
            reject("simulated_or_esports")
            return None
    if not env_bool("DAY_INVENTORY_ALLOW_LOW_TIER", False) and is_low_quality_inventory_match(league, home, away):
        reject("low_quality_inventory")
        return None
    meta = dict(metadata or {})
    source_ids = dict(meta.get("provider_source_ids") or {})
    if source_event_id:
        source_ids[source] = str(source_event_id)
    meta["provider_source_ids"] = source_ids
    meta.setdefault("sources_seen", source)
    return Match(
        source=source,
        source_event_id=str(source_event_id or ""),
        sport_key="soccer",
        league_name=league,
        home_team=home,
        away_team=away,
        commence_time=commence_time,
        home_team_norm=canonicalize_team_name(home),
        away_team_norm=canonicalize_team_name(away),
        league_key=canonicalize_league_name(league),
        tier="low" if is_low_tier_league(league) else "mid",
        metadata=meta,
    )


async def fetch_odds_api_io(settings: Settings, local_date: str) -> tuple[list[Match], dict[str, Any]]:
    stats: dict[str, Any] = {
        "enabled": True,
        "requests": 0,
        "response_errors": 0,
        "events_fetched": 0,
        "matches_built": 0,
        "matches_for_target_date": 0,
        "source": "runner_bootstrap",
    }
    try:
        os.environ["MATCH_BOOTSTRAP_PROVIDER"] = "odds_api_io"
        if hasattr(settings, "match_bootstrap_provider"):
            settings.match_bootstrap_provider = "odds_api_io"
        runner = PredictionRunner(settings)
        matches, meta = await runner._fetch_matches()  # noqa: SLF001
        deduped = runner._dedupe_matches(matches)  # noqa: SLF001
        provider_stats = dict((meta or {}).get("stats") or {})
        stats.update({k: v for k, v in provider_stats.items() if k not in {"last_body_preview"}})
        rows = []
        for match in deduped:
            if getattr(match, "sport_key", "") != "soccer":
                continue
            if local_date_for(settings, match.commence_time) != local_date:
                continue
            meta2 = dict(match.metadata or {})
            source_ids = dict(meta2.get("provider_source_ids") or {})
            if match.source_event_id:
                source_ids["odds_api_io"] = str(match.source_event_id)
            meta2["provider_source_ids"] = source_ids
            meta2["sources_seen"] = ",".join(
                sorted({"odds_api_io", *(str(meta2.get("sources_seen") or "").split(","))})
            ).strip(",")
            meta2["core_inventory"] = True
            meta2["has_current_odds_provider"] = True
            rows.append(Match(**{**asdict(match), "source": "odds_api_io", "metadata": meta2}))
        stats["matches_built"] = len(deduped)
        stats["matches_for_target_date"] = len(rows)
        return rows, stats
    except Exception as exc:
        stats["response_errors"] = int(stats.get("response_errors") or 0) + 1
        stats["last_error"] = f"{type(exc).__name__}: {exc}"
        return [], stats


def bzzoiro_name(row: dict[str, Any], *paths: str) -> str:
    """Accept only actual provider labels, never numeric IDs or object reprs."""
    for path in paths:
        value = nested(row, path)
        if isinstance(value, str) and value.strip() and not value.strip().isdigit():
            return clean_text(value)
    return ""


_BZZOIRO_LEAGUE_ID_PATHS = ("league", "league.id", "league_id", "competition.id")
_BZZOIRO_LEAGUE_NAME_PATHS = ("league_name", "league.name", "competition.name", "competition", "league")


def _bzzoiro_positive_ids(event: dict[str, Any], *paths: str) -> set[str]:
    ids = set()
    for path in paths:
        value = nested(event, path)
        if type(value) not in (str, int):
            continue
        value = str(value).strip()
        if value.isascii() and value.isdecimal() and int(value) > 0:
            ids.add(value)
    return ids


def _bzzoiro_witness_id(event: dict[str, Any], *paths: str) -> str | None:
    """Return one unambiguous positive provider ID, never infer from a name."""
    ids = _bzzoiro_positive_ids(event, *paths)
    return next(iter(ids)) if len(ids) == 1 else None


def _bzzoiro_explicit_league_labels(event: dict[str, Any]) -> set[str]:
    return {name for path in _BZZOIRO_LEAGUE_NAME_PATHS if (name := bzzoiro_name(event, path))}


def _bzzoiro_aware_kickoff(raw_start: Any) -> bool:
    if type(raw_start) in (int, float):
        return True
    if isinstance(raw_start, str):
        try:
            return datetime.fromisoformat(raw_start.replace("Z", "+00:00")).tzinfo is not None
        except ValueError:
            pass
    return False


def bzzoiro_row_to_match(
    row: dict[str, Any], settings: Settings, *, observed_at: datetime | None = None,
    rejection_counts: dict[str, int] | None = None,
    league_binding: dict[str, str] | None = None,
) -> Match | None:
    is_prediction = isinstance(row.get("event"), dict)
    event = row["event"] if is_prediction else row
    home = bzzoiro_name(
        event, "home_team_name", "home_team.name", "home_team_obj.name",
        "homeTeam.name", "home_name", "home_team", "home", "home_team_obj.short_name",
    )
    away = bzzoiro_name(
        event, "away_team_name", "away_team.name", "away_team_obj.name",
        "awayTeam.name", "away_name", "away_team", "away", "away_team_obj.short_name",
    )
    league = bzzoiro_name(event, *_BZZOIRO_LEAGUE_NAME_PATHS) or "Unknown"
    raw_league = league
    raw_start = nested(event, "event_date", "start_time", "commence_time", "date", "kickoff")
    start = to_utc(raw_start)
    sid = event_id(event, "id", "event_id")
    # A prediction ID cannot identify the fixture. Do not synthesize one.
    # Record one disjoint rejection reason in the original validation order.
    rejection = (
        "missing_or_invalid_kickoff" if start is None else
        "missing_event_id" if not sid else
        "missing_home_name" if not home else
        "missing_away_name" if not away else
        "excluded_status" if str(event.get("status") or "").casefold()
        in {"cancelled", "postponed", "unresolved", "abandoned"} else None
    )
    if rejection is not None:
        if rejection_counts is not None:
            rejection_counts[rejection] = rejection_counts.get(rejection, 0) + 1
        return None
    assert start is not None
    metadata = {
        "bzzoiro_raw_source": "predictions_v2" if is_prediction else "events_v2",
        "provider_source_ids": {"bzzoiro": sid},
        "sources_seen": "bzzoiro",
        "core_inventory": True,
        "bzzoiro_has_prediction": is_prediction,
        "bzzoiro_has_context_hint": True,
    }
    # Retain only fixture identity from actual pre-kickoff response bytes.
    # This is discovery provenance, not context or automatic alias evidence.
    aware_start = _bzzoiro_aware_kickoff(raw_start)
    # Recovery is only for genuinely absent names on events, not explicit
    # conflicting/unknown labels. The binding is from a named prediction
    # fixture in this exact response pass; both observations precede kickoff.
    if (
        league_binding is not None and not is_prediction
        and not _bzzoiro_explicit_league_labels(event)
        and _bzzoiro_witness_id(event, *_BZZOIRO_LEAGUE_ID_PATHS) == league_binding["league_id"]
        and aware_start and observed_at is not None and observed_at.tzinfo is not None
        and observed_at < start and datetime.fromisoformat(league_binding["observed_at_utc"]) < start
        and sid.isascii() and sid.isdecimal() and int(sid) > 0
    ):
        league = league_binding["league"]
        metadata["bzzoiro_league_label_binding"] = dict(league_binding)
    if (
        observed_at is not None and observed_at.tzinfo is not None and observed_at < start
        and aware_start and sid.isascii() and sid.isdecimal() and int(sid) > 0
    ):
        status = event.get("status")
        metadata["bzzoiro_fixture_witness"] = {
            "event_id": sid,
            "source_endpoint": "predictions_v2" if is_prediction else "events_v2",
            "observed_at_utc": observed_at.astimezone(UTC).isoformat(),
            "kickoff_utc": start.isoformat(),
            "raw_kickoff": raw_start,
            "home": home,
            "away": away,
            "league": raw_league if raw_league != "Unknown" else None,
            "provider_status": status if isinstance(status, str) else None,
            "home_team_id": _bzzoiro_witness_id(event, "home_team", "home_team.id", "home_team_id", "home_team_obj.id", "homeTeam.id"),
            "away_team_id": _bzzoiro_witness_id(event, "away_team", "away_team.id", "away_team_id", "away_team_obj.id", "awayTeam.id"),
            "league_id": _bzzoiro_witness_id(event, "league", "league.id", "league_id", "competition.id"),
            "basis": "fixture_discovery_only",
        }
    if any(key in row for key in ("prob_over_25", "expected_home_goals", "expected_away_goals", "prob_btts_yes")):
        metadata["bzzoiro_context_fields"] = True
    # The shared constructor also rejects rows after the provider parser.
    # Count these in the same disjoint receipt; recovered labels still pass
    # every ordinary constructor guard.
    construction_rejections: dict[str, int] = {}
    match = make_match(
        source="bzzoiro",
        source_event_id=sid,
        league_name=league,
        home_team=home,
        away_team=away,
        commence_time=start,
        metadata=metadata,
        rejection_counts=construction_rejections,
    )
    if rejection_counts is not None:
        for reason, count in construction_rejections.items():
            if reason == "unknown_league" and _bzzoiro_witness_id(
                event, "league", "league.id", "league_id", "competition.id"
            ) is not None:
                reason = "unknown_league_with_provider_id"
            rejection_counts[reason] = rejection_counts.get(reason, 0) + count
    return match


def _bzzoiro_same_pass_league_bindings(
    rows: list[tuple[dict[str, Any], datetime, str]], settings: Settings, local_date: str,
) -> dict[str, dict[str, str]]:
    """Only explicit, unambiguous labels from accepted pre-kickoff predictions.

    Every explicit label in this pass can veto a conflicting binding, including
    rows rejected by ordinary inventory filters. No persisted mappings, team
    name inference, additional API calls, or cross-provider identities.
    """
    labels: dict[str, set[str]] = {}
    ambiguous: set[str] = set()
    bindings: dict[str, dict[str, str]] = {}
    for row, observed, endpoint in rows:
        event = row["event"] if endpoint == "predictions_v2" else row
        ids = _bzzoiro_positive_ids(event, *_BZZOIRO_LEAGUE_ID_PATHS)
        names = _bzzoiro_explicit_league_labels(event)
        if len(ids) > 1:
            ambiguous.update(ids)
        for league_id in ids:
            labels.setdefault(league_id, set()).update(names)
        if endpoint != "predictions_v2" or len(ids) != 1 or len(names) != 1:
            continue
        match = bzzoiro_row_to_match(row, settings, observed_at=observed)
        if match is None or local_date_for(settings, match.commence_time) != local_date:
            continue
        witness = match.metadata.get("bzzoiro_fixture_witness")
        if not witness or not witness.get("league") or not witness.get("league_id"):
            continue
        league_id = witness["league_id"]
        binding = {
            "league_id": league_id,
            "league": witness["league"],
            "source_endpoint": "predictions_v2",
            "source_event_id": witness["event_id"],
            "observed_at_utc": witness["observed_at_utc"],
            "basis": "same_pass_explicit_provider_league_id",
        }
        old = bindings.get(league_id)
        if old is None or binding["observed_at_utc"] < old["observed_at_utc"]:
            bindings[league_id] = binding
    return {
        key: value for key, value in bindings.items()
        if key not in ambiguous and labels[key] == {value["league"]}
    }


async def fetch_bzzoiro(settings: Settings, local_date: str) -> tuple[list[Match], dict[str, Any]]:
    stats: dict[str, Any] = {
        "enabled": env_bool("DAY_INVENTORY_ENABLE_BZZOIRO", True),
        "api_key_present": bool(os.getenv("BZZOIRO_API_KEY") or getattr(settings, "bzzoiro_api_key", "")),
        "requests": 0,
        "response_errors": 0,
        "events_fetched": 0,
        "matches_built": 0,
        "matches_for_target_date": 0,
        "endpoints": {},
        # Counts of dictionary rows from the actual response pages, not
        # distinct events. No raw fields or provider IDs leave this diagnostic.
        "fixture_row_accounting": {
            endpoint: {
                "received_rows": 0, "invalid_event_rows": 0,
                "parser_rejections": {}, "other_local_date": 0, "target_date_rows": 0,
            }
            for endpoint in ("events_v2", "predictions_v2")
        },
    }
    if not stats["enabled"] or not stats["api_key_present"]:
        return [], stats
    token = str(os.getenv("BZZOIRO_API_KEY") or getattr(settings, "bzzoiro_api_key", "") or "").strip()
    headers = {"Authorization": f"Token {token}"}
    target = date.fromisoformat(local_date)
    date_from = (target - timedelta(days=env_int("DAY_INVENTORY_BZZOIRO_WINDOW_DAYS", 1))).isoformat()
    date_to = target.isoformat()
    max_requests = env_int("DAY_INVENTORY_BZZOIRO_MAX_REQUESTS", 8)
    rows: list[tuple[dict[str, Any], datetime, str]] = []
    async with BudgetedAsyncClient(
        timeout=float(os.getenv("BZZOIRO_TIMEOUT_SECONDS") or 20.0), headers=headers
    ) as client:
        async def request_page(url: str, params: dict[str, Any]) -> httpx.Response:
            stats["requests"] += 1
            try:
                return await client.get(url, params=params)
            except httpx.TimeoutException as exc:
                # One retry for the entire discovery pass, within the existing
                # request cap and BudgetedAsyncClient quota. Repeat the exact
                # page; do not retry quota/HTTP errors or extend the build deadline.
                if stats.get("timeout_retries", 0) or stats["requests"] >= max_requests:
                    raise
                stats["response_errors"] += 1
                stats["timeout_retries"] = 1
                stats["timeout_retry"] = {
                    "endpoint": url.rstrip("/").rsplit("/", 1)[-1],
                    "offset": params["offset"],
                    "error": type(exc).__name__,
                }
                stats["requests"] += 1
                response = await client.get(url, params=params)
                stats["timeout_retry"]["response_status"] = response.status_code
                return response

        # Cover the full Moscow day, including its previous-UTC-date evening.
        offset = 0
        for _ in range(max(1, max_requests - 4)):
            if stats["requests"] >= max_requests:
                break
            try:
                resp = await request_page(
                    "https://sports.bzzoiro.com/api/v2/events/",
                    {"date_from": date_from, "date_to": date_to, "limit": 200, "offset": offset},
                )
                stats["endpoints"]["events_v2_status"] = resp.status_code
                if resp.status_code != 200:
                    stats["response_errors"] += 1
                    break
                payload = resp.json()
                batch = iter_dicts(payload)
                observed = datetime.now(UTC)
                rows.extend((row, observed, "events_v2") for row in batch)
                stats["fixture_row_accounting"]["events_v2"]["received_rows"] += len(batch)
                stats["endpoints"]["events_v2_rows"] = stats["endpoints"].get("events_v2_rows", 0) + len(batch)
                if not batch or not isinstance(payload, dict) or not payload.get("next"):
                    break
                offset += len(batch)
            except Exception as exc:
                stats["response_errors"] += 1
                stats["events_v2_error"] = type(exc).__name__
                break
        # Legacy /api/predictions/ returned HTTP 410 in production.
        # The v2 prediction endpoint uses a separate UTC date-time window.
        target_start = datetime.combine(target, datetime.min.time(), tzinfo=app_tz(settings))
        target_end = target_start + timedelta(days=1)
        start_utc = target_start.astimezone(UTC).isoformat(timespec="seconds")
        end_utc = target_end.astimezone(UTC).isoformat(timespec="seconds")
        offset = 0
        max_pages = env_int("DAY_INVENTORY_BZZOIRO_MAX_PAGES", 4)
        for page in range(1, max_pages + 1):
            if stats["requests"] >= max_requests:
                break
            try:
                resp = await request_page(
                    "https://sports.bzzoiro.com/api/v2/predictions/",
                    {"date_from": start_utc, "date_to": end_utc, "status": "upcoming", "limit": 200, "offset": offset},
                )
                stats["endpoints"][f"predictions_v2_page_{page}_status"] = resp.status_code
                if resp.status_code != 200:
                    stats["response_errors"] += 1
                    break
                payload = resp.json()
                batch = iter_dicts(payload)
                if not batch:
                    break
                valid = [row for row in batch if isinstance(row.get("event"), dict)]
                accounting = stats["fixture_row_accounting"]["predictions_v2"]
                accounting["received_rows"] += len(batch)
                accounting["invalid_event_rows"] += len(batch) - len(valid)
                stats["endpoints"]["predictions_v2_invalid_event_rows"] = (
                    stats["endpoints"].get("predictions_v2_invalid_event_rows", 0) + len(batch) - len(valid)
                )
                observed = datetime.now(UTC)
                rows.extend((row, observed, "predictions_v2") for row in valid)
                if not isinstance(payload, dict) or not payload.get("next"):
                    break
                offset += len(batch)
            except Exception as exc:
                stats["response_errors"] += 1
                stats["predictions_error"] = type(exc).__name__
                break
    stats["events_fetched"] = len(rows)
    matches: list[Match] = []
    bindings = _bzzoiro_same_pass_league_bindings(rows, settings, local_date)
    recovery = {"unambiguous_league_ids": len(bindings), "target_date_rows_recovered": 0}
    stats["same_pass_league_label_recovery"] = recovery
    # Rejections precede the date gate. Separate their parsed local dates
    # without changing admission or claiming every rejected row is today's.
    rejection_dates: dict[str, dict[str, dict[str, int]]] = {
        endpoint: {bucket: {} for bucket in ("target_date", "other_date", "unparseable_date")}
        for endpoint in ("events_v2", "predictions_v2")
    }
    stats["fixture_rejection_date_accounting"] = rejection_dates
    accepted_ids: dict[str, set[str]] = {endpoint: set() for endpoint in rejection_dates}
    accepted_without_positive_id = dict.fromkeys(rejection_dates, 0)
    recovered_event_ids: set[str] = set()
    for row, observed, endpoint in rows:
        accounting = stats["fixture_row_accounting"][endpoint]
        event = row["event"] if endpoint == "predictions_v2" else row
        raw_start = nested(event, "event_date", "start_time", "commence_time", "date", "kickoff")
        parsed_date = local_date_for(settings, to_utc(raw_start))
        binding = None
        if endpoint == "events_v2":
            league_id = _bzzoiro_witness_id(row, *_BZZOIRO_LEAGUE_ID_PATHS)
            if league_id is not None and parsed_date == local_date:
                binding = bindings.get(league_id)
        row_rejections: dict[str, int] = {}
        match = bzzoiro_row_to_match(
            row, settings, observed_at=observed, rejection_counts=row_rejections,
            league_binding=binding,
        )
        bucket = "target_date" if parsed_date == local_date else ("other_date" if parsed_date else "unparseable_date")
        for reason, count in row_rejections.items():
            previous = accounting["parser_rejections"].get(reason, 0)
            accounting["parser_rejections"][reason] = previous + count
            date_counts = rejection_dates[endpoint][bucket]
            date_counts[reason] = date_counts.get(reason, 0) + count
        if match is None:
            continue
        if local_date_for(settings, match.commence_time) != local_date:
            accounting["other_local_date"] += 1
            continue
        accounting["target_date_rows"] += 1
        sid = _bzzoiro_witness_id(event, "id", "event_id")
        if sid is not None and sid == match.source_event_id:
            accepted_ids[endpoint].add(sid)
        else:
            accepted_without_positive_id[endpoint] += 1
        if "bzzoiro_league_label_binding" in match.metadata:
            recovery["target_date_rows_recovered"] += 1
            if sid is not None and sid == match.source_event_id:
                recovered_event_ids.add(sid)
        matches.append(match)
    stats["matches_built"] = len(matches)
    stats["matches_for_target_date"] = len(matches)
    events_ids = accepted_ids["events_v2"]
    prediction_ids = accepted_ids["predictions_v2"]
    # Count distinct provider IDs, not distinct canonical fixtures. Shared
    # IDs may still be disputed downstream; no raw IDs leave this receipt.
    stats["target_date_provider_id_accounting"] = {
        "events_v2_distinct_positive_ids": len(events_ids),
        "predictions_v2_distinct_positive_ids": len(prediction_ids),
        "distinct_positive_ids": len(events_ids | prediction_ids),
        "shared_positive_ids": len(events_ids & prediction_ids),
        "events_only_positive_ids": len(events_ids - prediction_ids),
        "predictions_only_positive_ids": len(prediction_ids - events_ids),
        "recovered_distinct_positive_ids": len(recovered_event_ids),
        "recovered_without_prediction_positive_ids": len(recovered_event_ids - prediction_ids),
        "accepted_rows_without_unambiguous_positive_id": accepted_without_positive_id,
    }
    return matches, stats


async def fetch_sportlogic(settings: Settings, local_date: str) -> tuple[list[Match], dict[str, Any]]:
    stats: dict[str, Any] = {
        "enabled": env_bool("DAY_INVENTORY_ENABLE_SPORTLOGIC", True),
        "api_key_present": bool(
            os.getenv("SPORTLOGIC_API_KEY")
            or os.getenv("SPORTLOGIC_KEY")
            or os.getenv("SPORTLOGIC_TOKEN")
            or getattr(settings, "sportlogic_api_key", "")
        ),
        "requests": 0,
        "response_errors": 0,
        "matches_built": 0,
        "matches_for_target_date": 0,
        "source": "sportlogic_provider.fetch_matches",
    }
    if not stats["enabled"] or not stats["api_key_present"]:
        return [], stats
    try:
        from app.providers.sportlogic_provider import SportLogicProvider

        provider = SportLogicProvider(settings)
        matches, provider_stats, _preview = await provider.fetch_matches()
        stats.update({k: v for k, v in dict(provider_stats or {}).items() if k not in {"last_body_preview"}})
        rows: list[Match] = []
        for match in matches or []:
            if getattr(match, "sport_key", "") != "soccer":
                continue
            if local_date_for(settings, match.commence_time) != local_date:
                continue
            meta2 = dict(match.metadata or {})
            source_ids = dict(meta2.get("provider_source_ids") or {})
            if match.source_event_id:
                source_ids["sportlogic"] = str(match.source_event_id)
            meta2["provider_source_ids"] = source_ids
            meta2["sources_seen"] = ",".join(
                sorted({"sportlogic", *(str(meta2.get("sources_seen") or "").split(","))})
            ).strip(",")
            meta2["core_inventory"] = True
            meta2["sportlogic_fixture_source"] = True
            rows.append(Match(**{**asdict(match), "source": "sportlogic", "metadata": meta2}))
        stats["matches_built"] = len(matches or [])
        stats["matches_for_target_date"] = len(rows)
        return rows, stats
    except Exception as exc:
        stats["response_errors"] = int(stats.get("response_errors") or 0) + 1
        stats["last_error"] = f"{type(exc).__name__}: {exc}"
        return [], stats


def sstats_team(row: dict[str, Any], side: str) -> str:
    candidates = [
        f"{side}Team.name",
        f"{side}Team.Name",
        f"{side}.name",
        f"{side}_team.name",
        f"{side}Name",
        f"{side}_name",
        f"{side}Team",
        f"{side}",
        "Home" if side == "home" else "Away",
        "team1" if side == "home" else "team2",
        "Team1" if side == "home" else "Team2",
        "teamHome.name" if side == "home" else "teamAway.name",
    ]
    value = nested(row, *candidates)
    if isinstance(value, dict):
        value = value.get("name") or value.get("title")
    if not value and isinstance(row.get("teams"), list) and len(row["teams"]) >= 2:
        idx = 0 if side == "home" else 1
        team = row["teams"][idx] if isinstance(row["teams"][idx], dict) else {}
        value = team.get("name") or team.get("Name") or team.get("title")
    return clean_text(value)


def sstats_row_to_match(row: dict[str, Any], settings: Settings) -> Match | None:
    home = sstats_team(row, "home") or clean_text(row.get("homeTeamName"))
    away = sstats_team(row, "away") or clean_text(row.get("awayTeamName"))
    league = (
        nested(
            row,
            "season.league.name",
            "league.name",
            "league.Name",
            "competition.name",
            "tournament.name",
            "leagueName",
            "LeagueName",
            "competitionName",
            "league",
            "League",
            "country",
        )
        or "Unknown"
    )
    start = to_utc(
        nested(
            row,
            "dateUtc",
            "dateTime",
            "DateTime",
            "startTime",
            "StartTime",
            "GameStart",
            "MatchDate",
            "start_time",
            "utcDate",
            "kickoff",
            "Kickoff",
            "date",
            "Date",
            "gameTime",
            "GameTime",
            "gameDate",
        )
    )
    if start is None:
        return None
    sid = event_id(row, "id", "gameId", "game_id", "flashId")
    metadata = {
        "provider_source_ids": {"sstats": sid} if sid else {},
        "sources_seen": "sstats",
        "core_inventory": True,
        "sstats_has_context_hint": True,
        "sstats_status": str(row.get("status") or ""),
    }
    if sid.isdecimal() and int(sid) > 0:
        # Preserve raw team IDs from this exact future fixture, not a context flag.
        metadata["sstats_fixture"] = {
            k: row[k] for k in ("id", "date", "dateUtc", "homeTeam", "awayTeam", "season") if k in row
        }
    if any(k in row for k in ("xg", "homeXg", "awayXg", "homeRating", "awayRating")):
        metadata["sstats_context_fields"] = True
    return make_match(
        source="sstats",
        source_event_id=sid,
        league_name=str(league or "Unknown"),
        home_team=home,
        away_team=away,
        commence_time=start,
        metadata=metadata,
    )


async def fetch_sstats(settings: Settings, local_date: str) -> tuple[list[Match], dict[str, Any]]:
    stats: dict[str, Any] = {
        "enabled": env_bool("DAY_INVENTORY_ENABLE_SSTATS", True),
        "api_key_present": bool(os.getenv("SSTATS_API_KEY") or getattr(settings, "sstats_api_key", "")),
        "requests": 0,
        "response_errors": 0,
        "rows_fetched": 0,
        "matches_built": 0,
        "matches_for_target_date": 0,
        "http_statuses": [],
        "endpoint": "Games/list",
    }
    if not stats["enabled"] or not stats["api_key_present"]:
        return [], stats
    key = str(os.getenv("SSTATS_API_KEY") or getattr(settings, "sstats_api_key", "") or "").strip()
    limit = env_int("DAY_INVENTORY_SSTATS_LIMIT", 1000)
    max_requests = env_int("DAY_INVENTORY_SSTATS_MAX_REQUESTS", 3)
    rows: list[dict[str, Any]] = []
    page_signatures = set()
    stats["pagination_complete"] = False
    timeout = float(os.getenv("SSTATS_TIMEOUT_SECONDS") or 25.0)
    headers = {"User-Agent": "HARIZON-day-inventory-sstats/1.0", "Accept": "application/json,text/plain,*/*"}
    async with BudgetedAsyncClient(
        timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)), follow_redirects=True, headers=headers
    ) as client:
        offset = 0
        retried_offsets: set[int] = set()
        while stats["requests"] < max_requests:
            # Query the UTC dates intersecting the Moscow day, then filter locally.
            day_start = datetime.fromisoformat(local_date).replace(tzinfo=app_tz(settings))
            day_end = day_start + timedelta(days=1)
            params: dict[str, Any] = {
                "from": day_start.isoformat(),
                "to": day_end.isoformat(),
                "limit": limit,
                "offset": offset,
                "apikey": key,
            }
            try:
                stats["requests"] += 1
                resp = await client.get("https://api.sstats.net/Games/list", params=params)
                stats["http_statuses"].append(resp.status_code)
                if resp.status_code != 200:
                    stats["response_errors"] += 1
                    stats["last_body_preview"] = resp.text[:800]
                    break
                payload = resp.json()
                batch = iter_dicts(payload)
                if not batch:
                    stats["pagination_complete"] = True
                    stats["pagination_stop"] = "empty_page"
                    break
                signature = json.dumps(batch, sort_keys=True, default=str)
                if signature in page_signatures:
                    stats["pagination_stop"] = "repeated_page"
                    break
                page_signatures.add(signature)
                rows.extend(batch)
                # A server may cap the requested page size. A short page alone
                # does not prove there are no more rows; advance by received rows.
                offset += len(batch)
            except httpx.TimeoutException as exc:
                stats["response_errors"] += 1
                stats["last_error"] = type(exc).__name__
                if offset not in retried_offsets and stats["requests"] < max_requests:
                    retried_offsets.add(offset)
                    stats["timeout_retries"] = len(retried_offsets)
                    continue
                stats["pagination_stop"] = "timeout"
                break
            except Exception as exc:
                stats["response_errors"] += 1
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
                break
    stats.setdefault("pagination_stop", "request_limit" if stats["requests"] >= max_requests else "provider_error")
    stats["rows_fetched"] = len(rows)
    matches: list[Match] = []
    seen_keys: set[str] = set()
    for row in rows:
        match = sstats_row_to_match(row, settings)
        if match is not None and local_date_for(settings, match.commence_time) == local_date:
            key = match.source_event_id or match.match_key
            if key not in seen_keys:
                seen_keys.add(key)
                matches.append(match)
    stats["matches_built"] = len(matches)
    stats["matches_for_target_date"] = len(matches)
    return matches, stats


def merge_matches(
    matches_by_provider: dict[str, list[Match]], settings: Settings
) -> tuple[list[Match], dict[str, Any]]:
    canonical: dict[str, Match] = {}
    quality: dict[str, dict[str, Any]] = {}
    crosswalk: dict[str, Any] = {
        "matched_rows": [],
        "unmatched_rows": [],
        "provider_rows": {k: len(v) for k, v in matches_by_provider.items()},
    }

    # Seed with odds_api_io first because it has current line ids.
    ordered = ["odds_api_io", "bzzoiro", "sstats", "sportlogic"]
    for provider in ordered:
        for match in matches_by_provider.get(provider, []):
            best_key: str | None = None
            best_score = 0.0
            best_quality = None
            for key, existing in canonical.items():
                try:
                    score, q, _, _ = score_event_match_variants(
                        sport="soccer",
                        match_home=existing.home_team,
                        match_away=existing.away_team,
                        match_start=existing.commence_time,
                        match_league=existing.league_name,
                        event_home_candidates=[match.home_team, match.home_team_norm],
                        event_away_candidates=[match.away_team, match.away_team_norm],
                        event_start=match.commence_time,
                        event_league=match.league_name,
                        exact_tolerance_hours=8,
                        fuzzy_tolerance_hours=18,
                    )
                except Exception:
                    score, q = 0.0, None
                if score > best_score:
                    best_score, best_quality, best_key = score, q, key
            threshold = 66.0 if best_quality != "fuzzy" else 76.0
            if best_key is None or best_score < threshold:
                canonical[match.match_key] = match
                quality[match.match_key] = {
                    "providers": {provider},
                    "scores": [],
                    "coverage_hints": dict(match.metadata or {}),
                }
                crosswalk["unmatched_rows"].append(
                    {
                        "provider": provider,
                        "match_key": match.match_key,
                        "home": match.home_team,
                        "away": match.away_team,
                        "reason": "new_canonical",
                    }
                )
                continue

            existing = canonical[best_key]
            meta = dict(existing.metadata or {})
            incoming = dict(match.metadata or {})
            source_ids = dict(meta.get("provider_source_ids") or {})
            source_ids.update(incoming.get("provider_source_ids") or {})
            if match.source_event_id:
                source_ids[provider] = str(match.source_event_id)
            sources_seen = {x for x in str(meta.get("sources_seen") or existing.source).split(",") if x}
            sources_seen.add(provider)
            meta.update(incoming)
            meta["provider_source_ids"] = source_ids
            meta["sources_seen"] = ",".join(sorted(sources_seen))
            meta["core_inventory"] = True
            canonical[best_key] = Match(**{**asdict(existing), "metadata": meta})
            quality.setdefault(best_key, {"providers": set(), "scores": [], "coverage_hints": {}})
            quality[best_key]["providers"].add(provider)
            quality[best_key]["scores"].append(round(best_score, 2))
            crosswalk["matched_rows"].append(
                {
                    "provider": provider,
                    "provider_match_key": match.match_key,
                    "canonical_match_key": best_key,
                    "score": round(best_score, 2),
                    "quality": best_quality,
                }
            )

    return list(canonical.values()), crosswalk


def priority_score(match: Match, now_utc: datetime) -> float:
    meta = dict(match.metadata or {})
    source_ids = dict(meta.get("provider_source_ids") or {})
    sources = {x for x in str(meta.get("sources_seen") or match.source).split(",") if x}
    sources.update(source_ids.keys())
    hours = (match.commence_time.astimezone(UTC) - now_utc).total_seconds() / 3600.0
    score = 0.0
    if 0 <= hours <= 4:
        score += 130
    elif 4 < hours <= 8:
        score += 115
    elif 8 < hours <= 12:
        score += 100
    elif 12 < hours <= 24:
        score += 80
    else:
        score += 40
    score += min(50, len(sources) * 18)
    if "odds_api_io" in sources:
        score += 30
    if "bzzoiro" in sources:
        score += 18
    if "sstats" in sources:
        score += 18
    if "sportlogic" in sources:
        score += 18
    if meta.get("bzzoiro_has_context_hint") or meta.get("sportlogic_context") or meta.get("sstats_has_context_hint"):
        score += 10
    league = str(match.league_name or "").lower()
    if any(
        term in league
        for term in (
            "premier",
            "serie a",
            "la liga",
            "bundesliga",
            "ligue 1",
            "eredivisie",
            "mls",
            "championship",
            "k league",
            "j1",
        )
    ):
        score += 12
    if str(match.tier).lower() == "low" or is_low_quality_inventory_match(
        match.league_name, match.home_team, match.away_team
    ):
        score -= 80
    return round(max(0.0, score), 3)


def top_cut(matches: list[Match], max_matches: int) -> list[Match]:
    now = datetime.now(UTC)
    unique = {m.match_key: m for m in matches}
    rows = sorted(
        unique.values(),
        key=lambda m: (-priority_score(m, now), m.commence_time.isoformat(), m.league_name, m.home_team),
    )
    return rows[:max_matches]


def enrich_payload_coverage(payload: dict[str, Any]) -> dict[str, Any]:
    matches = payload.get("matches") if isinstance(payload.get("matches"), list) else []
    counts: Counter[str] = Counter({"matches_ready_for_publish": 0})
    for row in matches:
        if not isinstance(row, dict):
            continue
        sources = set(row.get("sources_seen") if isinstance(row.get("sources_seen"), list) else [])
        if isinstance(row.get("source_ids"), dict):
            sources.update(str(k) for k in row["source_ids"])
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        coverage = dict(row.get("coverage") or {})
        has_odds = bool({"odds_api_io", "sportlogic"} & sources) or bool(meta.get("has_current_odds_provider"))
        has_context = bool({"bzzoiro", "sstats"} & sources) or bool(
            meta.get("bzzoiro_has_context_hint") or meta.get("sstats_has_context_hint")
        )
        has_xg = bool(meta.get("bzzoiro_context_fields") or meta.get("sstats_context_fields"))
        has_form = "sstats" in sources
        coverage.update(
            {
                "fixture_core": True,
                "odds": has_odds,
                "context": has_context,
                "xg": has_xg,
                "form": has_form,
                "ready_for_model": has_odds and has_context,
                "ready_for_publish": False,
            }
        )
        row["coverage"] = coverage
        row["priority"] = max(
            as_float(row.get("priority")),
            float(len(sources) * 20 + (30 if has_odds else 0) + (20 if has_context else 0)),
        )
        counts["matches_with_odds"] += int(has_odds)
        counts["matches_with_context"] += int(has_context)
        counts["matches_with_xg"] += int(has_xg)
        counts["matches_with_form"] += int(has_form)
        counts["matches_ready_for_model"] += int(has_odds and has_context)
        if len(sources & set(CORE_PROVIDERS)) >= 2:
            counts["matches_with_2plus_core_fixture_sources"] += 1
        if len(sources & set(CORE_PROVIDERS)) >= 3:
            counts["matches_with_3_core_fixture_sources"] += 1
    payload.setdefault("counts", {}).update({k: int(v) for k, v in counts.items()})
    payload["matches"] = matches
    return payload


def as_float(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


async def main_async() -> int:
    settings = Settings()
    local_date = target_local_date(settings)
    max_matches = env_int("DAY_INVENTORY_MAX_MATCHES", 300)
    store = DayInventoryStore(timezone_name=str(getattr(settings, "app_timezone", "Europe/Moscow") or "Europe/Moscow"))

    results = await asyncio.gather(
        fetch_odds_api_io(settings, local_date),
        fetch_bzzoiro(settings, local_date),
        fetch_sstats(settings, local_date),
        fetch_sportlogic(settings, local_date),
        return_exceptions=True,
    )
    names = list(CORE_PROVIDERS)
    matches_by_provider: dict[str, list[Match]] = {}
    source_meta: dict[str, Any] = {
        "mode": "core_fixture_discovery_top300",
        "providers": list(CORE_PROVIDERS),
        "attempts": {},
    }
    for name, result in zip(names, results, strict=False):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            matches_by_provider[name] = []
            source_meta["attempts"][name] = {
                "stats": {"enabled": True, "response_errors": 1, "last_error": f"{type(result).__name__}: {result}"}
            }
        else:
            matches, stats = result
            matches_by_provider[name] = matches
            source_meta["attempts"][name] = {"stats": stats}

    merged, crosswalk = merge_matches(matches_by_provider, settings)
    selected = top_cut(merged, max_matches)
    existing = {} if env_bool("DAY_INVENTORY_REBUILD_FROM_SCRATCH", False) else store.load_inventory(local_date)
    payload = store.build_payload(local_date=local_date, matches=selected, source_meta=source_meta, existing=existing)
    payload = enrich_payload_coverage(payload)
    from app.services.inventory_discovery_reserve import RESERVE_LIMIT, build_reserve

    # Keep a bounded, separate pool from the same discovery response. No new
    # provider request, and none of these rows are counted before admission.
    payload["discovery_reserve"] = build_reserve(
        top_cut(merged, max_matches + RESERVE_LIMIT), selected, local_date, datetime.now(UTC)
    )
    payload["counts"]["discovery_reserve_rows"] = len(payload["discovery_reserve"]["matches"])
    payload["daily_inventory_revision"] = 4
    payload.setdefault("counts", {})["matches_after_top_cut"] = len(selected)
    payload["counts"]["target_matches"] = max_matches
    payload["counts"]["target_shortfall"] = max(0, max_matches - len(selected))
    payload["counts"]["target_full"] = len(selected) >= max_matches
    # Fresh selection and accumulated discovery cards are different populations.
    # Neither is a verified count of unique fixtures or publishable predictions.
    payload["counts"]["fresh_selection_target_shortfall"] = max(0, max_matches - len(selected))
    payload["counts"]["persisted_inventory_card_shortfall"] = max(0, max_matches - len(payload["matches"]))
    payload["counts"]["matches_raw_before_merge"] = sum(len(v) for v in matches_by_provider.values())
    payload["counts"]["matches_after_core_merge"] = len(merged)
    payload["core_crosswalk"] = {
        "provider_rows": crosswalk.get("provider_rows"),
        "matched_rows_count": len(crosswalk.get("matched_rows") or []),
        "unmatched_rows_count": len(crosswalk.get("unmatched_rows") or []),
    }
    paths = store.save_inventory(payload)

    report = {
        "date_local": local_date,
        "build_status": "ok",
        "mode": "core_fixture_discovery_top300",
        "max_matches": max_matches,
        "target_matches": max_matches,
        "target_shortfall": max(0, max_matches - len(selected)),
        "target_full": len(selected) >= max_matches,
        "target_shortfall_basis": "fresh_selection_cards",
        "persisted_inventory_card_shortfall": payload["counts"]["persisted_inventory_card_shortfall"],
        "inventory_policy": "merge-only top-300 core fixture inventory from odds-api.io, Bzzoiro, SStats and quota-governed SportLogic; deep detail endpoints remain runtime shortlist enrichment",
        "providers": {name: dict(source_meta["attempts"].get(name, {}).get("stats") or {}) for name in CORE_PROVIDERS},
        "counts": dict(payload.get("counts") or {}),
        "source_match_counts": dict(payload.get("source_match_counts") or {}),
        "all_source_match_counts": dict(payload.get("all_source_match_counts") or {}),
        "saved_paths": paths,
        "created_at_utc": datetime.now(UTC).isoformat(),
    }
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    CORE_REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    CROSSWALK_PATH.write_text(
        json.dumps(crosswalk, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def main() -> int:
    timeout = env_int("DAY_INVENTORY_BUILD_TIMEOUT_SECONDS", 900)
    try:
        return asyncio.run(asyncio.wait_for(main_async(), timeout=timeout))
    except TimeoutError:
        payload = {
            "build_status": "timeout_guarded",
            "error": f"timeout_after_{timeout}s",
            "created_at_utc": datetime.now(UTC).isoformat(),
        }
        SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
        SUMMARY_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
