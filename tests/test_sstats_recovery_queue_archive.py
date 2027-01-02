import copy
import hashlib
import json
import zipfile
from datetime import datetime

import pytest

from scripts.review_sstats_recovery_queue_archive import review_archive, summarize

AT = datetime.fromisoformat("2026-12-31T00:00:00+00:00")
FLOOR = datetime.fromisoformat("2026-12-25T15:02:32.381591+00:00")
CHECK = "2026-12-29T00:00:00+00:00"


def row(sid, *, created="2026-12-26T00:00:00+00:00", kickoff="2026-12-28T00:00:00+00:00", **kw):
    return {
        "id": sid, "version": "v", "home": f"Team {sid}", "away": f"Other {sid}",
        "kickoff": kickoff, "created_at": created, "status": "pending", "source_ids": {"sstats": sid},
        **kw,
    }


def history(forecasts, trials=None, results=None, bindings=None, checks=None):
    return {
        "forecasts": forecasts, "priced_totals_trials": trials or [], "results": results or {},
        "fixture_ids": bindings or {}, "result_endpoint_checks": checks or {},
    }


def test_queue_read_only_scope_and_cooldowns():
    old = row("1", created="2026-12-24T00:00:00+00:00", provider_result_status="Postponed",
              provider_result_checked_at=CHECK)
    new = row("2", provider_result_status="Not Started", provider_result_checked_at=CHECK)
    mismatched_check = row("3", provider_result_status="Postponed", provider_result_checked_at=CHECK)
    no_id = row("4", source_ids={})
    conflict = row("5", resolution_reason="conflicting_result")
    duplicate = {**old, "created_at": "2026-12-24T01:00:00+00:00", "duplicate_of": "original"}
    d = history({"old": old, "dup": duplicate, "new": new, "bad": mismatched_check,
                 "missing": no_id, "conflict": conflict}, checks={
        "sstats:1": {"at": CHECK, "parser_version": 2, "status": "checked", "rows": 0},
        "sstats:2": {"at": "2026-12-30T22:00:00+00:00", "parser_version": 2, "status": "checked", "rows": 0},
        "sstats:3": {"at": "2026-12-30T16:00:00+00:00", "parser_version": 2, "status": "request_failed"},
    })
    original = copy.deepcopy(d)
    r = summarize(d, AT, FLOOR)
    assert d == original
    assert r["overdue_rows"] == 5
    assert r["creation_scopes"] == {"earlier": 1, "since": 4}
    assert r["excluded_rows"] == {"no_explicit_sstats_id": 1, "conflicting_result": 1}
    assert r["remaining"]["ordinary_due_ids"] == 2
    assert r["remaining"]["ordinary_not_due_ids"] == 1
    assert r["remaining"]["ordinary_due_ids_with_since_row"] == 1
    assert r["ordinary_due_age_rows"] == {"0-6d": 2}
    assert r["ordinary_due_id_recorded_status"] == {"Postponed": 2}
    assert r["remaining_rows_status_link"] == {"Postponed": 1, "not_linked_to_latest_zero_row_check": 2}
    assert r["since_rows_status_link"] == {"not_linked_to_latest_zero_row_check": 2}


def test_mismatch_and_priority_are_diagnostics_only():
    stale = row("1")
    exact = row("1", kickoff="2026-12-29T00:00:00+00:00")
    recent = row("2", kickoff="2026-12-30T17:00:00+00:00",
                 provider_result_status="Not Started", provider_result_checked_at="2026-12-30T21:00:00+00:00")
    result = {
        "home": exact["home"], "away": exact["away"], "kickoff": exact["kickoff"],
        "observed_at": "2026-12-29T03:00:00+00:00", "hg": 0, "ag": 1,
        "sources": ["sstats"], "provider_ids": {"sstats": "1"},
    }
    d = history({"stale": stale, "recent": recent}, [exact], {"some-result": result}, {
        "sstats:1": {k: result[k] for k in ("home", "away", "kickoff")},
    }, {"sstats:2": {"at": "2026-12-30T21:00:00+00:00", "parser_version": 2,
                    "status": "checked", "rows": 0}})
    d["totals_loss_review"] = {"decisions": {"2": {
        **{k: recent[k] for k in ("home", "away", "kickoff", "created_at")}, "pick": {"reason": "selected"},
    }}}
    original = copy.deepcopy(d)
    r = summarize(d, AT, FLOOR)
    assert d == original
    assert r["mismatch_rows"] == 1 and r["fully_mismatch_skipped_ids"] == 0
    assert r["remaining"]["remaining_rows"] == 2
    assert r["remaining"]["recent_filtered_priority_due_ids"] == 1
    assert r["remaining"]["priority_due_only_ids"] == 1
    assert r["remaining"]["ordinary_due_ids"] == 1
    assert r["remaining_rows_status_link"]["Not Started"] == 1
    d["priced_totals_trials"] = []
    assert summarize(d, AT, FLOOR)["fully_mismatch_skipped_ids"] == 1


@pytest.mark.parametrize("dry", [True, False, "true"])
def test_review_archive_no_mutation_and_dry_run_guard(tmp_path, dry):
    path = tmp_path / "archive.zip"
    d = history({"a": row("1", created="2026-12-26T00:00:00")})
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(".data/exports/latest-run-summary.json", json.dumps({
            "dry_run": dry, "daily_quality": {"coverage": {"as_of_utc": AT.isoformat()}},
        }))
        archive.writestr(".data/daily_quality/goal-history.json", json.dumps(d))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if dry is True:
        r = review_archive(str(path), FLOOR.isoformat())
        assert r["creation_scopes"] == {"unproven_creation_time": 1}
        with pytest.raises(ValueError, match="aware"):
            review_archive(str(path), "2026-12-25")
    else:
        with pytest.raises(ValueError, match="dry-run"):
            review_archive(str(path), FLOOR.isoformat())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
