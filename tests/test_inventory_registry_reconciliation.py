"""Reconcile loaded inventory rows to active registry cards without changing them."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.schemas import Match
from app.services.daily_match_registry import DailyMatchRegistry, match_identity
from app.services.daily_quality_runner import DailyQualityRunner


def fixture(now, name, minutes=90):
    return Match("test", name, "soccer", "Test League", name, "Away",
                 now + timedelta(minutes=minutes), name.lower(), "away", "test",
                 metadata={"provider_source_ids": {"sstats": name}})


def test_inventory_reconciliation_separates_alias_repeat_superseded_and_carryover(tmp_path, monkeypatch):
    now = datetime(2026, 12, 27, 8, tzinfo=UTC)
    a, alias, b, old, absent, extra = [fixture(now, name) for name in
                                     ("Home", "Home Alternate", "Second", "Old", "Absent", "Carryover")]
    tomorrow = fixture(now + timedelta(days=1), "Tomorrow")
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    registry.sync([a, b, old, extra, tomorrow])
    registry.data["aliases"] = {match_identity(alias): match_identity(a)}
    monkeypatch.setattr(registry, "rescheduled_fixture_records", lambda: {match_identity(old): {}})
    before = deepcopy(registry.data)
    file_before = registry.path.read_bytes()

    report = registry.inventory_reconciliation([a, alias, b, b, old, absent, tomorrow])
    assert report == {
        "date_local": "2026-12-27",
        "basis": "existing_registry_identity_and_alias_mapping",
        "loaded_rows": 6,
        "other_day_loaded_rows": 1,
        "unique_loaded_identity_keys": 5,
        "repeated_loaded_identity_rows": 1,
        "direct_mapped_rows": 3,
        "alias_mapped_rows": 1,
        "superseded_rows": 1,
        "unmapped_rows": 1,
        "mapped_active_registry_cards": 2,
        "mapped_row_consolidation": 2,
        "registry_only_cards": 1,
        "registry_only_match_ids": [match_identity(extra)],
        "active_registry_cards": 3,
    }
    assert registry.data == before and registry.path.read_bytes() == file_before


def test_daily_runner_exports_reconciliation_and_preserves_input(tmp_path):
    now = datetime.now(UTC)
    # Choose a kickoff guaranteed to belong to the same Moscow day.
    a = fixture(now, "Home", minutes=0)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    payloads = iter([([a, a], {"path": "", "loaded_matches": 2}), ([], {})])
    runner = SimpleNamespace(registry=registry, _load_day_inventory_matches=lambda _: next(payloads))
    matches, meta = asyncio.run(DailyQualityRunner._fetch_matches(runner))
    assert len(matches) == 1
    proof = meta["stats"]["inventory_reconciliation"]
    assert proof["loaded_rows"] == 2
    assert proof["mapped_active_registry_cards"] == 1
    assert proof["mapped_row_consolidation"] == 1
    assert proof["unmapped_rows"] == 0
    assert not registry.data["published"]
