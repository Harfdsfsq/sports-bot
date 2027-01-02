from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts import send_harizon_telegram_run_report_v14 as v14
from scripts.send_harizon_telegram_run_report_v5 import render as legacy_render


def _timeout_report(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(v14, "EXPORT", tmp_path)
    monkeypatch.setattr(v14, "DEBUG", tmp_path / "debug.json")
    now = datetime.now(UTC)
    (tmp_path / "latest-main-run-lifecycle.json").write_text(json.dumps({
        "status": "running", "started_at_utc": (now - timedelta(minutes=12)).isoformat(),
    }))
    (tmp_path / "latest-run-bot-step-status.json").write_text("run bot failed or timed out with status 124\n")
    (tmp_path / "debug.json").write_text(json.dumps({"summary": {
        "started_time_utc": (now - timedelta(days=1)).isoformat(), "published_to_telegram": 2,
    }}))
    payload = {"status": "published", "funnel": {
        "raw_candidates": 8, "main_pipeline_published_count": 2, "fallback_published_count": 1,
    }}
    return v14.repair_payload(payload, now=now)


def test_timeout_report_does_not_present_zero_matrix_as_measurement(monkeypatch, tmp_path: Path) -> None:
    # v14 owns current-run lifecycle truth; exercise the real renderer wrapper.
    payload = _timeout_report(monkeypatch, tmp_path)
    text = v14.render_run_report(payload, legacy_render)
    assert payload["diagnostics"]["main_run_funnel_measured"] is False
    assert "не обновлены в этом run" in text
    assert "не являются измерением покрытия" in text
    assert "status 124" in text


def test_timeout_truth_marks_stale_candidate_diagnostics(monkeypatch, tmp_path: Path) -> None:
    payload = _timeout_report(monkeypatch, tmp_path)
    text = v14.render_run_report(payload, legacy_render)
    assert payload["status"] == "run_failed"
    assert payload["funnel"]["published_count"] == 0
    assert payload["funnel"]["raw_candidates"] == 0
    assert "основной prediction run не завершён" in text
    assert "сохранённые диагностики не выдаются за текущие" in text
    assert "Главная причина отсутствия свежего результата" in text


def test_previous_run_timeout_and_debug_do_not_contaminate_report(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(v14, "EXPORT", tmp_path)
    monkeypatch.setattr(v14, "DEBUG", tmp_path / "debug.json")
    now = datetime.now(UTC)
    old = (now - timedelta(days=1)).isoformat()
    (tmp_path / "latest-main-run-lifecycle.json").write_text(json.dumps({"status": "failed", "started_at_utc": old}))
    (tmp_path / "latest-run-bot-step-status.json").write_text("run bot failed or timed out with status 124\n")
    (tmp_path / "debug.json").write_text(json.dumps({"summary": {"started_time_utc": old, "published_to_telegram": 3}}))
    result = v14.repair_payload({"coverage": {}, "funnel": {}}, now=now)
    assert result["status"] != "run_failed"
    assert result["funnel"]["published_count"] == 0
    assert result["diagnostics"]["main_run_lifecycle"]["unscoped_step_status_ignored"] is True


def test_status_one_is_failure_not_timeout(monkeypatch, tmp_path: Path) -> None:
    implementation = v14._IMPL
    monkeypatch.setattr(implementation, "EXPORT", tmp_path)
    monkeypatch.setattr(implementation, "STEP_STATUS", tmp_path / "latest-run-bot-step-status.json")
    monkeypatch.setattr(implementation, "RUN_LOG", tmp_path / "latest-run-bot.log")
    monkeypatch.setattr(implementation, "DEBUG", tmp_path / "debug-last-run.json")
    monkeypatch.setattr(implementation, "LIFECYCLE", tmp_path / "latest-main-run-lifecycle.json")
    now = v14.datetime.now(v14.UTC)
    (tmp_path / "latest-main-run-lifecycle.json").write_text(
        '{"status":"failed","started_at_utc":"' + now.isoformat() + '"}',
        encoding="utf-8",
    )
    (tmp_path / "latest-run-bot-step-status.json").write_text(
        "run bot failed or timed out with status 1\n",
        encoding="utf-8",
    )
    (tmp_path / "latest-run-bot.log").write_text(
        "Traceback (most recent call last):\n"
        "SyntaxError: source code string cannot contain null bytes\n",
        encoding="utf-8",
    )

    truth = implementation._run_lifecycle_truth(now)

    assert truth["failed"] is True
    assert truth["timed_out"] is False
    assert truth["failure_reason"] == "runner_failed_status_1"
    assert truth["failure_detail"] == "SyntaxError: source code string cannot contain null bytes"


def test_fallback_publication_requires_current_confirmed_rows(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(v14, "EXPORT", tmp_path)
    monkeypatch.setattr(v14, "DEBUG", tmp_path / "debug.json")
    now = datetime.now(UTC)
    payload = {"coverage": {}, "funnel": {"fallback_published_count": 9}}
    artifact = tmp_path / "latest-controlled-fallback-report.json"
    report = {"created_at": (now - timedelta(days=1)).isoformat(), "status": "published", "published": True,
              "dry_run": False, "selected_count": 9, "selected_all": [{"dedupe_key": "one", "telegram_sent": True}]}
    artifact.write_text(json.dumps(report))
    assert v14.repair_payload(payload, now=now)["funnel"]["published_count"] == 0
    report["created_at"] = (now - timedelta(minutes=3)).isoformat()
    report["dry_run"] = True
    artifact.write_text(json.dumps(report))
    assert v14.repair_payload(payload, now=now)["funnel"]["published_count"] == 0
    report["dry_run"] = False
    report["selected_all"].extend([{"dedupe_key": "one", "telegram_sent": True}, {"dedupe_key": "two", "telegram_sent": False}])
    artifact.write_text(json.dumps(report))
    assert v14.repair_payload(payload, now=now)["funnel"]["published_count"] == 1
