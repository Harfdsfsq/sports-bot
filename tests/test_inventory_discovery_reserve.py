from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.schemas import Match
from app.services.daily_match_registry import DailyMatchRegistry, match_identity
from app.services.inventory_discovery_reserve import RESERVE_LIMIT, build_reserve, refill_registry

NOW = datetime(2026, 12, 26, 10, tzinfo=UTC)
DATE = "2026-12-26"


def fixture(home, away, event_id, kickoff=NOW + timedelta(hours=2)):
    return Match(source="sstats", source_event_id=str(event_id), sport_key="soccer",
                 home_team=home, away_team=away, commence_time=kickoff, league_name="League One",
                 home_team_norm=home.lower(), away_team_norm=away.lower(), league_key="league one",
                 metadata={"provider_source_ids": {"sstats": str(event_id)}, "core_inventory": True})


def payload(ranked, selected=(), generated=NOW - timedelta(hours=1)):
    return {"date_local": DATE, "discovery_reserve": build_reserve(ranked, selected, DATE, generated)}


def test_builder_saves_real_unselected_rows_separately_and_preserves_order():
    first = fixture("First", "Second", 1)
    second = fixture("Third", "Fourth", 2)
    third = fixture("Fifth", "Sixth", 3)
    ranked = [first, second, third]
    before = deepcopy(ranked)
    reserve = build_reserve(ranked, [first], DATE, NOW)
    assert [r["source_event_id"] for r in reserve["matches"]] == ["2", "3"]
    assert reserve["matches"][0]["metadata"]["provider_source_ids"] == {"sstats": "2"}
    assert ranked == before


def test_reserve_is_bounded_and_excludes_duplicate_ranked_rows():
    ranked = [fixture(f"Home {i}", f"Away {i}", i+1) for i in range(120)]
    reserve = build_reserve([ranked[0], *ranked], [], DATE, NOW)
    assert len(reserve["matches"]) == RESERVE_LIMIT
    assert len({r["source_event_id"] for r in reserve["matches"]}) == RESERVE_LIMIT


