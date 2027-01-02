import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.providers.espn import EspnContextProvider
from app.schemas import Match


@pytest.mark.parametrize(("payload", "enabled", "scoreboard", "expected"), [
    (None, True, False, "summary_missing_or_invalid"),
    (None, True, True, "summary_not_requested_scoreboard_only"),
    ({}, False, False, "injury_processing_disabled"),
    ({}, True, False, "injury_coverage_unknown_no_list"),
    ({"injuries": []}, True, False, "injury_coverage_unknown_empty_lists"),
    ({"injuries": {}}, True, False, "injury_coverage_unknown_no_list"),
])
def test_no_summary_or_empty_is_not_proof_of_no_injuries(payload, enabled, scoreboard, expected):
    counts = EspnContextProvider._injury_evidence_receipt(
        payload, "Home United", "Away Town", enabled=enabled, scoreboard_only=scoreboard,
    )
    assert counts["contexts"] == 1
    assert counts[expected] == 1
    assert not counts.get("injury_explicit_home_name_items")
    assert not counts.get("injury_explicit_away_name_items")


def test_nested_team_items_and_disjoint_item_counts():
    payload = {"summary": {"injuries": [
        {"team": {"displayName": "Home United"}},
        {"teamName": "Away Town"},
        {"team": {"displayName": "Home United"}, "teamName": "Away Town"},
        {"displayName": "Home United"},  # player display name is not a team field
        None,
    ]}, "other": [{"injuries": []}, {"injuries": "unavailable"}]}
    original = deepcopy(payload)
    counts = EspnContextProvider._injury_evidence_receipt(
        payload, "Home United", "Away Town", enabled=True, scoreboard_only=False,
    )
    assert payload == original
    assert counts["injury_collection_lists"] == 2
    assert counts["injury_malformed_fields"] == 1
    assert counts["injury_lists_with_items"] == 1
    assert counts["injury_list_items"] == 5
    assert counts["injury_nested_team_items"] == 2
    assert sum(counts[k] for k in (
        "injury_explicit_home_name_items", "injury_explicit_away_name_items",
        "injury_ambiguous_team_items", "injury_unmapped_team_items", "injury_non_object_items",
    )) == 5
    assert counts["injury_explicit_home_name_items"] == counts["injury_explicit_away_name_items"] == 1
    assert counts["injury_ambiguous_team_items"] == counts["injury_unmapped_team_items"] == 1


def test_receipt_only_changes_stats_not_context_or_requests(monkeypatch):
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    now = datetime.now(UTC)
    m = Match("test", "1", "soccer", "Premier League", "Home United", "Away Town",
              now + timedelta(hours=4), "Home United", "Away Town", "Premier League", metadata={})
    event = {"id": "test", "date": m.commence_time.isoformat(), "competitions": [{"id": "test", "competitors": [
        {"homeAway": "home", "team": {"displayName": "Home United"}},
        {"homeAway": "away", "team": {"displayName": "Away Town"}},
    ]}]}
    payload = {"injuries": [{"team": {"displayName": "Home United"}}]}

    class Client:
        def __init__(self):
            self.calls = []

        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            body = {"items": [{"homeWinPercentage": .5, "awayWinPercentage": .25, "tiePercentage": .25}]} if url.endswith("/probabilities") else payload
            return httpx.Response(200, json=body)

    p = EspnContextProvider(SimpleNamespace(espn_base_site_url="", espn_base_core_url="",
                                           espn_timeout_seconds=5, espn_soccer_leagues=[]))

    def run():
        client = Client()
        stats = {"probability_requests": 0, "summary_requests": 0, "http_statuses": [],
                 "partial_contexts_built": 0}
        c = asyncio.run(p._build_context(client, m, "eng.1", event, stats, {"sample_probabilities": []}))
        return c, stats, client.calls

    context, stats, calls = run()
    assert context is not None
    assert stats["injury_evidence"]["injury_explicit_home_name_items"] == 1
    # The receipt is deliberately not a replacement for the existing injury input.
    assert context.details["home_injuries"] == 0
    receipt, = stats["injury_evidence_by_fixture"]
    assert receipt["match_key"] == m.match_key
    assert receipt["provider_event_id"] == "test"
    assert receipt["match_kickoff"] == receipt["provider_kickoff"]
    assert receipt["summary_pre_exact_kickoff"] is True
    assert receipt["structure_counts"] == stats["injury_evidence"]
    assert receipt["legacy_numeric_counts"] == {"home": 0, "away": 0}
    assert datetime.fromisoformat(receipt["summary_observed_at_utc"]) < m.commence_time
    monkeypatch.setattr(p, "_injury_evidence_receipt", lambda *args, **kwargs: {})
    old_context, old_stats, old_calls = run()
    assert old_context == context
    assert old_calls == calls and len(calls) == 2
    assert {k: v for k, v in stats.items() if k not in {"injury_evidence", "injury_evidence_by_fixture"}} == {
        k: v for k, v in old_stats.items() if k not in {"injury_evidence", "injury_evidence_by_fixture"}
    }

    for date in (None, m.commence_time.replace(tzinfo=None).isoformat(),
                 (m.commence_time + timedelta(minutes=1)).isoformat()):
        event["date"] = date
        _, checked, checked_calls = run()
        assert checked["injury_evidence_by_fixture"][0]["summary_pre_exact_kickoff"] is False
        assert checked_calls == calls

    # Restore the actual structural diagnostic, then exercise a non-object summary.
    monkeypatch.undo()
    event["date"] = m.commence_time.isoformat()
    payload = None
    missing, missing_stats, missing_calls = run()
    assert missing is not None
    missing_receipt, = missing_stats["injury_evidence_by_fixture"]
    assert missing_receipt["summary_observed_at_utc"] is None
    assert missing_receipt["summary_pre_exact_kickoff"] is False
    assert missing_receipt["structure_counts"]["injury_coverage_unknown_no_summary"] == 1
    assert missing_calls == calls
