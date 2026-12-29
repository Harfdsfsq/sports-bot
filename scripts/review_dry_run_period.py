"""Read-only, creation-time-scoped performance from verified dry-run archives.

Use the first actually deployed run and the latest run. This is a reporting
window only, not an attribution of predictive skill to code authors, a new
model protocol, training sample, or authorization of real bets.
"""
from __future__ import annotations

import argparse
import json
import math
import zipfile
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.services.daily_match_registry import parse_time
from app.services.prospective_validation import evaluate


def shadow_window(rows, since, as_of, timezone):
    valid, excluded = [], Counter()
    for row in rows:
        created = parse_time(row.get("published_at"))
        kickoff = parse_time(row.get("commence_time"))
        if created is None or kickoff is None:
            excluded["missing_or_naive_timestamp"] += 1
            continue
        if not since <= created <= as_of:
            excluded["outside_creation_window"] += 1
            continue
        if created >= kickoff:
            excluded["not_pre_kickoff"] += 1
            continue
        settlement = row.get("settlement")
        status = row.get("status")
        if settlement:
            settled_at = parse_time(settlement.get("settled_at"))
            pnl, stake = settlement.get("pnl"), row.get("stake_amount")
            if (
                settled_at is None or not kickoff < settled_at <= as_of
                or type(pnl) not in (int, float) or not math.isfinite(pnl)
                or type(stake) not in (int, float) or not math.isfinite(stake) or stake <= 0
                or status not in {"won", "lost", "push", "void", "half_won", "half_lost"}
            ):
                excluded["unverified_settlement"] += 1
                continue
        elif status != "shadow_pending":
            excluded["unverified_settlement"] += 1
            continue
        valid.append(row)

    def metrics(entries):
        counts = Counter(row["status"] for row in entries)
        settled = [row for row in entries if row.get("settlement")]
        pnl = round(sum(row["settlement"]["pnl"] for row in settled), 8)
        stake = sum(row["stake_amount"] for row in settled)
        decisions = counts["won"] + counts["lost"]

        def prices(items):
            return [
                row["odds"] for row in items
                if type(row.get("odds")) in (int, float)
                and math.isfinite(row["odds"]) and row["odds"] > 1
            ]

        all_prices, settled_prices = prices(entries), prices(settled)
        key_counts = Counter(row["match_key"] for row in entries if row.get("match_key"))
        single = [row for row in entries if key_counts.get(row.get("match_key")) == 1]
        multi = [row for row in entries if key_counts.get(row.get("match_key"), 0) > 1]
        unkeyed = [row for row in entries if not row.get("match_key")]

        def group_pnl(items):
            return round(sum(row["settlement"]["pnl"] for row in items if row.get("settlement")), 8)

        return {
            "tracked": len(entries),
            "match_keys": len({row.get("match_key") for row in entries if row.get("match_key")}),
            "settled": len(settled),
            "statuses": dict(counts),
            "paper_pnl": pnl,
            "stake_units": stake,
            "roi_pct": 100 * pnl / stake if stake else None,
            "hit_rate_full_win_loss_pct": 100 * counts["won"] / decisions if decisions else None,
            # Actual decimal odds, not fair/model prices. Missing or invalid
            # prices do not change the original settlement cohort.
            "actual_odds": {
                "tracked_price_count": len(all_prices),
                "mean_tracked": math.fsum(all_prices) / len(all_prices) if all_prices else None,
                "settled_price_count": len(settled_prices),
                "mean_settled": math.fsum(settled_prices) / len(settled_prices) if settled_prices else None,
            },
            # Descriptive, not an independent sample, alternative selection
            # rule, or attribution of model performance.
            "match_variant_concentration": {
                "single_variant_match_keys": sum(count == 1 for count in key_counts.values()),
                "multi_variant_match_keys": sum(count > 1 for count in key_counts.values()),
                "single_variant_rows": len(single),
                "multi_variant_rows": len(multi),
                "rows_without_match_key": len(unkeyed),
                "single_variant_paper_pnl": group_pnl(single),
                "multi_variant_paper_pnl": group_pnl(multi),
                "unkeyed_paper_pnl": group_pnl(unkeyed),
            },
        }

    def grouped(field):
        days: dict[str, list] = {}
        for row in valid:
            value = row.get("published_at") if field == "created" else (row.get("settlement") or {}).get("settled_at")
            at = parse_time(value)
            if at is not None:
                day = at.astimezone(timezone).date().isoformat()
                days.setdefault(day, []).append(row)
        return {day: metrics(entries) for day, entries in sorted(days.items())}

    return {
        "basis": "original_shadow_creation_at_then_local_day",
        "summary": metrics(valid),
        "created_by_day": grouped("created"),
        "settled_by_day": grouped("settled"),
        "excluded": dict(excluded),
    }


def _read(archive, path):
    return json.loads(archive.read(path))


def review(first_archive, latest_archive):
    with zipfile.ZipFile(first_archive) as first, zipfile.ZipFile(latest_archive) as latest:
        initial = _read(first, ".data/exports/latest-run-summary.json")
        current = _read(latest, ".data/exports/latest-run-summary.json")
        if initial.get("dry_run") is not True or current.get("dry_run") is not True:
            raise ValueError("Both run summaries must explicitly be dry-run")
        since = parse_time(initial.get("started_time_utc"))
        state = _read(latest, ".data/state.json")
        as_of = parse_time(state.get("updated_at"))
        if since is None or as_of is None or as_of < since:
            raise ValueError("Missing or invalid chronological run/ledger timestamps")
        timezone = ZoneInfo(current["app_timezone"])
        archived = _read(latest, ".data/exports/latest-prospective-validation.json")
        generated = parse_time(archived.get("generated_at"))
        if generated is None or generated < since:
            raise ValueError("Invalid prospective report timestamp")
        history = _read(latest, ".data/daily_quality/goal-history.json")
        if not history.get("prospective_validation"):
            raise ValueError("Missing frozen validation declaration")
        clv = _read(latest, ".data/daily_quality/priced-totals-clv.json")
        replay = evaluate(
            SimpleNamespace(data=history), datetime.fromisoformat(archived["generated_at"]),
            rules=archived["rules"], code_hash=archived["code_hash"], clv=clv, reporting_since=since,
        )
        window = replay.pop("reporting_window", None)
        if replay != archived or window is None:
            raise ValueError("Original frozen report replay did not exactly match the archive")
        return {
            "since_utc": since.isoformat(),
            "ledger_as_of_utc": as_of.isoformat(),
            "timezone": str(timezone),
            "research_only": True,
            "shadow": shadow_window(state["shadow_bets"], since, as_of, timezone),
            "prospective": window,
            "original_frozen_report_unchanged": True,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first_archive")
    parser.add_argument("latest_archive")
    args = parser.parse_args()
    print(json.dumps(review(args.first_archive, args.latest_archive), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
