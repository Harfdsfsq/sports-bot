from copy import deepcopy
from datetime import UTC, datetime, timedelta

from app.providers.sstats import SStatsContextProvider
from app.services.sstats_selected_history_evidence import summarize_selected_history_status
from tests.test_sstats_progress_recovery import fixture, history, setup


def test_selected_rows_count_finished_other_and_unknown(monkeypatch, tmp_path):
    settings = setup(monkeypatch, tmp_path)
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows[1]["status"] = 4
    rows[2].pop("status")
    m = fixture(now)
    contexts = provider._build_team_form_contexts([m], rows, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    })
    original = deepcopy(rows), deepcopy(contexts)
    report = summarize_selected_history_status(provider, rows, contexts)
    assert (rows, contexts) == original
    assert report["form_contexts"] == 1
    assert report["sample_rows"] == 6 and report["distinct_sample_projections"] == 6
    assert report["distinct_unique_candidate_ids"] == 3
    assert report["sample_status_counts"] == {
        "unique_candidate_finished_marker": 2,
        "unique_candidate_other_status": 2,
        "unique_candidate_status_unknown": 2,
    }
    assert report["other_numeric_status_markers"] == {"4": 2}


def test_ambiguous_status_reused_id_missing_and_no_input(monkeypatch, tmp_path):
    provider = SStatsContextProvider(setup(monkeypatch, tmp_path))
    now = datetime.now(UTC)
    rows = history(now)
    m = fixture(now)
    contexts = provider._build_team_form_contexts([m], rows, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    })
    conflict = deepcopy(rows[1])
    conflict["date"] = (now - timedelta(days=12)).isoformat()
    raw = [rows[0], {**rows[0], "status": 4}, rows[1], conflict, {**rows[2], "id": None}]
    report = summarize_selected_history_status(provider, raw, contexts)
    assert report["sample_status_counts"] == {
        "ambiguous_candidate_id_or_status": 2,
        "conflicting_candidate_id": 2,
        "missing_or_invalid_candidate_id": 2,
    }
    assert report["distinct_unique_candidate_ids"] == 0
    report = summarize_selected_history_status(provider, [], contexts)
    assert report["sample_status_counts"] == {"no_exact_input_projection": 6}


def test_exact_projection_keeps_original_archive_timestamp(monkeypatch, tmp_path):
    provider = SStatsContextProvider(setup(monkeypatch, tmp_path))
    now = datetime.now(UTC)
    rows = history(now)
    rows[0]["_history_observed_at"] = (now - timedelta(hours=5)).isoformat()
    contexts = provider._build_team_form_contexts([fixture(now)], rows, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    })
    changed = deepcopy(rows)
    changed[0]["_history_observed_at"] = (now - timedelta(hours=1)).isoformat()
    report = summarize_selected_history_status(provider, changed, contexts)
    assert report["sample_status_counts"] == {
        "no_exact_input_projection": 2,
        "unique_candidate_finished_marker": 4,
    }


def test_initial_stage_receipt_is_dry_run_only(monkeypatch, tmp_path):
    import asyncio
    import importlib

    settings = setup(monkeypatch, tmp_path)
    settings.publish_dry_run = True
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows[1]["status"] = 4
    original = deepcopy(rows)

    async def initial(client, start, end, stats):
        provider._daily_source_observed_at = (now - timedelta(minutes=5)).isoformat()
        stats["requests"] = 1
        return rows

    async def no_extension(provider, matches, rows, stats, preview):
        stats["targeted_history"] = {}
        return {}

    monkeypatch.setattr(provider, "_fetch_rows", initial)
    monkeypatch.setattr(importlib.import_module("app.services.sstats_targeted_history"), "enrich_team_form", no_extension)
    m = fixture(now)
    contexts, stats, _ = asyncio.run(provider.fetch_context([m]))
    receipt = stats["selected_history_status_evidence"]["initial_form"]
    assert receipt["sample_status_counts"]["unique_candidate_other_status"] == 2
    assert stats["requests"] == 1
    settings.publish_dry_run = False
    unchanged, stats, _ = asyncio.run(provider.fetch_context([m]))
    assert "selected_history_status_evidence" not in stats
    assert unchanged == contexts and rows == original and stats["requests"] == 1


