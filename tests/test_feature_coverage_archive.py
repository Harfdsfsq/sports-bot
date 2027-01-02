import hashlib
import json
import zipfile

import pytest

from scripts.review_feature_coverage_archive import review_archive


def archive(tmp_path, observations, serving=None, lines=None, dry_run=True):
    path = tmp_path / "run.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, value in {
            "run-summary": {"dry_run": dry_run, "daily_quality": {"coverage": {"inventory": 300}}},
            "context-observations": observations,
            "match-serving": serving or [],
            "line-snapshots": lines or [],
        }.items():
            z.writestr(f".data/exports/latest-{name}.json", json.dumps(value))
    return path


def test_feature_counts_do_not_infer_verified_xg_or_absence(tmp_path):
    common = {"match_key": "one", "metrics": {"expected_home": 0.8, "expected_away": 0.0}}
    observations = [
        dict(common, provider="sstats", kind="xg_form"),
        dict(common, provider="bzzoiro", details={"projection_basis": "provider_model"}),
        {"provider": "espn", "match_key": "one", "metrics": {
            "home_injuries": 0, "away_injuries": 0, "expected_home": True, "expected_away": 0.4,
        }},
        {"provider": "espn", "match_key": "two", "metrics": {
            "home_injuries": False, "away_injuries": 0,
        }},
        {"provider": "other", "match_key": "two", "metrics": {
            "expected_home": 1.0, "expected_away": 0.0, "shot_xg_verified": True,
            "home_injuries": 1, "away_injuries": 0,
        }, "details": {"shot_xg_verified": True}},
        None,
    ]
    p = archive(tmp_path, observations, [
        {"has_injuries": False}, {"has_injuries": True}, {"has_injuries": 0},
    ], [{"provider": "odds_api_io", "family": "totals", "match_key": "one"}] * 2)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    r = review_archive(str(p))
    assert hashlib.sha256(p.read_bytes()).hexdigest() == digest
    c = r["context"]
    assert c["export_rows"] == 6 and c["invalid_rows"] == 1
    assert c["distinct_export_match_keys"] == 2 and c["multi_provider_match_keys"] == 2
    assert c["providers"]["sstats"]["expected_goal_pair_sstats_form_estimate"] == 1
    assert c["providers"]["bzzoiro"]["expected_goal_pair_provider_projection"] == 1
    assert c["providers"]["espn"]["injury_count_pair_numeric_zero"] == 1
    assert c["providers"]["espn"]["injury_count_pair_missing_or_invalid"] == 1
    assert c["providers"]["espn"]["expected_goal_pair_missing_or_invalid"] == 2
    assert c["providers"]["other"]["expected_goal_pair_explicit_shot_xg_flag"] == 1
    assert c["providers"]["other"]["injury_count_pair_numeric_nonzero"] == 1
    assert r["serving"]["flags"]["has_injuries"] == {
        "explicit_false": 1, "explicit_true": 1, "unknown": 1,
    }
    assert r["line_snapshots"]["export_rows"] == 2
    assert r["line_snapshots"]["distinct_export_match_keys"] == 1
    assert r["reported_registry_coverage"]["inventory"] == 300


def test_history_timestamp_provenance_disjoint(tmp_path):
    old = "2026-12-01T10:00:00Z"
    mid = "2026-12-02T10:00:00Z"
    now = "2026-12-03T10:00:00Z"
    future = "2026-12-04T10:00:00Z"
    p = archive(tmp_path, [{
        "provider": "sstats", "observed_at": now, "payload": {
            "home_recent": [
                {"start": old, "history_observed_at": mid},
                {"start": old},
                {"start": old, "history_observed_at": future},
                {"start": future, "history_observed_at": mid},
            ],
            "away_recent": [{"start": "2026-12-01T10:00:00", "history_observed_at": mid}],
        },
    }])
    c = review_archive(str(p))["context"]
    assert c["providers"]["sstats"]["history_both_1_to_4_rows"] == 1
    assert c["sstats_history_rows"] == {
        "history_rows": 5,
        "start_before_context_observation": 3,
        "start_not_proven_before_observation": 2,
        "history_observed_after_start_by_context_time": 1,
        "history_observed_at_missing_or_invalid": 1,
        "history_observed_at_order_unproven": 3,
    }


