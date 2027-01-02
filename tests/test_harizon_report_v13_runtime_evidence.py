from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts import harizon_report_runtime_repairs as report
from scripts import send_harizon_telegram_run_report_v5 as v5


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _scope() -> dict:
    now = datetime.now(UTC)
    return {
        "created_at_utc": now.isoformat(),
        "started_at_utc": (now - timedelta(minutes=10)).isoformat(),
        "github_run_id": "test-run",
        "github_run_attempt": "1",
    }


def _stamp(scope):
    return scope["created_at_utc"]


def test_repairs_bzzoiro_provider_and_overlap_lines(tmp_path):
    scope = _scope()
    scope["coverage"] = {"bzzoiro_odds_overlap_with_odds_api_io": 0}
    scope["samples"] = {"fallback_evaluated": [{"metrics": {"ev_pct": 100, "confirmation_sources_count": 2}}]}
    scope["top_reason"] = "insufficient_context"
    _write(
        tmp_path / "latest-sstats-bzzoiro-odds-merge.json",
        {
            "created_at_utc": _stamp(scope),
            "after_2plus_sources": 4,
            "bzzoiro": {"matches_with_offers": 8, "offers_added_to_pool": 32, "v2_primary": {"odds_best_rows": 39}},
        },
    )
    payload, text = report.patch(scope, "Главный текущий стопор: недостаточный контекст", export=tmp_path)
    assert "batch odds rows 39" in text
    assert "matches with offers 8" in text
    assert "secondary offers 32" in text
    assert "2+ source matches 4" in text
    assert "Bzzoiro runtime merge" in text
    assert "недостаточный контекст" in text
    assert payload["coverage"]["bzzoiro_odds_overlap_with_odds_api_io"] == 0
    assert "quality_score" not in payload["samples"]["fallback_evaluated"][0]["metrics"]
    assert "Bzzoiro overlap bridge" not in text


def test_separates_waiting_rows_from_post_snapshot_drops(tmp_path):
    scope = _scope()
    dropped = []
    for index in range(8):
        if index < 5:
            reasons = ["needs_next_cron_line_movement_recheck"]
            lifecycle = "awaiting_next_run"
        elif index == 5:
            reasons = ["current_ev_below_floor:1.0<2.9", "needs_next_cron_line_movement_recheck"]
            lifecycle = "awaiting_next_run"
        else:
            reasons = ["current_ev_below_floor:1.0<2.9"]
            lifecycle = "movement_failed"
        dropped.append({"guard": {"reasons": reasons, "line_movement_lifecycle_status": lifecycle}})
    path = tmp_path / "latest-line-movement-guard-report.json"
    row = {"updated_at_utc": _stamp(scope), "candidates_dropped": 8, "files": [{"dropped_sample": dropped}]}
    _write(path, row)
    payload, text = report.patch(scope, "Line guard: увидел 24, оставил 0, отложил 6, снял 2", export=tmp_path)
    assert payload["scoped_runtime_diagnostics"]["movement_sample"] == {
        "dropped_total": 8,
        "sample_classified": 8,
        "complete_sample": True,
        "waiting_in_sample": 6,
        "movement_only_in_sample": 5,
        "with_other_in_sample": 1,
        "removed_after_snapshot_in_sample": 2,
    }
    assert "только ожидание 5; другие блокеры 1; после снимка снято 2" in text
    row["candidates_dropped"] = 20
    _write(path, row)
    _, text = report.patch(scope, "", export=tmp_path)
    assert "частичной выборке 8/20" in text


def test_stale_sstats_deep_report_is_not_reused_when_current_step_skipped(tmp_path):
    scope = _scope()
    scope["api"] = {"sstats": {"deep_enriched": 48}}
    _write(
        tmp_path / "latest-runbot-discovery-first-prepare.json",
        {
            "created_at_utc": _stamp(scope),
            "steps": [
                {"name": "apply_sstats_deep_inventory_enrichment_v4", "status": "skipped"},
            ],
        },
    )
    _write(
        tmp_path / "latest-sstats-deep-inventory-enrichment.json",
        {
            "created_at_utc": "2026-07-23T19:08:18+00:00",
            "enriched_matches": 48,
        },
    )
    payload, text = report.patch(scope, "• SStats: deep-enriched 48", export=tmp_path)
    assert payload["api"]["sstats"] == {"deep_enriched": 0, "deep_status": "current_run_skipped"}
    assert "deep-enriched 48" not in text


def test_fresh_successful_sstats_deep_report_is_preserved(tmp_path):
    scope = _scope()
    _write(
        tmp_path / "latest-runbot-discovery-first-prepare.json",
        {
            "created_at_utc": _stamp(scope),
            "steps": [
                {"name": "apply_sstats_deep_inventory_enrichment_v4", "status": "ok"},
            ],
        },
    )
    _write(
        tmp_path / "latest-sstats-deep-inventory-enrichment.json",
        {
            "created_at_utc": _stamp(scope),
            "enriched_matches": 17,
        },
    )
    payload, text = report.patch(scope, "", export=tmp_path)
    assert payload["scoped_runtime_diagnostics"]["sstats_deep"] == {"deep_enriched": 17, "status": "fresh"}
    assert "17 (fresh)" in text


def test_scope_rejects_stale_future_wrong_attempt_and_unstamped_sidecars(tmp_path):
    scope = _scope()
    path = tmp_path / "latest.json"
    for row in (
        {"created_at_utc": (datetime.now(UTC) - timedelta(minutes=30)).isoformat()},
        {"created_at_utc": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()},
        {"created_at_utc": _stamp(scope), "github_run_id": "test-run", "github_run_attempt": "2"},
        {"created_at_utc": _stamp(scope), "github_run_id": "different", "github_run_attempt": "1"},
        {"enriched_matches": 10},
    ):
        _write(path, row)
        assert report.scoped_read(tmp_path, path.name, scope) is None
    _write(path, {"created_at_utc": _stamp(scope)})
    assert report.scoped_read(tmp_path, path.name, {"created_at_utc": _stamp(scope)}) is None
    assert report.scoped_read(tmp_path, path.name, scope) is not None


def test_legacy_report_credentials_alone_cannot_send(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("HARIZON_LEGACY_REPORT_SEND", "true")
    monkeypatch.delenv("PUBLISH_DRY_RUN", raising=False)
    monkeypatch.setattr(
        v5.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network forbidden"))
    )
    assert not v5.report_delivery_allowed()
    assert not v5.send_telegram("paper report")
    monkeypatch.setenv("PUBLISH_DRY_RUN", "true")
    assert not v5.report_delivery_allowed()
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("HARIZON_MANUAL_DRY_RUN", "true")
    assert not v5.report_delivery_allowed()
    monkeypatch.setenv("HARIZON_MANUAL_DRY_RUN", "false")
    monkeypatch.delenv("HARIZON_LEGACY_REPORT_SEND")
    assert not v5.report_delivery_allowed()
