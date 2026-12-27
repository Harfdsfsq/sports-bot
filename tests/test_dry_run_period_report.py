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
