from datetime import UTC, datetime, timedelta

from app.schemas import Match, MatchContext
from app.services.daily_match_registry import DailyMatchRegistry, match_identity


def test_context_gap_report_distinguishes_rejection_from_legacy_empty(tmp_path):
    now = datetime(2026, 12, 28, 5, tzinfo=UTC)
    m = Match("test", "1", "soccer", "Test League", "Home", "Away",
              now + timedelta(hours=2), "home", "away", "test")
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    registry.sync([m])
    entry = registry.data["matches"][match_identity(m)]
    registry.record("espn", "context", [m], {}, {}, observed_at=now)
    registry.record("football_data", "context", [m], {}, {"response_errors": 1}, observed_at=now)
    stale = MatchContext("bzzoiro", {}, details={
        "daily_source_observed_at": (now - timedelta(hours=7)).isoformat()
    })
    counts = registry.record("bzzoiro", "context", [m], {m.match_key: stale}, {}, observed_at=now)
    assert counts["rejected"] == 1
    assert entry["attempts"]["bzzoiro:context"]["result"] == "empty"
    entry["evidence"]["sstats:context"] = {"observed_at": (now - timedelta(hours=7)).isoformat(), "payload": {}}
    entry["attempts"]["weather:context"] = {"result": "empty"}
    registry.save()
    original = registry.path.read_bytes()
    gaps = registry.actionable_gaps()
    assert gaps[0]["context_gap_reasons"] == {
        "bzzoiro": ["context_source_stale"],
        "espn": ["context_no_admitted_result"],
        "football_data": ["context_deferred"],
        "sstats": ["context_evidence_expired"],
    }
    assert registry.context_gap_counts(gaps) == {
        "context_source_stale": 1, "context_no_admitted_result": 1,
        "context_deferred": 1, "context_evidence_expired": 1,
    }
    assert registry.path.read_bytes() == original
    assert not registry.has_role(m, "context")
    assert not registry.coverage()["ready"]


def test_context_gap_report_without_sporting_attempts(tmp_path):
    now = datetime(2026, 12, 28, 5, tzinfo=UTC)
    m = Match("test", "1", "soccer", "Test League", "Home", "Away",
              now + timedelta(hours=2), "home", "away", "test")
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    registry.sync([m])
    assert registry.actionable_gaps()[0]["context_gap_reasons"] == {"fixture": ["context_not_attempted"]}
