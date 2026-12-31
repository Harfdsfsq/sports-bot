from copy import deepcopy
from datetime import datetime

import pytest

from app.services.serving_injury_evidence import annotate_serving_injury_evidence

START = datetime.fromisoformat("2026-12-30T12:00:00+00:00")
COVERAGE = datetime.fromisoformat("2026-12-30T12:10:00+00:00")
KICKOFF = datetime.fromisoformat("2026-12-30T15:00:00+00:00")


def evidence():
    row = {
        "provider": "espn", "match_key": "one",
        "metrics": {"home_injuries": 0.0, "away_injuries": 0.0},
        "details": {
            "home_injuries": 0.0, "away_injuries": 0.0,
            "espn_event_id": "123", "daily_evidence_provider": "espn",
            "daily_evidence_observed_at": "2026-12-30T12:05:00+00:00",
        },
    }
    receipt = {
        "match_key": "one", "provider_event_id": "123", "match_kickoff": KICKOFF.isoformat(),
        "provider_kickoff": KICKOFF.isoformat(), "summary_pre_exact_kickoff": True,
        "summary_observed_at_utc": "2026-12-30T12:04:00+00:00",
        "structure_counts": {"contexts": 1, "summary_object_received": 1, "injury_collection_lists": 0,
                             "injury_malformed_fields": 0, "injury_coverage_unknown_no_list": 1},
        "legacy_numeric_counts": {"home": 0.0, "away": 0.0},
    }
    return row, receipt


def annotate(rows, receipts, serving=None, kicks=None):
    return annotate_serving_injury_evidence(
        serving or [{"match_key": "one", "has_injuries": True}],
        rows, kicks or [("one", KICKOFF)], receipts, started=START, as_of=COVERAGE,
    )


def test_export_preserves_original_and_does_not_infer_absence():
    row, receipt = evidence()
    rows = [row, {**row, "provider": "weather"}]
    serving = [{"match_key": "one", "has_injuries": True, "context_source_count": 2}]
    original = deepcopy((rows, receipt, serving))
    result = annotate(rows, [receipt], serving)
    assert (rows, receipt, serving) == original
    assert {k: v for k, v in result[0].items() if k != "injury_evidence"} == serving[0]
    assert result[0]["injury_evidence"] == {
        "coverage_status": "unknown_not_verified",
        "legacy_flag_basis": "injury_related_field_name_presence",
        "non_weather_injury_field_rows_by_provider": {"espn": 1},
        "non_weather_numeric_pair_rows": {"numeric_zero_unverified": 1},
        "weather_inherited_field_rows": 1,
        "espn_fresh_receipt_status": "consistent_fresh_no_list_numeric_zero",
    }


@pytest.mark.parametrize("case", ["missing", "ambiguous_receipt", "ambiguous_observation", "wrong_kickoff",
                                  "late", "old", "nonzero", "boolean_zero", "list", "wrong_event",
                                  "wrong_provider", "duplicate_kickoff"])
def test_unproven_fresh_receipt_fails_closed(case):
    row, receipt = evidence()
    rows, receipts = [row], [receipt]
    kicks = [("one", KICKOFF)]
    if case == "missing":
        receipts = []
    elif case == "ambiguous_receipt":
        receipts.append({**receipt, "match_key": "two"})
    elif case == "ambiguous_observation":
        rows.append({**row, "match_key": "two"})
    elif case == "wrong_kickoff":
        receipt["provider_kickoff"] = "2026-12-30T15:01:00+00:00"
    elif case == "late":
        receipt["summary_observed_at_utc"] = "2026-12-30T12:11:00+00:00"
    elif case == "old":
        receipt["summary_observed_at_utc"] = "2026-12-30T11:59:00+00:00"
    elif case == "nonzero":
        row["metrics"]["home_injuries"] = 1
    elif case == "boolean_zero":
        row["metrics"]["home_injuries"] = False
    elif case == "list":
        receipt["structure_counts"]["injury_collection_lists"] = 1
    elif case == "wrong_event":
        row["details"]["espn_event_id"] = "456"
    elif case == "wrong_provider":
        row["details"]["daily_evidence_provider"] = "other"
    elif case == "duplicate_kickoff":
        kicks.append(("one", KICKOFF))
    result = annotate(rows, receipts, kicks=kicks)[0]["injury_evidence"]
    assert result["coverage_status"] == "unknown_not_verified"
    assert result["espn_fresh_receipt_status"] == "unproven_or_missing"


def test_missing_and_nonzero_and_weather_only_are_not_verified():
    rows = [
        {"match_key": "one", "provider": "sstats", "details": {"absence_data": None}},
        {"match_key": "one", "provider": "api_football", "metrics": {"home_injuries": 1, "away_injuries": 0}},
        {"match_key": "two", "provider": "weather", "metrics": {"home_injuries": 0, "away_injuries": 0}},
    ]
    serving = [{"match_key": "one", "has_injuries": True}, {"match_key": "two", "has_injuries": True},
               {"match_key": "three", "has_injuries": False}]
    a, b, c = [r["injury_evidence"] for r in annotate(rows, [], serving)]
    assert a["non_weather_numeric_pair_rows"] == {"missing_or_invalid": 1, "numeric_nonzero_unverified": 1}
    assert b["non_weather_injury_field_rows_by_provider"] == {}
    assert b["weather_inherited_field_rows"] == 1
    assert c["non_weather_numeric_pair_rows"] == {}
    assert all(r["coverage_status"] == "unknown_not_verified" for r in [a, b, c])
