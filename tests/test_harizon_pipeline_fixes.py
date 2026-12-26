from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta


def test_retired_sportlogic_cannot_supply_odds_by_game_or_odds_row_id(monkeypatch):
    import httpx

    from app.providers.sportlogic_provider import SportLogicProvider

    def forbidden(*args, **kwargs):
        raise AssertionError("retired provider must not fetch odds or results")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setenv("SPORTLOGIC_API_KEY", "test-key")
    provider = SportLogicProvider()
    for fixture_id in (41200, "41200", 6631453, "6631453"):
        assert provider.get_odds(fixture_id) == []
        assert provider.get_results(fixture_id) == {}
    assert provider._stats("offers")["requests"] == 0


def test_progressive_coverage_state_resets_when_target_date_changes(tmp_path, monkeypatch):
    from app.services import progressive_coverage_runtime_patch as patch

    state_path = tmp_path / "progressive_coverage_state.json"
    export_path = tmp_path / "latest-progressive-coverage-state.json"
    latest_path = tmp_path / "latest.json"
    state_path.write_text(
        json.dumps(
            {
                "version": "progressive_coverage_v1",
                "date_local": "2026-05-12",
                "matches": {
                    "old": {
                        "match_key": "old",
                        "kickoff_utc": "2026-05-12T18:00:00+00:00",
                        "odds_sources": ["odds_api_io"],
                    }
                },
                "runs": [{"created_at_utc": "2026-05-12T00:00:00+00:00"}],
            }
        ),
        encoding="utf-8",
    )
    latest_path.write_text(json.dumps({"date_local": "2026-05-28", "matches": []}), encoding="utf-8")

    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-28")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Moscow")
    monkeypatch.setattr(patch, "STATE_PATH", state_path)
    monkeypatch.setattr(patch, "STATE_EXPORT_PATH", export_path)
    monkeypatch.setattr(patch, "DAY_INV_DIR", tmp_path)
    monkeypatch.setattr(patch, "ARCHIVE_DIR", tmp_path / "archive")

    state = patch._load_state()

    assert state["date_local"] == "2026-05-28"
    assert state["matches"] == {}
    assert "target_date_changed" in state.get("reset_reason", "")
    assert list((tmp_path / "archive").glob("*.json"))


