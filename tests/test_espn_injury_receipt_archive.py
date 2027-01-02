import copy
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from scripts.review_espn_injury_receipt_archive import review_archives

START = "2026-12-30T13:00:00Z"
OBSERVED = "2026-12-30T13:01:00Z"
STAMP = "2026-12-30T13:02:00Z"
OLD_END = "2026-12-30T13:10:00Z"
NEW_START = "2026-12-30T17:00:00Z"
NEW_END = "2026-12-30T17:10:00Z"
KICKOFF = "2026-12-30T19:00:00Z"


@pytest.fixture
def archives():
    metrics = {"home_injuries": 0, "away_injuries": 0}
    details = dict(metrics, espn_event_id="123", daily_evidence_observed_at=STAMP)
    obs = {"provider": "espn", "match_key": "one", "metrics": metrics, "details": details, "payload": {}}
    receipt = {"match_key": "one", "provider_event_id": "123", "summary_pre_exact_kickoff": True,
               "match_kickoff": KICKOFF, "provider_kickoff": KICKOFF, "summary_observed_at_utc": OBSERVED,
               "legacy_numeric_counts": {"home": 0, "away": 0},
               "structure_counts": {"contexts": 1, "summary_object_received": 1, "injury_collection_lists": 0,
                                    "injury_malformed_fields": 0, "injury_coverage_unknown_no_list": 1}}
    old = {"run-summary": {"dry_run": True, "started_time_utc": START,
                           "daily_quality": {"coverage": {"as_of_utc": OLD_END}},
                           "source_stats": {"espn": {"injury_evidence_by_fixture": [receipt]}}},
           "context-observations": [obs], "match-serving": [],
           "registry": {"matches": {"mid": {
               "match": {"commence_time": KICKOFF, "home_team": "Home", "away_team": "Away", "league_name": "League"},
               "evidence": {"espn:context": {"observed_at": STAMP,
                                            "payload": {"source": "espn", "details": details, "payload": {}}}}}}}}
    new = copy.deepcopy(old)
    new["run-summary"].update(started_time_utc=NEW_START, daily_quality={"coverage": {"as_of_utc": NEW_END}},
                             source_stats={})
    new["match-serving"] = [{"match_key": "one", "has_injuries": True},
                            {"match_key": "two", "has_injuries": False}]
    new["context-observations"].append(dict(copy.deepcopy(obs), provider="weather"))
    return old, new


def write_archives(tmp_path, old, new):
    paths = []
    for name, data in zip(("old", "new"), (old, new), strict=True):
        p = tmp_path / (name + ".zip")
        with zipfile.ZipFile(p, "w") as archive:
            for field, value in data.items():
                dest = ".data/daily_quality/registry.json" if field == "registry" else f".data/exports/latest-{field}.json"
                archive.writestr(dest, json.dumps(value))
        paths.append(str(p))
    return paths


def test_exact_cached_receipt_does_not_confirm_absence(tmp_path, archives):
    paths = write_archives(tmp_path, *archives)
    before = [hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths]
    result = review_archives(*paths)
    assert result["flag_true_rows"] == 1
    assert result["reason_counts"] == {"linked_no_injury_list_numeric_zero": 1}
    assert result["weather_matching_field_rows"] == 1
    assert result["matches"][0]["injury_key_provider_rows"] == {"espn": 1, "weather": 1}
    assert result["basis"] == "archived_flag_linkage_not_verified_injury_absence_or_model_usage"
    assert before == [hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths]


@pytest.mark.parametrize(("change", "reason"), [
    ("changed_bool", "changed_observation_contents"),
    ("changed_payload", "changed_observation_contents"),
    ("receipt_event", "event_identity_unproven"),
    ("receipt_late", "original_time_order_unproven"),
    ("registry_stamp", "registry_binding_unproven"),
    ("registry_orientation", "registry_binding_unproven"),
    ("registry_duplicate", "registry_binding_unproven"),
    ("receipt_duplicate", "missing_or_ambiguous_original_observation_or_receipt"),
    ("new_espn_duplicate", "missing_or_ambiguous_current_espn_observation"),
    ("serving_duplicate", "unkeyed_or_duplicate_serving_rows"),
    ("serving_conflicting_duplicate", "unkeyed_or_duplicate_serving_rows"),
    ("event_duplicate_other_match", "event_identity_unproven"),
    ("receipt_nonzero", "linked_other_structure_not_verified_absence"),
    ("receipt_bool_zero", "linked_other_structure_not_verified_absence"),
])
def test_unproven_or_nonzero_receipts_not_classified_as_no_list_zero(tmp_path, archives, change, reason):
    old, new = archives
    receipts = old["run-summary"]["source_stats"]["espn"]["injury_evidence_by_fixture"]
    if change == "changed_bool":
        new["context-observations"][0]["metrics"]["home_injuries"] = False
    elif change == "changed_payload":
        new["context-observations"][0]["payload"] = {"x": 1}
    elif change == "receipt_event":
        receipts[0]["provider_event_id"] = "321"
    elif change == "receipt_late":
        receipts[0]["summary_observed_at_utc"] = KICKOFF
    elif change == "registry_stamp":
        new["registry"]["matches"]["mid"]["evidence"]["espn:context"]["observed_at"] = NEW_START
    elif change == "registry_orientation":
        new["registry"]["matches"]["mid"]["match"]["home_team"] = "Away"
    elif change == "registry_duplicate":
        new["registry"]["matches"]["other"] = copy.deepcopy(new["registry"]["matches"]["mid"])
    elif change == "receipt_duplicate":
        receipts.append(copy.deepcopy(receipts[0]))
    elif change == "new_espn_duplicate":
        new["context-observations"].append(copy.deepcopy(new["context-observations"][0]))
    elif change == "serving_duplicate":
        new["match-serving"].append(copy.deepcopy(new["match-serving"][0]))
    elif change == "serving_conflicting_duplicate":
        new["match-serving"].append({"match_key": "one", "has_injuries": False})
    elif change == "event_duplicate_other_match":
        new["context-observations"].append(dict(copy.deepcopy(new["context-observations"][0]), match_key="other"))
    elif change == "receipt_nonzero":
        receipts[0]["legacy_numeric_counts"]["away"] = 1
    elif change == "receipt_bool_zero":
        receipts[0]["legacy_numeric_counts"]["away"] = False
    r = review_archives(*write_archives(tmp_path, old, new))
    assert r["reason_counts"] == {reason: 2 if change == "serving_duplicate" else 1}


def test_later_receipt_archive_rejected(tmp_path, archives):
    with pytest.raises(ValueError, match="must not be later"):
        review_archives(*reversed(write_archives(tmp_path, *archives)))


def test_non_dry_run_rejected(tmp_path, archives):
    old, new = archives
    new["run-summary"]["dry_run"] = False
    with pytest.raises(ValueError, match="dry-run"):
        review_archives(*write_archives(tmp_path, old, new))
