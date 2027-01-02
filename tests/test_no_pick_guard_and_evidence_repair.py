from scripts.controlled_fallback_prepublish_guard import _should_block_send
from scripts.repair_inventory_source_counts import candidate_evidence


def test_controlled_fallback_prepublish_guard_allows_no_pick_report():
    text = """🧾 Отчёт по запуску бота\n❌ Прогнозов не было.\n\nОсновной слой качества не нашёл чистую ставку."""
    blocked, reason, details = _should_block_send(text, {})
    assert blocked is False
    assert reason == "non_pick_report"
    assert details["text_kind"] == "no_pick_or_diagnostic_report"


def test_controlled_fallback_prepublish_guard_still_blocks_real_pick_without_sources():
    text = """🔥 1 контролируемый прогноз на ближайшие 12 часов\n🎯 Ставка: Тотал — Меньше (3.5)\n💰 Сумма ставки: 5.00\nodds sources: 1\nконтекст: 2\nкачество 88.0\nуровень A"""
    blocked, reason, details = _should_block_send(text, {})
    assert blocked is True
    assert reason.startswith("telegram_price_odds_sources_below_min")
    assert details["odds_sources"] == 0  # text is not provider evidence


def test_controlled_fallback_prepublish_guard_requires_two_b_tier_contexts():
    text = "уровень B\nodds sources: 1\nконтекст: 1\nкачество 88.0"
    blocked, reason, details = _should_block_send(text, {})
    assert blocked is True
    assert reason == "telegram_price_odds_sources_below_min:0/2"
    assert details["min_odds_sources"] == 2
    assert details["min_context_sources"] == 2

    selected = {
        "tier": "B",
        "independent_odds_sources_count": 2,
        "confirmation_sources_count": 1,
        "quality_score": 88.0,
    }
    blocked, reason, details = _should_block_send("уровень B", selected)
    assert blocked is True
    assert reason == "telegram_context_sources_below_min:1/2"
    assert details["odds_sources"] == 2
    assert details["context_sources"] == 1
    selected["confirmation_sources_count"] = 2
    assert _should_block_send("уровень B", selected)[:2] == (True, "legacy_pick_delivery_retired")


def test_source_repair_does_not_infer_receipts_from_runtime_audit_sample_counts():
    candidate = {
        "match_key": "soccer|columbus crew 2|toronto 2|2026-05-25",
        "exact_odds_sources": ["bzzoiro", "odds_api_io_account1"],
        "exact_odds_sources_count": 2,
        "exact_books_count": 2,
        "context_sources": ["bzzoiro", "sstats", "clubelo", "model_xg"],
        "context_sources_count": 4,
        "confirmation_sources_count": 4,
    }
    ev = candidate_evidence(candidate, "latest-api-coverage-consensus-runtime-patch.json")
    assert set(ev["counts"].values()) == {0}
    assert ev["latest_odds_at"] is None
    assert ev["latest_context_at"] is None


def test_source_count_diagnostic_uses_only_exact_timestamped_quotes():
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    key = "soccer|alpha|beta|2026-12-26"
    kick = (now + timedelta(hours=2)).isoformat()
    raw = {
        "match_key": key,
        "kickoff_utc": kick,
        "observed_at": (now - timedelta(minutes=5)).isoformat(),
        "family": "totals",
        "selection": "Under",
        "point": 2.5,
        "price": 1.94,
    }
    candidate = {
        **raw,
        "raw_bucket_offers": [
            {**raw, "source": "odds_api_io_account1", "bookmaker": "Unibet"},
            {**raw, "source": "odds_api_io_account2", "bookmaker": "Bet365"},
            {**raw, "source": "bzzoiro", "bookmaker": "PARI", "selection": "Over"},
            {**raw, "source": "bzzoiro", "bookmaker": "William Hill", "price": 0},
            {
                **raw,
                "source": "sstats_pari",
                "bookmaker": "PARI",
                "observed_at": (now - timedelta(hours=3)).isoformat(),
            },
            {**raw, "source": "sstats_pari", "bookmaker": "Betano", "match_key": "different"},
        ],
    }
    ev = candidate_evidence(candidate, "test.json", now=now)
    assert ev["counts"]["independent_odds_sources_count"] == 1
    assert ev["counts"]["books_count"] == 2
    assert ev["latest_odds_at"] == raw["observed_at"]
    assert ev["context_sources"] == set()


def test_source_count_audit_preserves_dated_roster_and_aliases(tmp_path, monkeypatch):
    import json
    from scripts import repair_inventory_source_counts as repair

    monkeypatch.setattr(repair, "DAY_INV_DIR", tmp_path)
    monkeypatch.setattr(repair, "OUT", tmp_path / "report.json")
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-12-26")
    row = {
        "match_key": "m",
        "home_team": "A",
        "away_team": "B",
        "kickoff_utc": "2026-12-26T14:00:00Z",
        "source_ids": {"sstats": "1"},
        "metadata": {"books_count": 10, "odds_sources_count": 9},
    }
    data = json.dumps({"date_local": "2026-12-26", "matches": [row]})
    for name in ("2026-12-26.json", "current.json"):
        (tmp_path / name).write_text(data)
    assert repair.main() == 0
    assert (tmp_path / "2026-12-26.json").read_text() == data
    assert (tmp_path / "current.json").read_text() == data
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["inventory_changed"] is False
    assert report["counts"]["matches_total"] == 1
    assert report["counts"]["matches_with_2plus_price_confirmations"] == 0
    assert report["counts"]["matches_ready_for_publish"] == 0


def test_legacy_transport_never_sends_picks_even_with_explicit_flags(monkeypatch):
    from scripts import publish_controlled_fallback as fallback

    for name in ("PUBLISH_DRY_RUN", "CONTROLLED_FALLBACK_DRY_RUN", "HARIZON_MANUAL_DRY_RUN"):
        monkeypatch.setenv(name, "false")
    for name in (
        "CONTROLLED_FALLBACK_SEND_TELEGRAM",
        "CONTROLLED_FALLBACK_TELEGRAM_ENABLED",
        "CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT",
    ):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("RUN_MODE", "test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test")
    monkeypatch.setenv("TELEGRAM_TOKEN", "test")

    def forbidden(*args, **kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(fallback.request, "urlopen", forbidden)
    assert fallback.send_telegram("Ставка: тотал меньше 2.5")[0] is False
    disguised = "🧾 Отчёт по запуску бота\n❌ Прогнозов не было.\n🎯 Ставка: тотал 2.5"
    assert fallback.send_telegram(disguised)[0] is False
