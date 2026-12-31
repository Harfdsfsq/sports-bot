"""Existing detail calls expose structural evidence only."""
from datetime import UTC, datetime

import pytest

from app.services.research_result_recovery import detail_identity_counts, detail_statistics_receipt

STAMP = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("wrapper", "bound", "shape"),
    [
        ({"game": {}, "statistics": {"totalShotsHome": 4}}, False, "unbound_response"),
        ({"id": 42}, True, "no_game_wrapper"),
        ({"game": {}}, True, "missing"),
        ({"game": {}, "statistics": None}, True, "null"),
        ({"game": {}, "statistics": []}, True, "invalid"),
    ],
)
def test_shape(wrapper, bound, shape):
    receipt = detail_statistics_receipt(wrapper, exact_game_id=bound, observed_at=STAMP)
    assert receipt == {
        "observed_at_utc": STAMP.isoformat(),
        "exact_requested_game_id": bound,
        "statistics_shape": shape,
    }


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, "missing"),
        ({"expectedGoalsHome": 0, "expectedGoalsAway": "0.0"}, "paired_numeric_zero"),
        ({"expectedGoalsHome": 1.5, "expectedGoalsAway": "2.3e-1"}, "paired_numeric_nonzero"),
        ({"expectedGoalsHome": 0.1}, "one_side_only"),
        ({"expectedGoalsHome": True, "expectedGoalsAway": 1}, "invalid"),
        ({"expectedGoalsHome": "NaN", "expectedGoalsAway": 1}, "invalid"),
        ({"expectedGoalsHome": "1e999", "expectedGoalsAway": 1}, "invalid"),
        ({"expectedGoalsHome": -1, "expectedGoalsAway": 1}, "invalid"),
        ({"expectedGoalsHome": 10**400, "expectedGoalsAway": 1}, "invalid"),
    ],
)
def test_pair_receipts(values, expected):
    receipt = detail_statistics_receipt(
        {"game": {}, "statistics": values}, exact_game_id=True, observed_at=STAMP,
    )
    assert receipt["field_pairs"]["expectedGoals"] == expected
    assert receipt["field_pairs"]["totalShots"] == "missing"


def test_integer_field_numeric_schema_and_unknown_fields():
    receipt = detail_statistics_receipt(
        {"game": {}, "statistics": {
            "shotsOnGoalHome": "3", "shotsOnGoalAway": 4,
            "totalShotsHome": 256, "totalShotsAway": 1,
            "bigChancesHome": "1.5", "bigChancesAway": 2,
            "secret": "never retained",
        }},
        exact_game_id=True, observed_at=STAMP,
    )
    assert receipt["field_pairs"]["shotsOnGoal"] == "paired_numeric_nonzero"
    assert receipt["field_pairs"]["totalShots"] == "invalid"
    assert receipt["field_pairs"]["bigChances"] == "invalid"
    assert "secret" not in repr(receipt)


def test_identity_counts_distinguish_time_and_ordered_names_without_raw_values():
    event = {"home": "Home United", "away": "Away City", "kickoff": STAMP.isoformat()}
    forecasts = [
        dict(event),
        {**event, "kickoff": "2026-12-30T12:15:00+00:00"},
        {**event, "kickoff": "2026-12-30T12:15:01+00:00"},
        {**event, "kickoff": "2026-12-30T12:00:00"},
        {**event, "home": "Different Home", "away": "Different Away"},
        {**event, "home": event["away"], "away": event["home"]},
    ]
    receipt = detail_identity_counts(event, forecasts)
    assert receipt == {
        "target_rows": 6,
        "kickoff_missing_or_invalid": 1,
        "kickoff_outside_15_minutes": 1,
        "home_identity_mismatch": 2,
        "away_identity_mismatch": 2,
        "both_ordered_names_match": 4,
        "matched_existing_rule": 2,
    }
    assert "Home United" not in repr(receipt)
    assert STAMP.isoformat() not in repr(receipt)
    assert detail_identity_counts(None, forecasts) is None
