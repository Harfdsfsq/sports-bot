from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx

from app.config import Settings
from app.schemas import MarketFamily, Match, Offer
from app.services.api_budget import BudgetedAsyncClient
from app.services.market_period import is_full_match_market
from app.utils import (
    is_simulated_or_esports_event,
    normalize_bookmaker_name,
    parse_datetime,
    score_event_match,
)


class OddsApiIoProvider:
    ACCOUNT_BOOKMAKER_ALLOWLIST = {
        "account1": ("Bet365", "Unibet"),
        "account2": ("Betfair Exchange", "Sbobet"),
    }

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = "https://api.odds-api.io/v3"
        self._bootstrap_events_cache: list[dict[str, Any]] = []
        self.max_http_requests = max(0, int(getattr(settings, "odds_api_io_per_run_max", 8) or 0))
        self._requests_used = 0
        self._account_request_limits = {
            "account1": max(0, int(float(os.getenv("ODDS_API_IO_ACCOUNT1_PER_RUN_MAX") or 0))),
            "account2": max(0, int(float(os.getenv("ODDS_API_IO_ACCOUNT2_PER_RUN_MAX") or 0))),
        }
        self._account_requests_used: dict[str, int] = defaultdict(int)

    def _account_quota_path(self) -> Path:
        raw = str(os.getenv("ODDS_API_IO_ACCOUNT_QUOTA_STATE_PATH") or "").strip()
        if raw:
            return Path(raw)
        return Path(".data/odds_api_io_account_quota_state.json")

    def _account_quota_enabled(self) -> bool:
        raw = str(os.getenv("ODDS_API_IO_ACCOUNT_QUOTA_ENABLED", "true")).strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _account_quota_limit(self, account_name: str, scope: str) -> int:
        suffix = "HOURLY_LIMIT" if scope == "hour" else "DAILY_LIMIT"
        default = 100 if scope == "hour" else 500
        account_key = str(account_name or "").upper()
        env_names = (
            f"ODDS_API_IO_{account_key}_{suffix}",
            f"ODDS_API_IO_ACCOUNT_{suffix}",
        )
        for name in env_names:
            raw = str(os.getenv(name) or "").strip()
            if not raw:
                continue
            try:
                return max(0, int(float(raw)))
            except Exception:
                continue
        return default

    def _load_account_quota_state(self) -> dict[str, Any]:
        path = self._account_quota_path()
        try:
            if path.exists() and path.stat().st_size <= 1048576:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    return payload
        except Exception:
            pass
        return {"providers": {}}

    def _write_account_quota_state(self, state: dict[str, Any]) -> None:
        try:
            path = self._account_quota_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            state["updated_at"] = datetime.now(UTC).isoformat()
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception:
            pass

    def _quota_row(
        self,
        state: dict[str, Any],
        account_name: str,
        now: datetime,
    ) -> dict[str, Any]:
        provider_key = f"odds_api_io_{account_name}"
        providers = state.setdefault("providers", {})
        row = providers.setdefault(provider_key, {})
        hour_key = now.strftime("%Y-%m-%dT%H")
        day_key = now.strftime("%Y-%m-%d")
        if str(row.get("hour_window") or "") != hour_key:
            row["hour_window"] = hour_key
            row["hour_used"] = 0
        if str(row.get("day") or "") != day_key:
            row["day"] = day_key
            row["day_used"] = 0
        return row

    def _account_quota_allows(
        self,
        account_name: str,
    ) -> tuple[bool, str | None, dict[str, Any]]:
        if not account_name or not self._account_quota_enabled():
            return True, None, {}
        now = datetime.now(UTC)
        hourly_limit = self._account_quota_limit(account_name, "hour")
        daily_limit = self._account_quota_limit(account_name, "day")
        state = self._load_account_quota_state()
        row = self._quota_row(state, account_name, now)
        row["hourly_limit"] = hourly_limit
        row["daily_limit"] = daily_limit
        if hourly_limit <= 0:
            self._write_account_quota_state(state)
            return False, "hourly_limit_zero", row
        if daily_limit <= 0:
            self._write_account_quota_state(state)
            return False, "daily_limit_zero", row
        if int(row.get("hour_used") or 0) >= hourly_limit:
            self._write_account_quota_state(state)
            return False, f"hourly_quota_exhausted:{row.get('hour_used')}/{hourly_limit}", row
        if int(row.get("day_used") or 0) >= daily_limit:
            self._write_account_quota_state(state)
            return False, f"daily_quota_exhausted:{row.get('day_used')}/{daily_limit}", row
        self._write_account_quota_state(state)
        return True, None, row

    def _record_account_quota(self, account_name: str) -> None:
        if not account_name or not self._account_quota_enabled():
            return
        now = datetime.now(UTC)
        state = self._load_account_quota_state()
        row = self._quota_row(state, account_name, now)
        row["hourly_limit"] = self._account_quota_limit(account_name, "hour")
        row["daily_limit"] = self._account_quota_limit(account_name, "day")
        row["hour_used"] = int(row.get("hour_used") or 0) + 1
        row["day_used"] = int(row.get("day_used") or 0) + 1
        row["last_request_at"] = now.isoformat()
        self._write_account_quota_state(state)

    def _cooldown_path(self) -> Path:
        raw = str(os.getenv("ODDS_API_IO_COOLDOWN_PATH") or "").strip()
        if raw:
            return Path(raw)
        return Path(".data/provider_cooldowns/odds_api_io.json")

    def _cooldown_until(self) -> datetime | None:
        path = self._cooldown_path()
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            raw_until = payload.get("cooldown_until")
            until = parse_datetime(raw_until)
        except Exception:
            return None
        if until <= datetime.now(UTC):
            return None
        return until

    def _activate_auth_cooldown(self) -> None:
        minutes = max(
            60,
            int(float(os.getenv("ODDS_API_IO_AUTH_ERROR_COOLDOWN_MINUTES") or 1440)),
        )
        until = datetime.now(UTC) + timedelta(minutes=minutes)
        payload = {
            "cooldown_until": until.isoformat(),
            "created_at": datetime.now(UTC).isoformat(),
            "reason": "auth_error",
        }
        try:
            path = self._cooldown_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    def _cooldown_stats(self) -> dict[str, Any]:
        if os.getenv('PUBLICATION_PROFILE') == 'daily_quality':
            # The shared governor isolates cooldowns by credential in this profile.
            return {}
        cooldown_until = self._cooldown_until()
        if cooldown_until is None:
            return {}
        return {
            "cooldown_active": True,
            "cooldown_until": cooldown_until.isoformat(),
            "stop_reason": "cooldown_active",
            "last_body_preview": f"odds-api.io cooldown active until {cooldown_until.isoformat()}",
        }

    async def fetch_matches(self) -> tuple[list[Match], dict[str, Any], dict[str, Any]]:
        stats: dict[str, Any] = {
            "enabled": True,
            "api_key_present": bool(getattr(self.settings, "odds_api_io_key", None)),
            "event_requests": 0,
            "response_errors": 0,
            "events_fetched": 0,
            "matches_built": 0,
            "low_tier_skipped": 0,
            "simulated_skipped": 0,
            "event_http_statuses": [],
            "payload_shapes": [],
            "last_body_preview": None,
            "auth_error": False,
            "plan_restriction": False,
            "stop_reason": "",
            "rate_limited": False,
            "max_http_requests_per_run": self.max_http_requests,
            "budget_exhausted": False,
        }
        preview: dict[str, Any] = {"sample_events": [], "sample_matches": []}
        event_accounts = self._odds_accounts()
        api_key = event_accounts[0]['api_key'] if event_accounts else None
        event_account_name = event_accounts[0]['name'] if event_accounts else 'account1'
        if not api_key:
            return [], stats, preview
        cooldown = self._cooldown_stats()
        if cooldown:
            stats.update(cooldown)
            return [], stats, preview

        now = datetime.now(UTC)
        days_ahead = max(1, int(getattr(self.settings, "run_days_ahead", 4) or 4))
        until = now + timedelta(days=days_ahead)
        timeout = float(getattr(self.settings, "odds_api_io_timeout_seconds", 25.0) or 25.0)
        max_pages = max(1, int(getattr(self.settings, "odds_api_io_max_pages_per_sport", 4) or 4))
        page_limit = max(1, int(getattr(self.settings, "odds_api_io_page_limit", 100) or 100))
        matches: list[Match] = []
        seen_ids: set[int] = set()
        cached_events: list[dict[str, Any]] = []
        async with BudgetedAsyncClient(timeout=timeout) as client:
            for page in range(1, max_pages + 1):
                if not self._request_budget_allows(stats, account_name=event_account_name):
                    break
                params: dict[str, Any] = {
                    "apiKey": api_key,
                    "sport": "football",
                    "status": "pending,live",
                    "from": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    "to": until.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    "limit": page_limit,
                    "skip": (page - 1) * page_limit,
                }
                stats["event_requests"] += 1
                self._record_request(account_name=event_account_name)
                try:
                    response = await client.get(f"{self.base_url}/events", params=params)
                except Exception as exc:
                    stats["response_errors"] += 1
                    stats["last_body_preview"] = f"events request failed: {exc}"
                    continue
                stats["event_http_statuses"].append(response.status_code)
                stats["last_body_preview"] = response.text[:1500]
                if response.status_code in (401, 403):
                    self._mark_auth_error(stats, response.status_code)
                    break
                if response.status_code == 429:
                    stats["response_errors"] += 1
                    stats["rate_limited"] = True
                    break
                if response.status_code != 200:
                    stats["response_errors"] += 1
                    continue
                payload = self._safe_json(response)
                if payload is None:
                    stats["response_errors"] += 1
                    continue
                shape = self._payload_shape(payload)
                if shape not in stats["payload_shapes"]:
                    stats["payload_shapes"].append(shape)
                items = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
                if page == 1 and items:
                    preview["sample_events"] = items[:3]
                if not items:
                    break
                cached_events.extend(items)
                before = len(seen_ids)
                for raw in items:
                    event = self._parse_event(raw)
                    if event is None:
                        if isinstance(raw, dict) and is_simulated_or_esports_event(
                            str(raw.get("home") or ""),
                            str(raw.get("away") or ""),
                            str((raw.get("league") or {}).get("name") or ""),
                        ):
                            stats["simulated_skipped"] += 1
                        continue
                    event_id = int(event.get("id") or 0)
                    if event_id in seen_ids:
                        continue
                    seen_ids.add(event_id)
                    tier = "low" if self._looks_low_tier(event.get("league") or "") else "mid"
                    if tier == "low" and not bool(getattr(self.settings, "allow_low_tier", False)):
                        stats["low_tier_skipped"] += 1
                        continue
                    match = Match(
                        source="odds_api_io",
                        source_event_id=str(event_id),
                        sport_key="soccer",
                        league_name=str(event.get("league") or ""),
                        home_team=str(event.get("home") or ""),
                        away_team=str(event.get("away") or ""),
                        commence_time=event["commence_time"],
                        home_team_norm="",
                        away_team_norm="",
                        league_key="",
                        tier=tier,
                        metadata={
                            "odds_api_io_id": event_id,
                            "competition": event.get("league"),
                            "raw_event": raw,
                        },
                    )
                    matches.append(match)
                stats["events_fetched"] = len(seen_ids)
                stats["matches_built"] = len(matches)
                if len(seen_ids) == before or len(items) < page_limit:
                    break
        self._bootstrap_events_cache = list(cached_events)
        preview["sample_matches"] = [
            {
                "match_key": item.match_key,
                "league_name": item.league_name,
                "home_team": item.home_team,
                "away_team": item.away_team,
                "commence_time": item.commence_time.isoformat(),
                "tier": item.tier,
            }
            for item in matches[:5]
        ]
        return matches, stats, preview

    async def fetch_offers(self, matches: list[Match]) -> tuple[dict[str, list[Offer]], dict[str, Any], dict[str, Any]]:
        accounts = self._odds_accounts()
        stats: dict[str, Any] = {
            "enabled": True,
            "api_key_present": bool(accounts),
            "api_key_2_present": bool(getattr(self.settings, "odds_api_io_key_2", None)),
            "account2_missing": not bool(getattr(self.settings, "odds_api_io_key_2", None)),
            "event_requests": 0,
            "odds_requests": 0,
            "response_errors": 0,
            "events_fetched": 0,
            "events_matched": 0,
            "matched_exact": 0,
            "matched_loose": 0,
            "matched_fuzzy": 0,
            "unmatched_offer_events": 0,
            "markets_parsed": 0,
            "offers_parsed": 0,
            "event_http_statuses": [],
            "odds_http_statuses": [],
            "payload_shapes": [],
            "bookmakers_seen": 0,
            "last_body_preview": None,
            "auth_error": False,
            "plan_restriction": False,
            "stop_reason": "",
            "simulated_skipped": 0,
            "requested_bookmakers": None,
            "requested_bookmakers_by_account": [
                {
                    "account": account["name"],
                    "bookmakers": account["bookmakers"],
                    "fallback_bookmakers": account.get("fallback_bookmakers", ""),
                }
                for account in accounts
            ],
            "accounts": {
                account["name"]: {
                    "bookmakers": account["bookmakers"],
                    "fallback_bookmakers": account.get("fallback_bookmakers", ""),
                    "effective_bookmakers": account["bookmakers"],
                    "api_key_present": bool(account.get("api_key")),
                    "odds_requests": 0,
                    "response_errors": 0,
                    "offers_parsed": 0,
                    "events_matched": 0,
                    "rate_limited": False,
                    "plan_restriction": False,
                    "http_statuses": [],
                }
                for account in accounts
            },
            "bootstrap_events_reused": 0,
            "rate_limited": False,
            "max_http_requests_per_run": self.max_http_requests,
            "budget_exhausted": False,
        }
        preview: dict[str, Any] = {"sample_events": [], "sample_odds": []}

        if not accounts:
            return {}, stats, preview
        cooldown = self._cooldown_stats()
        if cooldown:
            stats.update(cooldown)
            return {}, stats, preview
        event_account = accounts[0]
        api_key = str(event_account["api_key"])

        soccer_matches = [
            match
            for match in matches
            if match.sport_key == "soccer" and not is_simulated_or_esports_event(match.home_team, match.away_team, match.league_name)
        ]
        if not soccer_matches:
            return {}, stats, preview

        now = datetime.now(UTC)
        days_ahead = max(1, int(getattr(self.settings, "run_days_ahead", 4) or 4))
        until = now + timedelta(days=days_ahead)
        target_books = ",".join(account["bookmakers"] for account in accounts if account.get("bookmakers"))
        stats["requested_bookmakers"] = target_books

        events: list[dict[str, Any]] = []
        seen_event_ids: set[int] = set()
        timeout = float(getattr(self.settings, "odds_api_io_timeout_seconds", 25.0) or 25.0)
        max_pages = max(1, int(getattr(self.settings, "odds_api_io_max_pages_per_sport", 4) or 4))
        page_limit = max(1, int(getattr(self.settings, "odds_api_io_page_limit", 100) or 100))

        registry_mapping = {}
        registry_missing = soccer_matches
        daily = os.getenv("PUBLICATION_PROFILE") == "daily_quality"
        attempted_keys: set[str] = set()
        discovery_complete = False
        diagnostics: dict[str, dict[str, Any]] = {}
        if os.getenv("PUBLICATION_PROFILE") == "daily_quality":
            registry_mapping, registry_missing = self._registry_mapping(soccer_matches)

        async with BudgetedAsyncClient(timeout=timeout) as client:
            if os.getenv('PUBLICATION_PROFILE') == 'daily_quality' and os.getenv('ODDS_API_IO_DISCOVER_SELECTED_BOOKMAKERS', 'true').lower() == 'true':
                accounts = await self._prepare_accounts(client, accounts, stats)
                if not accounts:
                    stats['stop_reason'] = 'no_available_account'
                    return {}, stats, preview
                event_account = accounts[0]
                api_key = str(event_account['api_key'])
            if registry_mapping and not registry_missing:
                stats["registry_event_ids_reused"] = len(registry_mapping)
            elif self._bootstrap_events_cache:
                events = [row for row in self._bootstrap_events_cache if isinstance(row, dict)]
                seen_event_ids = {int(row.get("id") or 0) for row in events if int(row.get("id") or 0)}
                stats["bootstrap_events_reused"] = len(seen_event_ids)
                stats["events_fetched"] = len(seen_event_ids)
                if events:
                    preview["sample_events"] = events[:3]
            else:
                for page in range(1, max_pages + 1):
                    if not self._request_budget_allows(stats, account_name=str(event_account["name"])):
                        break
                    params: dict[str, Any] = {
                        "apiKey": api_key,
                        "sport": "football",
                        "status": "pending,live",
                        "from": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                        "to": until.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                        "limit": page_limit,
                        "skip": (page - 1) * page_limit,
                    }
                    stats["event_requests"] += 1
                    self._record_request(account_name=str(event_account["name"]))
                    try:
                        response = await client.get(f"{self.base_url}/events", params=params)
                    except Exception as exc:
                        stats["response_errors"] += 1
                        stats["last_body_preview"] = f"events request failed: {exc}"
                        continue

                    stats["event_http_statuses"].append(response.status_code)
                    stats["last_body_preview"] = response.text[:1500]
                    if response.status_code in (401, 403):
                        self._mark_auth_error(stats, response.status_code, account_name=str(event_account["name"]))
                        break
                    if response.status_code == 429:
                        stats["response_errors"] += 1
                        stats["rate_limited"] = True
                        break
                    if response.status_code != 200:
                        stats["response_errors"] += 1
                        continue

                    payload = self._safe_json(response)
                    if payload is None:
                        stats["response_errors"] += 1
                        continue
                    shape = self._payload_shape(payload)
                    if shape not in stats["payload_shapes"]:
                        stats["payload_shapes"].append(shape)

                    items = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
                    if page == 1 and items:
                        preview["sample_events"] = items[:3]
                    if not items:
                        discovery_complete = True
                        break

                    before = len(seen_event_ids)
                    for item in items:
                        event_id = item.get("id")
                        if not isinstance(event_id, int):
                            continue
                        if event_id in seen_event_ids:
                            continue
                        seen_event_ids.add(event_id)
                        events.append(item)
                    stats["events_fetched"] = len(events)
                    if len(seen_event_ids) == before:
                        break
                    if len(items) < page_limit:
                        discovery_complete = True
                        break
            mapping: dict[str, dict[str, Any]] = dict(registry_mapping)
            rejected_discovery: dict[str, list[int]] = defaultdict(list)
            bound_by_id = {row["event"]["id"]: row["match"] for row in registry_mapping.values()}
            for raw_event in events:
                event = self._parse_event(raw_event)
                if event is None:
                    if isinstance(raw_event, dict) and is_simulated_or_esports_event(
                        str(raw_event.get("home") or ""),
                        str(raw_event.get("away") or ""),
                        str((raw_event.get("league") or {}).get("name") or ""),
                    ):
                        stats["simulated_skipped"] += 1
                    continue
                matched = self._match_event(event, registry_missing)
                if matched is None:
                    stats["unmatched_offer_events"] += 1
                    continue
                if daily and self._discovery_identity_rejected(raw_event, matched, event["id"], bound_by_id):
                    rejected_discovery[matched.match_key].append(event["id"])
                    continue
                existing = mapping.get(matched.match_key)
                if existing is None or float(event.get("match_score") or 0.0) > float(existing["event"].get("match_score") or 0.0):
                    mapping[matched.match_key] = {"match": matched, "event": event}

            stats["events_matched"] = len(mapping)
            if daily:
                stats["discovery_identity_rejected_events"] = sum(len(ids) for ids in rejected_discovery.values())
                diagnostics = {
                    m.match_key: {"home": m.home_team, "away": m.away_team,
                                  "event_id": (mapping.get(m.match_key) or {}).get("event", {}).get("id"),
                                  "accounts": {}, "reason": "not_queried"}
                    for m in soccer_matches
                }
                if discovery_complete:
                    attempted_keys.update(m.match_key for m in registry_missing if m.match_key not in mapping)
                for m in registry_missing:
                    if m.match_key in rejected_discovery:
                        diagnostics[m.match_key]["discovery_rejected_event_ids"] = sorted(set(rejected_discovery[m.match_key]))
                    if m.match_key not in mapping:
                        diagnostics[m.match_key]["reason"] = (
                            "discovery_fixture_identity_mismatch" if m.match_key in rejected_discovery
                            else "event_not_found" if discovery_complete else "discovery_incomplete"
                        )
            for item in mapping.values():
                quality = item["event"].get("match_quality")
                if quality == "exact":
                    stats["matched_exact"] += 1
                elif quality == "loose":
                    stats["matched_loose"] += 1
                elif quality == "fuzzy":
                    stats["matched_fuzzy"] += 1

            matched_items = list(mapping.values())
            if daily:
                # Keep the registry's deadline and coverage priorities when
                # mixing known IDs with freshly discovered events.
                queue_order = {match.match_key: i for i, match in enumerate(soccer_matches)}
                matched_items.sort(key=lambda row: queue_order[row["match"].match_key])
            else:
                matched_items.sort(key=lambda row: self._match_priority(row["match"], now))
            matched_items = self._unique_event_targets(matched_items, stats, daily=daily)
            if daily:
                exact_ids = set(stats["exact_registry_duplicate_event_ids"])
                exact_keys = {row["match"].match_key for row in matched_items if row.get("exact_registry_duplicate")}
                for key, diagnostic in diagnostics.items():
                    if diagnostic.get("event_id") in exact_ids and key not in exact_keys:
                        diagnostic["reason"] = "shared_event_routed_to_exact_bound_card"
            max_fetch = max(1, int(getattr(self.settings, "max_matches_for_odds_fetch", 40) or 40))
            if len(matched_items) > max_fetch:
                matched_items = matched_items[:max_fetch]
                stats["matches_limited_to"] = max_fetch

            offers_by_match: dict[str, list[Offer]] = defaultdict(list)
            bookmakers_seen: set[str] = set()
            for start in range(0, len(matched_items), 10):
                chunk = matched_items[start : start + 10]
                if not chunk:
                    continue
                event_id_list = [int(item["event"]["id"]) for item in chunk]
                for account in accounts:
                    before_requests = stats["odds_requests"]
                    before_errors = stats["response_errors"]
                    event_list = await self._fetch_odds_multi_chunk(
                        client,
                        str(account["api_key"]),
                        event_id_list,
                        str(account["bookmakers"]),
                        stats,
                        account_name=str(account["name"]),
                        fallback_books=str(account.get("fallback_bookmakers") or ""),
                    )
                    if daily:
                        queried = stats["odds_requests"] > before_requests
                        account_state = stats["accounts"][str(account["name"])]
                        missing_ids = set(stats.get("missing_batch_event_ids", []))
                        for item in chunk:
                            key = item["match"].match_key
                            missing = int(item["event"]["id"]) in missing_ids
                            if queried or missing:
                                attempted_keys.add(key)
                            diagnostics[key]["accounts"][str(account["name"])] = {
                                "bookmakers": account_state.get("effective_bookmakers") or account["bookmakers"],
                                "result": "event_not_found" if missing else "request_error" if stats["response_errors"] > before_errors
                                or account_state.get("auth_error") or account_state.get("plan_restriction")
                                else "response_absent" if queried else "not_queried",
                            }
                    if stats.get("rate_limited") and os.getenv('PUBLICATION_PROFILE') != 'daily_quality':
                        break
                    if len(preview["sample_odds"]) < 2 and event_list:
                        preview["sample_odds"].append(event_list[:2])
                    for event_payload in event_list:
                        event_id = int(event_payload.get("id") or 0)
                        row = next((item for item in chunk if int(item["event"]["id"]) == event_id), None)
                        if row is None:
                            continue
                        if daily:
                            from app.services.odds_line_audit import quote_identity_reason

                            account_result = diagnostics[row["match"].match_key]["accounts"][str(account["name"])]
                            account_result["returned_fixture"] = {
                                k: event_payload.get(k) for k in ("id", "home", "away", "date", "status", "league", "homeId", "awayId")
                            }
                            reason = quote_identity_reason(event_payload, row["match"], event_id)
                            if not reason and row.get("exact_registry_duplicate") and not self._exact_bound_fixture(
                                event_payload, row["match"], event_id
                            ):
                                reason = "fixture_identity_mismatch"
                            if reason:
                                account_result["result"] = reason
                                continue
                        parsed = self._parse_event_odds(event_payload, row["match"])
                        if daily:
                            account_result.update(
                                result="quotes" if parsed else "no_supported_full_match_markets" if event_payload.get("bookmakers") else "empty_bookmakers",
                                returned_bookmakers=list(event_payload.get("bookmakers") or {}),
                                parsed_offers=len(parsed),
                            )
                        if not parsed:
                            continue
                        for offer in parsed:
                            offer.metadata["odds_api_io_account"] = str(account["name"])
                            account_stats = stats["accounts"].setdefault(str(account["name"]), {})
                            effective_books = str(
                                account_stats.get("effective_bookmakers")
                                or account["bookmakers"]
                            )
                            offer.metadata["requested_bookmakers"] = effective_books
                            offer.metadata["configured_bookmakers"] = str(account["bookmakers"])
                            offer.metadata["entitlement_fallback_used"] = bool(
                                account_stats.get("entitlement_fallback_used")
                            )
                        offers_by_match[row["match"].match_key].extend(parsed)
                        stats["offers_parsed"] += len(parsed)
                        stats["markets_parsed"] += len({(offer.bookmaker, offer.family, offer.market_name, offer.point) for offer in parsed})
                        bookmakers_seen.update(offer.bookmaker for offer in parsed)
                        account_stats = stats["accounts"].setdefault(str(account["name"]), {})
                        account_stats["offers_parsed"] = int(account_stats.get("offers_parsed") or 0) + len(parsed)
                        account_stats["events_matched"] = int(account_stats.get("events_matched") or 0) + 1
                if stats.get("rate_limited") and os.getenv('PUBLICATION_PROFILE') != 'daily_quality':
                    break

            stats["bookmakers_seen"] = len(bookmakers_seen)
            stats["bookmakers_seen_names"] = sorted(bookmakers_seen)
            stats["matches_with_2plus_books"] = sum(
                1
                for offers in offers_by_match.values()
                if len({offer.bookmaker for offer in offers if str(offer.bookmaker or "").strip()}) >= 2
            )
            stats["matches_with_1_book"] = sum(
                1
                for offers in offers_by_match.values()
                if len({offer.bookmaker for offer in offers if str(offer.bookmaker or "").strip()}) == 1
            )
            offers_by_family: dict[str, int] = defaultdict(int)
            for offers in offers_by_match.values():
                for offer in offers:
                    offers_by_family[str(offer.family or "unknown")] += 1
            stats["offers_by_family"] = dict(sorted(offers_by_family.items()))
            result_offers = dict(offers_by_match)
            if os.getenv('PUBLICATION_PROFILE') == 'daily_quality':
                account_rows = list(stats['accounts'].values())
                for flag in ('auth_error', 'plan_restriction', 'rate_limited'):
                    stats['any_account_' + flag] = any(row.get(flag) for row in account_rows)
                    stats[flag] = bool(account_rows) and all(row.get(flag) for row in account_rows)
                for key, diagnostic in diagnostics.items():
                    results = [r["result"] for r in diagnostic["accounts"].values()]
                    if key in result_offers:
                        diagnostic["reason"] = "quotes_collected"
                    elif results:
                        diagnostic["reason"] = (
                            "event_not_found"
                            if all(r == "event_not_found" for r in results)
                            else "no_quotes_from_selected_books"
                            if all(r in {"response_absent", "empty_bookmakers"} for r in results)
                            else "no_supported_full_match_markets"
                            if all(r == "no_supported_full_match_markets" for r in results)
                            else "incomplete_or_rejected_response"
                        )
                from app.services.odds_line_audit import audit_empty_lines

                try:
                    await audit_empty_lines(self, client, accounts, mapping, diagnostics, stats)
                except (OSError, ValueError, TypeError, KeyError):
                    stats.setdefault("line_availability_audit", {})["status"] = "audit_cache_error"
                stats["attempted_match_keys"] = sorted(attempted_keys)
                stats["line_gap_reasons"] = {
                    reason: sum(d["reason"] == reason for d in diagnostics.values())
                    for reason in sorted({d["reason"] for d in diagnostics.values()})
                }
                preview["line_diagnostics"] = diagnostics
                stats["line_diagnostics"] = diagnostics
            self._write_offer_snapshot(soccer_matches, result_offers, stats)
            return result_offers, stats, preview


    def _offer_side(self, selection: Any, market_name: Any = "") -> str:
        text = f"{selection or ''} {market_name or ''}".lower()
        if any(token in text for token in ("under", "меньше", "тм")):
            return "under"
        if any(token in text for token in ("over", "больше", "тб")):
            return "over"
        return ""

    @staticmethod
    def _json_safe(value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, dict):
            return {str(k): OddsApiIoProvider._json_safe(v) for k, v in value.items() if k not in {"raw_event", "raw_payload"}}
        if isinstance(value, (list, tuple, set)):
            return [OddsApiIoProvider._json_safe(v) for v in list(value)[:50]]
        if hasattr(value, "isoformat"):
            try:
                return value.isoformat()
            except Exception:
                pass
        return str(value)

    def _write_offer_snapshot(self, matches: list[Match], offers_by_match: dict[str, list[Offer]], stats: dict[str, Any]) -> None:
        if str(os.getenv("ODDS_API_IO_OFFER_SNAPSHOT_ENABLED", "true")).strip().lower() in {"0", "false", "no", "off"}:
            return
        out_dir = Path(".data/exports")
        snapshot_path = out_dir / "latest-odds-api-io-offer-snapshot.json"
        status_path = out_dir / "latest-odds-api-io-offer-snapshot-install.json"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            match_by_key = {str(match.match_key): match for match in matches or []}
            rows: list[dict[str, Any]] = []
            by_match: dict[str, dict[str, Any]] = {}
            by_market_books: dict[str, set[str]] = defaultdict(set)
            for match_key, offers in (offers_by_match or {}).items():
                match = match_by_key.get(str(match_key))
                if match is None:
                    continue
                for offer in offers or []:
                    metadata = offer.metadata if isinstance(offer.metadata, dict) else {}
                    price = float(offer.price or 0.0)
                    if price <= 1.0 or not str(offer.bookmaker or "").strip():
                        continue
                    kickoff_utc = match.commence_time.isoformat() if match.commence_time else ""
                    event_id = (
                        offer.source_event_id
                        or match.source_event_id
                        or metadata.get("event_id")
                        or metadata.get("source_event_id")
                        or metadata.get("odds_api_io_id")
                        or ""
                    )
                    side = self._offer_side(offer.selection, offer.market_name)
                    row = {
                        "source": "odds_api_io",
                        "provider": "odds_api_io",
                        "api": "odds_api_io",
                        "match_key": str(match.match_key),
                        "canonical_match_id": str(match.match_key),
                        "event_id": str(event_id or ""),
                        "source_event_id": str(event_id or ""),
                        "sport_key": str(match.sport_key or "soccer"),
                        "league_name": str(match.league_name or ""),
                        "home_team": str(match.home_team or ""),
                        "away_team": str(match.away_team or ""),
                        "kickoff_utc": kickoff_utc,
                        "commence_time": kickoff_utc,
                        "bookmaker": str(offer.bookmaker or ""),
                        "book": str(offer.bookmaker or ""),
                        "family": str(offer.family or ""),
                        "market_family": str(offer.family or ""),
                        "market_name": str(offer.market_name or ""),
                        "market_key": str(offer.market_key or ""),
                        "selection": str(offer.selection or ""),
                        "selection_key": str(offer.selection or ""),
                        "side": side,
                        "point": offer.point,
                        "price": price,
                        "odds": price,
                        "decimal_odds": price,
                        "team_side": offer.team_side,
                        "odds_api_io_account": str(metadata.get("odds_api_io_account") or ""),
                        "requested_bookmakers": str(metadata.get("requested_bookmakers") or ""),
                        "metadata": self._json_safe(metadata),
                    }
                    rows.append(row)
                    mkey = row["match_key"]
                    bucket = f"{row.get('family') or ''}|{side}|{row.get('point') if row.get('point') is not None else ''}"
                    if side and row.get("point") is not None:
                        by_market_books[f"{mkey}::{bucket}"].add(str(row.get("bookmaker") or "").strip())
                    summary = by_match.setdefault(mkey, {
                        "match_key": mkey,
                        "home_team": row.get("home_team"),
                        "away_team": row.get("away_team"),
                        "kickoff_utc": row.get("kickoff_utc"),
                        "books": set(),
                        "offers": 0,
                        "best_same_side_books": 0,
                    })
                    summary["books"].add(str(row.get("bookmaker") or "").strip())
                    summary["offers"] += 1
            for key, books in by_market_books.items():
                match_key = key.split("::", 1)[0]
                if match_key in by_match:
                    by_match[match_key]["best_same_side_books"] = max(int(by_match[match_key].get("best_same_side_books") or 0), len({b for b in books if b}))
            flat_by_match = []
            for item in by_match.values():
                sorted_books = sorted({b for b in item.pop("books", set()) if b})
                item["books"] = sorted_books
                item["books_count"] = len(sorted_books)
                flat_by_match.append(item)
            payload = {
                "status": "ok",
                "created_at_utc": datetime.now(UTC).isoformat(),
                "provider": "odds_api_io",
                "policy": "direct_provider_parsed_offer_snapshot_for_bookmaker_quorum_backfill",
                "rows_count": len(rows),
                "matches_count": len(by_match),
                "matches_with_2plus_books_any_market": sum(1 for item in flat_by_match if int(item.get("books_count") or 0) >= 2),
                "matches_with_2plus_books_same_side_market": sum(1 for item in flat_by_match if int(item.get("best_same_side_books") or 0) >= 2),
                "stats": {
                    "events_matched": int(stats.get("events_matched") or 0),
                    "offers_parsed": int(stats.get("offers_parsed") or 0),
                    "matches_with_2plus_books": int(stats.get("matches_with_2plus_books") or 0),
                    "bookmakers_seen": int(stats.get("bookmakers_seen") or 0),
                },
                "by_match": sorted(flat_by_match, key=lambda x: (-int(x.get("best_same_side_books") or 0), str(x.get("kickoff_utc") or ""), str(x.get("match_key") or "")))[:500],
                "offers": rows[:20000],
                "truncated": len(rows) > 20000,
            }
            snapshot_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            status_path.write_text(json.dumps({"status": "installed_direct_provider", "snapshot_path": str(snapshot_path), "rows_count": len(rows), "matches_count": len(by_match)}, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except Exception as exc:
            try:
                status_path.parent.mkdir(parents=True, exist_ok=True)
                status_path.write_text(json.dumps({"status": "error", "stage": "direct_provider_snapshot", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            except Exception:
                pass


    async def _request_odds_multi(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        event_ids: list[int],
        target_books: str | None,
    ) -> httpx.Response | None:
        params = {
            "apiKey": api_key,
            "eventIds": ",".join(str(item) for item in event_ids),
        }
        if str(target_books or "").strip():
            params["bookmakers"] = str(target_books).strip()
        return await client.get(f"{self.base_url}/odds/multi", params=params)

    async def _fetch_odds_multi_chunk(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        event_ids: list[int],
        target_books: str,
        stats: dict[str, Any],
        account_name: str = "account1",
        fallback_books: str = "",
    ) -> list[dict[str, Any]]:
        missing_ids = set(stats.get("missing_batch_event_ids", []))
        event_ids = [event_id for event_id in event_ids if event_id not in missing_ids]
        if not event_ids:
            return []
        default_books = list(
            self.ACCOUNT_BOOKMAKER_ALLOWLIST.get(
                str(account_name or ""),
                self.ACCOUNT_BOOKMAKER_ALLOWLIST["account1"],
            )
        )
        target_books = self._bookmakers_param_for_account(
            account_name,
            target_books,
            default_books,
        )
        fallback_books = self._bookmakers_param_for_account(
            account_name,
            fallback_books,
            [],
        )
        account_stats = stats.setdefault("accounts", {}).setdefault(account_name, {})
        account_stats.setdefault("bookmakers", target_books)
        account_stats.setdefault("fallback_bookmakers", fallback_books)
        account_stats.setdefault("effective_bookmakers", target_books)
        account_stats.setdefault("http_statuses", [])
        if bool(account_stats.get("auth_error")):
            return []
        if bool(account_stats.get("plan_restriction")):
            return []
        if bool(account_stats.get('rate_limited')):
            return []
        request_books = str(account_stats.get("effective_bookmakers") or target_books)
        attempts = 0
        while attempts < 2:
            if not self._request_budget_allows(stats, account_name=account_name):
                return []
            attempts += 1
            stats["odds_requests"] += 1
            account_stats["odds_requests"] = int(account_stats.get("odds_requests") or 0) + 1
            self._record_request(account_name=account_name)
            try:
                response = await self._request_odds_multi(client, api_key, event_ids, request_books)
            except Exception as exc:
                stats["response_errors"] += 1
                account_stats["response_errors"] = int(account_stats.get("response_errors") or 0) + 1
                stats["last_body_preview"] = f"odds request failed: {exc}"
                response = None
            if response is None:
                continue
            stats["odds_http_statuses"].append(response.status_code)
            account_stats["http_statuses"].append(response.status_code)
            stats["last_body_preview"] = response.text[:2000]
            if self._is_plan_restriction(response):
                stats["plan_restriction_responses"] = int(
                    stats.get("plan_restriction_responses") or 0
                ) + 1
                account_stats["plan_restriction_responses"] = int(
                    account_stats.get("plan_restriction_responses") or 0
                ) + 1
                can_fallback = (
                    bool(str(fallback_books or "").strip())
                    and str(fallback_books).strip() != request_books
                    and not bool(account_stats.get("entitlement_fallback_attempted"))
                )
                if can_fallback:
                    account_stats["entitlement_fallback_attempted"] = True
                    account_stats["configured_bookmakers"] = target_books
                    request_books = str(fallback_books).strip()
                    account_stats["effective_bookmakers"] = request_books
                    continue
                self._mark_plan_restriction(
                    stats,
                    response.status_code,
                    account_name=account_name,
                )
                return []
            if response.status_code in (401, 403):
                self._mark_auth_error(stats, response.status_code, account_name=account_name)
                return []
            if response.status_code == 429:
                stats["response_errors"] += 1
                account_stats["response_errors"] = int(account_stats.get("response_errors") or 0) + 1
                account_stats["rate_limited"] = True
                stats["rate_limited"] = True
                return []
            if response.status_code == 400 and os.getenv("PUBLICATION_PROFILE") == "daily_quality":
                payload = self._safe_json(response)
                message = payload.get("error") if isinstance(payload, dict) else None
                missing = re.fullmatch(r"One or more eventIds not found:\s*(\d+(?:\s*,\s*\d+)*)\s*", str(message))
                if missing:
                    invalid = {int(value.strip()) for value in missing[1].split(",")}
                    if invalid <= set(event_ids):
                        missing_ids.update(invalid)
                        stats["missing_batch_event_ids"] = sorted(missing_ids)
                        stats["missing_batch_responses"] = stats.get("missing_batch_responses", 0) + 1
                        event_ids = [event_id for event_id in event_ids if event_id not in invalid]
                        if event_ids and attempts < 2:
                            stats["missing_batch_retries"] = stats.get("missing_batch_retries", 0) + 1
                            continue
                        if not event_ids:
                            return []
            if response.status_code == 200:
                payload = self._safe_json(response)
                if payload is None:
                    stats["response_errors"] += 1
                    continue
                shape = self._payload_shape(payload)
                if shape not in stats["payload_shapes"]:
                    stats["payload_shapes"].append(shape)
                account_stats["effective_bookmakers"] = request_books
                if bool(account_stats.get("entitlement_fallback_attempted")):
                    account_stats["entitlement_fallback_used"] = True
                    account_stats["plan_restriction_recovered"] = True
                    stats["plan_restriction_recovered"] = True
                if not isinstance(payload, list):
                    stats["response_errors"] += 1
                    account_stats["response_errors"] = int(account_stats.get("response_errors") or 0) + 1
                    return []
                return [item for item in payload if isinstance(item, dict)]
            if response.status_code >= 500 and len(event_ids) > 1:
                mid = max(1, len(event_ids) // 2)
                left = await self._fetch_odds_multi_chunk(
                    client,
                    api_key,
                    event_ids[:mid],
                    target_books,
                    stats,
                    account_name=account_name,
                    fallback_books=fallback_books,
                )
                right = await self._fetch_odds_multi_chunk(
                    client,
                    api_key,
                    event_ids[mid:],
                    target_books,
                    stats,
                    account_name=account_name,
                    fallback_books=fallback_books,
                )
                return left + right
            stats["response_errors"] += 1
            account_stats["response_errors"] = int(account_stats.get("response_errors") or 0) + 1
            if response.status_code < 500:
                return []
        return []

    def _mark_auth_error(self, stats: dict[str, Any], status_code: int, account_name: str | None = None) -> None:
        stats["response_errors"] = int(stats.get("response_errors") or 0) + 1
        stats["auth_error"] = True
        stats["auth_status_code"] = status_code
        stats["stop_reason"] = "auth_error"
        if account_name is None:
            self._activate_auth_cooldown()
        if account_name:
            account_stats = stats.setdefault("accounts", {}).setdefault(account_name, {})
            account_stats["response_errors"] = int(account_stats.get("response_errors") or 0) + 1
            account_stats["auth_error"] = True
            account_stats["auth_status_code"] = status_code

    @staticmethod
    def _is_plan_restriction(response: httpx.Response) -> bool:
        if response.status_code != 403:
            return False
        body = str(response.text or "").lower()
        markers = (
            "only available on our paid plan",
            "only available on our paid plans",
            "sharp or exchange book",
            "sharp/exchange",
            "not included in your plan",
        )
        return any(marker in body for marker in markers)

    def _mark_plan_restriction(
        self,
        stats: dict[str, Any],
        status_code: int,
        account_name: str | None = None,
    ) -> None:
        stats["response_errors"] = int(stats.get("response_errors") or 0) + 1
        stats["plan_restriction"] = True
        stats["plan_restriction_status_code"] = status_code
        stats["stop_reason"] = "plan_restriction"
        if account_name:
            account_stats = stats.setdefault("accounts", {}).setdefault(
                account_name, {}
            )
            account_stats["response_errors"] = int(
                account_stats.get("response_errors") or 0
            ) + 1
            account_stats["plan_restriction"] = True
            account_stats["plan_restriction_status_code"] = status_code

    def _request_budget_allows(self, stats: dict[str, Any], account_name: str | None = None) -> bool:
        if self.max_http_requests <= 0:
            stats["budget_exhausted"] = True
            return False
        if self._requests_used >= self.max_http_requests:
            stats["budget_exhausted"] = True
            return False
        if account_name:
            limit = int(self._account_request_limits.get(account_name, 0) or 0)
            used = int(self._account_requests_used.get(account_name, 0) or 0)
            if limit > 0 and used >= limit:
                stats["budget_exhausted"] = True
                account_stats = stats.setdefault("accounts", {}).setdefault(account_name, {})
                account_stats["budget_exhausted"] = True
                account_stats["request_limit"] = limit
                account_stats["requests_used"] = used
                return False
            allowed, reason, quota_row = self._account_quota_allows(account_name)
            account_stats = stats.setdefault("accounts", {}).setdefault(account_name, {})
            account_stats["hourly_limit"] = int(quota_row.get("hourly_limit") or self._account_quota_limit(account_name, "hour"))
            account_stats["daily_limit"] = int(quota_row.get("daily_limit") or self._account_quota_limit(account_name, "day"))
            account_stats["hour_used"] = int(quota_row.get("hour_used") or 0)
            account_stats["day_used"] = int(quota_row.get("day_used") or 0)
            if not allowed:
                stats["budget_exhausted"] = True
                stats["quota_exhausted"] = True
                stats["stop_reason"] = reason or "account_quota_exhausted"
                account_stats["budget_exhausted"] = True
                account_stats["quota_exhausted"] = True
                account_stats["quota_stop_reason"] = reason or "account_quota_exhausted"
                return False
        return True

    def _record_request(self, account_name: str | None = None) -> None:
        self._requests_used += 1
        if account_name:
            self._account_requests_used[account_name] = int(self._account_requests_used.get(account_name, 0) or 0) + 1
            self._record_account_quota(account_name)

    def _bookmakers_param(self) -> str:
        return ",".join(account["bookmakers"] for account in self._odds_accounts()) or "Bet365,Unibet"

    @staticmethod
    def _split_bookmakers(value: str | list[str] | tuple[str, ...]) -> list[str]:
        raw_items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
        return [str(item or "").strip() for item in raw_items if str(item or "").strip()]

    def _bookmakers_param_from_values(
        self,
        preferred: list[str],
        fallback: list[str],
        allowed_names: tuple[str, ...],
    ) -> str:
        values: list[str] = []
        allowed = {
            normalize_bookmaker_name(item): item
            for item in allowed_names
            if str(item or "").strip()
        }
        for item in preferred:
            raw = str(item or "").strip()
            if not raw:
                continue
            value = allowed.get(normalize_bookmaker_name(raw))
            if value and value not in values:
                values.append(value)
        return ",".join(values or fallback)

    def _bookmakers_param_for_account(
        self,
        account_name: str,
        preferred: str | list[str] | tuple[str, ...],
        fallback: list[str] | None = None,
    ) -> str:
        if os.getenv('PUBLICATION_PROFILE') == 'daily_quality':
            # Account entitlements, rather than a hard-coded paid-book allowlist,
            # determine which bookmakers this key may query.
            return ','.join(dict.fromkeys(self._split_bookmakers(preferred) or list(fallback or [])))
        allowed = self.ACCOUNT_BOOKMAKER_ALLOWLIST.get(
            str(account_name or ""),
            self.ACCOUNT_BOOKMAKER_ALLOWLIST["account1"],
        )
        return self._bookmakers_param_from_values(
            self._split_bookmakers(preferred),
            list(fallback or []),
            allowed,
        )

    def _odds_accounts(self) -> list[dict[str, str]]:
        account1_key = str(getattr(self.settings, "odds_api_io_key", "") or "").strip()
        account2_key = str(getattr(self.settings, "odds_api_io_key_2", "") or "").strip()
        account1_books = self._bookmakers_param_for_account(
            "account1",
            list(getattr(self.settings, "odds_api_io_bookmakers_account1", []) or []),
            ["Bet365", "Unibet"],
        )
        account2_books = self._bookmakers_param_for_account(
            "account2",
            list(getattr(self.settings, "odds_api_io_bookmakers_account2", []) or []),
            ["Betfair Exchange", "Sbobet"],
        )
        accounts: list[dict[str, str]] = []
        if account1_key:
            accounts.append({"name": "account1", "api_key": account1_key, "bookmakers": account1_books})
        if account2_key and account2_key != account1_key:
            accounts.append(
                {
                    "name": "account2",
                    "api_key": account2_key,
                    "bookmakers": account2_books,
                    "fallback_bookmakers": "",
                }
            )
        return accounts

    async def _prepare_accounts(self, client, accounts, stats):
        available = []
        for account in accounts:
            name = account['name']
            account_stats = stats['accounts'][name]
            fingerprint = hashlib.sha256(account['api_key'].encode()).hexdigest()[:16]
            path = Path('.data/daily_quality') / ('odds-books-' + fingerprint + '.json')
            payload = None
            try:
                cached = json.loads(path.read_text())
                if cached.get('configured_bookmakers') == account['bookmakers'] and datetime.now(UTC).timestamp() - float(cached['at']) < 21600:
                    payload = cached['payload']
                    account_stats['selected_books_cached'] = True
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if payload is None:
                if not self._request_budget_allows(stats, account_name=name):
                    continue
                self._record_request(account_name=name)
                account_stats['bookmaker_requests'] = 1
                try:
                    response = await client.get(f'{self.base_url}/bookmakers/selected', params={'apiKey': account['api_key']})
                    account_stats['selected_books_status'] = response.status_code
                    if response.status_code != 200:
                        account_stats['rate_limited' if response.status_code == 429 else 'auth_error' if response.status_code in {401, 403} else 'discovery_error'] = True
                        if response.status_code not in {401, 403, 429}:
                            available.append(account)
                        continue
                    payload = response.json()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    # Store only normalized names; account responses can contain metadata.
                    names = self._selected_bookmakers(payload)
                    if names:
                        path.write_text(json.dumps({'at': datetime.now(UTC).timestamp(), 'configured_bookmakers': account['bookmakers'], 'payload': {'bookmakers': names}}))
                except (httpx.HTTPError, ValueError, OSError):
                    account_stats['discovery_error'] = True
                    available.append(account)
                    continue
            names = self._selected_bookmakers(payload)
            if not names:
                account_stats['discovery_error'] = True
                # The official endpoint leaves its object schema unspecified.
                # Keep the configured request contract if its shape is unknown.
                available.append(account)
                continue
            configured = self._split_bookmakers(account['bookmakers'])
            selected = [n for n in names if normalize_bookmaker_name(n) in {normalize_bookmaker_name(b) for b in configured}]
            books = ','.join(selected or names)
            account_stats.update(effective_bookmakers=books, selected_bookmakers=names, entitlement_resolved=True)
            available.append({**account, 'bookmakers': books})
        return available

    @staticmethod
    def _selected_bookmakers(payload):
        if isinstance(payload, dict):
            payload = payload.get('bookmakers') or payload.get('selectedBookmakers') or payload.get('selected_bookmakers') or payload.get('selected') or payload.get('data') or []
            if isinstance(payload, dict):
                payload = payload.get('bookmakers') or payload.get('selectedBookmakers') or []
        if not isinstance(payload, list):
            return []
        names = [row if isinstance(row, str) else row.get('name') if isinstance(row, dict) else None for row in payload]
        return list(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip()))

    @staticmethod
    def _safe_json(response: httpx.Response) -> Any | None:
        try:
            return response.json()
        except Exception:
            return None

    @staticmethod
    def _payload_shape(payload: Any) -> str:
        if isinstance(payload, list):
            return "list"
        if isinstance(payload, dict):
            return ",".join(sorted(map(str, payload.keys()))[:12])
        return type(payload).__name__

    def _parse_event(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        home = str(raw.get("home") or "").strip()
        away = str(raw.get("away") or "").strip()
        league = str((raw.get("league") or {}).get("name") or "").strip()
        if not home or not away:
            return None
        if is_simulated_or_esports_event(home, away, league):
            return None
        try:
            commence_time = parse_datetime(raw.get("date"))
        except Exception:
            return None
        return {
            "id": int(raw.get("id") or 0),
            "home": home,
            "away": away,
            "league": league,
            "commence_time": commence_time,
            "raw": raw,
        }

    @staticmethod
    def _discovery_identity_rejected(raw, match, event_id, bound_by_id):
        """Do not spend a quote request on a known contradictory discovery.

        A pending discovery with fixture metadata must meet the existing quote
        identity guard. Keep the exact-bound collision route available when
        the same discovery independently verifies an already bound card.
        Incomplete discovery status is not a negative identity receipt.
        """
        from app.services.odds_line_audit import quote_identity_reason

        if quote_identity_reason(raw, match, event_id) != "fixture_identity_mismatch":
            return False
        bound = bound_by_id.get(event_id)
        return bound is None or not OddsApiIoProvider._exact_bound_fixture(raw, bound, event_id)

    @staticmethod
    def _exact_bound_fixture(raw, match, event_id):
        """Check exact ordered names, competition, kickoff and the bound ID."""
        from app.services.daily_match_registry import parse_time
        from app.services.odds_line_audit import quote_identity_reason

        kickoff = parse_time(raw.get("date"))
        league = raw.get("league")
        league_name = league.get("name") if isinstance(league, dict) else None
        source_ids = match.metadata.get("provider_source_ids") or match.metadata.get("day_inventory_source_ids") or {}
        return bool(
            isinstance(league_name, str) and league_name.strip() and kickoff
            and isinstance(source_ids, dict)
            and str(source_ids.get("odds_api_io")) == str(event_id)
            and match.commence_time == kickoff
            and match.home_team == raw.get("home")
            and match.away_team == raw.get("away")
            and match.league_name == league_name
            and quote_identity_reason(raw, match, event_id) is None
        )

    @staticmethod
    def _exact_registry_duplicate_target(rows):
        """Prefer a unique, already bound card when discovery confirms it.

        A discovery timestamp alone cannot favor a fuzzy, unbound card over
        the exact provider fixture. No identity is transferred to other cards;
        the actual batch quote must independently pass the exact same check.
        """
        raw_events = [row["event"]["raw"] for row in rows if isinstance(row["event"].get("raw"), dict)]
        if len(raw_events) != 1:
            return None
        event_id = rows[0]["event"]["id"]
        candidates = [
            row for row in rows
            if OddsApiIoProvider._exact_bound_fixture(raw_events[0], row["match"], event_id)
        ]
        return {**candidates[0], "exact_registry_duplicate": True} if len(candidates) == 1 else None

    @staticmethod
    def _unique_event_targets(items, stats, *, daily=False):
        """One request target per event; disputed identities receive no quotes."""
        from app.services.fixture_identity import same_team_identity
        groups = defaultdict(list)
        for item in items:
            groups[int(item['event']['id'])].append(item)
        unique = []
        stats['duplicate_event_targets_removed'] = len(items) - len(groups)
        stats['conflicting_event_targets'] = 0
        if daily:
            stats['exact_registry_duplicate_event_ids'] = []
        for rows in groups.values():
            if len(rows) == 1:
                unique.append(rows[0])
                continue
            if daily:
                exact_bound = OddsApiIoProvider._exact_registry_duplicate_target(rows)
                if exact_bound is not None:
                    unique.append(exact_bound)
                    stats["exact_registry_duplicate_event_ids"].append(int(exact_bound["event"]["id"]))
                    continue
            # Discovery may resolve an obsolete registry kickoff. Prefer the
            # actual event timestamp, never the fixture nearest the current run.
            exact_time = [row for row in rows if row['event'].get('commence_time') == row['match'].commence_time]
            candidates = exact_time or rows
            first = candidates[0]['match']
            compatible = all(
                row['match'].commence_time == first.commence_time
                and same_team_identity(first.home_team, [row['match'].home_team])
                and same_team_identity(first.away_team, [row['match'].away_team])
                for row in candidates)
            if compatible:
                unique.append(candidates[0])
            else:
                stats['conflicting_event_targets'] += 1
        return unique

    @staticmethod
    def _registry_mapping(matches: list[Match]):
        """Route already verified registry IDs straight to the odds batch endpoint."""
        ids: dict[int, list[Match]] = {}
        for match in matches:
            source_ids = match.metadata.get("provider_source_ids") or match.metadata.get("day_inventory_source_ids") or {}
            value = source_ids.get("odds_api_io")
            try:
                event_id = int(value)
            except (TypeError, ValueError):
                continue
            if event_id > 0:
                ids.setdefault(event_id, []).append(match)
        mapping = {}
        for event_id, rows in ids.items():
            if len(rows) == 1:
                match = rows[0]
                mapping[match.match_key] = {"match": match, "event": {"id": event_id, "match_quality": "exact", "match_score": 100}}
        return mapping, [m for m in matches if m.match_key not in mapping]

    def _match_event(self, event: dict[str, Any], matches: list[Match]) -> Match | None:
        best_match: Match | None = None
        best_score = 0.0
        best_quality: str | None = None
        exact_tol = float(getattr(self.settings, "match_start_tolerance_hours", 12) or 12)
        fuzzy_tol = float(getattr(self.settings, "fallback_match_start_tolerance_hours", 8) or 8)
        for match in matches:
            score, quality = score_event_match(
                sport=match.sport_key,
                match_home=match.home_team,
                match_away=match.away_team,
                match_start=match.commence_time,
                match_league=match.league_name,
                event_home=event["home"],
                event_away=event["away"],
                event_start=event["commence_time"],
                event_league=event["league"],
                exact_tolerance_hours=exact_tol,
                fuzzy_tolerance_hours=fuzzy_tol,
            )
            if score > best_score:
                best_score = score
                best_quality = quality
                best_match = match
        if best_match is None or best_score < 48.0:
            return None
        event["match_score"] = best_score
        event["match_quality"] = best_quality
        return best_match

    def _match_priority(self, match: Match, now: datetime) -> tuple[int, int, float, int, int, str, str]:
        publish_window = now + timedelta(hours=max(1, int(getattr(self.settings, "publish_window_hours", 48) or 48)))
        in_window = 0 if now <= match.commence_time <= publish_window else 1
        tier_rank = 0 if match.tier == "top" else 1 if match.tier == "mid" else 2
        kickoff_distance = abs((match.commence_time - now).total_seconds()) / 3600.0
        soon_bucket = 0 if kickoff_distance <= 6 else 1 if kickoff_distance <= 12 else 2 if kickoff_distance <= 24 else 3
        return (in_window, soon_bucket, kickoff_distance, tier_rank, 0 if match.metadata.get("bet365_id") else 1, match.league_name.lower(), match.home_team.lower())

    def _parse_event_odds(self, payload: dict[str, Any], match: Match) -> list[Offer]:
        bookmakers = payload.get("bookmakers")
        offers: list[Offer] = []
        seen: set[tuple[str, str, str, float | None, str | None]] = set()
        fetched_at = datetime.now(UTC).isoformat()
        market_changed_at = None

        def to_float(value: Any) -> float | None:
            try:
                if value in (None, ""):
                    return None
                return float(str(value).replace(",", "."))
            except Exception:
                return None

        def add_offer(
            bookmaker: str,
            family: str,
            selection: str,
            price_value: Any,
            point: Any = None,
            market_name: str = "",
            team_side: str | None = None,
        ) -> None:
            price = to_float(price_value)
            if price is None or price <= 1.0:
                return
            point_value = to_float(point)
            book = self._canonical_bookmaker(bookmaker)
            normalized_team_side = str(team_side or "").strip().lower() or None
            key = (book, family, selection, point_value, normalized_team_side)
            if key in seen:
                return
            seen.add(key)
            offers.append(
                Offer(
                    source="odds_api_io",
                    bookmaker=book,
                    family=cast(MarketFamily, family),
                    selection=selection,
                    price=price,
                    point=point_value,
                    team_side=normalized_team_side,
                    market_name=market_name,
                    market_key=family,
                    metadata={"odds_api_io": True, "market_period": "full_time",
                              "fetched_at_utc": fetched_at,
                              # Vendor updatedAt means last PRICE CHANGE, not
                              # last check. Never use it as a freshness TTL.
                              "provider_market_updated_at": market_changed_at,
                              "provider_timestamp_basis": "last_price_change"},
                )
            )

        def parse_outcomes(bookmaker_name: str, market_key: str, outcomes: list[dict[str, Any]]) -> None:
            if not self._is_supported_market(market_key):
                return
            family = self._family_for_market(market_key)
            if family is None:
                return
            default_team_side = self._infer_team_total_side(market_key, None, match)
            for row in outcomes:
                if not isinstance(row, dict) or not is_full_match_market(row):
                    continue
                name = str(row.get("name") or row.get("label") or row.get("selection") or "").strip()
                point = self._line_from_value(
                    row.get("point")
                    or row.get("line")
                    or row.get("handicap")
                    or row.get("hdp")
                    or row.get("max")
                )
                price_value = row.get("price") or row.get("odds") or row.get("decimal") or row.get("value")
                if family == "h2h":
                    selection = self._map_h2h_selection(name, match)
                    add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue
                if family == "totals":
                    selection = "Over" if name.lower().startswith("over") else "Under" if name.lower().startswith("under") else name
                    add_offer(bookmaker_name, family, selection, price_value, point, market_key)
                    continue
                if family == "spreads":
                    selection = match.home_team if name.lower() in {"home", match.home_team.lower(), "1"} else match.away_team if name.lower() in {"away", match.away_team.lower(), "2"} else name
                    team_side = "home" if selection == match.home_team else "away" if selection == match.away_team else None
                    if team_side == "away" and point is not None:
                        point = -float(point)
                    add_offer(bookmaker_name, family, selection, price_value, point, market_key, team_side=team_side)
                    continue
                if family == "btts":
                    selection = self._normalize_yes_no(name)
                    if selection is not None:
                        add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue
                if family == "doubleChance":
                    selection = self._normalize_double_chance_selection(name, match)
                    if selection is not None:
                        add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue
                if family == "dnb":
                    selection = self._normalize_dnb_selection(name, match)
                    if selection is not None:
                        add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue
                if family == "teamTotals":
                    selection = "Over" if name.lower().startswith("over") else "Under" if name.lower().startswith("under") else name
                    team_side = self._infer_team_total_side(market_key, name, match) or default_team_side
                    if team_side is not None:
                        add_offer(bookmaker_name, family, selection, price_value, point, market_key, team_side=team_side)
                    continue

        def parse_market_rows(bookmaker_name: str, market_key: str, rows: list[dict[str, Any]]) -> None:
            if not self._is_supported_market(market_key):
                return
            family = self._family_for_market(market_key)
            if family is None:
                return
            for row in rows:
                if not isinstance(row, dict) or not is_full_match_market(row):
                    continue

                point = self._line_from_value(
                    row.get("point")
                    or row.get("line")
                    or row.get("handicap")
                    or row.get("hdp")
                    or row.get("max")
                )
                label = str(row.get("label") or row.get("name") or row.get("selection") or "").strip()
                price_value = row.get("price") or row.get("odds") or row.get("decimal") or row.get("value")

                if family == "h2h":
                    added = False
                    for selection, field in ((match.home_team, "home"), ("Draw", "draw"), (match.away_team, "away")):
                        price = row.get(field) or row.get(f"{field}_od")
                        if price not in (None, ""):
                            add_offer(bookmaker_name, family, selection, price, None, market_key)
                            added = True
                    if not added and label:
                        selection = self._map_h2h_selection(label, match)
                        add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue

                if family == "totals":
                    added = False
                    over_price = row.get("over") or row.get("over_od")
                    under_price = row.get("under") or row.get("under_od")
                    if over_price not in (None, ""):
                        add_offer(bookmaker_name, family, "Over", over_price, point, market_key)
                        added = True
                    if under_price not in (None, ""):
                        add_offer(bookmaker_name, family, "Under", under_price, point, market_key)
                        added = True
                    if not added and label:
                        selection = "Over" if label.lower().startswith("over") else "Under" if label.lower().startswith("under") else label
                        add_offer(bookmaker_name, family, selection, price_value, point, market_key)
                    continue

                if family == "spreads":
                    added = False
                    home_price = row.get("home") or row.get("home_od")
                    away_price = row.get("away") or row.get("away_od")
                    if home_price not in (None, ""):
                        add_offer(bookmaker_name, family, match.home_team, home_price, point, market_key, team_side="home")
                        added = True
                    if away_price not in (None, ""):
                        away_point = -point if point is not None else None
                        add_offer(bookmaker_name, family, match.away_team, away_price, away_point, market_key, team_side="away")
                        added = True
                    if not added and label:
                        selection = match.home_team if label.lower() in {"home", match.home_team.lower(), "1"} else match.away_team if label.lower() in {"away", match.away_team.lower(), "2"} else label
                        team_side = "home" if selection == match.home_team else "away" if selection == match.away_team else None
                        normalized_point = point
                        if team_side == "away" and normalized_point is not None:
                            normalized_point = -normalized_point
                        add_offer(bookmaker_name, family, selection, price_value, normalized_point, market_key, team_side=team_side)
                    continue

                if family == "btts":
                    added = False
                    for selection, field in (("Yes", "yes"), ("No", "no")):
                        price = row.get(field) or row.get(f"{field}_od")
                        if price not in (None, ""):
                            add_offer(bookmaker_name, family, selection, price, None, market_key)
                            added = True
                    if not added and label:
                        selection = self._normalize_yes_no(label)
                        if selection is not None:
                            add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue

                if family == "doubleChance":
                    added = False
                    mapping = (("Home or Draw", "home_draw"), ("Away or Draw", "away_draw"), ("No Draw", "home_away"))
                    for selection, field in mapping:
                        price = row.get(field) or row.get(f"{field}_od")
                        if price not in (None, ""):
                            add_offer(bookmaker_name, family, selection, price, None, market_key)
                            added = True
                    if not added and label:
                        selection = self._normalize_double_chance_selection(label, match)
                        if selection is not None:
                            add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue

                if family == "dnb":
                    added = False
                    for selection, field in ((match.home_team, "home"), (match.away_team, "away")):
                        price = row.get(field) or row.get(f"{field}_od")
                        if price not in (None, ""):
                            add_offer(bookmaker_name, family, selection, price, None, market_key)
                            added = True
                    if not added and label:
                        selection = self._normalize_dnb_selection(label, match)
                        if selection is not None:
                            add_offer(bookmaker_name, family, selection, price_value, None, market_key)
                    continue

                if family == "teamTotals":
                    added = False
                    team_side = self._infer_team_total_side(market_key, label, match)
                    over_price = row.get("over") or row.get("over_od")
                    under_price = row.get("under") or row.get("under_od")
                    if over_price not in (None, "") and team_side is not None:
                        add_offer(bookmaker_name, family, "Over", over_price, point, market_key, team_side=team_side)
                        added = True
                    if under_price not in (None, "") and team_side is not None:
                        add_offer(bookmaker_name, family, "Under", under_price, point, market_key, team_side=team_side)
                        added = True
                    if not added and label:
                        selection = "Over" if label.lower().startswith("over") else "Under" if label.lower().startswith("under") else label
                        inferred_side = self._infer_team_total_side(market_key, label, match)
                        if inferred_side is not None:
                            add_offer(bookmaker_name, family, selection, price_value, point, market_key, team_side=inferred_side)

        if isinstance(bookmakers, dict):
            iterator = list(bookmakers.items())
        elif isinstance(bookmakers, list):
            iterator = []
            for item in bookmakers:
                if isinstance(item, dict):
                    iterator.append((str(item.get("name") or item.get("bookmaker") or "unknown"), item))
        else:
            iterator = []

        for bookmaker_name, bookmaker_payload in iterator:
            if isinstance(bookmaker_payload, list):
                markets = bookmaker_payload
            elif isinstance(bookmaker_payload, dict):
                markets = bookmaker_payload.get("markets", bookmaker_payload)
            else:
                continue

            if isinstance(markets, list):
                for market in markets:
                    if not isinstance(market, dict) or not is_full_match_market(market):
                        continue
                    market_key = str(market.get("key") or market.get("name") or market.get("market") or "").lower()
                    market_changed_at = market.get("updatedAt")
                    outcomes = market.get("outcomes")
                    if isinstance(outcomes, list):
                        parse_outcomes(bookmaker_name, market_key, [row for row in outcomes if isinstance(row, dict)])
                        continue
                    odds_rows = market.get("odds")
                    if isinstance(odds_rows, list):
                        parse_market_rows(bookmaker_name, market_key, [row for row in odds_rows if isinstance(row, dict)])
            elif isinstance(markets, dict):
                for market_key, market_value in markets.items():
                    key = str(market_key or "").lower()
                    market_changed_at = market_value.get("updatedAt") if isinstance(market_value, dict) else None
                    if isinstance(market_value, dict):
                        if not is_full_match_market(market_value):
                            continue
                        outcomes = market_value.get("outcomes")
                        if isinstance(outcomes, list):
                            parse_outcomes(bookmaker_name, key, [row for row in outcomes if isinstance(row, dict)])
                            continue
                        odds_rows = market_value.get("odds")
                        if isinstance(odds_rows, list):
                            parse_market_rows(bookmaker_name, key, [row for row in odds_rows if isinstance(row, dict)])
                            continue
                    if isinstance(market_value, list):
                        rows = [row for row in market_value if isinstance(row, dict)]
                        parse_outcomes(bookmaker_name, key, rows)
                        parse_market_rows(bookmaker_name, key, rows)

        return offers

    @staticmethod
    def _is_supported_market(market_key: str) -> bool:
        key = str(market_key or '').lower().strip()
        if not key or not is_full_match_market({'market_name': key}):
            return False
        banned_terms = (
            '1st half', 'first half', '2nd half', 'second half', 'half time', 'halftime', 'ht',
            'corner', 'corners', 'booking', 'bookings', 'card', 'cards', 'throw', 'throws',
            'offside', 'offsides', 'shot', 'shots', 'foul', 'fouls', 'player', 'next goal',
            'correct score', 'alternative', 'alternate', 'alt ', 'race to', 'odd/even',
            'clean sheet', 'win to nil', 'to qualify', 'penalty', 'minute', 'asian corners',
        )
        return not any(term in key for term in banned_terms)

    @staticmethod
    def _family_for_market(market_key: str) -> str | None:
        key = str(market_key or "").lower().strip()
        if key in {"h2h", "1x2", "moneyline", "ml", "match winner", "match result", "full time result"} or "moneyline" in key:
            return "h2h"
        if 'draw no bet' in key or key in {'dnb', 'pk'}:
            return 'dnb'
        if 'double chance' in key or key in {'1x x2 12', 'doublechance'}:
            return 'doubleChance'
        if key in {'btts', 'both teams to score', 'both teams score', 'gg/ng'} or 'both teams to score' in key:
            return 'btts'
        if 'team total' in key or 'team totals' in key or key.startswith('home total') or key.startswith('away total') or 'goals over/under - home' in key or 'goals over/under - away' in key:
            return 'teamTotals'
        if key in {"totals", "goals over/under", "goal line", "over/under", "over under", "ou", "o/u"} or key.startswith("totals ") or key.startswith("goals over/under"):
            return "totals"
        if key in {"spread", "spreads", "handicap", "asian handicap"} or key.startswith("spread ") or key.startswith("handicap "):
            return "spreads"
        return None

    @staticmethod
    def _canonical_bookmaker(name: str) -> str:
        norm = normalize_bookmaker_name(name)
        if norm == "bet365":
            return "Bet365"
        if norm == "unibet":
            return "Unibet"
        if norm == "betfair":
            return "Betfair Exchange"
        if norm == "betfairexchange":
            return "Betfair Exchange"
        if norm == "sbobet":
            return "Sbobet"
        if norm == "pinnacle":
            return "Pinnacle"
        return str(name or "Unknown")

    @staticmethod
    def _line_from_value(value: Any) -> float | None:
        try:
            if value in (None, ''):
                return None
            return float(str(value).replace(',', '.'))
        except Exception:
            return None

    @staticmethod
    def _map_h2h_selection(raw_name: str, match: Match) -> str:
        name = str(raw_name or "").strip().lower()
        if name in {"home", "1", match.home_team.lower()}:
            return match.home_team
        if name in {"away", "2", match.away_team.lower()}:
            return match.away_team
        if name in {"draw", "x", "tie"}:
            return "Draw"
        return raw_name or ""

    @staticmethod
    def _normalize_yes_no(raw_name: str) -> str | None:
        name = str(raw_name or '').strip().lower().replace('-', ' ')
        if name in {'yes', 'да', 'btts yes', 'both teams to score yes', 'both teams score yes', 'gg'} or name.endswith(' yes'):
            return 'Yes'
        if name in {'no', 'нет', 'btts no', 'both teams to score no', 'both teams score no', 'ng'} or name.endswith(' no'):
            return 'No'
        return None

    @staticmethod
    def _normalize_double_chance_selection(raw_name: str, match: Match) -> str | None:
        text = str(raw_name or '').strip().lower().replace(' ', '')
        if text in {'1x', 'homeordraw'}:
            return f'{match.home_team} or Draw'
        if text in {'x2', 'awayordraw'}:
            return f'{match.away_team} or Draw'
        if text in {'12', 'nodraw'}:
            return 'No Draw'
        normalized = str(raw_name or '').strip()
        if normalized:
            return normalized
        return None

    @staticmethod
    def _normalize_dnb_selection(raw_name: str, match: Match) -> str | None:
        name = str(raw_name or '').strip().lower()
        if name in {'home', '1', match.home_team.lower()}:
            return match.home_team
        if name in {'away', '2', match.away_team.lower()}:
            return match.away_team
        return None

    @staticmethod
    def _infer_team_total_side(market_key: str, label: str | None, match: Match) -> str | None:
        key = str(market_key or '').strip().lower()
        raw_label = str(label or '').strip().lower()
        label_text = raw_label.replace('team total', '').replace('total', '').replace('goals', '').strip()
        if any(token in key for token in ('home total', 'team total home', 'goals over/under - home')):
            return 'home'
        if any(token in key for token in ('away total', 'team total away', 'goals over/under - away')):
            return 'away'
        if raw_label in {'home', '1'} or label_text in {match.home_team.lower(), 'home', '1'}:
            return 'home'
        if raw_label in {'away', '2'} or label_text in {match.away_team.lower(), 'away', '2'}:
            return 'away'
        if match.home_team.lower() in raw_label:
            return 'home'
        if match.away_team.lower() in raw_label:
            return 'away'
        return None


    def _looks_low_tier(self, league_name: str) -> bool:
        text = str(league_name or "").lower()
        markers = ("u17", "u18", "u19", "u20", "u21", "u23", "women", "reserve", "friendly", "esports")
        return any(marker in text for marker in markers)
