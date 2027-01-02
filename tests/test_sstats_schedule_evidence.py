import hashlib
import json
import zipfile
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from scripts.review_sstats_schedule_evidence import review_archive, schedule_report

AS_OF = datetime(2026, 12, 30, 5, tzinfo=UTC)
KICKOFF = "2026-12-30T12:00:00Z"
OBS = "2026-12-30T04:00:00Z"
START = "2026-12-28T12:00:00Z"


def entry():
    def row(team):
        return {"team_id": team, "start": START, "opponent_key": "other",
                "goals_for": 0.0, "goals_against": 1.0, "home": True}
    return {
        "match": {"sport_key": "soccer", "commence_time": KICKOFF, "metadata": {
            "sstats_fixture": {"id": 100, "date": KICKOFF,
                               "homeTeam": {"id": 1}, "awayTeam": {"id": 2}},
        }},
        "provider_ids": {"sstats": "100"},
        "evidence": {"sstats:context": {"observed_at": OBS, "payload": {
            "source": "sstats_form",
            "details": {"daily_source_observed_at": OBS,
                        "sstats_score_basis": "regulation-preferred-v2"},
            "payload": {"mode": "team_form", "home_recent": [row(1), row(1)],
                        "away_recent": [dict(row(2), history_observed_at=OBS)]},
        }}},
    }


def test_exact_fixture_sample_deduplicates_and_preserves_stamp_status(tmp_path):
    p = tmp_path / "run.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(".data/exports/latest-run-summary.json", json.dumps({
            "dry_run": True, "daily_quality": {"coverage": {"as_of_utc": AS_OF.isoformat()}},
        }))
        z.writestr(".data/daily_quality/registry.json", json.dumps({"matches": {"a": entry()}}))
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    r = review_archive(str(p))
    assert hashlib.sha256(p.read_bytes()).hexdigest() == digest
    assert r["counts"]["both_samples_qualified"] == 1
    assert r["pairs"][0]["home_sample"]["distinct_sampled_kickoffs"] == 1
    assert r["sampled_gap_at_most_72_hours"] == 2
    assert r["median_sampled_gap_hours"] == 48
    assert r["explicit_row_stamps"] == 1 and r["missing_row_stamps"] == 2


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("team_id", 2, "history_team_id_unproven"),
    ("team_id", True, "history_team_id_unproven"),
    ("start", KICKOFF, "history_start_unproven"),
    ("start", "2026-12-29T12:00:00", "history_start_unproven"),
    ("history_observed_at", KICKOFF, "history_row_stamp_unproven"),
    ("goals_for", True, "history_score_invalid"),
    ("goals_for", 1.5, "history_score_invalid"),
    ("opponent_key", "conflict", "conflicting_same_start_rows"),
])
def test_bad_row_invalidates_sample(field, value, reason):
    e = entry()
    e["evidence"]["sstats:context"]["payload"]["payload"]["home_recent"][1][field] = value
    r = schedule_report({"matches": {"a": e}}, AS_OF)
    assert r["side_counts"][reason] == 1
    assert not r["pairs"]


def test_shared_id_and_missing_fixture_are_not_qualified():
    e = entry()
    r = schedule_report({"matches": {"a": e, "b": deepcopy(e)}}, AS_OF)
    assert r["counts"]["unproven_unique_exact_fixture_binding"] == 2
    assert not r["pairs"]
    del e["match"]["metadata"]["sstats_fixture"]
    assert not schedule_report({"matches": {"a": e}}, AS_OF)["pairs"]


def test_future_receipt_and_source_stamp_are_rejected():
    e = entry()
    e["evidence"]["sstats:context"]["payload"]["details"]["daily_source_observed_at"] = KICKOFF
    r = schedule_report({"matches": {"a": e}}, AS_OF)
    assert r["counts"]["unproven_context_time"] == 1
    assert not r["pairs"]


def test_conflicting_epoch_and_receipt_time_cannot_override_source_stamp():
    e = entry()
    e["match"]["metadata"]["sstats_fixture"]["dateUtc"] = 1
    r = schedule_report({"matches": {"a": e}}, AS_OF)
    assert r["counts"]["unproven_unique_exact_fixture_binding"] == 1
    del e["match"]["metadata"]["sstats_fixture"]["dateUtc"]
    e["evidence"]["sstats:context"]["payload"]["details"]["daily_source_observed_at"] = (
        "2026-12-30T03:00:00Z"
    )
    r = schedule_report({"matches": {"a": e}}, AS_OF)
    assert r["side_counts"]["history_row_stamp_unproven"] == 1
    assert not r["pairs"]
