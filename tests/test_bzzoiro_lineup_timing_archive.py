import copy
import hashlib
import json
import zipfile

import pytest

from scripts.review_bzzoiro_lineup_timing_archive import review_archive

START = "2026-12-30T17:00:00Z"
DETAIL = "2026-12-30T19:03:00Z"
AVAIL = "2026-12-30T19:03:10Z"
LINEUP = "2026-12-30T19:03:20Z"
COVERAGE = "2026-12-30T19:13:00Z"
KICKOFF = "2026-12-30T19:45:00Z"


@pytest.fixture
def data():
    common = {"transport": "network", "observed_before_fixture_kickoff": True}
    receipt = {"match_key": "one", "provider_event_id": "123", "home": "Home", "away": "Away",
               "fixture_kickoff": KICKOFF,
               "detail": dict(common, observed_at_utc=DETAIL, identity_admitted=True,
                              provider_kickoff_exact=True, provider_kickoff=KICKOFF),
               "availability": dict(common, observed_at_utc=AVAIL, same_event_id=True,
                                    lineups_flag=True, lineup_status="confirmed"),
               "lineup": dict(common, observed_at_utc=LINEUP, same_event_id=True,
                              lineup_status="confirmed", confirmed_payload_nonempty=True)}
    return {"run": {"dry_run": True, "daily_quality": {"coverage": {"as_of_utc": COVERAGE}},
                    "source_stats": {"bzzoiro": {"v2_native": {"detail_attempts": 1,
                                                              "lineup_evidence_receipts": [receipt]}}}},
            "registry": {"matches": {"mid": {
                "provider_ids": {"bzzoiro": "123"},
                "match": {"home_team": "Home", "away_team": "Away", "commence_time": KICKOFF},
                "evidence": {"bzzoiro:context": {"observed_at": DETAIL,
                                                 "payload": {"details": {"bzzoiro_confirmed_lineups": {"home": [1]}}}}}
            }}},
            "history": {"prospective_validation": {"declared_at": START, "cohort_id": "cohort", "code_hash": "model"},
                        "priced_totals_trials": [{"id": "mid", "match_key": "one", "home": "Home", "away": "Away",
                                                 "kickoff": KICKOFF, "created_at": "2026-12-30T17:08:00Z",
                                                 "validation_cohort_id": "cohort", "model_hash": "model",
                                                 "protocol": "priced-totals-v1", "anchor": {"point": 2.5}}]}}


def write_archive(tmp_path, data):
    path = tmp_path / "run.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in ((".data/exports/latest-run-summary.json", data["run"]),
                            (".data/daily_quality/registry.json", data["registry"]),
                            (".data/daily_quality/goal-history.json", data["history"])):
            archive.writestr(name, json.dumps(value))
    return path


def test_exact_lineup_time_not_context_stamp_or_first_publication(tmp_path, data):
    p = write_archive(tmp_path, data)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    result = review_archive(str(p))
    assert hashlib.sha256(p.read_bytes()).hexdigest() == digest
    assert result["reason_counts"] == {"observed_after_recorded_trial": 1}
    r = result["rows"][0]
    assert r["seconds_lineup_minus_trial"] == 6920
    assert r["seconds_kickoff_minus_lineup"] == 2500
    assert r["registry_context_stamp_is_earlier_than_lineup_receipt"] is True


def test_lineup_observed_by_trial_time_not_model_use(tmp_path, data):
    data["history"]["priced_totals_trials"][0]["created_at"] = "2026-12-30T19:10:00Z"
    result = review_archive(str(write_archive(tmp_path, data)))
    assert result["reason_counts"] == {"observed_by_recorded_trial_time": 1}
    assert "not_first_publication_or_feature_use" in result["basis"]


@pytest.mark.parametrize(("change", "reason"), [
    ("predicted", "no_exact_prekickoff_confirmed_payload_receipt"),
    ("no_lineups", "no_exact_prekickoff_confirmed_payload_receipt"),
    ("late", "no_exact_prekickoff_confirmed_payload_receipt"),
    ("naive", "no_exact_prekickoff_confirmed_payload_receipt"),
    ("wrong_event", "no_exact_prekickoff_confirmed_payload_receipt"),
    ("duplicate_event", "missing_or_ambiguous_receipt_identity"),
    ("registry_duplicate", "unproven_unique_registry_event_binding"),
    ("registry_orientation", "unproven_ordered_registry_fixture_or_stored_payload"),
    ("registry_empty_payload", "unproven_ordered_registry_fixture_or_stored_payload"),
    ("trial_duplicate", "missing_or_ambiguous_original_trial"),
    ("trial_orientation", "original_exact_trial_or_time_unproven"),
    ("trial_model", "original_exact_trial_or_time_unproven"),
    ("trial_late", "original_exact_trial_or_time_unproven"),
    ("trial_false_point", "original_exact_trial_or_time_unproven"),
])
def test_unproven_evidence_does_not_get_timing_classification(tmp_path, data, change, reason):
    receipts = data["run"]["source_stats"]["bzzoiro"]["v2_native"]["lineup_evidence_receipts"]
    receipt = receipts[0]
    registry = data["registry"]["matches"]
    trials = data["history"]["priced_totals_trials"]
    if change == "predicted":
        receipt["availability"]["lineup_status"] = "predicted"
    elif change == "no_lineups":
        receipt["lineup"]["confirmed_payload_nonempty"] = False
    elif change == "late":
        receipt["lineup"]["observed_at_utc"] = KICKOFF
    elif change == "naive":
        receipt["lineup"]["observed_at_utc"] = LINEUP[:-1]
    elif change == "wrong_event":
        receipt["lineup"]["same_event_id"] = False
    elif change == "duplicate_event":
        receipts.append(dict(copy.deepcopy(receipt), match_key="two"))
    elif change == "registry_duplicate":
        registry["dup"] = copy.deepcopy(registry["mid"])
    elif change == "registry_orientation":
        registry["mid"]["match"]["home_team"] = "Away"
    elif change == "registry_empty_payload":
        registry["mid"]["evidence"]["bzzoiro:context"]["payload"]["details"]["bzzoiro_confirmed_lineups"] = {}
    elif change == "trial_duplicate":
        trials.append(copy.deepcopy(trials[0]))
    elif change == "trial_orientation":
        trials[0]["home"] = "Away"
    elif change == "trial_model":
        trials[0]["model_hash"] = "different"
    elif change == "trial_late":
        trials[0]["created_at"] = "2026-12-30T19:20:00Z"
    elif change == "trial_false_point":
        trials[0]["anchor"]["point"] = False
    result = review_archive(str(write_archive(tmp_path, data)))
    assert result["reason_counts"] == {reason: 2 if change == "duplicate_event" else 1}


def test_non_dry_run_rejected(tmp_path, data):
    data["run"]["dry_run"] = False
    with pytest.raises(ValueError, match="dry-run"):
        review_archive(str(write_archive(tmp_path, data)))
