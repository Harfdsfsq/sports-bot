from copy import deepcopy

import pytest

from app.services.prospective_validation import reliability_diagnostics


def anchor(p, market, outcome, status="resolved", point=2.5):
    return {"status": status, "total": outcome, "anchor": {"opponent": p, "market": market, "point": point}}


def test_fixed_bins_are_descriptive_and_partition_identical_paired_rows():
    rows = [
        anchor(.1, .3, 3), anchor(.2, .4, 1), anchor(.399, .55, 3),
        anchor(.4, .45, 1), anchor(.6, .5, 3), anchor(.8, .7, 3),
        anchor(.95, .7, 2, "pending"), anchor(.5, .55, 2, point=2),
    ]
    before = deepcopy(rows)
    report = reliability_diagnostics(rows, "opponent")
    assert report["descriptive_only"] is True
    assert report["paired_count"] == 6
    bins = report["bins"]
    assert [b["paired_count"] for b in bins] == [1, 2, 1, 1, 1]
    assert sum(b["over_count"] for b in bins) == 4
    assert bins[1]["observed_over_fraction"] == .5
    assert bins[1]["mean_model_probability"] == pytest.approx((.2+.399)/2)
    assert bins[0]["model_brier"] == pytest.approx(.81)
    assert bins[0]["market_brier"] == pytest.approx(.49)
    assert bins[0]["brier_difference"] == pytest.approx(.32)
    assert rows == before


def test_empty_bins_show_unknown_not_zero_probability_or_accuracy():
    report = reliability_diagnostics([], "opponent")
    assert report["paired_count"] == 0
    assert len(report["bins"]) == 5
    for b in report["bins"]:
        assert b["paired_count"] == b["over_count"] == 0
        assert all(b[k] is None for k in ("mean_model_probability", "mean_market_probability",
                                         "observed_over_fraction", "model_brier", "market_brier",
                                         "brier_difference"))
