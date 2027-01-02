from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

from scripts.build_day_inventory_core import bzzoiro_row_to_match, fetch_sstats


def test_bzzoiro_nested_names_and_provider_id(monkeypatch):
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    event = {
        "id": 42,
        "home_team": {"id": 10, "name": "Home City"},
        "away_team": 20,
        "away_team_obj": {"id": 20, "name": "Away Town"},
        "league": {"id": 7, "name": "National League"},
        "event_date": "2026-12-25T14:00:00Z",
        "status": "upcoming",
    }
    match = bzzoiro_row_to_match({"id": 99, "event": event}, SimpleNamespace())
    assert match is not None
    assert (match.home_team, match.away_team, match.league_name) == (
        "Home City", "Away Town", "National League"
    )
    assert match.metadata["provider_source_ids"] == {"bzzoiro": "42"}
    event.pop("id")
    assert bzzoiro_row_to_match({"id": 99, "event": event}, SimpleNamespace()) is None


def test_bzzoiro_rejects_numeric_names_or_cancelled(monkeypatch):
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    event = {"id": 42, "home_team": 10, "away_team": "Away Town",
             "league_name": "National League", "event_date": "2026-12-25T14:00:00Z"}
    assert bzzoiro_row_to_match(event, SimpleNamespace()) is None
    event["home_team"] = "Home City"
    event["status"] = "cancelled"
    assert bzzoiro_row_to_match(event, SimpleNamespace()) is None


def test_sstats_recovers_same_page_after_timeout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SSTATS_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_SSTATS_MAX_REQUESTS", "5")
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    offsets = []

    async def get(self, url, **kwargs):
        offset = kwargs["params"]["offset"]
        offsets.append(offset)
        if offsets == [0, 1]:
            raise httpx.ReadTimeout("temporary timeout")
        rows = [] if offset >= 2 else [{
            "id": 100 + offset, "homeTeam": {"name": f"Home {offset} City"},
            "awayTeam": {"name": f"Away {offset} Town"},
            "league": {"name": "National League"}, "dateUtc": "2026-12-25T14:00:00Z",
        }]
        return httpx.Response(200, request=httpx.Request("GET", url), json=rows)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_sstats(SimpleNamespace(app_timezone="Europe/Moscow"), "2026-12-25"))
    assert offsets == [0, 1, 1, 2]
    assert len(matches) == 2
    assert stats["timeout_retries"] == 1
    assert stats["requests"] == 4
    assert stats["pagination_complete"] is True


def test_sstats_persistent_timeout_does_not_exceed_single_retry(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SSTATS_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_SSTATS_MAX_REQUESTS", "5")

    async def get(self, url, **kwargs):
        raise httpx.ReadTimeout("persistent timeout")

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_sstats(SimpleNamespace(app_timezone="Europe/Moscow"), "2026-12-25"))
    assert matches == []
    assert stats["requests"] == 2
    assert stats["timeout_retries"] == 1
    assert stats["pagination_stop"] == "timeout"


def test_bzzoiro_v2_prediction_fixture_only(monkeypatch, tmp_path):
    from scripts.build_day_inventory_core import fetch_bzzoiro

    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    urls = []
    fixture = {
        "id": 42, "home_team": "Home City", "away_team": "Away Town",
        "league_name": "National League", "event_date": "2026-12-25T14:00:00Z",
    }

    async def get(self, url, **kwargs):
        urls.append(url)
        rows = [{"id": 99, "event": fixture}, {"id": 98, "event": 42, **fixture}] if url.endswith("/v2/predictions/") else []
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(
        fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), "2026-12-25")
    )
    assert len(matches) == 1
    assert matches[0].source_event_id == "42"
    assert stats["endpoints"]["predictions_v2_invalid_event_rows"] == 1
    assert all("/api/v2/" in url for url in urls)
