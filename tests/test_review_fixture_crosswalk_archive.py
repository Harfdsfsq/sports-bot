import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zipfile import ZipFile

import pytest

from scripts.review_fixture_crosswalk_archive import classify_group, review_archive


@pytest.fixture
def evidence():
    as_of = datetime(2026, 12, 26, 13, tzinfo=UTC)
    kickoff = as_of + timedelta(hours=2)
    start = kickoff.isoformat()
    raw_sstats = {
        "id": 101, "date": start, "dateUtc": int(kickoff.timestamp()),
        "homeTeam": {"id": 21, "name": "North"}, "awayTeam": {"id": 22, "name": "South"},
        "season": {"league": {"name": "League One", "country": {"name": "England", "code": "GB-ENG"}}},
    }
    raw_odds = {
        "id": 202, "date": start, "home": "North City FC", "away": "South Town",
        "league": {"name": "England - League One"}, "sport": {"slug": "football"},
    }
    matches = {
        "a": {"match": {"home_team": "North", "away_team": "South", "commence_time": start,
                        "sport_key": "soccer", "league_name": "League One",
                        "metadata": {"sstats_fixture": raw_sstats}},
              "provider_ids": {"sstats": "101", "sstats_pari": "303"}},
        "b": {"match": {"home_team": "North City FC", "away_team": "South Town", "commence_time": start,
                        "sport_key": "soccer", "league_name": "England - League One",
                        "metadata": {"raw_event": raw_odds}},
              "provider_ids": {"odds_api_io": "202", "sstats_pari": "303"}},
    }
    cards, bindings = [], {}
    for key, row in matches.items():
        match = row["match"]
        cards.append({"match_id": key, "home": match["home_team"], "away": match["away_team"],
                      "kickoff_utc": start})
        bindings[key] = {"match_id": key, "registry_home": match["home_team"],
                         "registry_away": match["away_team"], "registry_kickoff_utc": start,
                         "provider_kickoff_utc": start, "observed_at_utc": as_of.isoformat(),
                         "provider_event_id": "303", "provider_status": "NotStarted",
                         "provider_home": {"mappings": {"sstats": ["21"]}},
                         "provider_away": {"mappings": {"sstats": ["22"]}},
                         "provider_game_mappings": {"sstats": ["101"]}}
    group = {"provider": "sstats_pari", "provider_event_id": "303", "matches": cards}
    return group, {"date_local": "2026-12-26", "matches": matches}, bindings, as_of


def test_complete_crosswalk_is_read_only_and_requires_manual_league_review(evidence):
    before = deepcopy(evidence)
    result = classify_group(*evidence)
    assert result["reason"] == "crosswalk_evidence_complete_manual_league_review"
    assert result["valid_bindings"] == 2
    assert result["automatic_merge"] is False
    assert result["sstats"]["teams"] == ["21", "22"]
    assert result["odds_api_io"]["event_id"] == "202"
    assert evidence == before


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("observed_at_utc", "2026-12-26T14:00:00+00:00", "missing_or_invalid_binding"),
    ("provider_event_id", "304", "missing_or_invalid_binding"),
    ("match_id", "a", "missing_or_invalid_binding"),
    ("provider_kickoff_utc", "2026-12-26T15:00:01+00:00", "missing_or_invalid_binding"),
    ("provider_status", "Finished", "missing_or_invalid_binding"),
    ("provider_game_mappings", {}, "missing_or_conflicting_game_mapping"),
    ("provider_game_mappings", {"sstats": ["101", "102"]}, "missing_or_conflicting_game_mapping"),
    ("provider_home", {"mappings": {"sstats": ["22"]}}, "missing_or_conflicting_ordered_team_mapping"),
])
def test_bad_receipt_blocks_crosswalk(evidence, field, value, reason):
    _, _, bindings, _ = evidence
    bindings["b"][field] = value
    result = classify_group(*evidence)
    assert result["reason"] == reason
    assert result["automatic_merge"] is False


def test_one_missing_binding_is_not_a_complete_crosswalk(evidence):
    _, _, bindings, _ = evidence
    del bindings["b"]
    result = classify_group(*evidence)
    assert result["valid_bindings"] == 1
    assert result["reason"] == "missing_or_invalid_binding"


def test_wrong_country_even_with_exact_numeric_crosswalk(evidence):
    _, registry, _, _ = evidence
    row = registry["matches"]["b"]["match"]
    row["league_name"] = "Scotland - League One"
    row["metadata"]["raw_event"]["league"]["name"] = row["league_name"]
    assert classify_group(*evidence)["reason"] == "country_mismatch"


def test_conflicting_shared_source_ids_block_crosswalk(evidence):
    _, registry, _, _ = evidence
    registry["matches"]["b"]["provider_ids"]["sstats"] = "999"
    assert classify_group(*evidence)["reason"] == "conflicting_shared_source_ids"


def test_wrong_raw_fixture_id_blocks_crosswalk(evidence):
    _, registry, _, _ = evidence
    registry["matches"]["b"]["match"]["metadata"]["raw_event"]["id"] = 999
    assert classify_group(*evidence)["reason"] == "missing_or_ambiguous_raw_sources"


def test_archive_exact_run_and_immutable_input(evidence, tmp_path):
    group, registry, bindings, as_of = evidence
    archive = tmp_path / "run.zip"
    with ZipFile(archive, "w") as z:
        z.writestr(".data/exports/latest-daily-provider-plan.json",
                   json.dumps({"run_id": "42", "date_local": registry["date_local"],
                               "pari_verified_bindings": bindings}))
        z.writestr(".data/exports/latest-coverage-identity-review.json",
                   json.dumps({"created_at_utc": as_of.isoformat(), "shared_provider_ids": [group]}))
        z.writestr(".data/daily_quality/registry.json", json.dumps(registry))
    before = sha256(archive.read_bytes()).hexdigest()
    result = review_archive(archive, "42")
    assert result["counts"] == {"crosswalk_evidence_complete_manual_league_review": 1}
    with pytest.raises(ValueError, match="requested run"):
        review_archive(archive, "43")
    assert sha256(archive.read_bytes()).hexdigest() == before


def test_missing_ordered_team_field_is_reported(evidence):
    _, _, bindings, _ = evidence
    del bindings["b"]["provider_away"]
    assert classify_group(*evidence)["reason"] == "missing_or_conflicting_ordered_team_mapping"


def test_duplicate_match_keys_are_not_two_cards(evidence):
    group, _, _, _ = evidence
    group["matches"][1] = deepcopy(group["matches"][0])
    assert classify_group(*evidence)["reason"] == "not_two_distinct_cards"


def test_squad_marker_mismatch_blocks_crosswalk(evidence):
    group, registry, bindings, _ = evidence
    registry["matches"]["b"]["match"]["home_team"] += " U21"
    group["matches"][1]["home"] += " U21"
    bindings["b"]["registry_home"] += " U21"
    assert classify_group(*evidence)["reason"] == "squad_mismatch"
