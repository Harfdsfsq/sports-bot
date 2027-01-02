"""Reviewed scopes are diagnostic only and never admit a result."""
from copy import deepcopy

import pytest

from app.services.reviewed_sstats_result_evidence import reviewed_result_scope_counts

KICKOFF = "2027-01-01T12:30:00+00:00"


def sample():
    country = {"code": "GB-ENG"}
    raw = {"id": 1563376, "date": KICKOFF,
           "homeTeam": {"id": 58, "name": "Millwall", "country": country},
           "awayTeam": {"id": 39, "name": "Wolves", "country": country},
           "season": {"league": {"name": "Championship", "country": country}}}
    final = {"kickoff": KICKOFF, "home": "millwall", "away": "wolves"}
    target = {"kickoff": KICKOFF, "home": "millwall", "away": "wolverhampton wanderers",
              "source_ids": {"sstats": "1563376"}, "competition_name": "England - Championship",
              "created_at": "2027-01-01T09:06:24.566740+00:00"}
    return deepcopy(raw), final, target


def test_exact_reviewed_scope_counts_without_mutation():
    raw, final, target = sample()
    original = deepcopy((raw, final, target))
    result = reviewed_result_scope_counts(raw, final, [target], "1563376")
    assert result == {"target_rows": 1, "unique_review_scope": True,
                      "raw_event_matches_review": True, "target_rows_matching_review": 1,
                      "normalized_final_rows_matching_review": 1}
    assert (raw, final, target) == original
    assert "Wolves" not in repr(result) and "1563376" not in repr(result)


@pytest.mark.parametrize("bad", ["wrong_id", "wrong_team_id", "missing_country", "wrong_kickoff",
                                "naive_kickoff", "different_squad", "wrong_league", "reversed"])
def test_raw_identity_guard(bad):
    raw, final, target = sample()
    if bad == "wrong_id":
        raw["id"] = 1563377
    elif bad == "wrong_team_id":
        raw["awayTeam"]["id"] = 123
    elif bad == "missing_country":
        raw["awayTeam"].pop("country")
    elif bad == "wrong_kickoff":
        raw["date"] = "2027-01-01T12:31:00+00:00"
    elif bad == "naive_kickoff":
        raw["date"] = "2027-01-01T12:30:00"
    elif bad == "different_squad":
        raw["awayTeam"]["name"] = "Wolves U21"
    elif bad == "wrong_league":
        raw["season"]["league"]["name"] = "League One"
    else:
        raw["homeTeam"], raw["awayTeam"] = raw["awayTeam"], raw["homeTeam"]
    result = reviewed_result_scope_counts(raw, final, [target], "1563376")
    assert result["raw_event_matches_review"] is False
    assert result["target_rows_matching_review"] == result["normalized_final_rows_matching_review"] == 0


@pytest.mark.parametrize("change", [{"source_ids": {}}, {"competition_name": "Championship"},
    {"created_at": "2027-01-01T05:00:00+00:00"}, {"created_at": KICKOFF},
    {"away": "Wolverhampton Wanderers U21"}, {"kickoff": "2027-01-01T12:31:00+00:00"}])
def test_target_scope_is_strict(change):
    raw, final, target = sample()
    result = reviewed_result_scope_counts(raw, final, [{**target, **change}], "1563376")
    assert result["raw_event_matches_review"] is True
    assert result["target_rows_matching_review"] == result["normalized_final_rows_matching_review"] == 0


def test_unproven_final_and_no_raw():
    raw, final, target = sample()
    for normalized in (None, {**final, "away": "Other side"}):
        result = reviewed_result_scope_counts(raw, normalized, [target], "1563376")
        assert result["target_rows_matching_review"] == 1
        assert result["normalized_final_rows_matching_review"] == 0
    assert reviewed_result_scope_counts(None, final, [target], "1563376")["unique_review_scope"] is False
