import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.providers.odds_api_io import OddsApiIoProvider
from app.schemas import Match
from tests.test_native_data_expansion import client_patch


def fixture():
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    exact = Match("day_inventory", "123", "soccer", "Mauritania - Super D1", "ASC Snim", "Nouakchott Academie",
                  kickoff, "asc snim", "nouakchott academie", "mauritania super d1",
                  metadata={"provider_source_ids": {"odds_api_io": "123"}})
    alias = replace(exact, source_event_id="456", home_team="SNIM", home_team_norm="snim",
                    league_name="Super D1", metadata={"provider_source_ids": {"sstats": "456"}})
    raw = {"id": 123, "home": exact.home_team, "away": exact.away_team, "date": kickoff.isoformat(),
           "status": "pending", "league": {"name": exact.league_name},
           "bookmakers": {"Unibet": [{"name": "Totals", "odds": [{"hdp": 2.5, "over": 1.91, "under": 1.95}]}]}}
    return exact, alias, raw


def items(exact, alias, raw):
    return [{"match": exact, "event": {"id": 123, "match_quality": "exact"}},
            {"match": alias, "event": {"id": 123, "commence_time": alias.commence_time, "raw": raw}}]


def test_daily_routes_discovery_collision_to_exact_bound_card():
    exact, alias, raw = fixture()
    old = OddsApiIoProvider._unique_event_targets(items(exact, alias, raw), {})
    assert old[0]["match"] is alias  # Previous timestamp-only routing.
    for rows in (items(exact, alias, raw), list(reversed(items(exact, alias, raw)))):
        stats = {}
        selected = OddsApiIoProvider._unique_event_targets(rows, stats, daily=True)
        assert len(selected) == 1 and selected[0]["match"] is exact
        assert selected[0]["exact_registry_duplicate"]
        assert stats["exact_registry_duplicate_event_ids"] == [123]
        assert stats["duplicate_event_targets_removed"] == 1
        assert not any(row.get("exact_registry_duplicate") for row in rows)


@pytest.mark.parametrize("change", ["wrong_id", "wrong_league", "wrong_side", "wrong_time", "live", "naive_time",
                                   "missing_binding", "two_exact_bindings", "two_raw_events"])
def test_override_requires_unique_exact_bound_pending_fixture(change):
    exact, alias, raw = fixture()
    if change == "wrong_id":
        raw["id"] = 999
    elif change == "wrong_league":
        raw["league"]["name"] = "Other country - Super D1"
    elif change == "wrong_side":
        raw["home"], raw["away"] = raw["away"], raw["home"]
    elif change == "wrong_time":
        raw["date"] = (exact.commence_time + timedelta(minutes=1)).isoformat()
    elif change == "live":
        raw["status"] = "live"
    elif change == "naive_time":
        raw["date"] = exact.commence_time.replace(tzinfo=None).isoformat()
    elif change == "missing_binding":
        exact.metadata = {}
    elif change == "two_exact_bindings":
        alias = deepcopy(exact)
    rows = items(exact, alias, raw)
    if change == "two_raw_events":
        rows[0]["event"]["raw"] = deepcopy(raw)
    assert OddsApiIoProvider._exact_registry_duplicate_target(rows) is None


@pytest.mark.parametrize("response_change", ["valid", "wrong_league", "wrong_time", "wrong_team", "live"])
def test_daily_fetch_requests_once_and_admits_only_actual_exact_quote(tmp_path, monkeypatch, response_change):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    monkeypatch.setenv("ODDS_API_IO_DISCOVER_SELECTED_BOOKMAKERS", "false")
    monkeypatch.setenv("ODDS_API_IO_ACCOUNT_QUOTA_ENABLED", "false")
    exact, alias, raw = fixture()
    discovery = {k: v for k, v in raw.items() if k != "bookmakers"}
    quote = deepcopy(raw)
    if response_change == "wrong_league":
        quote["league"]["name"] = "Other country - Super D1"
    elif response_change == "wrong_time":
        quote["date"] = (exact.commence_time + timedelta(minutes=1)).isoformat()
    elif response_change == "wrong_team":
        quote["home"] = "Unrelated"
    elif response_change == "live":
        quote["status"] = "live"

    calls = []

    def response(url, params):
        calls.append((url, params))
        if url.endswith("/events"):
            return 200, [discovery]
        assert url.endswith("/odds/multi")
        return 200, [quote]

    client_patch(monkeypatch, "app.providers.odds_api_io", response)
    provider = OddsApiIoProvider(SimpleNamespace(odds_api_io_key="test-key", odds_api_io_per_run_max=8))
    # Preserve the actual discovery candidate collision independent of scoring tweaks.
    original = provider._match_event

    def match_event(event, matches):
        matched = original(event, matches)
        assert matched is alias
        return matched

    monkeypatch.setattr(provider, "_match_event", match_event)
    offers, stats, _ = asyncio.run(provider.fetch_offers([exact, alias]))
    assert [url.rsplit("/", 1)[-1] for url, _ in calls] == ["events", "multi"]
    assert stats["exact_registry_duplicate_event_ids"] == [123]
    assert stats["attempted_match_keys"] == [exact.match_key]
    assert stats["line_diagnostics"][alias.match_key]["reason"] == "shared_event_routed_to_exact_bound_card"
    assert alias.match_key not in offers
    assert bool(offers.get(exact.match_key)) == (response_change == "valid")
    if response_change == "valid":
        assert len(offers[exact.match_key]) == 2
