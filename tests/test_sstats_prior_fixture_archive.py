import hashlib
import json
import zipfile
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from scripts.review_sstats_prior_fixture_archive import prior_fixture_report, review_archive

AS_OF = datetime(2026, 12, 31, 11, tzinfo=UTC)
KICKOFF = "2026-12-31T12:00:00Z"
OBS = "2026-12-31T10:00:00Z"
PREVIOUS = "2026-12-29T15:00:00Z"


def inputs():
    home = {"team_id": 1, "team_key": "one", "opponent_key": "two",
            "start": PREVIOUS, "goals_for": 2.0, "goals_against": 1.0, "home": True}
    away = dict(home, team_id=2, team_key="two", opponent_key="one",
                goals_for=1.0, goals_against=2.0, home=False)
    registry = {"matches": {"a": {
        "match": {"sport_key": "soccer", "commence_time": KICKOFF, "metadata": {
            "sstats_fixture": {"id": 100, "date": KICKOFF, "homeTeam": {"id": 1}, "awayTeam": {"id": 2}},
        }},
        "provider_ids": {"sstats": "100"},
        "evidence": {"sstats:context": {"observed_at": OBS, "payload": {
            "source": "sstats_form", "details": {"daily_source_observed_at": OBS,
                                               "sstats_score_basis": "regulation-preferred-v2"},
            "payload": {"mode": "team_form", "home_recent": [home, deepcopy(home)], "away_recent": [away]},
        }}},
    }}}
    fixture = {"home": "one", "away": "two", "kickoff": PREVIOUS, "league": "sstats:12"}
    history = {"results": {"r": {**fixture, "sources": ["sstats"], "provider_ids": {"sstats": "200"},
                                  "hg": 2, "ag": 1, "observed_at": "2026-12-29T18:00:00Z"}},
               "fixture_ids": {"sstats:200": fixture}}
    return registry, history, {"checks": []}


def test_deduplicates_both_team_sides_and_row_repeats(tmp_path):
    registry, history, recovery = inputs()
    p = tmp_path / "run.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(".data/exports/latest-run-summary.json", json.dumps({
            "dry_run": True, "daily_quality": {"coverage": {"as_of_utc": AS_OF.isoformat()}},
        }))
        z.writestr(".data/daily_quality/registry.json", json.dumps(registry))
        z.writestr(".data/daily_quality/goal-history.json", json.dumps(history))
        z.writestr(".data/exports/latest-goal-research.json", json.dumps({
            "result_refresh": {"alternative": recovery},
        }))
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    r = review_archive(str(p))
    assert hashlib.sha256(p.read_bytes()).hexdigest() == digest
    assert r["sample_row_counts"] == {"candidate_result_and_fixture_id": 3}
    assert r["distinct_candidate_archive_provider_ids"] == 1
    assert r["candidate_ids_by_archived_league"] == {"sstats:12": 1}
    assert r["candidate_ids_without_observed_exact_id_recovery_receipt"] == 1
    assert r["candidate_ids_with_observed_exact_id_recovery_receipt"] == 0
    assert not any(r["candidate_ids_with_any_recovery_paired_numeric_field"].values())


@pytest.mark.parametrize(("change", "expected"), [
    ({"conflict": True}, "archived_result_conflict"),
    ({"hg": 5}, "archived_regulation_score_mismatch"),
    ({"hg": True}, "archived_regulation_score_mismatch"),
    ({"observed_at": KICKOFF}, "archived_result_time_not_proven_by_context_source"),
    ({"observed_at": PREVIOUS}, "archived_result_time_not_proven_by_context_source"),
    ({"provider_ids": {"sstats": "201"}}, "no_unique_agreeing_archived_fixture_id"),
])
def test_bad_result_is_not_a_candidate(change, expected):
    registry, history, recovery = inputs()
    history["results"]["r"].update(change)
    r = prior_fixture_report(registry, history, recovery, AS_OF)
    assert r["distinct_candidate_archive_provider_ids"] == 0
    assert r["distinct_ordered_label_kickoff_status"] == {expected: 1}


def test_reused_id_or_ambiguous_binding_excluded():
    registry, history, recovery = inputs()
    history["results"]["other"] = dict(history["results"]["r"], kickoff="2026-12-28T15:00:00Z")
    r = prior_fixture_report(registry, history, recovery, AS_OF)
    assert r["distinct_ordered_label_kickoff_status"] == {"archived_result_provider_id_reused": 1}
    del history["results"]["other"]
    history["fixture_ids"]["sstats:201"] = deepcopy(history["fixture_ids"]["sstats:200"])
    r = prior_fixture_report(registry, history, recovery, AS_OF)
    assert r["distinct_ordered_label_kickoff_status"] == {"no_unique_agreeing_archived_fixture_id": 1}


def test_disagreeing_ordered_scores_exclude_whole_signature():
    registry, history, recovery = inputs()
    registry["matches"]["a"]["evidence"]["sstats:context"]["payload"]["payload"]["away_recent"][0]["goals_for"] = 0.0
    r = prior_fixture_report(registry, history, recovery, AS_OF)
    assert r["distinct_ordered_label_kickoff_status"] == {"conflicting_sample_scores": 1}
    assert r["distinct_candidate_archive_provider_ids"] == 0


def test_recovery_id_overlaps_count_once_but_are_not_coverage():
    registry, history, recovery = inputs()
    detail = {"observed_at_utc": "2026-12-31T09:00:00Z", "exact_requested_game_id": True,
              "field_pairs": {"totalShots": "paired_numeric_nonzero", "expectedGoals": "missing"},
              "finished_regulation_row": False, "existing_result_identity_admitted": False}
    check = {"provider": "sstats", "target": "sstats:200", "detail_statistics_evidence": detail}
    recovery["checks"] = [check, deepcopy(check), dict(check, target="sstats:201"),
                          {**check, "detail_statistics_evidence": dict(detail, observed_at_utc=KICKOFF)}]
    r = prior_fixture_report(registry, history, recovery, AS_OF)
    assert r["candidate_ids_with_observed_exact_id_recovery_receipt"] == 1
    assert r["candidate_ids_with_receipt_no_later_than_all_linked_context_source_stamps"] == 1
    assert r["candidate_ids_with_any_recovery_paired_numeric_field"]["totalShots"] == 1
    assert r["candidate_ids_with_any_recovery_paired_numeric_field"]["expectedGoals"] == 0
    assert "not verified" in r["note"]
