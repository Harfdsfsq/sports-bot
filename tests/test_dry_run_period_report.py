from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from scripts.review_dry_run_period import shadow_window


def test_creation_cutoff_precedes_settlement_day_grouping():
    start = datetime(2026, 12, 25, 15, 2, tzinfo=UTC)
    now = start + timedelta(days=3)

    def row(created, status, pnl, kickoff=None):
        kickoff = kickoff or created + timedelta(hours=2)
        return {
            "published_at": created.isoformat(),
            "commence_time": kickoff.isoformat(),
            "status": status,
            "stake_amount": 1,
            "match_key": "fixture",
            "settlement": {
                "pnl": pnl, "settled_at": (start + timedelta(days=2)).isoformat()
            } if pnl is not None else None,
        }

    rows = [
        row(start - timedelta(minutes=1), "won", 10.0),  # Old forecast settled inside period.
        row(start, "won", 0.9),
        row(start + timedelta(days=1), "lost", -1.0),
        row(start + timedelta(days=1), "push", 0.0),
        row(start + timedelta(days=2), "shadow_pending", None),
        row(start + timedelta(days=2), "won", 10.0, kickoff=start),  # Post-kickoff creation.
    ]
    rows.append({**rows[1], "published_at": "2026-12-25T18:00:00"})
    out = shadow_window(rows, start, now, ZoneInfo("Europe/Moscow"))
    assert out["summary"]["tracked"] == 4 and out["summary"]["settled"] == 3
    assert out["summary"]["statuses"] == {"won": 1, "lost": 1, "push": 1, "shadow_pending": 1}
    assert out["summary"]["paper_pnl"] == -0.1
    assert out["summary"]["hit_rate_full_win_loss_pct"] == 50
    assert out["settled_by_day"]["2026-12-27"]["settled"] == 3
    assert out["created_by_day"]["2026-12-25"]["tracked"] == 1
    assert out["excluded"] == {
        "outside_creation_window": 1, "not_pre_kickoff": 1, "missing_or_naive_timestamp": 1
    }


def test_actual_odds_and_variant_concentration_use_same_creation_cohort():
    start = datetime(2026, 12, 25, 15, 2, tzinfo=UTC)
    now = start + timedelta(days=3)

    def row(match, odds, status, pnl, created=start):
        result = {
            "match_key": match, "published_at": created.isoformat(),
            "commence_time": (created + timedelta(hours=2)).isoformat(),
            "status": status, "stake_amount": 1, "odds": odds, "fair_odds": 99,
        }
        if pnl is not None:
            result["settlement"] = {"pnl": pnl, "settled_at": now.isoformat()}
        return result

    rows = [
        row("multi", 2.0, "won", 1.0), row("multi", 3.0, "lost", -1.0),
        row("single", 4.0, "shadow_pending", None),
        row("invalid", float("nan"), "won", 0.7),
        row("", True, "lost", -1.0),
        row("other", None, "push", 0.0),
        row("old", 100.0, "won", 99.0, start - timedelta(seconds=1)),
    ]
    report = shadow_window(rows, start, now, ZoneInfo("Europe/Moscow"))
    metrics = report["summary"]
    assert metrics["tracked"] == 6 and metrics["settled"] == 5
    assert metrics["match_keys"] == 4 and metrics["paper_pnl"] == -0.3
    assert metrics["actual_odds"] == {
        "tracked_price_count": 3, "mean_tracked": 3.0,
        "settled_price_count": 2, "mean_settled": 2.5,
    }
    assert metrics["match_variant_concentration"] == {
        "single_variant_match_keys": 3, "multi_variant_match_keys": 1,
        "single_variant_rows": 3, "multi_variant_rows": 2, "rows_without_match_key": 1,
        "single_variant_paper_pnl": 0.7, "multi_variant_paper_pnl": 0.0,
        "unkeyed_paper_pnl": -1.0,
    }
    assert report["settled_by_day"]["2026-12-28"]["actual_odds"] == {
        "tracked_price_count": 2, "mean_tracked": 2.5,
        "settled_price_count": 2, "mean_settled": 2.5,
    }
    assert shadow_window([], start, now, ZoneInfo("Europe/Moscow"))["summary"]["actual_odds"] == {
        "tracked_price_count": 0, "mean_tracked": None,
        "settled_price_count": 0, "mean_settled": None,
    }
