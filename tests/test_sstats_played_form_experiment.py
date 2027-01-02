from copy import deepcopy
from datetime import UTC, datetime, timedelta

from app.providers.sstats import SStatsContextProvider
from app.services.sstats_played_form_experiment import collect_receipts
from tests.test_sstats_progress_recovery import fixture, history, setup


def inputs(monkeypatch, tmp_path):
    p = SStatsContextProvider(setup(monkeypatch, tmp_path))
    observed = datetime(2027, 1, 3, 10, tzinfo=UTC)
    m = fixture(observed)
    m.league_name = "Test Country - Test League"
    teams = {side + "Team": {"id": sid, "name": getattr(m, side + "_team"), "country": {"code": "TC"}}
             for side, sid in (("home", 10), ("away", 11))}
    league = {"id": 5, "name": "Test League", "country": {"name": "Test Country", "code": "TC"}}
    m.metadata = {"provider_source_ids": {"sstats": "100"}, "sstats_fixture": {
        "id": 100, "date": m.commence_time.isoformat(), "dateUtc": int(m.commence_time.timestamp()),
        **teams, "season": {"league": league}}}
    rows = history(observed)
    for row in rows:
        row.update(teams)
        row["season"] = {"league": league}
    rows[0].update(status=14, homeFTResult=10)
    rows.append({**rows[-1], "id": 9, "date": (observed-timedelta(days=4)).isoformat()})
    preview = {"team_form_examples": [], "skip_goal_history_archive": True}
    old = p._build_team_form_contexts([m], rows, preview)
    new = p._build_team_form_contexts([m], rows[1:], preview)
    return m, old, new, observed


def test_future_receipt_keeps_both_form_means_and_actual_time(monkeypatch, tmp_path):
    m, old, new, now = inputs(monkeypatch, tmp_path)
    before = deepcopy((old, new, m))
    result = collect_receipts([m], old, new, {m.match_key}, now-timedelta(minutes=1), now)
    assert result["status"] == "collecting" and result["excluded"] == {}
    r, = result["receipts"]
    assert r["sstats_id"] == 100 and r["league_id"] == 5
    assert r["recorded_at_utc"] == now.isoformat()
    assert r["means"]["baseline"] != r["means"]["strict"]
    assert r["baseline_sample"]["rows_with_explicit_stamp"] == 0
    assert r["baseline_sample"]["rows_without_explicit_stamp"] == r["baseline_sample"]["sample_rows"]
    assert before == (old, new, m)
    assert result["spec"]["automatic_promotion"] is False
    assert not (tmp_path / ".data").exists()


def test_experiment_fails_closed_on_cutoff_and_conflicting_binding(monkeypatch, tmp_path):
    m, old, new, now = inputs(monkeypatch, tmp_path)
    earlier = now - timedelta(days=1)
    assert collect_receipts([m], old, new, {m.match_key}, earlier, earlier)["status"] == "before_declared_start"
    assert collect_receipts([m, deepcopy(m)], old, new, {m.match_key}, now, now)["receipts"] == []
    m.metadata["day_inventory_source_ids"] = {"sstats": "101"}
    assert collect_receipts([m], old, new, {m.match_key}, now, now)["receipts"] == []
    m.metadata.pop("day_inventory_source_ids")
    m.metadata["sstats_fixture"]["dateUtc"] += 1
    assert collect_receipts([m], old, new, {m.match_key}, now, now)["receipts"] == []


def test_experiment_rejects_late_source_and_history_time_or_country(monkeypatch, tmp_path):
    m, old, new, now = inputs(monkeypatch, tmp_path)
    assert collect_receipts([m], old, new, {m.match_key}, now + timedelta(seconds=1), now)["status"] == "source_timestamp_unproven"
    row = new[m.match_key].payload["home_recent"][0]
    row["history_observed_at"] = (now+timedelta(seconds=1)).isoformat()
    assert collect_receipts([m], old, new, {m.match_key}, now, now)["excluded"] == {"history_identity_or_time_unproven": 1}
    row.pop("history_observed_at")
    m.league_name = "Test League"
    assert collect_receipts([m], old, new, {m.match_key}, now, now)["excluded"] == {"country_qualified_league_unproven": 1}
