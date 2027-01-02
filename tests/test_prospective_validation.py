from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.daily_context_reliability import GOAL_MODEL_VERSION
from app.services.prospective_validation import evaluate, live_admission, policy
from app.services.totals_strategy_lab import MODELS, PROTOCOL

NOW = datetime(2026, 11, 11, 18, tzinfo=UTC)


def cohort(model="opponent"):
    rules = {
        **policy(),
        "primary_strategy": model,
        "min_bets": 20,
        "min_paired": 20,
        "min_match_days": 10,
        "min_clv": 20,
    }
    rows = []
    clv = {}
    for i in range(24):
        kickoff = NOW - timedelta(days=20 - i // 2, hours=i % 2)
        pick = {
            "point": 2.5,
            "side": "over",
            "odds": 1.9,
            "book": "pari",
            "p": 0.9,
            "push": 0,
            "ev": 0.71,
            "quote_observed_at": (kickoff - timedelta(hours=2)).isoformat(),
        }
        row = {
            "id": str(i),
            "protocol": PROTOCOL,
            "validation_cohort_id": "test-cohort",
            "model_hash": "test",
            "pipeline_hash": "pipeline-1",
            "home": f"Home {i}",
            "away": f"Away {i}",
            "kickoff": kickoff.isoformat(),
            "created_at": (kickoff - timedelta(hours=2)).isoformat(),
            "result_evidence": {"records": 1, "provider_ids": {"sstats": [str(i)]}},
            "status": "resolved",
            "resolved_at": (kickoff + timedelta(hours=3)).isoformat(),
            "total": 3,
            "picks": {name: deepcopy(pick) if name == model else None for name in MODELS},
            "anchor": {"point": 2.5, **{name: 0.3 if name == "market" else 0.9 for name in MODELS}},
        }
        rows.append(row)
        clv[str(i) + "|" + model] = {
            **pick,
            "status": "measured",
            "reference_price": 1.8,
            "reference_at": (kickoff - timedelta(minutes=5)).isoformat(),
        }
    state = {
        "protocol_id": rules["protocol_id"],
        "declared_at": (NOW - timedelta(days=40)).isoformat(),
        "code_hash": "test",
        "cohort_id": "test-cohort",
        "rules": deepcopy(rules),
    }
    return SimpleNamespace(data={"priced_totals_trials": rows, "prospective_validation": state}), rules, clv


def test_historical_winner_does_not_count_after_new_protocol_declaration():
    h, rules, clv = cohort()
    h.data.pop("prospective_validation")
    frozen = deepcopy(h.data["priced_totals_trials"])
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    assert report["cohort"] == 0 and not report["live_ready"]
    assert h.data["priced_totals_trials"] == frozen
    assert h.data["prospective_validation"]["declared_at"] == NOW.isoformat()


def test_forward_cohort_can_validate_challenger_but_never_other_live_model():
    h, rules, clv = cohort()
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    assert report["status"] == "validated_for_review"
    assert report["metrics"]["bets"] == 24 and report["clv_measured"] == 24
    assert report["metrics"]["wins"] == 24 and report["metrics"]["hit_rate_pct"] == 100
    assert report["metrics"]["losses"] == report["metrics"]["pushes"] == 0
    assert not report["live_ready"]
    assert not live_admission(report, GOAL_MODEL_VERSION, NOW)[0]


def test_changed_model_code_blocks_protocol_without_reusing_old_results():
    h, rules, clv = cohort()
    frozen = deepcopy(h.data)
    report = evaluate(h, NOW, rules=rules, code_hash="different", clv=clv)
    assert report["status"] == "protocol_changed" and not report["live_ready"]
    assert h.data == frozen


@pytest.mark.parametrize(
    "problem", ["losses", "future_result", "wrong_book_clv", "old_clv", "too_few_days", "missing_results"]
)
def test_validation_requires_real_profit_probability_and_price_evidence(problem):
    h, rules, clv = cohort()
    if problem == "losses":
        for row in h.data["priced_totals_trials"]:
            row["total"] = 0
    if problem == "future_result":
        for row in h.data["priced_totals_trials"]:
            row["resolved_at"] = (NOW + timedelta(days=1)).isoformat()
    if problem == "wrong_book_clv":
        for row in clv.values():
            row["book"] = "Other"
    if problem == "old_clv":
        for row in clv.values():
            row["reference_at"] = (NOW - timedelta(days=40)).isoformat()
    if problem == "too_few_days":
        rules["min_match_days"] = 30
    if problem == "missing_results":
        for row in h.data["priced_totals_trials"][:3]:
            row["status"] = "pending"
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    assert report["status"] == "collecting" and report["reasons"] and not report["live_ready"]


def test_live_release_requires_matching_native_strategy_and_complete_report(monkeypatch):
    h, rules, clv = cohort("current_goals")
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    monkeypatch.setattr("app.services.prospective_validation.policy", lambda: rules)
    monkeypatch.setattr("app.services.prospective_validation.fingerprint", lambda _: "test")
    assert live_admission(report, GOAL_MODEL_VERSION, NOW)[0]
    assert not live_admission(report, "unrelated-model", NOW)[0]
    assert not live_admission(report, GOAL_MODEL_VERSION, NOW + timedelta(hours=5))[0]
    broken = deepcopy(report)
    broken.pop("metrics")
    assert not live_admission(broken, GOAL_MODEL_VERSION, NOW)[0]


def test_same_fixture_alias_cannot_replace_earlier_losing_forecast():
    h, rules, clv = cohort()
    first = h.data["priced_totals_trials"][0]
    first["home"] = "AS Arsenal"
    first["total"] = 0
    later = deepcopy(first)
    later.update(
        id="alias",
        home="Arsenal",
        total=3,
        created_at=(datetime.fromisoformat(first["created_at"]) + timedelta(minutes=1)).isoformat(),
    )
    h.data["priced_totals_trials"].append(later)
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    assert report["cohort"] == 24 and report["metrics"]["paper_pnl"] < 24 * 0.9


def test_forward_outcomes_and_hit_rate_match_frozen_profit_cohort():
    from scripts.send_daily_quality_report import render

    h, rules, clv = cohort()
    rows = h.data["priced_totals_trials"]
    model = rules["primary_strategy"]
    rows[0]["total"] = 1  # loss
    rows[1]["picks"][model]["point"] = 3.0  # push
    rows[2]["status"] = "pending"  # not counted in settled picks
    rows[3]["picks"][model] = None  # comparison observation, not a pick
    original = deepcopy(h.data)
    report = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    metrics = report["metrics"]
    assert (metrics["wins"], metrics["losses"], metrics["pushes"], metrics["bets"]) == (20, 1, 1, 22)
    assert metrics["hit_rate_pct"] == pytest.approx(100 * 20 / 21)
    assert metrics["paper_pnl"] == pytest.approx(17.0)
    assert h.data == original
    text = render({"dry_run": True, "prospective_validation": report})
    assert "выигрыши 20, проигрыши 1, возвраты 1" in text
    assert "проходимость без возвратов 95.24%" in text
    assert "PnL +17.00 ед., ROI +77.27%" in text
    old_report = {"metrics": {"bets": 22, "roi_pct": None, "paper_pnl": 0.0}}
    old_text = render({"dry_run": True, "prospective_validation": old_report})
    assert "проходимость без возвратов" not in old_text
    assert "Независимая тестовая доходность:" not in old_text


def test_forward_all_push_cohort_has_no_decided_hit_rate():
    h, rules, clv = cohort()
    model = rules["primary_strategy"]
    for row in h.data["priced_totals_trials"]:
        row["picks"][model]["point"] = 3.0
    metrics = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)["metrics"]
    assert metrics["bets"] == metrics["pushes"] == 24
    assert metrics["wins"] == metrics["losses"] == 0
    assert metrics["hit_rate_pct"] is None
    assert metrics["paper_pnl"] == metrics["roi_pct"] == 0


