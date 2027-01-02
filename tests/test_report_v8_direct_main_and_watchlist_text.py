def test_v8_report_has_direct_main_guard(monkeypatch, tmp_path):
    import json
    from scripts import send_harizon_telegram_run_report_v8 as report

    base = report.v7.v5
    for name in ("OUT_V5_JSON", "OUT_V5_TXT", "OUT_JSON", "OUT_TXT"):
        monkeypatch.setattr(base, name, tmp_path / (name + (".json" if name.endswith("JSON") else ".txt")))
    for name in ("TELEGRAM_CHAT_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(report, "build_payload", lambda: {"coverage": {"day_inventory_total": 300}})
    monkeypatch.setattr(base, "build_payload", base.build_payload)
    monkeypatch.setattr(base, "render", base.render)
    assert report.main() == 0
    payload = json.loads(base.OUT_JSON.read_text())
    assert payload["telegram_sent"] is False
    assert "Инвентарь дня: собрано 300/300" in base.OUT_TXT.read_text()


def test_fallback_watchlist_separates_prices_and_sources():
    from scripts.publish_controlled_fallback import build_no_pick_message

    text = build_no_pick_message({"watchlist": [{
        "home_team": "Alpha", "away_team": "Beta", "family": "totals",
        "selection": "Under", "point": 2.5,
        "metrics": {"canonical_ev_pct": 5, "books_count": 4,
                    "odds_sources_count": 1, "confirmation_sources_count": 2},
        "reject_reasons": ["tier_b_odds_sources_below_min:1/2"],
    }]})
    assert "букмекеров 4, источников линии 1, контекст 2" in text
    assert "не публикую" in text
    assert "линий 4" not in text


def test_fallback_watchlist_reports_missing_evidence_as_unknown():
    from scripts.publish_controlled_fallback import build_no_pick_message

    text = build_no_pick_message({"watchlist": [{
        "home_team": "Alpha", "away_team": "Beta", "family": "totals",
        "selection": "Under", "metrics": {"books_count": 0},
        "reject_reasons": ["proxy_single_book_guard"],
    }]})
    assert "букмекеров 0, источников линии н/д, контекст н/д" in text
