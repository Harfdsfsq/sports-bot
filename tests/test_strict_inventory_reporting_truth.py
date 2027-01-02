import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.services.day_inventory import DayInventoryStore
from scripts import build_day_inventory_core as core
from scripts.build_day_inventory_core_v3 import install_strict_enrich, install_strict_merge


def test_discovery_only_strict_enrichment_resets_stale_publication_count():
    isolated = SimpleNamespace(CORE_PROVIDERS=core.CORE_PROVIDERS)
    install_strict_enrich(isolated)
    payload = {
        "counts": {"matches_ready_for_publish": 24, "matches_ready_for_model": 12},
        "matches": [{
            "coverage": {"ready_for_publish": True, "ready_for_model": True, "odds": True, "context": True},
            "source_ids": {"odds_api_io": "1", "sstats": "2", "bzzoiro": "3"},
        }],
    }
    result = isolated.enrich_payload_coverage(payload)
    assert result["counts"]["matches_ready_for_publish"] == 0
    assert result["counts"]["matches_ready_for_model"] == 0
    assert result["counts"]["matches_with_3_core_fixture_sources"] == 1
    assert not result["matches"][0]["coverage"]["ready_for_publish"]
    assert result["matches"][0]["coverage"]["evidence_basis"] == "fixture_discovery_only"


def test_repeated_core_build_distinguishes_fresh_from_persisted_card_shortfall(tmp_path, monkeypatch):
    kickoff = datetime.now(UTC) + timedelta(hours=2)
    day = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    def match(home, away, sid):
        return core.make_match(source="sstats", source_event_id=sid, league_name="England - Premier League",
                               home_team=home, away_team=away, commence_time=kickoff, metadata={})

    old = match("Lancaster", "Cambridge", "1001")
    new = match("Plymouth", "Oxford", "1002")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", day)
    monkeypatch.setenv("DAY_INVENTORY_MAX_MATCHES", "4")
    monkeypatch.setattr(core, "Settings", lambda: SimpleNamespace(app_timezone="Europe/Moscow"))
    monkeypatch.setattr(core, "merge_matches", core.merge_matches)
    monkeypatch.setattr(core, "enrich_payload_coverage", core.enrich_payload_coverage)
    install_strict_merge(core)
    install_strict_enrich(core)
    store = DayInventoryStore(timezone_name="Europe/Moscow")
    store.save_inventory(store.build_payload(local_date=day, matches=[old]))
    calls = []

    def provider(name, matches):
        async def fetch(settings, local_date):
            assert local_date == day
            calls.append(name)
            return matches, {"enabled": True}
        return fetch

    monkeypatch.setattr(core, "fetch_sstats", provider("sstats", [new]))
    for name in ("odds_api_io", "bzzoiro", "sportlogic"):
        monkeypatch.setattr(core, f"fetch_{name}", provider(name, []))
    assert asyncio.run(core.main_async()) == 0
    data = store.load_inventory(day)
    counts = data["counts"]
    assert sorted(calls) == sorted(core.CORE_PROVIDERS)
    assert counts["matches_after_top_cut"] == 1
    assert counts["matches_total"] == len(data["matches"]) == 2
    assert counts["target_shortfall"] == counts["fresh_selection_target_shortfall"] == 3
    assert counts["persisted_inventory_card_shortfall"] == 2
    assert counts["matches_ready_for_publish"] == 0
    report = json.loads(core.CORE_REPORT_PATH.read_text())
    assert report["target_shortfall_basis"] == "fresh_selection_cards"
    assert report["persisted_inventory_card_shortfall"] == 2
