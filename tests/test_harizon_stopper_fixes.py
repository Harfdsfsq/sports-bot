from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_controlled_fallback_b_tier_rejects_legacy_single_bookmaker_contract(monkeypatch):
    mod = _load_module(Path("scripts/publish_controlled_fallback.py"), "publish_controlled_fallback_test")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_MIN_BOOKS", "1")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_MIN_CONTEXT_SOURCES", "2")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_MIN_CONFIRMATION_SOURCES", "2")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_REQUIRE_ODDS_SOURCES", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_REQUIRE_2_BOOKS_FOR_TELEGRAM", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_TIER_B_REQUIRE_INDEPENDENT_SOURCES", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_REQUIRE_LINE_MOVEMENT_FOR_TELEGRAM", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_PROXY_SINGLE_SOURCE_STRICT", "false")
    monkeypatch.setenv("CONTROLLED_FALLBACK_FINAL_MIN_EDGE_PP", "1.0")
    monkeypatch.setenv("CONTROLLED_FALLBACK_FINAL_MIN_EV_PCT", "2.0")

    candidate = {
        "family": "spreads",
        "bookmaker": "testbook",
        "raw_bucket_offers": [{"bookmaker": "testbook", "price": 1.91}],
    }
    metrics = {
        "odds": 1.91,
        "books_count": 1,
        "odds_sources_count": 0,
        "sources_count": 2,
        "confirmation_sources_count": 2,
        "confirmation_sources": ["sstats", "bzzoiro"],
        "confidence": 72.0,
        "quality_score": 74.0,
        "quality_score_source": "raw",
        "publication_score": 25.0,
        "canonical_edge_pp": 2.5,
        "canonical_ev_pct": 4.8,
        "quality_reasons": [],
    }

    tier_reasons = mod.tier_reasons("B", candidate, dict(metrics))
    assert "tier_b_books_below_min" in tier_reasons
    assert "tier_b_odds_sources_below_min:0/2" in tier_reasons

    final_reasons = mod.final_publish_guard_reasons(candidate, dict(metrics), "B")
    assert "telegram_publish_books_guard" in final_reasons
    assert "telegram_publish_odds_sources_guard" in final_reasons
    assert not any(reason.startswith("controlled_fallback_confirmation_sources_below_min") for reason in final_reasons)


def test_line_movement_key_is_stable_for_russian_english_totals(monkeypatch, tmp_path):
    mod = _load_module(Path("app/services/line_movement_state.py"), "line_movement_state_test")
    monkeypatch.setenv("LINE_MOVEMENT_STATE_PATH", str(tmp_path / "line.json"))
    monkeypatch.setenv("LINE_MOVEMENT_USE_SCHEDULED_CRON", "false")
    monkeypatch.setenv("LINE_MOVEMENT_MIN_RECHECK_MINUTES", "60")

    now = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
    kickoff = now + timedelta(hours=5)
    base = {
        "canonical_match_id": "match-1",
        "family": "totals",
        "point": 2.5,
        "odds": 2.10,
        "ev_pct": 8.0,
        "edge_pct": 4.0,
        "books_count": 1,
        "commence_time": kickoff.isoformat(),
    }
    first = dict(base, selection="Under 2.5")
    second = dict(base, selection="Меньше 2.5", odds=2.06, ev_pct=7.0, edge_pct=3.5)

    # These observations represent two cron runs, even under GitHub Actions.
    monkeypatch.setenv("GITHUB_RUN_ID", "first-observation")
    out1 = mod.evaluate_and_record_line_movement(first, object(), now=now)
    monkeypatch.setenv("GITHUB_RUN_ID", "second-observation")
    out2 = mod.evaluate_and_record_line_movement(second, object(), now=now + timedelta(minutes=130))

    assert out1["status"] == "awaiting_next_run"
    assert out2["status"] == "movement_confirmed"
    assert out1["line_key"] == out2["line_key"]


def _fixture_payload(day, count):
    return {
        "date_local": day,
        "matches": [
            {
                "canonical_match_id": f"fixture-{i}",
                "home_team": f"Home {i}",
                "away_team": f"Away {i}",
                "kickoff_utc": f"{day}T14:00:00+00:00",
                "source_ids": {"sstats": str(i + 1)},
            }
            for i in range(count)
        ],
        "counts": {"matches_total": count},
    }


def _inventory_guard(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    module_path = Path(os.environ.get("PATCH_BUILD_ROOT", ".")) / "scripts" / "guard_day_inventory_no_shrink.py"
    if not module_path.exists():
        module_path = Path(__file__).resolve().parents[1] / "scripts" / "guard_day_inventory_no_shrink.py"
    mod = _load_module(module_path, "guard_day_inventory_no_shrink_test")
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-06-10")

    # Exercise the guard itself, not unrelated legacy expansion/dedupe scripts.
    monkeypatch.setenv("DAY_INVENTORY_SEMANTIC_DEDUPE_ENABLED", "false")
    monkeypatch.setenv("DAY_INVENTORY_NO_SHRINK_RUN_TARGET_EXPAND", "false")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Moscow")
    day_dir = tmp_path / ".data" / "day_inventory"
    day_dir.mkdir(parents=True)
    return mod, day_dir


def test_day_inventory_guard_restores_larger_snapshot(monkeypatch, tmp_path):
    mod, day_dir = _inventory_guard(monkeypatch, tmp_path)
    big = _fixture_payload("2026-06-10", 300)
    small = _fixture_payload("2026-06-10", 160)
    (day_dir / "current.json").write_text(json.dumps(big), encoding="utf-8")
    snap = mod.snapshot()
    assert snap["best_matches"] == 300
    (day_dir / "current.json").write_text(json.dumps(small), encoding="utf-8")
    repaired = mod.repair()
    assert repaired["status"] == "promoted_current_high_watermark"
    restored = json.loads((day_dir / "current.json").read_text(encoding="utf-8"))
    assert len(restored["matches"]) == 300


def test_day_inventory_guard_rejects_wrong_day_and_duplicates(monkeypatch, tmp_path):
    mod, day_dir = _inventory_guard(monkeypatch, tmp_path)
    good = _fixture_payload("2026-06-10", 5)
    wrong_day = _fixture_payload("2026-06-09", 300)
    wrong_day["date_local"] = "2026-06-10"  # row dates, not just label, must match
    duplicates = _fixture_payload("2026-06-10", 300)
    duplicates["matches"][1]["source_ids"] = duplicates["matches"][0]["source_ids"]
    (day_dir / "current.json").write_text(json.dumps(good), encoding="utf-8")
    (day_dir / "latest.json").write_text(json.dumps(wrong_day), encoding="utf-8")
    (day_dir / "today.json").write_text(json.dumps(duplicates), encoding="utf-8")
    result = mod.repair()
    assert result["current_best_matches"] == 5
    assert json.loads((day_dir / "today.json").read_text())["matches"] == good["matches"]
    assert json.loads((day_dir / "latest.json").read_text())["matches"] == good["matches"]


def test_day_inventory_guard_never_promotes_identity_only_inventory(monkeypatch, tmp_path):
    mod, day_dir = _inventory_guard(monkeypatch, tmp_path)
    (day_dir / "current.json").write_text(
        json.dumps({"date_local": "2026-06-10", "matches": [{"id": i} for i in range(300)]})
    )
    assert mod.snapshot()["status"] == "no_inventory_found"
    assert not mod.SNAPSHOT_PATH.exists()
