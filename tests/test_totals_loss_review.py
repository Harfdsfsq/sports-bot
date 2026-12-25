from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.totals_loss_review import assess, price_gate, run

NOW = datetime(2026, 11, 18, 9, tzinfo=UTC)


def fixture(key, *, support):
    def book(name, over, under):
        return {
            "book": name,
            "quotes": {
                side: {"price": price, "observed_at": NOW.isoformat()}
                for side, price in (("over", over), ("under", under))
            },
        }

    return {
        "id": key, "home": f"Home {key}", "away": f"Away {key}",
        "protocol": "priced-totals-v1", "validation_cohort_id": "cohort", "model_hash": "model",
        "created_at": NOW.isoformat(), "kickoff": (NOW + timedelta(hours=2)).isoformat(), "status": "pending",
        "picks": {"opponent": {"point": 2.0, "side": "under", "book": "Pari", "odds": 2.2,
                              "quote_observed_at": NOW.isoformat()}},
        "lines": [{"point": 2.0, "books": [book("Pari", 1.7, 2.2),
                                         book("Betano", 2.1, 1.75) if support else book("Betano", 1.7, 2.2)]}],
    }


def test_market_support_uses_fresh_pairs_at_the_exact_line_and_excludes_selected_book():
    row = fixture("A", support=True)
    result = assess(row)
    assert result["reason"] == "selected"
    assert result["reference_books"] == ["betano"]
    assert result["reference_probability"] > .5
    row["lines"][0]["books"][1]["quotes"]["over"]["observed_at"] = (NOW - timedelta(minutes=16)).isoformat()
    assert assess(row)["reason"] == "missing_reference_book"
    row["lines"][0]["point"] = 2.5
    assert assess(row)["reason"] == "missing_exact_line"


def test_book_alias_and_quote_mismatch_do_not_create_reference_support():
    row = fixture("A", support=True)
    row["lines"][0]["books"][1]["book"] = "PARI"
    assert assess(row)["reason"] == "duplicate_book_identity"
    row = fixture("A", support=True)
    row["picks"]["opponent"]["odds"] = 2.3
    assert assess(row)["reason"] == "selected_quote_mismatch"


def test_forward_comparison_preserves_refusals_and_counts_returns_separately():
    rows = [fixture("A", support=True), fixture("B", support=False), fixture("C", support=True)]
    baseline = {"cohort_id": "cohort", "code_hash": "model"}
    historical = fixture("D", support=True)
    historical["created_at"] = (NOW - timedelta(minutes=1)).isoformat()
    rows.append(historical)
    history = SimpleNamespace(data={"prospective_validation": baseline, "priced_totals_trials": rows}, save=lambda: None)
    original = deepcopy(history.data)
    first = run(history, NOW)
    assert first["new"] == 3 and first["filtered"]["pending"] == 2
    assert history.data["priced_totals_trials"] == original["priced_totals_trials"]
    assert history.data["prospective_validation"] == original["prospective_validation"]

    for row, total in zip(rows[:3], (1, 3, 2), strict=True):
        row.update(status="resolved", total=total, resolved_at=(NOW + timedelta(hours=4)).isoformat(),
                   result_evidence={"provider_ids": {"sstats": [row["id"]]}})
    # A later edit to the source prices must not change the stored decision.
    rows[1]["lines"] = deepcopy(rows[0]["lines"])
    quote = {
        "status": "measured", "reference_at": (NOW + timedelta(minutes=100)).isoformat(),
        "reference_price": 2.0, "book": "Pari", "point": 2.0, "side": "under",
        "created_at": rows[0]["created_at"], "kickoff": rows[0]["kickoff"],
    }
    second = run(history, NOW + timedelta(hours=4), closing_quotes={
        "A|opponent": quote, "C|opponent": {**quote, "book": "Betano"},
    })
    assert second["new"] == 0 and second["losses_avoided"] == 1 and second["wins_skipped"] == 0
    assert second["filtered"]["wins"] == 1 and second["filtered"]["pushes"] == 1
    assert second["baseline"]["settled"] == 3 and second["filtered"]["settled"] == 2
    assert second["baseline"]["settled_match_days"] == second["filtered"]["settled_match_days"] == 1
    assert second["filtered"]["roi_interval_95"] is None
    assert second["filtered"]["closing_price"]["measured"] == 1
    assert second["filtered"]["closing_price"]["coverage_pct"] == 50
    assert second["filtered"]["roi_at_lower_entry_odds_pct"]["1.0"] == pytest.approx(58.9)

    rows[0].update(status="pending", resolution_reason="result_not_found", provider_result_status="Postponed")
    third = run(history, NOW + timedelta(hours=5))
    assert third["filtered"]["wins"] == 0 and third["filtered"]["pending"] == 1
    assert third["filtered_pending_reasons"] == {"provider_postponed": 1}


