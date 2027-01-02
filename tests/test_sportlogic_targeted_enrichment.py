from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import requests

from app.providers.sportlogic_provider import SportLogicProvider
from app.schemas import Match


class DummySettings:
    sportlogic_api_key = "test-key"
    sportlogic_timeout_seconds = 2
    sportlogic_per_run_max = 6
    sportlogic_match_limit = 10
    sportlogic_odds_match_limit = 5
    run_days_ahead = 1
    match_start_tolerance_hours = 2
    fallback_match_start_tolerance_hours = 2


def _match() -> Match:
    return Match(
        source="odds_api_io",
        source_event_id="m1",
        sport_key="soccer",
        league_name="Portugal - Liga Portugal",
        home_team="Casa Pia Lisbon",
        away_team="SCU Torreense",
        commence_time=datetime(2026, 5, 28, 19, 0, tzinfo=UTC),
        home_team_norm="",
        away_team_norm="",
        league_key="portugal",
    )


# The previous live parser contract is preserved in git at eba7311 and
# documented in docs/sportlogic-retirement-contract.md. These tests exercise
# every public entry point of the currently supported inert adapter.
@pytest.fixture(autouse=True)
def forbid_http(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("retired SportLogic must not access the network")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(requests.Session, "send", forbidden)


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.asyncio
async def test_retired_provider_discovery_never_fetches(configured, monkeypatch):
    monkeypatch.setenv("SPORTLOGIC_ENABLED", str(configured).lower())
    monkeypatch.setenv("SPORTLOGIC_API_KEY", "test-key" if configured else "")
    provider = SportLogicProvider(DummySettings() if configured else None)
    matches, stats, preview = await provider.fetch_matches()
    assert matches == []
    assert stats["mode"] == "matches"
    assert stats["enabled"] is False
    assert stats["api_key_present"] is False
    assert stats["requests"] == stats["fixtures_fetched"] == stats["matches_built"] == 0
    assert stats["reason"] == "disabled_zero_rows_guard"
    assert preview == {"sample_fixtures": [], "sample_matches": [], "errors": []}


@pytest.mark.parametrize("matches", [[], [_match()]])
@pytest.mark.asyncio
async def test_retired_provider_cannot_supply_odds(matches, monkeypatch):
    monkeypatch.setenv("SPORTLOGIC_ACTIVE_ODDS_ALLOW_WITHOUT_CURRENT_GAMES", "true")
    provider = SportLogicProvider(DummySettings())
    # Even explicitly modifying an instance must not cause legacy calls.
    provider.max_requests_per_run = 6
    offers, stats, preview = await provider.fetch_offers(matches)
    assert offers == {}
    assert stats["requests"] == stats["odds_requests"] == stats["offers_parsed"] == 0
    assert stats["max_requests_per_run"] == 0
    assert preview == {"sample_fixtures": [], "sample_odds": [], "errors": []}


@pytest.mark.asyncio
async def test_retired_provider_never_supplies_context():
    provider = SportLogicProvider(DummySettings())
    assert provider.supports_match(_match()) is False
    contexts, stats, preview = await provider.fetch_context([_match()])
    assert contexts == {}
    assert stats["mode"] == "context"
    assert stats["requests"] == stats["contexts_built"] == stats["events_matched"] == 0
    assert preview == {"sample_contexts": [], "errors": []}


def test_sportlogic_request_budget_cannot_reenable_retired_provider(monkeypatch):
    monkeypatch.setenv("SPORTLOGIC_REQUEST_BUDGET_GRANTED", "4")
    monkeypatch.setenv("SPORTLOGIC_PER_RUN_MAX", "16")
    monkeypatch.setenv("SPORTLOGIC_ENABLED", "true")
    provider = SportLogicProvider(DummySettings())
    assert provider.enabled is False
    assert provider.max_requests_per_run == 0
    assert provider._stats("offers")["max_requests_per_run"] == 0


@pytest.mark.asyncio
async def test_legacy_installers_do_not_replace_retired_adapter(monkeypatch, tmp_path):
    from app.services import sportlogic_future_fallback_patch as future
    from app.services import sportlogic_games_date_contract_runtime_patch as dates
    from app.services import sportlogic_query_runtime_guard as query

    monkeypatch.setattr(dates, "_INSTALLED", False)
    monkeypatch.setattr(dates, "REPORT", tmp_path / "report.json")
    monkeypatch.setenv("SPORTLOGIC_QUERY_GUARD_ENABLED", "true")
    original_fetch = SportLogicProvider.fetch_matches
    assert dates.install() is None
    assert future.install() is False
    assert query.install() is False
    assert SportLogicProvider.fetch_matches is original_fetch
    assert not hasattr(SportLogicProvider, "_load_fixtures_for_matches")
    assert not (tmp_path / "report.json").exists()
    provider = SportLogicProvider(DummySettings())
    matches, stats, _ = await provider.fetch_matches()
    assert matches == []
    assert stats["requests"] == 0


def test_sportlogic_query_guard_compact_mode_uses_two_dated_variants(monkeypatch) -> None:
    from app.services import sportlogic_query_runtime_guard as guard

    monkeypatch.setenv("SPORTLOGIC_COMPACT_QUERY_MODE", "true")
    monkeypatch.delenv("SPORTLOGIC_GAMES_DATE_FROM_ONLY_FALLBACK", raising=False)

    variants = guard._param_variants_for_date("2026-05-29", per_page=50)

    assert variants == [
        {"status": "scheduled", "date_from": "2026-05-29", "date_to": "2026-05-30", "per_page": 50},
        {"date_from": "2026-05-29", "date_to": "2026-05-30", "per_page": 50},
    ]
