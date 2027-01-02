import json
from datetime import UTC, datetime, timedelta

from scripts import send_harizon_telegram_run_report_v8 as report


def _payload(tmp_path, monkeypatch, *, stale=False, evaluated=None):
    now = datetime.now(UTC)
    payload = {"created_at_utc": now.isoformat(), "started_at_utc": (now - timedelta(minutes=5)).isoformat()}
    monkeypatch.setattr(report, "EXPORT_DIR", tmp_path)
    (tmp_path / "latest-controlled-fallback-report.json").write_text(
        json.dumps(
            {
                "created_at": (now - timedelta(hours=4) if stale else now).isoformat(),
                "candidates_seen": 0 if evaluated is None else len(evaluated),
                "evaluated": [] if evaluated is None else evaluated,
                "pool_counts": {
                    "rescue_not_in_day_inventory": 7,
                    "rescue_stale_or_outside_window": 4,
                    "day_inventory_membership_keys": 300,
                    "debug_candidates_before_quality": 20,
                },
            }
        )
    )
    report._apply_controlled_fallback_pool_status(payload)
    return payload


def test_v8_reports_fallback_pool_filters_before_quality_status(tmp_path, monkeypatch):
    payload = _payload(tmp_path, monkeypatch)
    text = report.render(payload)
    assert "кандидаты отфильтрованы до fallback" in text
    assert "candidates_filtered_before_fallback" in text
    assert payload["diagnostics"]["controlled_fallback_pool_filter_counts"] == {
        "rescue_not_in_day_inventory": 7,
        "rescue_stale_or_outside_window": 4,
    }
    stale = _payload(tmp_path, monkeypatch, stale=True)
    assert "Controlled fallback pool filter" not in report.render(stale)


def test_v8_renders_day_inventory_membership_filter_block(tmp_path, monkeypatch):
    payload = _payload(tmp_path, monkeypatch, evaluated=[{"candidate_id": "test"}])
    text = report.render(payload)
    assert "Controlled fallback pool filter" in text
    assert "rescue_not_in_day_inventory: 7" in text
    assert "кандидат не входит в frozen day inventory" in text
    assert "day_inventory_membership_keys" not in text
    assert "кандидаты отфильтрованы до fallback" not in text