def test_price_gate_can_reject_a_likely_outcome_and_accept_a_lower_probability_at_a_better_price():
    cheap, value = fixture("cheap", support=True), fixture("value", support=False)
    for row in (cheap, value):
        row["picks"]["opponent"]["push"] = .2

    cheap["picks"]["opponent"]["odds"] = 1.65
    cheap["lines"][0]["books"][0]["quotes"]["over"]["price"] = 2.1
    cheap["lines"][0]["books"][0]["quotes"]["under"]["price"] = 1.65
    quotes = value["lines"][0]["books"][1]["quotes"]
    quotes["over"]["price"], quotes["under"]["price"] = 1.7, 1.9
    assert assess(cheap)["reason"] == "selected"
    assert assess(value)["reason"] == "market_against_pick"
    assert price_gate(cheap, assess(cheap), NOW)["reason"] == "nonpositive_reference_ev"
    assert price_gate(value, assess(value), NOW)["reason"] == "selected"

    review = {"protocol": "market-supported-totals-v1", "source_cohort": "cohort", "source_model_hash": "model",
              "declared_at": (NOW - timedelta(hours=1)).isoformat(), "decisions": {}}
    old = fixture("old", support=True)
    old["created_at"] = (NOW - timedelta(seconds=2)).isoformat()
    history = SimpleNamespace(data={"prospective_validation": {"cohort_id": "cohort", "code_hash": "model"},
                                    "totals_loss_review": review, "priced_totals_trials": [old, cheap, value]},
                              save=lambda: None)
    first = run(history, NOW, closing_quotes={})["forward_price_gate"]
    assert first["observed"] == 2 and first["price_filter"]["pending"] == first["previous_filter"]["pending"] == 1
    quotes["under"]["price"] = 2.2
    for row, total in ((cheap, 3), (value, 1)):
        row.update(status="resolved", total=total, resolved_at=(NOW + timedelta(hours=3)).isoformat(),
                   result_evidence={"provider_ids": {"sstats": [row["id"]]}})
    later = run(history, NOW + timedelta(hours=4), closing_quotes={})["forward_price_gate"]
    assert later["losses_avoided"] == later["added_by_price"]["wins"] == 1
    assert later["wins_skipped"] == 0 and later["price_filter"]["wins"] == 1
    assert later["price_filter"]["settled_match_days"] == 1
    assert later["price_filter"]["roi_interval_95"] is None


def test_price_gate_requires_both_sides_of_reference_to_be_fresh_at_decision():
    row = fixture("A", support=True)
    row["picks"]["opponent"]["push"] = 0.2
    row["lines"][0]["books"][1]["quotes"]["over"]["observed_at"] = (NOW - timedelta(minutes=14)).isoformat()
    pick = assess(row)
    assert pick["reason"] == "selected"
    assert price_gate(row, pick, NOW + timedelta(minutes=2))["reason"] == "missing_independent_quote"
    assert price_gate(row, pick, NOW + timedelta(minutes=16))["reason"] == "entry_quote_expired"


def test_day_block_intervals_keep_pushes_and_calendar_days():
    from app.services.totals_loss_review import day_block_summary

    day = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
    pick = {"point": 2.0, "side": "under", "odds": 2.2}
    rows = []
    for index in range(12):
        kickoff = day + timedelta(days=index)
        rows.extend([(kickoff, pick, 1), (kickoff, pick, 2), (kickoff, pick, 3)])
    report = day_block_summary(rows)
    assert report["settled_match_days"] == 12
    interval = report["roi_interval_95"]
    assert interval["blocks"] == 12 and interval["exploratory"]
    assert interval["low"] == pytest.approx((1.2 + 0 - 1) / 3)
    assert interval["high"] == pytest.approx(interval["low"])
    assert day_block_summary(rows[:3]) == {"settled_match_days": 1, "roi_interval_95": None}