def test_refill_only_admits_new_cards_without_manufacturing_evidence(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    main = fixture("First", "Second", 1)
    registry.sync([main])
    duplicate = replace(main, source_event_id="2", metadata={"provider_source_ids": {"sstats": "2"}})
    shared_id = fixture("Different", "Opponent", 1)
    swap = fixture("Second", "First", 3)
    delayed = fixture("First", "Second", 4, NOW + timedelta(hours=3))
    valid = fixture("Third", "Fourth", 5)
    extra = fixture("Fifth", "Sixth", 6)
    data = payload([duplicate, shared_id, swap, delayed, valid, extra])
    before = deepcopy(data)
    marks = deepcopy(registry.data["published"])
    result = refill_registry(registry, data, timedelta(hours=24), target=2)
    assert result["accepted"] == 1
    assert result["skipped"]["duplicate_or_shared_identity"] == 2  # swapped and delayed share a ranked match key
    assert {match_identity(m) for m in registry.matches()} == {match_identity(main), match_identity(valid)}
    new = registry.data["matches"][match_identity(valid)]
    assert new["provider_ids"] == {"sstats": "5"}
    assert not new["evidence"]
    assert not registry.has_role(valid, "offers") and not registry.has_role(valid, "context")
    assert registry.data["published"] == marks
    assert data == before
    assert refill_registry(registry, data, timedelta(hours=24), target=2)["accepted"] == 0


def test_reserve_skips_expired_wrong_date_and_conflicting_source_id(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    expired = fixture("First", "Second", 1, NOW + timedelta(minutes=5))
    wrong_date = fixture("Third", "Fourth", 2, NOW + timedelta(days=1))
    conflicting = fixture("Fifth", "Sixth", 3)
    conflicting.metadata["provider_source_ids"]["sstats"] = "999"
    good = fixture("Seventh", "Eighth", 4)
    data = payload([expired, wrong_date, conflicting, good])
    assert len(data["discovery_reserve"]["matches"]) == 2  # wrong date and conflicting source excluded
    result = refill_registry(registry, data, timedelta(hours=24), target=2)
    assert result["accepted"] == 1 and result["skipped"]["invalid_or_outside_window"] == 1
    assert [m.home_team for m in registry.matches()] == ["Seventh"]


def test_future_or_other_day_reserve_is_ignored(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    row = fixture("First", "Second", 1)
    for data in (payload([row], generated=NOW + timedelta(minutes=1)),
                 {"date_local": "2026-12-27", "discovery_reserve": payload([row])["discovery_reserve"]},
                 {"date_local": DATE}):
        assert refill_registry(registry, data, timedelta(hours=24))["accepted"] == 0
    assert not registry.matches()


def test_refill_does_not_consume_reserve_on_full_registry(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    registry.sync([fixture("First", "Second", 1)])
    new = fixture("Third", "Fourth", 2)
    assert refill_registry(registry, payload([new]), timedelta(hours=24), target=1)["accepted"] == 0
    assert len(registry.matches()) == 1


def test_real_registry_cap_uses_only_vacancies_and_preserves_receipts(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    main = [fixture(f"FixtureHome{i}", f"FixtureAway{i}", i+1) for i in range(298)]
    registry.sync(main)
    key = match_identity(main[0])
    entry = registry.data["matches"][key]
    entry["evidence"]["sentinel"] = {"observed_at": NOW.isoformat(), "payload": {"source": "historical"}}
    original = deepcopy(entry)
    choices = [fixture("Lancaster", "Cambridge", 1001),
               fixture("Plymouth", "Oxford", 1002), fixture("Chelsea", "Brighton", 1003)]
    result = refill_registry(registry, payload(choices), timedelta(hours=24))
    assert result["accepted"] == 2
    assert len(registry.matches()) == 300
    assert registry.data["matches"][key] == original
    assert all(not registry.data["matches"][match_identity(m)]["evidence"] for m in choices[:2])
    assert match_identity(choices[2]) not in registry.data["matches"]


def test_reserve_respects_explicit_smaller_inventory_cap(tmp_path):
    registry = DailyMatchRegistry(tmp_path / "registry.json", NOW)
    data = payload([fixture("First", "Second", 1), fixture("Third", "Fourth", 2)])
    data["counts"] = {"target_matches": 1}
    assert refill_registry(registry, data, timedelta(hours=24))["accepted"] == 1


def test_core_builder_persists_unselected_discovery_without_extra_provider_calls(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from scripts import build_day_inventory_core as core
    from scripts.build_day_inventory_core_v3 import install_strict_enrich, install_strict_merge

    kickoff = datetime.now(UTC) + timedelta(hours=2)
    date = kickoff.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    raw = [fixture("Lancaster", "Cambridge", 1001, kickoff),
           fixture("Plymouth", "Oxford", 1002, kickoff), fixture("Chelsea", "Brighton", 1003, kickoff)]
    calls = []

    def provider(name, matches):
        async def fetch(settings, local_date):
            assert local_date == date
            calls.append(name)
            return matches, {"enabled": True}
        return fetch

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", date)
    monkeypatch.setenv("DAY_INVENTORY_MAX_MATCHES", "2")
    monkeypatch.setattr(core, "Settings", lambda: SimpleNamespace(app_timezone="Europe/Moscow"))
    monkeypatch.setattr(core, "fetch_sstats", provider("sstats", raw))
    for name in ("odds_api_io", "bzzoiro", "sportlogic"):
        monkeypatch.setattr(core, f"fetch_{name}", provider(name, []))
    # Install the same strict merge/coverage policy as the production wrapper.
    monkeypatch.setattr(core, "merge_matches", core.merge_matches)
    monkeypatch.setattr(core, "enrich_payload_coverage", core.enrich_payload_coverage)
    install_strict_merge(core)
    install_strict_enrich(core)
    assert asyncio.run(core.main_async()) == 0
    data = json.loads((tmp_path / ".data" / "day_inventory" / f"{date}.json").read_text())
    assert sorted(calls) == sorted(core.CORE_PROVIDERS)
    assert len(data["matches"]) == data["counts"]["matches_total"] == 2
    assert data["counts"]["matches_after_core_merge"] == 3
    assert data["counts"]["discovery_reserve_rows"] == 1
    assert data["counts"]["matches_with_odds"] == data["counts"]["matches_with_context"] == 0
    all_ids = {row["source_ids"]["sstats"] for row in data["matches"]}
    all_ids.update(row["source_event_id"] for row in data["discovery_reserve"]["matches"])
    assert all_ids == {"1001", "1002", "1003"}
