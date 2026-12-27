import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from scripts.build_day_inventory_core import bzzoiro_row_to_match, fetch_bzzoiro


def fixture(kickoff):
    return {"id": 42, "home_team": {"id": 10, "name": "Home City"},
            "away_team": 20, "away_team_obj": {"id": 20, "name": "Away Town"},
            "league": {"id": 7, "name": "National League"}, "event_date": kickoff.isoformat(),
            "status": "upcoming", "unrelated": "not part of witness"}


@pytest.mark.parametrize("problem", ["valid", "naive_kickoff", "past", "no_observed", "conflicting_team_id"])
def test_witness_is_a_bounded_pre_kickoff_receipt(problem):
    now = datetime.now(UTC)
    kickoff = now + timedelta(hours=2)
    raw = fixture(kickoff)
    observed = now
    if problem == "naive_kickoff":
        raw["event_date"] = kickoff.replace(tzinfo=None).isoformat()
    elif problem == "past":
        observed = kickoff + timedelta(seconds=1)
    elif problem == "no_observed":
        observed = None
    elif problem == "conflicting_team_id":
        raw["home_team_id"] = 999
    before = deepcopy(raw)
    match = bzzoiro_row_to_match({"id": 99, "event": raw}, SimpleNamespace(), observed_at=observed)
    assert match is not None and match.source_event_id == "42"
    assert raw == before
    witness = match.metadata.get("bzzoiro_fixture_witness")
    if problem in {"naive_kickoff", "past", "no_observed"}:
        assert witness is None
        return
    assert witness["event_id"] == "42"
    assert witness["source_endpoint"] == "predictions_v2"
    assert witness["observed_at_utc"] == now.isoformat()
    assert witness["kickoff_utc"] == kickoff.isoformat()
    assert witness["home_team_id"] == (None if problem == "conflicting_team_id" else "10")
    assert witness["away_team_id"] == "20"
    assert witness["league_id"] == "7"
    assert witness["provider_status"] == "upcoming"
    assert witness["basis"] == "fixture_discovery_only"
    assert "unrelated" not in witness


def test_actual_fetch_captures_receipts_without_extra_requests(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    before = datetime.now(UTC)
    kickoff = before + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = fixture(kickoff)
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        rows = [raw] if url.endswith("/events/") else [{"id": 99, "event": {**raw, "id": 43}}]
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    after = datetime.now(UTC)
    assert len(calls) == stats["requests"] == 2
    assert [m.source_event_id for m in matches] == ["42", "43"]
    for match, endpoint in zip(matches, ("events_v2", "predictions_v2"), strict=True):
        w = match.metadata["bzzoiro_fixture_witness"]
        assert w["source_endpoint"] == endpoint and w["event_id"] == match.source_event_id
        assert before <= datetime.fromisoformat(w["observed_at_utc"]) <= after
        assert w["kickoff_utc"] == kickoff.isoformat()


@pytest.mark.parametrize(
    "cap, outcomes, expected_requests, expected_matches, expected_errors, expected_retry",
    [
        (8, [200, "timeout", 200], 3, 1, 1, 1),
        (2, [200, "timeout", 200], 2, 0, 1, 0),
        (8, [200, "timeout", "timeout"], 3, 0, 2, 1),
        (8, [200, 429, 200], 2, 0, 1, 0),
        (8, [200, 401, 200], 2, 0, 1, 0),
        (8, ["timeout", 200, "timeout"], 3, 0, 2, 1),
    ],
)
def test_discovery_timeout_retry_is_bounded_and_preserves_exact_page(
    monkeypatch, tmp_path, cap, outcomes, expected_requests, expected_matches,
    expected_errors, expected_retry,
):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    monkeypatch.setenv("DAY_INVENTORY_BZZOIRO_MAX_REQUESTS", str(cap))
    before = datetime.now(UTC)
    kickoff = before + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = fixture(kickoff)
    calls = []

    async def get(self, url, **kwargs):
        calls.append((url, dict(kwargs["params"])))
        result = outcomes[len(calls) - 1]
        request = httpx.Request("GET", url)
        if result == "timeout":
            raise httpx.ReadTimeout("mocked transient timeout", request=request)
        rows = [{"id": 99, "event": raw}] if url.endswith("/predictions/") and result == 200 else []
        return httpx.Response(result, request=request, json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    assert len(calls) == stats["requests"] == expected_requests <= cap
    assert len(matches) == expected_matches
    assert stats["response_errors"] == expected_errors
    assert stats.get("timeout_retries", 0) == expected_retry
    if expected_retry:
        index = outcomes.index("timeout")
        assert calls[index] == calls[index + 1]
        assert stats["timeout_retry"]["offset"] == calls[index][1]["offset"]
    if matches:
        witness = matches[0].metadata["bzzoiro_fixture_witness"]
        assert witness["event_id"] == "42"
        assert before <= datetime.fromisoformat(witness["observed_at_utc"]) < kickoff
        assert stats["timeout_retry"]["response_status"] == 200
