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


def test_discovery_accounts_for_every_received_dict_row_by_endpoint(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = fixture(kickoff)
    events = [
        raw, {**raw, "event_date": None}, {**raw, "id": None},
        {**raw, "home_team": 10}, {**raw, "away_team_obj": None},
        {**raw, "status": "postponed"}, fixture(kickoff - timedelta(days=1)),
    ]
    predictions = [
        {"id": 99, "event": raw}, {"id": 100, "event": 42},
        {"id": 101, "event": {**raw, "id": None, "event_date": None}},
    ]
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        rows = events if url.endswith("/events/") else predictions
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    assert len(calls) == stats["requests"] == 2
    assert len(matches) == stats["matches_for_target_date"] == 2
    assert [m.source_event_id for m in matches] == ["42", "42"]  # row counts, not unique fixtures
    assert stats["events_fetched"] == 9  # legacy counter excludes invalid wrappers
    accounting = stats["fixture_row_accounting"]
    assert accounting == {
        "events_v2": {
            "received_rows": 7, "invalid_event_rows": 0,
            "parser_rejections": {
                "missing_or_invalid_kickoff": 1, "missing_event_id": 1, "missing_home_name": 1,
                "missing_away_name": 1, "excluded_status": 1,
            },
            "other_local_date": 1, "target_date_rows": 1,
        },
        "predictions_v2": {
            "received_rows": 3, "invalid_event_rows": 1,
            "parser_rejections": {"missing_or_invalid_kickoff": 1},
            "other_local_date": 0, "target_date_rows": 1,
        },
    }
    for counts in accounting.values():
        assert counts["received_rows"] == (
            counts["invalid_event_rows"] + sum(counts["parser_rejections"].values())
            + counts["other_local_date"] + counts["target_date_rows"]
        )

    dates = stats["fixture_rejection_date_accounting"]
    assert dates["events_v2"] == {
        "target_date": {"missing_event_id": 1, "missing_home_name": 1, "missing_away_name": 1, "excluded_status": 1},
        "other_date": {}, "unparseable_date": {"missing_or_invalid_kickoff": 1},
    }
    assert dates["predictions_v2"]["unparseable_date"] == {"missing_or_invalid_kickoff": 1}
    ids = stats["target_date_provider_id_accounting"]
    assert ids["distinct_positive_ids"] == ids["shared_positive_ids"] == 1
    assert ids["events_only_positive_ids"] == ids["predictions_only_positive_ids"] == 0


def test_shared_inventory_filters_are_in_disjoint_row_accounting(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "false")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = {**fixture(kickoff), "league": {"id": 7, "name": "Premier League"}}
    # The documented events list may carry a numeric league ID but no name.
    unlabeled = {**raw, "league": None, "league_id": 7}
    events = [
        raw, unlabeled, {**raw, "league": None},
        {**raw, "league": {"name": "Esoccer"}},
        {**raw, "home_team": {"id": 10, "name": "Home City U19"}},
        {**unlabeled, "status": "cancelled"},  # earlier status gate wins
    ]
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        rows = events if url.endswith("/events/") else []
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    assert len(calls) == stats["requests"] == 2
    assert [m.source_event_id for m in matches] == ["42"]
    a = stats["fixture_row_accounting"]["events_v2"]
    assert a == {
        "received_rows": 6, "invalid_event_rows": 0, "other_local_date": 0, "target_date_rows": 1,
        "parser_rejections": {"unknown_league_with_provider_id": 1, "unknown_league": 1,
                              "simulated_or_esports": 1, "low_quality_inventory": 1, "excluded_status": 1},
    }
    assert a["received_rows"] == sum(a["parser_rejections"].values()) + a["target_date_rows"]


def test_same_pass_league_label_recovery_is_exact_and_does_not_bypass_filters(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "false")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = {**fixture(kickoff), "league": {"id": 7, "name": "Premier League"}}
    unlabeled = {**raw, "league": None, "league_id": 7}
    events = [
        {**unlabeled, "id": 50},  # recover exact ID, no prediction for this event
        unlabeled,  # same recovered event ID also occurs in the predictions response
        {**unlabeled, "id": 51, "league_id": 8},  # no binding
        {**unlabeled, "id": 53, "status": "cancelled"},
        {**unlabeled, "id": 54, "home_team": {"id": 10, "name": "Home City U19"}},
        {**unlabeled, "id": 55, "event_date": (kickoff + timedelta(days=1)).isoformat()},
        {**unlabeled, "id": 56, "event_date": kickoff.replace(tzinfo=None).isoformat()},
        {**unlabeled, "id": 57, "league_id": 10, "league": 11},
        {**raw, "id": 58},
    ]
    predictions = [{"id": 99, "event": raw}]
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        rows = events if url.endswith("/events/") else predictions
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    before = deepcopy(events)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    assert events == before
    assert len(calls) == stats["requests"] == 2
    assert [m.source_event_id for m in matches] == ["50", "42", "58", "42"]
    recovered = matches[0]
    assert recovered.league_name == "Premier League"
    assert recovered.metadata["bzzoiro_fixture_witness"]["league"] is None
    binding = recovered.metadata["bzzoiro_league_label_binding"]
    assert binding["league_id"] == "7" and binding["league"] == "Premier League"
    assert binding["source_event_id"] == "42" and binding["source_endpoint"] == "predictions_v2"
    assert datetime.fromisoformat(binding["observed_at_utc"]) < kickoff
    assert "bzzoiro_league_label_binding" not in matches[2].metadata
    assert not recovered.metadata["bzzoiro_has_prediction"]
    assert stats["same_pass_league_label_recovery"] == {"unambiguous_league_ids": 1, "target_date_rows_recovered": 2}
    accounting = stats["fixture_row_accounting"]["events_v2"]
    assert accounting["received_rows"] == sum(accounting["parser_rejections"].values()) + accounting["target_date_rows"]
    assert accounting["parser_rejections"]["low_quality_inventory"] == 1
    assert accounting["parser_rejections"]["excluded_status"] == 1

    dates = stats["fixture_rejection_date_accounting"]["events_v2"]
    assert dates["other_date"] == {"unknown_league_with_provider_id": 1}
    assert dates["target_date"]["unknown_league_with_provider_id"] == 2
    for reason, count in accounting["parser_rejections"].items():
        assert sum(bucket.get(reason, 0) for bucket in dates.values()) == count
    ids = stats["target_date_provider_id_accounting"]
    assert ids == {
        "events_v2_distinct_positive_ids": 3, "predictions_v2_distinct_positive_ids": 1,
        "distinct_positive_ids": 3, "shared_positive_ids": 1, "events_only_positive_ids": 2,
        "predictions_only_positive_ids": 0, "recovered_distinct_positive_ids": 2,
        "recovered_without_prediction_positive_ids": 1,
        "accepted_rows_without_unambiguous_positive_id": {"events_v2": 0, "predictions_v2": 0},
    }


@pytest.mark.parametrize("conflict", ["different_label", "multiple_ids", "multiple_labels", "late_prediction", "wrong_date"])
def test_same_pass_binding_fails_closed(monkeypatch, tmp_path, conflict):
    monkeypatch.chdir(tmp_path)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BZZOIRO_API_KEY", "test")
    monkeypatch.setenv("API_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("DAY_INVENTORY_ALLOW_LOW_TIER", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    local_date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = {**fixture(kickoff), "league": {"id": 7, "name": "Premier League"}}
    events = [{**raw, "id": 50, "league": 7}]
    predictions = [{"id": 99, "event": raw}]
    if conflict == "different_label":
        events.append({**raw, "id": 51, "league": {"id": 7, "name": "Other League"}, "status": "cancelled"})
    elif conflict == "multiple_ids":
        events.append({**raw, "id": 51, "league": 8, "league_id": 7})
    elif conflict == "multiple_labels":
        predictions[0]["event"] = {**raw, "league_name": "Other League"}
    elif conflict == "late_prediction":
        predictions[0]["event"] = {**raw, "event_date": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}
    elif conflict == "wrong_date":
        predictions[0]["event"] = {**raw, "event_date": (kickoff + timedelta(days=1)).isoformat()}

    async def get(self, url, **kwargs):
        rows = events if url.endswith("/events/") else predictions
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": rows, "next": None})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    matches, stats = asyncio.run(fetch_bzzoiro(SimpleNamespace(app_timezone="Europe/Moscow"), local_date))
    assert all(m.source_event_id != "50" for m in matches)
    assert stats["same_pass_league_label_recovery"] == {"unambiguous_league_ids": 0, "target_date_rows_recovered": 0}
    assert stats["fixture_row_accounting"]["events_v2"]["parser_rejections"]["unknown_league_with_provider_id"] >= 1
