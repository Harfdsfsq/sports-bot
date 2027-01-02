from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from app.services.sstats_played_form_experiment import SPEC
from app.utils import build_match_key
from scripts.review_sstats_played_form_experiment import capture, checked_digest, digest, evaluate


def times(run="1", hour=8):
    started = datetime(2027, 1, 3, hour, tzinfo=UTC)
    return {
        "run_id": run, "artifact_id": str(int(run) + 10), "sha256": f"{int(run):064x}",
        "started_at_utc": started.isoformat(),
        "as_of_utc": (started + timedelta(minutes=10)).isoformat(),
        "artifact_created_at_utc": (started + timedelta(minutes=15)).isoformat(),
        "artifact_expires_at_utc": (started + timedelta(days=14)).isoformat(),
    }


def setup():
    source = times()
    kickoff = datetime(2027, 1, 3, 12, tzinfo=UTC)
    sample = {"sample_rows": 6, "rows_with_explicit_stamp": 2, "rows_without_explicit_stamp": 4}
    row = {
        "match_key": build_match_key("soccer", "Home Team", "Away Team", kickoff),
        "sstats_id": 100, "league_id": 5, "league": "Test League", "league_country": "TC",
        "home": {"id": 10, "name": "Home Team", "country": "TC"},
        "away": {"id": 11, "name": "Away Team", "country": "TC"},
        "recorded_at_utc": "2027-01-03T08:05:00+00:00", "kickoff_utc": kickoff.isoformat(),
        "batch_source_stamp_utc": "2027-01-03T08:03:00+00:00",
        "means": {"baseline": [2.0, 3.0], "strict": [1.0, 2.0]},
        "baseline_sample": sample, "strict_sample": sample,
    }
    league = {"id": 5, "name": "Test League", "country": {"name": "Test Country", "code": "TC"}}
    registry = {"matches": {"key": {"provider_ids": {"sstats": "100"}, "match": {
        "sport_key": "soccer", "home_team": "Home Team", "away_team": "Away Team",
        "league_name": "Test Country - Test League", "commence_time": kickoff.isoformat(),
        "metadata": {"sstats_fixture": {
            "id": 100, "date": kickoff.isoformat(), "dateUtc": int(kickoff.timestamp()),
            "homeTeam": {"id": 10, "name": "Home Team", "country": {"code": "TC"}},
            "awayTeam": {"id": 11, "name": "Away Team", "country": {"code": "TC"}},
            "season": {"league": league}}}}}}}
    preview = {"status": "compared", "compared_contexts": 1, "future_paired_means": {
        "spec": dict(SPEC), "research_only": True, "status": "collecting", "receipts": [row]}}
    summary = {"dry_run": True, "source_stats": {"sstats": {"selected_history_status_evidence": {
        "initial_form": {"played_status_preview": preview}}}}}
    binding = {"league": "sstats:5", "home": "home team", "away": "away team", "kickoff": kickoff.isoformat()}
    result = {**binding, "hg": 1, "ag": 2, "sources": ["sstats"],
              "provider_ids": {"sstats": "100"}, "observed_at": "2027-01-03T14:05:00+00:00"}
    history = {"results": {"r": result}, "fixture_ids": {"sstats:100": binding}}
    return source, row, summary, registry, history


def test_capture_exact_and_reject_duplicate_and_unfrozen_artifact():
    source, row, summary, registry, _ = setup()
    before = deepcopy((summary, registry))
    m = capture(source, summary, registry)
    assert m["receipts"] == [row] and m["excluded"] == {}
    assert before == (summary, registry)
    registry["matches"]["duplicate"] = deepcopy(registry["matches"]["key"])
    assert capture(source, summary, registry)["excluded"] == {"unproven_unique_registry_binding": 1}
    registry["matches"].pop("duplicate")
    late = {**source, "artifact_created_at_utc": "2027-01-03T12:01:00+00:00"}
    assert capture(late, summary, registry)["excluded"] == {"invalid_receipt_time_or_shape": 1}


def test_evaluate_preserves_first_receipt_and_requires_exact_result():
    source, row, summary, registry, history = setup()
    m = capture(source, summary, registry)
    later = deepcopy(m)
    later["source"] = times("2", 10)
    r = later["receipts"][0]
    r.update(recorded_at_utc="2027-01-03T10:05:00+00:00", batch_source_stamp_utc="2027-01-03T10:03:00+00:00")
    r["means"]["strict"] = [5.0, 5.0]
    outcome = times("3", 15)
    out = evaluate([later, m], outcome, history)
    assert out["eligible"] == out["resolved"] == 1
    assert out["metrics"]["baseline"]["mean_squared_goal_error"] == 1
    assert out["metrics"]["strict"]["mean_squared_goal_error"] == 0
    assert out["status"] == "collecting" and out["excluded"] == {"later_or_repeated_receipts": 1}
    assert out["automatic_promotion"] is False
    history["results"]["r"]["sources"] = ["sstats", "football_data"]
    out = evaluate([m], outcome, history)
    assert out["pending_reasons"] == {"unproven_regulation_score_or_source_time": 1}
    assert out["metrics"] == {}
    history["results"]["r"]["sources"] = ["sstats"]
    history["fixture_ids"]["sstats:101"] = history["fixture_ids"]["sstats:100"]
    assert evaluate([m], outcome, history)["pending_reasons"] == {"conflicting_result_or_fixture_binding": 1}


def test_conflicting_first_or_changed_fixture_cannot_replace_earliest():
    source, row, summary, registry, history = setup()
    m = capture(source, summary, registry)
    other = deepcopy(m)
    other["source"] = times("2")
    other["receipts"][0]["means"]["strict"] = [5.0, 5.0]
    outcome = times("3", 15)
    out = evaluate([m, other], outcome, history)
    assert out["eligible"] == 0 and out["excluded"] == {"conflicting_first_receipt_ids": 1}
    x = other["receipts"][0]
    x["home"]["id"] = 20
    assert evaluate([m, other], outcome, history)["excluded"] == {"conflicting_fixture_identity_ids": 1}


def test_digest_rejects_modified_file(tmp_path):
    p = tmp_path / "manifest.json"
    p.write_text("{}")
    sha = digest(str(p))
    checked_digest(str(p), sha)
    p.write_text("[]")
    with pytest.raises(ValueError, match="SHA-256"):
        checked_digest(str(p), sha)
