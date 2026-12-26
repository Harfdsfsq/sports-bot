import asyncio
import importlib
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.services.daily_match_registry import DailyMatchRegistry, match_identity
from app.services.daily_quality_runner import DailyQualityRunner
from tests.test_free_api_enrichment import fixture, history_rows, targeted_provider


def setup_runner(tmp_path, now=None):
    now = now or datetime.now(UTC)
    m, p = fixture(now), targeted_provider()
    context = p._build_team_form_contexts([m], history_rows(now), {"team_form_examples": []})[m.match_key]
    stamp = (now - timedelta(hours=1)).isoformat()
    context.details["daily_source_observed_at"] = stamp
    r = DailyQualityRunner.__new__(DailyQualityRunner)
    r.registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    r.registry.sync([m])
    r.registry.record("sstats", "context", [m], {m.match_key: context}, {}, observed_at=now)
    r.inventory_matches, r.work_plan, r.settings = [m], {}, p.settings
    r._provider_name = lambda _: "sstats"
    return r, p, m, context, stamp


@pytest.mark.parametrize("change", ["normal", "removed", "expired", "replaced"])
def test_standings_never_resurrect_or_overwrite_obsolete_form(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)
    r, p, m, context, stamp = setup_runner(tmp_path)
    row = r.registry.data["matches"][match_identity(m)]
    previous = deepcopy(row["evidence"]["sstats:context"])

    async def standings(provider, matches, contexts, stats):
        contexts[m.match_key].details["sstats_standings"] = {"home_rank": 1, "away_rank": 2}
        contexts[m.match_key].payload["verified_standings"] = {"home": {}, "away": {}}
        # Mutation of a detached enrichment copy must not alter stored form.
        assert row["evidence"]["sstats:context"]["observed_at"] == previous["observed_at"]
        assert "sstats_standings" not in row["evidence"]["sstats:context"]["payload"]["details"]
        assert "verified_standings" not in row["evidence"]["sstats:context"]["payload"]["payload"]
        if change == "removed":
            row["evidence"].pop("sstats:context")
        elif change == "expired":
            row["evidence"]["sstats:context"]["observed_at"] = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
        elif change == "replaced":
            new = replace(context, expected_home=2.6, details={**context.details,
                          "daily_source_observed_at": (datetime.now(UTC) - timedelta(minutes=20)).isoformat()})
            r.registry.record("sstats", "context", [m], {m.match_key: new}, {})

    monkeypatch.setattr(importlib.import_module("app.services.sstats_standings"), "enrich_standings", standings)
    result, _, _ = asyncio.run(r._fetch_provider(p, "fetch_context", [], empty_data={}))
    if change == "normal":
        assert result[m.match_key].details["sstats_standings"]["home_rank"] == 1
        assert row["evidence"]["sstats:context"]["observed_at"] == stamp
    elif change in {"removed", "expired"}:
        assert m.match_key not in result
        if change == "removed":
            assert "sstats:context" not in row["evidence"]
    else:
        assert result[m.match_key].expected_home == 2.6
        assert "sstats_standings" not in result[m.match_key].details


