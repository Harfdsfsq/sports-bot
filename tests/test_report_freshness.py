from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from scripts import build_detailed_run_report as detailed
from scripts import day_inventory_aliases
from scripts import publish_controlled_fallback as fallback
from scripts import send_enhanced_telegram_run_report as enhanced

UTC = timezone.utc


def payload(stamp: str):
    return {"created_at_utc": stamp}


def test_enhanced_report_uses_newest_payload_as_reference():
    old = payload("2026-04-27T01:26:52+00:00")
    new = payload("2026-05-05T19:07:33+00:00")

    reference = enhanced.newest_timestamp(old, new)

    assert reference == datetime(2026, 5, 5, 19, 7, 33, tzinfo=UTC)
    assert not enhanced.is_fresh(old, reference)
    assert enhanced.is_fresh(new, reference)


def test_detailed_report_marks_stale_fallback_unusable():
    old_fallback = payload("2026-04-26T22:32:02+00:00")
    current_run = payload("2026-05-05T19:07:33+00:00")
    reference = detailed.newest_timestamp(old_fallback, current_run)

    row = detailed.freshness_row("fallback", old_fallback, reference)

    assert row["present"] is True
    assert row["fresh"] is False
    assert row["age_minutes_vs_reference"] > 60 * 24


def test_controlled_fallback_rejects_stale_artifact_payload():
    old_fallback = payload("2026-04-26T22:32:02+00:00")
    current_run = payload("2026-05-05T19:07:33+00:00")
    reference = fallback.newest_timestamp(old_fallback, current_run)

    assert not fallback.is_payload_fresh(old_fallback, reference)
    assert fallback.is_payload_fresh(current_run, reference)


def test_day_inventory_aliases_skip_non_current_target(monkeypatch):
    monkeypatch.setenv("DAY_INVENTORY_CURRENT_DATE", "2026-05-16")
    writes = []

    def fake_write(path, payload):
        writes.append((path, payload))

    result = day_inventory_aliases.write_current_aliases(Path(".codex_tmp"), "2026-05-17", {"matches": []}, fake_write)

    assert result["status"] == "skipped"
    assert writes == []


def test_day_inventory_aliases_update_current_target(monkeypatch):
    monkeypatch.setenv("DAY_INVENTORY_CURRENT_DATE", "2026-05-16")
    writes = []

    def fake_write(path, payload):
        writes.append(path)

    result = day_inventory_aliases.write_current_aliases(Path(".codex_tmp"), "2026-05-16", {"matches": []}, fake_write)

    assert result["status"] == "ok"
    assert [path.name for path in writes] == ["latest.json", "current.json", "today.json"]


def test_detailed_report_does_not_use_checkout_mtime_as_run_evidence(tmp_path, monkeypatch):
    path = tmp_path / "summary.json"
    detailed._write(path, {"matches_seen": 300})
    monkeypatch.setattr(detailed, "SUMMARY_SOURCES", (("run-summary", path),))
    report, freshness = detailed._resolve_summary()
    assert freshness["stale"] is True
    assert freshness["selected_timestamp_utc"] is None
    assert detailed._payload_ts({"matches_seen": 300}, path) is None


def test_detailed_report_excludes_stale_fallback_and_never_treats_selection_as_send(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    summary = {"current_time_utc": now.isoformat(), "matches_seen": 1,
               "published_to_telegram": 0, "dry_run": True}
    detailed._write(Path(".data/exports/latest-run-summary.json"), summary)
    fallback_path = Path(".data/exports/latest-controlled-fallback-report.json")
    detailed._write(fallback_path, {"created_at_utc": "2026-01-01T00:00:00Z",
                                   "selected_count": 1, "published": True})
    result = detailed.build()
    assert result["fallback_freshness"]["fresh"] is False
    assert result["candidate_counts"]["selected_count"] is None
    assert result["published"] is False
    detailed._write(fallback_path, {"created_at_utc": now.isoformat(), "selected_count": 1})
    fresh = detailed.build()
    assert fresh["fallback_freshness"]["fresh"] is True
    assert fresh["candidate_counts"]["selected_count"] == 1
    assert fresh["published"] is False


def test_summary_rejects_future_timestamp_and_stale_previous_run_fallback(tmp_path, monkeypatch):
    from datetime import timedelta

    now = datetime.now(UTC)
    fresh = tmp_path / "fresh.json"
    future = tmp_path / "future.json"
    detailed._write(fresh, {"current_time_utc": now.isoformat(), "matches_seen": 12})
    detailed._write(future, {"current_time_utc": (now + timedelta(hours=2)).isoformat(), "matches_seen": 99})
    monkeypatch.setattr(detailed, "SUMMARY_SOURCES", (("future", future), ("fresh", fresh)))
    summary, freshness = detailed._resolve_summary()
    assert summary["matches_seen"] == 12 and freshness["selected"] == "fresh"
    previous = {"created_at_utc": (now - timedelta(hours=2)).isoformat()}
    assert detailed.freshness_row("fallback", previous, now)["fresh"] is False