def test_reporting_window_never_readmits_alias_or_changes_frozen_result():
    h, rules, clv = cohort()
    first = h.data["priced_totals_trials"][0]
    first["total"] = 0
    start = datetime.fromisoformat(first["created_at"]) + timedelta(minutes=1)
    newer = deepcopy(first)
    newer.update(id="newer", created_at=start.isoformat(), total=3)
    h.data["priced_totals_trials"].append(newer)
    baseline = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    frozen = deepcopy(h.data)
    window = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv, reporting_since=start)
    subset = window.pop("reporting_window")
    assert subset["basis"] == "original_frozen_cohort_created_at"
    assert subset["research_only"] is True
    assert subset["tracked"] == 22 and subset["metrics"]["bets"] == 22
    assert subset["metrics"]["wins"] == 22
    assert window == baseline and h.data == frozen


@pytest.mark.parametrize("start", [NOW.replace(tzinfo=None), NOW + timedelta(seconds=1)])
def test_reporting_window_requires_valid_aware_cutoff(start):
    h, rules, clv = cohort()
    with pytest.raises(ValueError, match="reporting_since"):
        evaluate(h, NOW, rules=rules, code_hash="test", clv=clv, reporting_since=start)


def test_future_experiment_is_separate_and_only_after_frozen_admission(monkeypatch):
    from app.services.forward_probability_experiment import EXPERIMENT

    h, rules, clv = cohort()
    first = min(h.data["priced_totals_trials"], key=lambda row: row["created_at"])
    # The newer alias must not be re-admitted merely because it is after the experiment start.
    alias = deepcopy(first)
    alias.update(id="newer", created_at=(datetime.fromisoformat(first["created_at"]) + timedelta(minutes=5)).isoformat())
    h.data["priced_totals_trials"].append(alias)
    cutoff = datetime.fromisoformat(first["created_at"]) + timedelta(minutes=1)
    monkeypatch.setattr("app.services.forward_probability_experiment.EXPERIMENT", {
        **EXPERIMENT, "starts_at_utc": cutoff.isoformat(),
        "original_cohort_id": "test-cohort", "original_code_hash": "test",
    })
    frozen = deepcopy(h.data)
    original = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv)
    with_experiment = evaluate(h, NOW, rules=rules, code_hash="test", clv=clv, future_probability_experiment=True)
    exp = with_experiment.pop("future_probability_experiment")
    assert with_experiment == original and h.data == frozen
    assert exp["eligible"] == 23 and exp["paired_count"] == 23
    assert exp["excluded"] == {"outside_future_creation_window": 1}
    assert exp["metrics"]["fixed_blend"]["mean_probability"] == pytest.approx(.75*.3 + .25*.9)
    assert exp["metrics"]["fixed_blend"]["brier"] == pytest.approx((1-.45)**2)
    assert exp["status"] == "collecting" and exp["automatic_promotion"] is False
    assert exp["blend_minus_market_brier_interval_95"] is None