@pytest.mark.parametrize("hour,inventory", [(10, 2), (19, 1)])
def test_same_day_kickoff_collision_is_visible_but_never_transfers_evidence(tmp_path, monkeypatch, hour, inventory):
    monkeypatch.chdir(tmp_path)
    now = datetime(2026, 11, 12, hour, 30, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    for module in ("daily_match_registry", "daily_quality_runner"):
        monkeypatch.setattr(importlib.import_module("app.services." + module), "datetime", FixedClock)
    r, p, first, _, _ = setup_runner(tmp_path, now)
    second = replace(first, commence_time=first.commence_time + timedelta(hours=1))
    assert first.match_key == second.match_key and match_identity(first) != match_identity(second)
    r.registry.sync([second])
    r.inventory_matches = [first, second]
    snapshot = deepcopy(r.registry.data["matches"])
    assert len(r.registry.matches()) == 2
    assert not r.registry.runtime_matches()
    assert not r.registry.targets("sstats", "context")
    result, stats, _ = asyncio.run(r._fetch_provider(p, "fetch_context", [], empty_data={}))
    assert result == {} and stats["assigned_matches"] == 0
    assert r.registry.data["matches"] == snapshot
    assert "sstats:context" not in r.registry.data["matches"][match_identity(second)]["evidence"]
    coverage = r.registry.coverage()
    assert coverage["runtime_identity_quarantined"] == 2
    # Inventory is scoped to Moscow's date, while collision keys use UTC.
    # At 19:30 UTC the second kickoff is already on the next Moscow day.
    assert coverage["inventory"] == inventory and coverage["near_ready"] == 0
    # Once authoritative inventory correction removes the conflicting record,
    # the original receipt becomes usable without moving or re-dating it.
    r.registry.data["matches"].pop(match_identity(second))
    assert len(r.registry.runtime_matches()) == 1
    assert r.registry.cached("sstats", "context", first)


def _rescheduled_pair(now):
    def metadata(kickoff, refresh, with_odds):
        raw = {
            "id": 123, "date": kickoff.isoformat(), "dateUtc": int(kickoff.timestamp()),
            "homeTeam": {"id": 11, "name": "Home"},
            "awayTeam": {"id": 12, "name": "Away"},
        }
        result = {
            "provider_source_ids": {"sstats": "123"},
            "sstats_fixture": raw,
            "day_inventory_refresh": {"last_fixture_refresh_utc": refresh.isoformat()},
        }
        if with_odds:
            result["provider_source_ids"]["odds_api_io"] = "456"
            result["raw_event"] = {"id": 456, "home": "Home", "away": "Away",
                                   "date": kickoff.isoformat(), "status": "pending"}
        return result

    old_kickoff, new_kickoff = now + timedelta(hours=5), now + timedelta(hours=2)
    old = replace(fixture(now), commence_time=old_kickoff,
                  metadata=metadata(old_kickoff, now - timedelta(hours=6), False))
    new = replace(fixture(now), commence_time=new_kickoff,
                  metadata=metadata(new_kickoff, now - timedelta(minutes=10), True))
    return old, new


@pytest.mark.parametrize("problem", [
    "none", "same_refresh", "reversed_team_ids", "wrong_odds_id", "wrong_odds_time",
    "wrong_odds_team", "old_confirmed_by_other_source", "future_refresh", "old_publication",
    "ambiguous_third", "wrong_sstats_timestamp", "old_independent_evidence",
])
def test_rescheduled_fixture_requires_newer_independent_evidence(tmp_path, problem):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    old, new = _rescheduled_pair(now)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    if problem == "same_refresh":
        new.metadata["day_inventory_refresh"] = old.metadata["day_inventory_refresh"]
    elif problem == "reversed_team_ids":
        new.metadata["sstats_fixture"]["homeTeam"]["id"] = 12
    elif problem == "wrong_odds_id":
        new.metadata["raw_event"]["id"] = 999
    elif problem == "wrong_odds_time":
        new.metadata["raw_event"]["date"] = old.commence_time.isoformat()
    elif problem == "wrong_odds_team":
        new.metadata["raw_event"]["home"] = "Home U21"
    elif problem == "old_confirmed_by_other_source":
        old.metadata["provider_source_ids"]["odds_api_io"] = "777"
    elif problem == "future_refresh":
        new.metadata["day_inventory_refresh"]["last_fixture_refresh_utc"] = (now + timedelta(hours=1)).isoformat()
    elif problem == "wrong_sstats_timestamp":
        new.metadata["sstats_fixture"]["dateUtc"] = int(old.commence_time.timestamp())
    registry.sync([old])
    old_entry = registry.data["matches"][match_identity(old)]
    old_entry["evidence"]["sstats:context"] = {"old_receipt": True}
    if problem == "old_independent_evidence":
        old_entry["evidence"]["odds_api_io:offers"] = {"old_receipt": True}
    if problem == "old_publication":
        old_entry["publication"] = {"match_id": match_identity(old)}
    items = [new]
    if problem == "ambiguous_third":
        third = replace(old, commence_time=old.commence_time + timedelta(minutes=10))
        items.append(third)
    registry.sync(items)
    assert old_entry["evidence"]["sstats:context"] == {"old_receipt": True}
    assert registry.data["matches"][match_identity(new)]["evidence"] == {}
    if problem == "none":
        assert set(m.commence_time for m in registry.matches()) == {new.commence_time}
        assert len(registry.runtime_matches()) == 1
        assert registry.rescheduled_fixture_records()[match_identity(old)]["replacement_match_id"] == match_identity(new)
        # Reopening/refreshing must retain original evidence but not transfer it.
        restored = DailyMatchRegistry(registry.path, now)
        assert len(restored.runtime_matches()) == 1
        assert len(restored.data["matches"]) == 2
    else:
        assert not registry.rescheduled_fixture_records()
        assert len(registry.matches()) >= 2
        assert not registry.runtime_matches()


def test_reschedule_conflict_reopens_if_stale_kickoff_is_newly_reported(tmp_path):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    old, new = _rescheduled_pair(now)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    registry.sync([old, new])
    assert len(registry.runtime_matches()) == 1
    old.metadata["day_inventory_refresh"]["last_fixture_refresh_utc"] = now.isoformat()
    registry.sync([old])
    # A new contradictory observation invalidates the previous suppression.
    assert not registry.rescheduled_fixture_records()
    assert len(registry.matches()) == 2 and not registry.runtime_matches()
    assert not registry.data["superseded_fixture_records"]


def test_shared_provider_id_review_counts_cards_without_merging_or_moving_receipts(tmp_path):
    now = datetime(2026, 12, 26, 9, tzinfo=UTC)
    first = replace(fixture(now), home_team="First Name", away_team="Second Name",
                    commence_time=now + timedelta(hours=2))
    alias = replace(first, home_team="Other Home", away_team="Other Away",
                    commence_time=now + timedelta(hours=2))
    later = replace(first, home_team="Later Home", away_team="Later Away",
                    commence_time=now + timedelta(hours=7))
    different_provider = replace(first, home_team="Separate Home", away_team="Separate Away")
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    registry.sync([first, alias, later, different_provider])
    for m, ids in (
        (first, {"sstats_pari": 42, "odds_api_io": "56"}),
        (alias, {"sstats_pari": "42", "odds_api_io": "56"}),
        (later, {"sstats_pari": "42"}),
        (different_provider, {"bzzoiro": "42"}),
    ):
        registry.data["matches"][match_identity(m)]["provider_ids"] = ids
    before = deepcopy(registry.data)
    review = registry.shared_provider_id_review()
    assert len(review) == 2
    assert {r["provider"] for r in review} == {"sstats_pari", "odds_api_io"}
    assert all(r["automatic_merge"] is False for r in review)
    coverage = registry.coverage()
    assert coverage["inventory"] == 4
    assert coverage["shared_provider_id_groups"] == 2
    assert coverage["inventory_shared_provider_id_cards"] == 3
    assert coverage["near_shared_provider_id_cards"] == 2
    assert registry.data == before


def test_readiness_and_report_distinguish_card_count_from_unresolved_source_ids():
    from app.services.system_readiness import assess
    from scripts.send_daily_quality_report import render

    coverage = {"inventory": 300, "near": 10, "near_ready": 10,
                "inventory_shared_provider_id_cards": 28, "shared_provider_id_groups": 14,
                "near_shared_provider_id_cards": 6}
    report = assess({"prospective_validation": {"live_ready": True}}, coverage)
    assert report["data_status"] == "degraded"
    assert report["betting_status"] == "paper_only"
    assert "unresolved_shared_provider_ids" in report["blockers"]
    rendered = render({"dry_run": True, "daily_quality": {"coverage": coverage}})
    assert "300 карточек" in rendered
    assert "28 карточек в 14 группах требуют сверки" in rendered
    assert "6 карточек с общими ID" in rendered
