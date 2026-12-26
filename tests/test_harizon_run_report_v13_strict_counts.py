from __future__ import annotations

import json


def test_strict_report_does_not_replace_joint_coverage_with_bookmaker_count():
    from scripts import send_harizon_telegram_run_report_v8 as report

    text = report.render(
        {
            "funnel": {"published_count": 0, "fallback_published_count": 0},
            "diagnostics": {
                "coverage_truth": {
                    "counts": {
                        "matches_total": 300,
                        "matches_with_2plus_price_confirmations": 156,
                        "matches_with_2plus_odds_sources": 17,
                        "matches_with_2plus_context_sources": 71,
                        "matches_ready_for_publish": 13,
                    }
                },
                "bookmaker_quorum_normalizer": {"normalized_inventory_2plus_books": 156},
            },
        }
    )
    assert "A/B legacy coverage intersection: 13/300 (4.3%)" in text
    assert "Ready publish fresh: н/д" in text
    assert "2+ подтверждения цены: 156/300 (52%)" in text
    assert "B-tier в активном native-процессе — только наблюдение" in text


def test_autonomous_section_uses_persisted_flat_ledgers(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from scripts import harizon_report_runtime_repairs as report

    now = datetime.now(UTC)
    scope = {"created_at_utc": now.isoformat(), "started_at_utc": (now - timedelta(minutes=5)).isoformat()}
    (tmp_path / "latest-autonomous-coverage-matrix.json").write_text(
        json.dumps(
            {
                "created_at_utc": now.isoformat(),
                "summary": {
                    "matches_total": 300,
                    "matches_full_2plus_coverage": 13,
                    "matches_with_2plus_exact_odds_sources": 17,
                    "matches_with_2plus_core_contexts": 71,
                },
            }
        )
    )
    (tmp_path / "latest-autonomous-prediction-ledger.json").write_text(
        json.dumps(
            [
                {"candidate_id": "a"},
                {"candidate_id": "b"},
            ]
        )
    )
    payload, rendered = report.patch(scope, "Отчёт", export=tmp_path)
    assert "13/300" in rendered
    assert "Prediction ledger: 2 строк" in rendered
    assert "не число публикаций" in rendered
    assert payload["scoped_runtime_diagnostics"]["historical_prediction_ledger_rows"] == 2
    assert "funnel" not in payload
