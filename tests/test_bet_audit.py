from datetime import UTC, datetime, timedelta

from app.services.bet_audit import audit, render


def test_audit_links_only_archived_predictions_and_verified_score():
    kickoff = datetime(2026, 12, 2, 20, tzinfo=UTC)
    created = (kickoff - timedelta(hours=1)).isoformat()
    resolved = (kickoff + timedelta(hours=3)).isoformat()
    identity = {"home": "<Home>", "away": "Away", "kickoff": kickoff.isoformat(), "created_at": created}
    pick = {"point": 2.5, "side": "under", "odds": 1.65, "book": "pari",
            "reference_probability": .58, "reason": "selected"}
    trial = {**identity, "id": "test", "protocol": "priced-totals-v1", "model_hash": "model",
             "validation_cohort_id": "cohort", "status": "resolved", "resolved_at": resolved, "total": 5,
             "result_evidence": {"provider_ids": {"sstats": ["42"]}},
             "picks": {"opponent": {"p": .65, "ev": .0725, "push": 0}}}
    history = {
        "priced_totals_trials": [trial, {**trial, "validation_cohort_id": "other"}],
        "totals_loss_review": {"source_cohort": "cohort", "source_model_hash": "model",
                               "decisions": {"test": {**identity, "pick": pick},
                                             "absent": {**identity, "pick": pick}}},
        "results": {"result": {**identity, "hg": 3, "ag": 2, "observed_at": resolved,
                               "provider_ids": {"sstats": "42"}}},
    }
    state = {"bets": [{"published_at": created, "commence_time": identity["kickoff"],
                       "raw_bucket_offers": [
                           {"metadata": {"fetched_at_utc": created}, "price": 1.65},
                           {"metadata": {"fetched_at_utc": resolved}, "price": 2},
                       ]}]}
    report = audit(history, state, {}, kickoff + timedelta(hours=4))
    selected, absent, published = report["cases"]
    assert selected["after"]["status"] == "lost" and selected["after"]["score"] == [3, 2]
    assert selected["decision"]["reference_ev"] < 0 < selected["decision"]["model_ev"]
    assert absent["after"]["status"] == "pending" and "pnl" not in absent["after"]
    assert len(published["before"]["quotes"]) == published["before"]["unverified_quote_count"] == 1
    assert report["paper_diagnostics"]["reference_ev_negative"]["roi_pct"] == -100
    assert "&lt;Home&gt;" in render(report) and "<Home>" not in render(report)