def test_line_guard_ingests_watchlist_diagnostic_snapshots(tmp_path, monkeypatch):
    from scripts import update_day_inventory_priority_and_line_state as line_state

    exports = tmp_path / "exports"
    line_history = tmp_path / "line_history"
    exports.mkdir()
    line_history.mkdir()
    candidate_diag = exports / "latest-candidate-value-runtime-patch.json"
    candidate_diag.write_text(
        json.dumps(
            {
                "sample": [
                    {
                        "match_key": "soccer|a|b|2026-05-28",
                        "kickoff": "2026-05-28T11:00:00+00:00",
                        "family": "totals",
                        "selection": "Under",
                        "point": 2.0,
                        "odds": 2.28,
                        "canonical_ev_pct": 5.8,
                        "canonical_edge_pp": 2.5,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(line_state, "EXPORT_DIR", exports)
    monkeypatch.setattr(line_state, "LINE_HISTORY_DIR", line_history)
    monkeypatch.setattr(line_state, "LINE_GUARD_REPORT_PATH", exports / "latest-line-movement-guard-report.json")
    monkeypatch.setattr(line_state, "CANDIDATE_PATHS", [])
    monkeypatch.setattr(line_state, "WATCHLIST_SOURCE_PATHS", [candidate_diag])

    now = line_state.parse_dt("2026-05-28T03:00:00+00:00")
    assert now is not None
    report = line_state.mutate_candidate_files("2026-05-28", now)

    assert report["candidate_files_seen"] == 0
    assert report["watchlist_candidates_seen"] == 1
    assert report["watchlist_snapshots_written"] == 1
    history = json.loads((line_history / "2026-05-28.json").read_text(encoding="utf-8"))
    assert history["lines"]


def test_market_family_guard_rejects_one_source_even_under_legacy_relief(monkeypatch):
    from app.services import market_family_publication_guard as guard

    candidate = {
        "family": "totals",
        "selection": "Under 2.5",
        "source_summary": {"odds_sources": ["odds_api_io"], "odds_sources_count": 1},
        "raw_bucket_offers": [{"source": "odds_api_io", "family": "totals", "point": 2.5, "price": 2.0}],
        "point": 2.5,
    }
    monkeypatch.setenv("PUBLICATION_REQUIRE_MIN_ODDS_SOURCES", "true")
    monkeypatch.setenv("PUBLICATION_MIN_ODDS_SOURCES", "2")

    kept, blocked = guard._filter_candidates([candidate])
    assert kept == []
    assert 'insufficient_publication_odds_sources' in blocked[0]['reason']
    monkeypatch.setenv("PUBLICATION_REQUIRE_MIN_ODDS_SOURCES", "false")
    monkeypatch.setenv("PUBLICATION_MIN_ODDS_SOURCES", "1")
    assert guard._filter_candidates([candidate])[0] == []


def test_market_family_guard_telegram_odds_text_cannot_authorize_delivery(monkeypatch):
    from app.services import market_family_publication_guard as guard

    text = "🎯 Ставка: Тотал меньше 2.5\nodds sources 1"
    monkeypatch.setenv("CONTROLLED_FALLBACK_REQUIRE_2_ODDS_SOURCES_FOR_TELEGRAM", "false")
    assert "telegram_insufficient_odds_sources:1<2" in guard._text_block_reasons(text)
    monkeypatch.setenv("CONTROLLED_FALLBACK_REQUIRE_2_ODDS_SOURCES_FOR_TELEGRAM", "true")
    assert "telegram_insufficient_odds_sources:1<2" in guard._text_block_reasons(text)
    assert 'legacy_pick_text_not_publication_evidence' in guard._text_block_reasons(text.replace('1', '9'))
    response = guard._fake_response("https://api.telegram.org/botTEST/sendMessage", ["blocked"])
    assert response.status_code == 403
    assert response.json()['ok'] is False
    assert 'result' not in response.json()


def test_sportlogic_active_odds_embedded_game_fallback_filters_requested_date(monkeypatch):
    from app.services import sportlogic_query_runtime_guard as guard

    class Provider:
        timeout = 1
        def __init__(self):
            self.calls = 0
        def _budget_left(self):
            return True
        def _headers(self):
            return {}
        def _extract_odds_rows(self, payload):
            return payload.get("data", [])
        def _extract_list(self, payload):
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                return payload["data"]
            return []
        def _fixture_datetime(self, row):
            return guard.datetime.fromisoformat(row["start_time"].replace("Z", "+00:00"))
        def _event_id(self, row):
            return str(row.get("game_id") or row.get("id") or "")
        def _game_id(self, row):
            return str(row.get("game_id") or "")
        async def _get_json(self, client, path, params, stats, preview):
            self.calls += 1
            assert path == "/odds"
            return {
                "data": [
                    {"id": 999, "game_id": 123, "game": {"id": 123, "start_time": "2026-05-28T18:00:00Z"}},
                    {"id": 1000, "game_id": 124, "game": {"id": 124, "start_time": "2026-05-02T18:00:00Z"}},
                ]
            }

    monkeypatch.setenv("SPORTLOGIC_ACTIVE_ODDS_FALLBACK_ENABLED", "true")
    provider = Provider()
    stats = {}
    preview = {}

    import asyncio
    rows = asyncio.run(guard._load_games_from_active_odds(provider, ["2026-05-28"], stats, preview))

    assert [row["id"] for row in rows] == [123]
    assert stats["active_odds_rows_seen"] == 2
    assert stats["active_odds_recovered_fixtures"] == 1


def _movement_candidate(now, minutes=240):
    return {
        "match_key": "soccer|jazz|salpa|2026-05-28",
        "family": "totals", "selection": "Under 2.5", "point": 2.5,
        "commence_time": (now + timedelta(minutes=minutes)).isoformat(),
        "bookmaker": "Unibet", "odds": 2.0, "ev_pct": 5.0, "edge_pct": 3.0,
    }


def _movement_settings(monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setenv("LINE_MOVEMENT_STATE_PATH", str(tmp_path / "lines.json"))
    monkeypatch.setenv("LINE_MOVEMENT_USE_SCHEDULED_CRON", "true")
    monkeypatch.setenv("LINE_MOVEMENT_CRON_INTERVAL_MINUTES", "120")
    monkeypatch.setenv("LINE_MOVEMENT_MIN_RECHECK_MINUTES", "60")
    monkeypatch.setenv("LINE_MOVEMENT_MIN_LEAD_MINUTES", "30")
    monkeypatch.setenv("LINE_MOVEMENT_MAX_ADVERSE_DRIFT_PCT", "3")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Moscow")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("HARIZON_RUN_ID", raising=False)
    return SimpleNamespace(line_movement_next_run_minutes=120)


def test_controlled_fallback_wrapper_cannot_enable_delivery_or_enrichment(monkeypatch, tmp_path):
    import os
    from scripts import publish_controlled_fallback_guarded as guarded
    from scripts import publish_controlled_fallback_guarded_v20 as v20
    monkeypatch.chdir(tmp_path)
    for key in guarded.PAPER_ENV:
        monkeypatch.setenv(key, "false" if "DRY_RUN" in key else "true")
    monkeypatch.setenv("ODDS_API_IO_MAX_HTTP_REQUESTS_PER_RUN", "3")
    calls = []

    def diagnostic():
        assert not guarded.base.fallback_delivery_allowed()
        assert os.environ["ODDS_API_IO_MAX_HTTP_REQUESTS_PER_RUN"] == "3"
        assert all(os.environ[k] == v for k, v in guarded.PAPER_ENV.items())
        calls.append(True)
        return 0

    monkeypatch.setattr(guarded.base, "main", diagnostic)
    assert guarded.main() == v20.main() == 0
    assert calls == [True, True]
    assert os.environ["PUBLISH_DRY_RUN"] == "false"
    assert not list(tmp_path.iterdir())


def test_native_movement_does_not_trust_candidate_confirmed_flag(monkeypatch, tmp_path):
    from app.services.line_movement_state import evaluate_and_record_line_movement
    settings = _movement_settings(monkeypatch, tmp_path)
    now = datetime(2026, 5, 28, 12, 0, tzinfo=UTC)
    row = _movement_candidate(now)
    row["line_movement_guard"] = {"passed": True, "status": "movement_confirmed"}
    result = evaluate_and_record_line_movement(row, settings, now=now)
    assert result["status"] == "awaiting_next_run"
    assert result["passed"] is False


def test_native_movement_confirmed_only_from_recorded_later_quote(monkeypatch, tmp_path):
    from app.services.line_movement_state import evaluate_and_record_line_movement
    settings = _movement_settings(monkeypatch, tmp_path)
    now = datetime(2026, 5, 28, 12, 0, tzinfo=UTC)
    row = _movement_candidate(now)
    assert not evaluate_and_record_line_movement(row, settings, now=now)["passed"]
    assert evaluate_and_record_line_movement(row, settings, now=now + timedelta(minutes=70))["status"] == "movement_confirmed"


def test_last_window_adverse_movement_remains_blocked(monkeypatch, tmp_path):
    from app.services.line_movement_state import evaluate_and_record_line_movement
    settings = _movement_settings(monkeypatch, tmp_path)
    now = datetime(2026, 5, 28, 12, 0, tzinfo=UTC)
    row = _movement_candidate(now, minutes=180)
    evaluate_and_record_line_movement(row, settings, now=now)
    row["odds"] = 2.25
    result = evaluate_and_record_line_movement(row, settings, now=now + timedelta(minutes=130))
    assert result["status"] == "movement_failed"
    assert result["passed"] is False


def test_native_movement_waits_for_later_snapshot_not_same_run(monkeypatch, tmp_path):
    from app.services.line_movement_state import evaluate_and_record_line_movement
    settings = _movement_settings(monkeypatch, tmp_path)
    now = datetime(2026, 5, 28, 12, 0, tzinfo=UTC)
    row = _movement_candidate(now)
    monkeypatch.setenv("GITHUB_RUN_ID", "test-run")
    evaluate_and_record_line_movement(row, settings, now=now)
    result = evaluate_and_record_line_movement(row, settings, now=now + timedelta(minutes=70))
    assert result["status"] == "awaiting_next_run"
    assert not result["passed"]


def test_legacy_wrapper_actual_empty_paper_run_has_no_delivery(monkeypatch, tmp_path):
    import httpx
    import requests
    from scripts import publish_controlled_fallback_guarded as guarded

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONTROLLED_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("CONTROLLED_FALLBACK_SEND_TELEGRAM", "true")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT", "true")
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_DRY_RUN", "false")

    def forbidden(*args, **kwargs):
        raise AssertionError("legacy paper run must not contact a provider or Telegram")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "send", forbidden)
    assert guarded.main() == 0
    report = json.loads((tmp_path / ".data/exports/latest-controlled-fallback-report.json").read_text())
    assert report["dry_run"] is True
    assert report["published"] is False
    assert report["candidates_seen"] == 0
    assert not (tmp_path / ".data/fallback-sent-index.json").exists()
