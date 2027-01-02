"""Fixed future-only probability experiment. No prices, picks, stakes or promotion."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import UTC, datetime
from statistics import mean
from typing import Any

from app.services.daily_match_registry import parse_time
from app.services.totals_strategy_lab import cluster_interval

# Declared before the first eligible creation timestamp. This experiment uses
# existing stored anchor probabilities, not outcomes or a fitted coefficient.
EXPERIMENT: dict[str, Any] = {
    "id": "future-fixed-market-current-goals-blend-v1",
    "starts_at_utc": "2026-12-30T07:00:00+00:00",
    "original_cohort_id": "a5b7259a0c524d76e7a80dcd",
    "original_code_hash": "9d6a5f6b09a3506737c81b607f6b979ac85f9caf8e5f155ede3db0f621bb0580",
    "current_goals_weight": 0.25,
    "market_weight": 0.75,
    "anchor_scope": "existing_first_frozen_half_goal_totals_anchor",
    "min_paired_resolved": 300,
    "min_utc_fixture_days": 30,
}


def summarize_experiment(
    admitted_rows: list[dict],
    declaration: dict,
    now: datetime,
    experiment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate only rows already admitted/deduplicated by the frozen evaluator."""
    spec = dict(EXPERIMENT if experiment is None else experiment)
    result: dict[str, Any] = {
        "spec": spec, "research_only": True, "automatic_promotion": False,
        "evaluated_at": now.isoformat(),
    }
    start = parse_time(spec.get("starts_at_utc"))
    if start is None or now.utcoffset() is None:
        raise ValueError("Invalid experiment or evaluation time")
    if (declaration.get("cohort_id") != spec["original_cohort_id"]
            or declaration.get("code_hash") != spec["original_code_hash"]):
        return {**result, "status": "incompatible_frozen_lineage"}
    if now < start:
        return {**result, "status": "awaiting_start"}
    weights = (spec["market_weight"], spec["current_goals_weight"])
    if (not all(type(w) in (int, float) and math.isfinite(w) and 0 <= w <= 1 for w in weights)
            or not math.isclose(sum(weights), 1.0, rel_tol=0.0, abs_tol=1e-12)):
        raise ValueError("Invalid fixed probability weights")
    excluded: Counter[str] = Counter()
    pairs: list[tuple[str, float, float, float, int]] = []
    pending = 0
    eligible = 0
    for row in admitted_rows:
        created = parse_time(row.get("created_at"))
        kickoff = parse_time(row.get("kickoff"))
        anchor = row.get("anchor") or {}
        point = anchor.get("point")
        if created is None or kickoff is None or not start <= created <= now or created >= kickoff:
            excluded["outside_future_creation_window"] += 1
            continue
        if type(point) not in (int, float) or not math.isfinite(point) or point % 1 != .5:
            excluded["not_half_goal_anchor"] += 1
            continue
        market, current = anchor.get("market"), anchor.get("current_goals")
        if not all(type(p) in (int, float) and math.isfinite(p) and 0 < p < 1 for p in (market, current)):
            excluded["invalid_paired_probabilities"] += 1
            continue
        if row.get("status") != "resolved":
            eligible += 1
            pending += 1
            continue
        total = row.get("total")
        resolved = parse_time(row.get("resolved_at"))
        if (type(total) not in (int, float) or not math.isfinite(total)
                or not 0 <= total <= 30 or total % 1 != 0
                or resolved is None or not kickoff < resolved <= now):
            excluded["invalid_resolved_result"] += 1
            continue
        eligible += 1
        blend = weights[0] * market + weights[1] * current
        pairs.append((kickoff.astimezone(UTC).date().isoformat(),
                      market, current, blend, int(total > point)))

    def average(values):
        return mean(values) if values else None

    metrics = {}
    differences = defaultdict(list)
    for name in ("market", "current_goals", "fixed_blend"):
        probabilities = [
            ({"market": market, "current_goals": current, "fixed_blend": blend}[name], actual)
            for _, market, current, blend, actual in pairs
        ]
        metrics[name] = {
            "brier": average([(p - actual) ** 2 for p, actual in probabilities]),
            "log_loss": average([-math.log(p if actual else 1-p) for p, actual in probabilities]),
            "mean_probability": average([p for p, _ in probabilities]),
        }
    for day, market, _, blend, actual in pairs:
        differences[day].append((blend - actual) ** 2 - (market - actual) ** 2)
    enough = len(pairs) >= spec["min_paired_resolved"] and len(differences) >= spec["min_utc_fixture_days"]
    return {
        **result,
        "status": "sample_ready_for_review" if enough else "collecting",
        "eligible": eligible, "pending": pending, "paired_count": len(pairs),
        "utc_fixture_days": len(differences), "excluded": dict(excluded),
        "observed_over_fraction": average([r[4] for r in pairs]),
        "metrics": metrics,
        "blend_minus_market_brier_interval_95": cluster_interval(differences) if enough else None,
    }
