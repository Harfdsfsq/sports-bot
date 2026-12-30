import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from app.providers.bzzoiro import BzzoiroContextProvider
from app.services.bzzoiro_free_enrichment import enrich
from tests.test_free_api_enrichment import fixture, prediction
from tests.test_native_data_expansion import client_patch


@pytest.mark.parametrize("detail_failure,expected", [("timeout", "ReadTimeout"), ("http", "http_503")])
def test_optional_detail_failure_does_not_imply_prediction_request_failure(tmp_path, monkeypatch, detail_failure, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_REQUEST_LIMIT", "2")
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_MATCH_LIMIT", "1")
    now = datetime.now(UTC)
    m = fixture(now)
    calls = []

    def response(url, params):
        calls.append(url)
        if url.endswith("/predictions/"):
            return 200, {"results": [prediction(now)], "next": None}
        assert url.endswith("/events/42/")
        if detail_failure == "timeout":
            raise httpx.ReadTimeout("do not retain exception contents")
        return 503, {"error": "do not retain response body"}

    client_patch(monkeypatch, "app.services.bzzoiro_free_enrichment", response)
    provider = BzzoiroContextProvider(SimpleNamespace())
    provider.api_key = "test-only"
    contexts, stats = {}, {"requests": 0}
    asyncio.run(enrich(provider, [m], contexts, stats))
    report = stats["v2_native"]
    assert set(contexts) == {m.match_key}
    assert len(calls) == stats["requests"] == report["requests"] == 2
    assert report["endpoint_requests"] == {"predictions": 1, "event_detail": 1}
    assert report["errors"] == 1
    assert report["endpoint_failures"] == {"event_detail": {expected: 1}}
    assert "do not retain" not in str(report["endpoint_failures"])
    receipt, = report["lineup_evidence_receipts"]
    assert receipt["detail"]["transport"] == "network"
    assert receipt["detail"]["observed_at_utc"] is None
    assert receipt["detail"]["identity_admitted"] is False
    assert "availability" not in receipt


def test_blocked_prediction_error_does_not_count_skipped_requests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_REQUEST_LIMIT", "2")
    calls = []

    def response(url, params):
        calls.append(url)
        assert url.endswith("/predictions/")
        return 429, {}

    client_patch(monkeypatch, "app.services.bzzoiro_free_enrichment", response)
    provider = BzzoiroContextProvider(SimpleNamespace())
    provider.api_key = "test-only"
    contexts, stats = {}, {"requests": 0}
    asyncio.run(enrich(provider, [fixture(datetime.now(UTC))], contexts, stats))
    report = stats["v2_native"]
    assert not contexts
    assert len(calls) == stats["requests"] == report["requests"] == 1
    assert report["endpoint_requests"] == {"predictions": 1}
    assert report["endpoint_failures"] == {"predictions": {"http_429": 1}}
    assert report["blocked_status"] == 429


@pytest.mark.parametrize("lineup_status", ["confirmed", "predicted", "unavailable", None])
def test_lineup_receipts_keep_existing_conditional_calls(tmp_path, monkeypatch, lineup_status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_EXTRA_FACTS_ENABLED", "true")
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_REQUEST_LIMIT", "24")
    monkeypatch.setenv("BZZOIRO_V2_NATIVE_MATCH_LIMIT", "8")
    now = datetime.now(UTC)
    m = fixture(now)
    calls = []

    def response(url, params):
        calls.append(url)
        if url.endswith("/predictions/"):
            return 200, {"results": [prediction(now)], "next": None}
        if url.endswith("/availability/"):
            return 200, {"event_id": 42, "available": {"lineups": True}, "lineup_status": lineup_status}
        if url.endswith("/lineups/"):
            assert lineup_status == "confirmed"
            return 200, {"event_id": 42, "lineup_status": "confirmed", "lineups": {"home": ["private-test"]}}
        if url.endswith("/h2h/"):
            return 200, {"recent_matches": []}
        return 200, prediction(now)["event"]

    client_patch(monkeypatch, "app.services.bzzoiro_free_enrichment", response)
    provider = BzzoiroContextProvider(SimpleNamespace())
    provider.api_key = "test-only"
    contexts, stats = {}, {"requests": 0}
    asyncio.run(enrich(provider, [m], contexts, stats))
    report = stats["v2_native"]
    receipt, = report["lineup_evidence_receipts"]
    assert sum(report["target_timing_bands"].values()) == 1
    assert receipt["detail"]["identity_admitted"] and receipt["detail"]["provider_kickoff_exact"]
    av = receipt["availability"]
    assert av["transport"] == "network" and av["same_event_id"] and av["lineups_flag"] is True
    assert av["lineup_status"] == (lineup_status or "unknown")
    assert av["observed_before_fixture_kickoff"]
    assert ("lineup" in receipt) == (lineup_status == "confirmed")
    assert any("/lineups/" in url for url in calls) == (lineup_status == "confirmed")
    if lineup_status == "confirmed":
        assert receipt["lineup"]["confirmed_payload_nonempty"]
    assert "private-test" not in str(receipt)
    assert ("bzzoiro_confirmed_lineups" in contexts[m.match_key].details) == (lineup_status == "confirmed")
    # Same existing cache; no new endpoint call, original receipt time retained.
    before = len(calls)
    next_contexts, next_stats = {}, {"requests": 0}
    asyncio.run(enrich(provider, [m], next_contexts, next_stats))
    next_receipt, = next_stats["v2_native"]["lineup_evidence_receipts"]
    assert next_receipt["availability"]["transport"] == "cache"
    assert next_receipt["availability"]["observed_at_utc"] == av["observed_at_utc"]
    assert all("/availability/" not in url and "/lineups/" not in url for url in calls[before:])


def test_target_band_boundaries_and_exact_tuple_deduplication():
    from dataclasses import replace
    from datetime import timedelta

    from app.services.bzzoiro_free_enrichment import target_timing_bands

    now = datetime.now(UTC)
    targets = [replace(fixture(now), commence_time=now + timedelta(minutes=m)) for m in (30, 45, 46, 75, 76)]
    assert target_timing_bands(targets + [targets[0]], now) == {
        "30_to_45_minutes": 2, "over_45_to_75_minutes": 2, "over_75_minutes": 1,
    }
