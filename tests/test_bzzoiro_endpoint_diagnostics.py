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