@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_non_dry_run_fails_closed(tmp_path, value):
    with pytest.raises(ValueError, match="dry-run"):
        review_archive(str(archive(tmp_path, [], dry_run=value)))


def test_wrong_export_shape_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="list exports"):
        review_archive(str(archive(tmp_path, {"not": "an observation list"})))


def test_context_level_source_stamp_not_per_row_provenance():
    from scripts.review_feature_coverage_archive import context_report, timestamp

    observed = "2026-12-30T00:02:00Z"
    as_of = timestamp("2026-12-30T00:12:00Z")
    reports = context_report([
        {"provider": "sstats", "observed_at": observed, "details": {"daily_source_observed_at": stamp}}
        for stamp in ("2026-12-30T00:01:00Z", "2026-12-30T00:05:00Z",
                      "2026-12-30T00:13:00Z", None)
    ], as_of)
    s = reports["providers"]["sstats"]
    assert s["context_source_stamp_by_export_observation"] == 1
    assert s["context_source_stamp_after_export_observation_by_coverage"] == 1
    assert s["context_source_stamp_order_unproven"] == 1
    assert s["context_source_stamp_missing_or_invalid"] == 1
    assert reports["sstats_history_rows"] == {}


def test_observation_timing_distinguishes_run_source_evidence_and_standings():
    from scripts.review_feature_coverage_archive import observation_timing_report, timestamp

    before = "2026-12-30T00:01:00Z"
    start = "2026-12-30T00:02:00Z"
    after = "2026-12-30T00:05:00Z"
    later = "2026-12-30T00:06:00Z"
    coverage = "2026-12-30T00:12:00Z"
    future = "2026-12-30T00:13:00Z"
    details = {
        "daily_source_observed_at": after,
        "daily_evidence_observed_at": after,
        "sstats_standings": {"observed_at": later},
    }
    report = observation_timing_report([
        {"provider": "sstats", "observed_at": start, "details": details},
        {"provider": "sstats", "observed_at": start, "details": {
            "daily_source_observed_at": before, "daily_evidence_observed_at": start,
            "sstats_standings": {"observed_at": before},
        }},
        {"provider": "sstats", "observed_at": start, "details": {
            "daily_source_observed_at": future, "daily_evidence_observed_at": "2026-12-30T00:02:00",
        }, "payload": {"verified_standings": {"home": {}}}},
        {"provider": "espn", "observed_at": start, "details": {"daily_evidence_observed_at": after}},
        {"provider": "weather", "observed_at": start, "details": details},
        None,
    ], timestamp(start), timestamp(coverage))
    assert report["run_window_valid"] is True
    assert report["invalid_rows"] == 1
    s = report["providers"]["sstats"]
    assert s["rows"] == s["export_observed_at_at_run_start"] == 3
    assert s["source_stamp_before_run_start"] == 1
    assert s["source_stamp_after_run_start_by_coverage"] == 1
    assert s["source_stamp_after_coverage"] == 1
    assert s["evidence_stamp_missing_or_invalid"] == 1
    assert s["paired_source_evidence_same"] == s["paired_source_evidence_different"] == 1
    assert s["standings_rows"] == 3
    assert s["standings_stamp_after_source"] == s["standings_stamp_at_or_before_source"] == 1
    assert s["standings_stamp_missing_or_invalid"] == 1
    assert report["providers"]["espn"]["source_stamp_missing_or_invalid"] == 1
    assert report["providers"]["weather"] == {
        "rows": 1, "export_observed_at_at_run_start": 1,
        "derived_weather_rows_not_independent_receipts": 1,
    }


@pytest.mark.parametrize("coverage", [None, "2026-12-29T00:00:00Z"])
def test_observation_timing_unproven_window(coverage):
    from scripts.review_feature_coverage_archive import observation_timing_report, timestamp

    start = "2026-12-30T00:00:00Z"
    report = observation_timing_report([
        {"provider": "sstats", "observed_at": start, "details": {
            "daily_source_observed_at": start, "daily_evidence_observed_at": start,
        }},
    ], timestamp(start), timestamp(coverage))
    assert report["run_window_valid"] is False
    s = report["providers"]["sstats"]
    assert s["export_observed_at_run_window_unproven"] == 1
    assert s["source_stamp_run_window_unproven"] == 1
    assert s["evidence_stamp_run_window_unproven"] == 1
    assert "source_stamp_at_run_start" not in s
