from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from scripts import patch_semantic_movement_current_price_guard as guard

NOW = datetime(2026, 7, 23, 16, tzinfo=UTC)


def _candidate():
    return {
        "match_key": "soccer|twente|ferencvaros|2026-07-23",
        "home_team": "FC Twente", "away_team": "Ferencváros TC",
        "commence_time": (NOW + timedelta(hours=2)).isoformat(),
        "family": "totals", "selection": "Меньше", "point": 2.5,
        "market_period": "full_match", "bookmaker": "Unibet",
        "source": "odds_api_io", "odds": 2.16,
    }


def _offer(candidate, **overrides):
    return {**candidate, "observed_at_utc": NOW.isoformat(), **overrides}


def _snapshot(tmp_path, monkeypatch, offers):
    path = tmp_path / "offers.json"
    path.write_text(json.dumps({"created_at_utc": NOW.isoformat(), "offers": offers}))
    monkeypatch.setattr(guard, "OFFER_PATHS", (path,))
    return path


def test_twente_fuzzy_alias_and_stale_selected_price_are_rejected(monkeypatch, tmp_path):
    row = _candidate()
    _snapshot(tmp_path, monkeypatch, [_offer(row, home_team="FC Twente Enschede", odds=2.35)])
    assert guard.semantic_integrity_reasons(row, now=NOW) == ["semantic_current_exact_selected_quote_missing"]
    _snapshot(tmp_path, monkeypatch, [_offer(row, odds=2.35), _offer(row, bookmaker="Bet365", odds=2.16)])
    diag = {}
    assert guard.semantic_integrity_reasons(row, diag, now=NOW) == ["semantic_selected_price_not_current:2.160/2.350"]
    assert diag["semantic_current_price_guard"]["current_price"] == 2.35


def test_exact_current_selected_receipt_is_diagnostic_not_movement_or_permission(monkeypatch, tmp_path):
    row = _candidate()
    _snapshot(tmp_path, monkeypatch, [_offer(row), _offer(row, bookmaker="Bet365", odds=2.45)])
    diag = {}
    assert guard.semantic_integrity_reasons(row, diag, now=NOW) == []
    assert diag["semantic_current_price_guard"]["publication_authority"] is False
    assert diag["semantic_current_price_guard"]["current_price"] == row["odds"]
    _snapshot(tmp_path, monkeypatch, [_offer(row), _offer(row, odds=2.35)])
    assert guard.semantic_integrity_reasons(row, now=NOW) == ["semantic_conflicting_selected_quotes"]


def test_missing_selected_book_or_stale_quote_never_falls_back(monkeypatch, tmp_path):
    row = _candidate()
    _snapshot(tmp_path, monkeypatch, [_offer(row, bookmaker="Bet365")])
    assert guard.semantic_integrity_reasons(row, now=NOW) == ["semantic_current_exact_selected_quote_missing"]
    assert guard.semantic_integrity_reasons({**row, "bookmaker": ""}, now=NOW) == ["semantic_selected_quote_identity_missing"]
    for timestamp in (None, (NOW - timedelta(hours=3)).isoformat(), (NOW + timedelta(minutes=1)).isoformat()):
        _snapshot(tmp_path, monkeypatch, [_offer(row, observed_at_utc=timestamp)])
        assert guard.semantic_integrity_reasons(row, now=NOW) == ["semantic_current_exact_selected_quote_missing"]


def test_match_total_does_not_use_team_total_half_or_wrong_fixture_price(monkeypatch, tmp_path):
    row = _candidate()
    _snapshot(tmp_path, monkeypatch, [
        _offer(row, family="teamtotals"), _offer(row, team_side="home"),
        _offer(row, market_period="first_half"), _offer(row, selection="Over"),
        _offer(row, commence_time=(NOW + timedelta(hours=3)).isoformat()),
        _offer(row, source="sstats_pari"), _offer(row, match_key="different"),
    ])
    assert guard.semantic_integrity_reasons(row, now=NOW) == ["semantic_current_exact_selected_quote_missing"]


def test_install_never_recovers_price_removes_reason_or_rewrites_history(monkeypatch, tmp_path):
    row = _candidate()
    source_path = _snapshot(tmp_path, monkeypatch, [_offer(row, odds=2.35)])
    before = source_path.read_bytes()
    saved = copy.deepcopy(row)
    base = SimpleNamespace(hard_reject_reasons=lambda *args: ["current_price_recheck_value_lost", "movement_failed"])
    assert guard.install(base)["status"] == "diagnostic_only"
    reasons = base.hard_reject_reasons(row, {}, {})
    assert "current_price_recheck_value_lost" in reasons
    assert "movement_failed" in reasons
    assert "legacy_semantic_diagnostics_not_publication_authority" in reasons
    assert row == saved and source_path.read_bytes() == before
    assert guard.sanitize_rescue_pool()["modified"] == 0