def test_extended_stage_has_separate_input_scope(monkeypatch, tmp_path):
    import asyncio
    import importlib

    settings = setup(monkeypatch, tmp_path)
    settings.publish_dry_run = True
    monkeypatch.setenv("DAILY_SSTATS_BROAD_EXTENSION_ENABLED", "true")
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    older = history(now - timedelta(days=30))
    for index, row in enumerate(older):
        row["id"] = 20 + index
    older[0]["status"] = 4

    async def initial(client, start, end, stats, **kwargs):
        provider._daily_source_observed_at = (now - timedelta(minutes=5)).isoformat()
        stats["requests"] = stats.get("requests", 0) + 1
        return older if kwargs.get("newest_first") else rows

    async def no_targeted(provider, matches, rows, stats, preview):
        stats["targeted_history"] = {}
        return {}

    monkeypatch.setattr(provider, "_fetch_rows", initial)
    monkeypatch.setattr(importlib.import_module("app.services.sstats_targeted_history"), "enrich_team_form", no_targeted)
    _, stats, _ = asyncio.run(provider.fetch_context([fixture(now)]))
    reports = stats["selected_history_status_evidence"]
    assert reports["initial_form"]["input_rows"] == 3
    assert reports["extended_form"]["input_rows"] == 6
    assert reports["extended_form"]["sample_status_counts"]["unique_candidate_other_status"] == 2
    assert stats["requests"] == 2


def test_targeted_stage_looks_only_at_validated_input(monkeypatch, tmp_path):
    import asyncio
    import importlib

    settings = setup(monkeypatch, tmp_path)
    settings.publish_dry_run = True
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows.append({**rows[0], "id": 9, "status": 4, "date": (now - timedelta(days=5)).isoformat()})

    class Response:
        def json(self):
            return {"data": rows}
    response = Response()
    calls = []

    async def request(client, url, *, params, stats, request_ceiling):
        calls.append(params["Offset"])
        stats["requests"] += 1
        if params["Offset"]:
            class Empty:
                def json(self):
                    return {"data": []}
            return Empty()
        return response

    monkeypatch.setattr(provider, "_request_with_retries", request)
    mod = importlib.import_module("app.services.sstats_targeted_history")
    monkeypatch.setattr(mod, "BudgetedAsyncClient", provider.fetch_context.__func__.__globals__["BudgetedAsyncClient"])
    stats = {"requests": 0}
    result = asyncio.run(mod.enrich_team_form(provider, [fixture(now)], rows, stats, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    }))
    assert result and calls == [0, 4]
    report = stats["targeted_history"]
    assert report["rejected_rows"] == 1
    assert report["selected_history_status_evidence"]["sample_status_counts"] == {
        "unique_candidate_finished_marker": 6,
    }


def test_played_preview_rebuilds_after_excluding_postponed_unknown_and_administrative(monkeypatch, tmp_path):
    settings = setup(monkeypatch, tmp_path)
    settings.sstats_recent_matches = 4
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows[0].update(status=14, homeFTResult=10)
    rows[1].update(status=16, homeFTResult=5)
    rows[2].update(status=18, homeFTResult=3)
    for i in range(3, 8):
        rows.append({**rows[2], "id": i + 1, "status": 8, "homeFTResult": 1,
                     "date": (now - timedelta(days=i + 1)).isoformat()})
    m = fixture(now)
    contexts = provider._build_team_form_contexts([m], rows, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    })
    before = deepcopy(rows), deepcopy(contexts)
    report = summarize_selected_history_status(provider, rows, contexts, [m])["played_status_preview"]
    assert report["status"] == "compared"
    assert report["raw_retained_rows"] == 5
    assert report["raw_excluded_reasons"] == {"not_explicit_played_completion": 3}
    assert report["affected_sample_rows"] == 6 and report["affected_stage_contexts"] == 1
    assert report["compared_contexts"] == 1 and report["missing_after_filter"] == 0
    assert report["recent_counts_changed"] == 0  # older played rows refill the sample
    assert report["expected_goals_pair_changed"] == 1
    assert report["max_absolute_expected_goal_delta"] > 0
    assert before == (rows, contexts)
    assert not (tmp_path / ".data").exists()


def test_played_preview_missing_regulation_score_and_bounds(monkeypatch, tmp_path):
    import dataclasses

    settings = setup(monkeypatch, tmp_path)
    provider = SStatsContextProvider(settings)
    now = datetime.now(UTC)
    rows = history(now)
    rows[0]["status"] = 9
    rows[0]["homeResult"] = rows[0].pop("homeFTResult")
    rows[1]["status"] = 17
    m = fixture(now)
    contexts = provider._build_team_form_contexts([m], rows, {
        "team_form_examples": [], "skip_goal_history_archive": True,
    })
    report = summarize_selected_history_status(provider, rows, contexts, [m])["played_status_preview"]
    assert report["raw_excluded_reasons"] == {
        "extra_time_regulation_score_missing": 1, "not_explicit_played_completion": 1,
    }
    assert report["affected_sample_rows"] == 4 and report["missing_after_filter"] == 1
    assert report["compared_contexts"] == 0
    many = {str(i): contexts[m.match_key] for i in range(13)}
    report = summarize_selected_history_status(provider, rows, many, [m])["played_status_preview"]
    assert report["status"] == "bounded_preview_not_run"
    assert "compared_contexts" not in report
    unbound = dataclasses.replace(m, away_team="Different", away_team_norm="different")
    report = summarize_selected_history_status(provider, rows, contexts, [unbound])["played_status_preview"]
    assert report["status"] == "target_binding_unproven"
