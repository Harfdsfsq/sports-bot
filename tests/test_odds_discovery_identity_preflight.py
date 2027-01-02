import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.providers.odds_api_io import OddsApiIoProvider
from tests.test_native_data_expansion import client_patch
from tests.test_odds_exact_bound_duplicate_routing import fixture


@pytest.mark.parametrize("kind", ["unrelated", "reverse", "wrong_time", "valid", "missing_status"])
def test_discovery_preflight_is_daily_only_and_preserves_quote_guard(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    monkeypatch.setenv("ODDS_API_IO_DISCOVER_SELECTED_BOOKMAKERS", "false")
    monkeypatch.setenv("ODDS_API_IO_ACCOUNT_QUOTA_ENABLED", "false")
    match, _, raw = fixture()
    match = replace(match, metadata={"provider_source_ids": {"sstats": "99"}})
    discovery = {k: v for k, v in raw.items() if k != "bookmakers"}
    if kind == "unrelated":
        discovery["home"], discovery["away"] = "Al Wahda", "Al Nawaeir"
    elif kind == "reverse":
        discovery["home"], discovery["away"] = discovery["away"], discovery["home"]
    elif kind == "wrong_time":
        from datetime import timedelta
        discovery["date"] = (match.commence_time + timedelta(hours=2)).isoformat()
    elif kind == "missing_status":
        discovery.pop("status")

    calls = []

    def response(url, params):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/events"):
            return 200, [discovery]
        assert url.endswith("/odds/multi")
        quote = deepcopy(raw)
        # Even the valid discovery must not bypass the actual quote guard.
        quote["away"] = "Wrong team"
        return 200, [quote]

    client_patch(monkeypatch, "app.providers.odds_api_io", response)
    provider = OddsApiIoProvider(SimpleNamespace(odds_api_io_key="test-key", odds_api_io_per_run_max=8))

    # Simulate the legacy loose matching route, independent of scorer versions.
    monkeypatch.setattr(provider, "_match_event", lambda event, matches: match if matches else None)
    offers, stats, _ = asyncio.run(provider.fetch_offers([match]))
    assert not offers
    diag = stats["line_diagnostics"][match.match_key]
    rejected = kind in {"unrelated", "reverse", "wrong_time"}
    assert calls == (["events"] if rejected else ["events", "multi"])
    assert stats["discovery_identity_rejected_events"] == int(rejected)
    if rejected:
        assert diag["reason"] == "discovery_fixture_identity_mismatch"
        assert diag["discovery_rejected_event_ids"] == [123]
        assert diag["accounts"] == {}
    else:
        assert diag["accounts"]["account1"]["result"] == "fixture_identity_mismatch"


def test_rejected_unbound_does_not_remove_verified_bound_route():
    exact, alias, raw = fixture()
    assert OddsApiIoProvider._discovery_identity_rejected(raw, alias, 123, {})
    assert not OddsApiIoProvider._discovery_identity_rejected(raw, alias, 123, {123: exact})
    assert not OddsApiIoProvider._discovery_identity_rejected(raw, exact, 123, {})
