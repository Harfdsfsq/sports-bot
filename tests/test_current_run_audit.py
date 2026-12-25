import json
from pathlib import Path

from scripts.build_current_run_audit import build_audit, render

REPO = "Harfdsfsq/sports-bot"


def metadata():
    return {
        "id": 51759478075,
        "name": "run-bot",
        "head_sha": "34e931fc8e74411e26c941b84b082ca9d128203d",
        "head_branch": "fix/coverage-integrity-a-only",
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2026-12-25T09:00:55Z",
        "updated_at": "2026-12-25T09:18:24Z",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }


def fixture(source_dir: Path):
    # Aggregate coverage in the current-run report; no private data or picks.
    exports = source_dir / ".data" / "exports"
    exports.mkdir(parents=True)
    summary = {
        "started_time_utc": "2026-12-25T09:01:34Z",
        "dry_run": True,
        "daily_quality": {"coverage": {
            "inventory": 130, "collected_line": 92, "collected_context": 89,
            "collected_ready": 60, "future_matches": 121, "future_line": 62,
            "future_context": 81, "future_ready": 49, "near": 72, "near_line": 37,
            "near_context": 45, "near_ready": 28, "near_two_book_lines": 31,
            "near_two_context_sources": 0, "near_two_book_and_context": 0,
        }},
    }
    report = {"created_at_utc": "2026-12-25T09:18:09Z", "summary_valid": True, "dry_run": True}
    return exports, summary, report


def write(exports, summary, report):
    (exports / "latest-run-summary.json").write_text(json.dumps(summary))
    (exports / "latest-daily-quality-report.json").write_text(json.dumps(report))


def test_current_native_run(tmp_path):
    exports, summary, report = fixture(tmp_path)
    write(exports, summary, report)
    audit = build_audit(tmp_path, metadata(), REPO)
    assert audit["status"] == "ok"
    assert audit["dry_run"] is True
    assert audit["ideal_score"] is None
    assert audit["near_ready_pct"] == 38.9
    assert "Near 4h ready: 28/72" in render(audit)
    assert "near_window_no_combined_two_source_evidence" in audit["blockers"]


def test_old_committed_files_not_used(tmp_path, monkeypatch):
    stale_dir = tmp_path / "checkout"
    exports, summary, report = fixture(stale_dir)
    write(exports, summary, report)
    monkeypatch.chdir(stale_dir)
    audit = build_audit(tmp_path / "missing-artifact", metadata(), REPO)
    assert audit["status"] == "unavailable"
    assert audit["blockers"] == ["current_run_artifacts_missing"]
    assert "coverage" not in audit


def test_stale_and_future_artifacts_rejected(tmp_path):
    exports, summary, report = fixture(tmp_path)
    for value in ("2026-09-01T09:08:48Z", "2026-12-25T09:19:00Z", "bad-date"):
        report["created_at_utc"] = value
        write(exports, summary, report)
        assert build_audit(tmp_path, metadata(), REPO)["blockers"] == ["current_run_artifacts_stale_or_invalid"]


def test_missing_metric_not_converted_to_zero(tmp_path):
    exports, summary, report = fixture(tmp_path)
    del summary["daily_quality"]["coverage"]["near_context"]
    write(exports, summary, report)
    assert build_audit(tmp_path, metadata(), REPO)["blockers"] == ["native_coverage_missing_or_invalid"]


def test_inconsistent_counts_rejected(tmp_path):
    exports, summary, report = fixture(tmp_path)
    summary["daily_quality"]["coverage"]["near_ready"] = 73
    write(exports, summary, report)
    assert build_audit(tmp_path, metadata(), REPO)["blockers"] == ["inconsistent_coverage_counts"]


def test_failed_and_foreign_source_rejected(tmp_path):
    meta = metadata()
    meta["conclusion"] = "failure"
    assert build_audit(tmp_path, meta, REPO)["blockers"] == ["source_run_not_successful"]
    meta["head_repository"]["full_name"] = "other/repo"
    assert build_audit(tmp_path, meta, REPO)["blockers"] == ["invalid_source_run_metadata"]


def test_scorecard_does_not_turn_unavailable_into_zero(tmp_path):
    from scripts.patch_ideal_audit_scorecard import build_scorecard

    audit = build_audit(tmp_path, metadata(), REPO)
    text = build_scorecard(audit)
    assert "Audit unavailable" in text
    assert "Score:" not in text
    assert "ready:" not in text


def test_scorecard_renders_native_window(tmp_path):
    from scripts.patch_ideal_audit_scorecard import build_scorecard

    exports, summary, report = fixture(tmp_path)
    write(exports, summary, report)
    text = build_scorecard(build_audit(tmp_path, metadata(), REPO))
    assert "Near 4h ready: 28/72" in text
    assert "Near 6h" not in text
    assert "Score:" not in text
