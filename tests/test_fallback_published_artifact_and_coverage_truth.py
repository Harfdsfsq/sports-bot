from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import build_day_inventory_coverage_truth as truth
from scripts import sync_controlled_fallback_selected_to_ledger as fallback_sync
from scripts import sync_publication_ledger as ledger


def test_inventory_coverage_is_not_publication_readiness(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(truth, "DAY_INV_DIR", tmp_path)
    monkeypatch.setattr(truth, "OUT_JSON", tmp_path / "truth.json")
    monkeypatch.setattr(truth, "OUT_CSV", tmp_path / "truth.csv")
    monkeypatch.setattr(truth, "SUMMARY_PATH", tmp_path / "summary.json")
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-22")
    inv = {"date_local": "2026-05-22", "matches": [{
        "match_key": "soccer|acf fiorentina|atalanta|2026-05-22",
        "kickoff_utc": "2026-05-22T18:45:00+00:00",
        "home_team": "ACF Fiorentina", "away_team": "Atalanta BC",
        "source_ids": {"odds_api_io": "123", "bzzoiro": "345"},
        "odds_sources": ["odds_api_io", "bzzoiro"],
        "context_sources": ["sstats", "bzzoiro"],
        "books": ["Betfair Exchange", "Unibet"],
    }]}
    (tmp_path / "2026-05-22.json").write_text(json.dumps(inv))
    assert truth.main() == 0
    payload = json.loads((tmp_path / "truth.json").read_text())
    row = payload["rows"][0]
    assert row["strict_coverage_intersection"] is True
    assert row["ready_for_publish"] is False
    assert payload["counts"]["matches_strict_coverage_intersection"] == 1
    assert payload["counts"]["matches_ready_for_publish"] == 0
    assert payload["coverage_scope"] == "legacy_inventory_named_sources_not_current_market_evidence"


def _confirmed_report():
    sent = datetime(2026, 5, 22, 18, 30, tzinfo=UTC)
    row = {
        "dedupe_key": "abc", "match_key": "soccer|a|b|2026-05-22",
        "home_team": "A", "away_team": "B", "family": "totals",
        "selection": "Under", "point": 2.5, "odds": 2.1, "stake": 5.0,
        "commence_time": (sent + timedelta(hours=2)).isoformat(),
        "telegram_sent": True, "publication_lifecycle_status": "telegram_sent",
        "status": "pending",
    }
    return {
        "published": True, "dry_run": False, "status": "published",
        "selected": row, "selected_all": [row],
        "created_at": (sent - timedelta(minutes=5)).isoformat(),
        "telegram_result": json.dumps({"ok": True, "result": {"message_id": 123, "date": int(sent.timestamp())}}),
    }


def _isolate_ledger(monkeypatch, tmp_path):
    out = tmp_path / "exports"
    out.mkdir()
    monkeypatch.setattr(fallback_sync, "EXPORT_DIR", out)
    monkeypatch.setattr(fallback_sync, "REPORT_PATH", out / "sync.json")
    monkeypatch.setattr(ledger, "EXPORT_DIR", out)
    monkeypatch.setattr(ledger, "PUBLISHED_JSONL", tmp_path / "published.jsonl")
    monkeypatch.setattr(ledger, "SETTLED_JSONL", tmp_path / "settled.jsonl")
    monkeypatch.setattr(ledger, "PENDING_JSON", tmp_path / "pending.json")
    monkeypatch.setattr(ledger, "STATE_JSON", tmp_path / "state.json")
    monkeypatch.setattr(ledger, "collect_text_rows", lambda: [])
    return out


def test_confirmed_fallback_receipt_deduplicates_and_preserves_send_timestamp(tmp_path, monkeypatch):
    out = _isolate_ledger(monkeypatch, tmp_path)
    report = _confirmed_report()
    (out / "latest-controlled-fallback-report.json").write_text(json.dumps(report))
    # A paper row in the generic export must not be normalized into a real bet.
    (out / "latest-picks.json").write_text(json.dumps([{"match_key": "paper", "telegram_sent": False}]))
    assert len(ledger.collect_publication_rows()) == 1
    assert fallback_sync.main() == 0
    for name in ("latest-picks.json", "latest-bets.json", "latest-pending-bets.json"):
        rows = json.loads((out / name).read_text())
        assert len(rows) == 1
        assert rows[0]["match_key"] == report["selected"]["match_key"]
        assert rows[0]["published_at_utc"] == "2026-05-22T18:30:00+00:00"
        assert rows[0]["telegram_sent"] is True
    assert fallback_sync.main() == 0  # idempotent semantic merge
    assert len(ledger.iter_jsonl(ledger.PUBLISHED_JSONL)) == 1


@pytest.mark.parametrize("overrides", [
    {"dry_run": True}, {"published": False}, {"status": "send_failed"},
    {"telegram_result": ""}, {"published": "true"}, {"dry_run": None},
])
def test_unconfirmed_fallback_never_changes_existing_ledger(tmp_path, monkeypatch, overrides):
    out = _isolate_ledger(monkeypatch, tmp_path)
    report = _confirmed_report()
    report.update(overrides)
    (out / "latest-controlled-fallback-report.json").write_text(json.dumps(report))
    original = '{"old":"unmodified"}\n'
    ledger.PUBLISHED_JSONL.write_text(original)
    assert fallback_sync.selected_rows(report) == []
    assert ledger.collect_publication_rows() == []
    assert fallback_sync.main() == 0
    assert ledger.PUBLISHED_JSONL.read_text() == original
    assert not (out / "latest-bets.json").exists()


def test_only_explicitly_sent_selected_rows_are_admitted():
    report = _confirmed_report()
    report["selected_all"].append({**report["selected"], "match_key": "second", "telegram_sent": False})
    report["selected_all"].append({**report["selected"], "match_key": "third", "status": "generated"})
    report["selected_all"].append({**report["selected"], "match_key": "fourth", "commence_time": "2026-05-22T18:00:00Z"})
    assert [row["dedupe_key"] for row in fallback_sync.selected_rows(report)] == ["abc"]
