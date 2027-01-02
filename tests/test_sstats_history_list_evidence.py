from copy import deepcopy

from app.services.sstats_history_list_evidence import summarize_initial_history_list


def test_initial_history_list_counts_existing_shapes_without_mutating_rows():
    rows = [
        {"id": 11, "status": 8, "homeFTResult": 2, "awayFTResult": 1},
        {"id": "11", "status": "8", "statistics": {"expectedGoalsHome": 0, "expectedGoalsAway": 0}},
        {"id": 12, "status": 0, "statistics": {"expectedGoalsHome": 1.2}, "totalShotsHome": 0},
        {"id": True, "status": 9, "statistics": None, "totalShotsHome": 4, "totalShotsAway": 5},
        {"id": "001", "status": 10, "statistics": []},
        {"id": 2**31, "status": 17, "statistics": {"bigChancesAway": None}},
    ]
    before = deepcopy(rows)
    report = summarize_initial_history_list(rows)
    assert rows == before
    assert report["rows"] == 6
    assert report["rows_with_positive_id"] == 3
    assert report["distinct_positive_ids"] == 2
    assert report["statistics_shapes"] == {"missing": 1, "object": 3, "null": 1, "invalid": 1}
    assert report["nested_field_presence"] == {"expectedGoals:both_non_null": 1, "expectedGoals:one_non_null": 1}
    assert report["flat_field_presence"] == {"totalShots:one_non_null": 1, "totalShots:both_non_null": 1}
    assert report["finished_status_marker_rows"] == 5
    assert report["finished_marker_rows_with_positive_id"] == 2
    assert report["finished_marker_distinct_positive_ids"] == 1
    assert report["finished_marker_statistics_shapes"] == {"missing": 1, "object": 2, "null": 1, "invalid": 1}
    assert report["finished_marker_nested_field_presence"] == {"expectedGoals:both_non_null": 1}
    assert report["finished_marker_flat_field_presence"] == {"totalShots:both_non_null": 1}


def test_empty_list_is_not_evidence_of_missing_fields():
    report = summarize_initial_history_list([])
    assert report["rows"] == 0
    assert report["statistics_shapes"] == report["flat_field_presence"] == report["nested_field_presence"] == {}


def test_provider_receipt_is_dry_run_only_and_does_not_change_context(monkeypatch, tmp_path):
    import asyncio
    import importlib
    from datetime import UTC, datetime, timedelta

    from app.providers.sstats import SStatsContextProvider
    from tests.test_sstats_progress_recovery import fixture, history, setup

    settings = setup(monkeypatch, tmp_path)
    settings.publish_dry_run = True
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows[0]["statistics"] = {"expectedGoalsHome": 0, "expectedGoalsAway": 0}
    original = deepcopy(rows)
    match = fixture(now)
    calls = []

    async def initial(client, start, end, stats):
        calls.append((start, end))
        provider._daily_source_observed_at = (now - timedelta(minutes=5)).isoformat()
        stats["requests"] = 1
        return rows

    async def no_extension(provider, matches, rows, stats, preview):
        stats["targeted_history"] = {}
        return {}

    monkeypatch.setattr(provider, "_fetch_rows", initial)
    monkeypatch.setattr(importlib.import_module("app.services.sstats_targeted_history"), "enrich_team_form", no_extension)
    with_receipt, stats, _ = asyncio.run(provider.fetch_context([match]))
    assert stats["rows_fetched"] == 3
    assert stats["history_list_statistics_evidence"]["nested_field_presence"] == {"expectedGoals:both_non_null": 1}
    assert stats["requests"] == 1
    settings.publish_dry_run = False
    without_receipt, stats, _ = asyncio.run(provider.fetch_context([match]))
    assert "history_list_statistics_evidence" not in stats
    assert stats["requests"] == 1 and len(calls) == 2
    assert with_receipt == without_receipt and match.match_key in with_receipt
    assert rows == original
