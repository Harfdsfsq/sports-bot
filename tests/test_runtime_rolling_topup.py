from __future__ import annotations

import json
from datetime import datetime, timezone

from app.services import top_inventory_runtime_scope_patch as scope


def _row(i: int, kickoff: str) -> dict:
    return {
        "date_local": "2026-05-31",
        "match_key": f"2026-05-31|old_home{i}|old_away{i}",
        "home_team": f"Old Home {i}",
        "away_team": f"Old Away {i}",
        "league_name": "Old League",
        "kickoff_utc": kickoff,
    }


def _future_match(i: int) -> dict:
    return {
        "source": "odds_api_io",
        "source_event_id": str(i),
        "sport_key": "soccer",
        "match_key": f"soccer|future_home_{i}|future_away_{i}|2026-06-01",
        "home_team": f"Future Home {i}",
        "away_team": f"Future Away {i}",
        "league_name": "Future League",
        "commence_time": "2026-05-31T22:00:00+00:00",
    }


def test_scope_result_never_replaces_frozen_roster_with_next_day_fixtures(monkeypatch, tmp_path):
    day = tmp_path / "day_inventory"
    out = tmp_path / "exports"
    day.mkdir()
    out.mkdir()
    monkeypatch.setattr(scope, "DAY_INV_DIR", day)
    monkeypatch.setattr(scope, "EXPORT_DIR", out)
    monkeypatch.setattr(scope, "REPORT_PATH", out / "latest-top-inventory-runtime-scope.json")
    monkeypatch.setattr(scope, "PROGRESSIVE_STATE_PATH", day / "progressive_coverage_state.json")
    monkeypatch.setattr(scope, "PROGRESSIVE_EXPORT_PATH", out / "latest-progressive-coverage-state.json")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Moscow")
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-31")
    monkeypatch.setenv("TOP_INVENTORY_RUNTIME_MAX_MATCHES", "300")
    monkeypatch.setenv("TOP_INVENTORY_RUNTIME_MIN_FUTURE_ROWS", "5")
    stale_rows = [_row(i, "2026-05-31T12:00:00+00:00") for i in range(300)]
    (day / "2026-05-31.json").write_text(json.dumps({"date_local": "2026-05-31", "matches": stale_rows}), encoding="utf-8")
    (day / "frozen_inventory_roster_2026-05-31.json").write_text(json.dumps({"date_local": "2026-05-31", "matches": stale_rows}), encoding="utf-8")

    roster = day / "frozen_inventory_roster_2026-05-31.json"
    original = roster.read_bytes()
    raw_future = [_future_match(i) for i in range(12)]
    # Even an old topup file or forged same-day label cannot authorize cross-date rows.
    old_topup = day / "runtime_topup_roster_2026-05-31.json"
    old_topup.write_text(json.dumps({"date_local": "2026-05-31", "matches": raw_future}))
    topup_original = old_topup.read_bytes()
    raw_future.append({**raw_future[0], "date_local": "2026-05-31", "match_key": stale_rows[0]["match_key"]})
    monkeypatch.setenv("TOP_INVENTORY_RUNTIME_ROLLING_TOPUP_ENABLED", "true")
    scoped, report = scope._scope_result("fetch_matches", raw_future, now_utc=datetime(2026, 5, 31, 15, 34, tzinfo=timezone.utc))
    assert scoped == []
    assert report["inventory_rows"] == 300
    assert report["runtime_topup_report"]["created"] is False
    assert report["fail_open"] is False
    assert roster.read_bytes() == original
    assert old_topup.read_bytes() == topup_original
    # Without a verified roster, neither admit raw rows nor wipe existing state.
    roster.unlink()
    (day / "2026-05-31.json").unlink()
    state = day / "progressive_coverage_state.json"
    state.write_text(json.dumps({"matches": {"record": stale_rows[0]}}))
    saved = state.read_bytes()
    scoped, report = scope._scope_result("fetch_matches", raw_future)
    assert scoped == []
    assert state.read_bytes() == saved