def test_future_experiment_refuses_wrong_lineage_and_unstarted_window():
    from app.services.forward_probability_experiment import EXPERIMENT, summarize_experiment

    original = {
        "cohort_id": EXPERIMENT["original_cohort_id"], "code_hash": EXPERIMENT["original_code_hash"],
    }
    start = datetime.fromisoformat(EXPERIMENT["starts_at_utc"])
    assert summarize_experiment([], original, start - timedelta(seconds=1))["status"] == "awaiting_start"
    assert summarize_experiment([], {**original, "code_hash": "new"}, start)["status"] == "incompatible_frozen_lineage"
    empty = summarize_experiment([], original, start)
    assert empty["paired_count"] == 0 and empty["status"] == "collecting"
    assert empty["metrics"]["fixed_blend"]["brier"] is None


def test_future_experiment_excludes_nonbinary_anchor_and_invalid_result():
    from app.services.forward_probability_experiment import EXPERIMENT, summarize_experiment

    original = {
        "cohort_id": EXPERIMENT["original_cohort_id"], "code_hash": EXPERIMENT["original_code_hash"],
    }
    start = datetime.fromisoformat(EXPERIMENT["starts_at_utc"])
    now = start + timedelta(days=2)
    row = {
        "created_at": start.isoformat(), "kickoff": (start + timedelta(hours=2)).isoformat(),
        "anchor": {"point": 2.5, "market": .4, "current_goals": .6},
        "status": "resolved", "resolved_at": (start + timedelta(hours=4)).isoformat(), "total": 3,
    }
    rows = [row, {**row, "status": "pending"}, {**row, "total": 2.5},
            {**row, "anchor": {**row["anchor"], "point": 3.0}},
            {**row, "anchor": {**row["anchor"], "market": True}}]
    frozen = deepcopy(rows)
    out = summarize_experiment(rows, original, now)
    assert rows == frozen
    assert out["eligible"] == 2 and out["pending"] == 1 and out["paired_count"] == 1
    assert out["excluded"] == {"not_half_goal_anchor": 1, "invalid_resolved_result": 1,
                               "invalid_paired_probabilities": 1}
    assert out["metrics"]["fixed_blend"]["mean_probability"] == pytest.approx(.45)
    assert out["utc_fixture_days"] == 1
