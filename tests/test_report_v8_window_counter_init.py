from scripts import send_harizon_telegram_run_report_v8 as report


def test_v8_current_inventory_windows_distinguish_zero_and_unmeasured():
    text = report.render({
        "diagnostics": {"bookmaker_quorum_normalizer": {"window_counts": {
            "0-4": {"matches": 0, "bookmaker_2plus": 0, "context_2plus": 0},
            "4-8": {"matches": 9, "bookmaker_2plus": 5, "context_2plus": 3,
                    "strict_ready_fresh": 2, "already_published": 1},
        }}},
    })
    assert "0-4 ч: матчей 0; 2+ бук 0; 2+ конт 0" in text
    assert "strict-ready fresh н/д; already sent н/д" in text
    assert "strict-ready fresh 2; already sent 1" in text
    assert "не финальный допуск" in text


def test_v8_reports_fresh_strict_and_already_sent_truth_counts():
    text = report.render({
        "coverage": {"day_inventory_total": 300, "matches_with_offers": 99,
                     "matches_with_context": 88, "ready_for_model": 77},
        "funnel": {"published_count": 4},
        "diagnostics": {"coverage_truth": {"counts": {
            "matches_total": 300, "matches_with_odds": 0, "matches_with_context": 0,
            "matches_ready_for_model": 0, "matches_with_2plus_price_confirmations": 0,
            "matches_with_2plus_odds_sources": 0, "matches_with_2plus_context_sources": 0,
            "matches_ready_for_publish": 0, "matches_ready_for_publish_strict": 0,
            "matches_strict_ready_already_published": 0,
        }}},
    })
    assert "1+ линия: 0/300 (0%) | 1+ контекст: 0/300 (0%)" in text
    assert "Готово для модели: 0/300 (0%)" in text
    assert "Ready publish fresh: 0 | already sent: 0" in text
    assert "Опубликовано: 4" in text


def test_v8_missing_joint_is_not_inferred_from_marginal_counts():
    text = report.render({"diagnostics": {"coverage_truth": {"counts": {
        "matches_total": 300, "matches_with_2plus_price_confirmations": 156,
        "matches_with_2plus_odds_sources": 17, "matches_with_2plus_context_sources": 71,
    }}}})
    assert "A/B legacy coverage intersection: н/д" in text
    assert "Ready publish fresh: н/д" in text


def test_retired_normalizer_never_overwrites_strict_coverage(monkeypatch):
    monkeypatch.setattr(report, "_base_build_payload", lambda: {"coverage": {}, "diagnostics": {}})
    monkeypatch.setattr(report, "_normalize_runtime_patched_sstats", lambda payload: None)

    def fake_load(path):
        if path == report.TRUTH_REPORT:
            return {"counts": {"matches_total": 300, "matches_ready_for_publish": 13,
                               "matches_with_2plus_price_confirmations": 156,
                               "matches_with_2plus_odds_sources": 17,
                               "matches_with_2plus_context_sources": 71}}
        if path == report.BOOKMAKER_NORMALIZER_PATH:
            return {"counts": {"matches_total": 300, "matches_ready_for_publish": 156}}
        return {}

    monkeypatch.setattr(report, "_load_json", fake_load)
    payload = report.build_payload()
    assert payload["diagnostics"]["coverage_truth"]["counts"]["matches_ready_for_publish"] == 13
    assert "A/B legacy coverage intersection: 13/300 (4.3%)" in report.render(payload)
