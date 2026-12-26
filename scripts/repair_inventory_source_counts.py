"""Audit legacy source counts without manufacturing or refreshing evidence.

The daily registry owns the dated roster and current provider receipts.
Archived candidate samples, cumulative counts and line-history snapshots do
not establish fresh coverage. Keep the compatibility report path, but never
reorder, truncate or rewrite the roster on the basis of these samples.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.market_period import is_full_match_market
from app.services.publication_thresholds import publish_min_context_sources, publish_min_odds_sources
from app.services.telegram_market_display import is_quarter_total_point
from app.utils import normalize_bookmaker_name
from scripts import build_day_inventory_coverage_truth as truth
from scripts.publish_controlled_fallback import canonical_selection_key

ROOT = Path(".").resolve()
EXPORT_DIR = ROOT / ".data" / "exports"
DAY_INV_DIR = ROOT / ".data" / "day_inventory"
OUT = EXPORT_DIR / "latest-inventory-source-count-repair.json"


def _number(value: Any) -> float | None:
    try:
        if isinstance(value, bool):
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def _stamp(value: Any) -> datetime | None:
    try:
        time = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return time.astimezone(UTC) if time.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def candidate_evidence(candidate: dict[str, Any], path_name: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Describe exact explicitly timestamped quotes, never amend coverage.

    The legacy candidate schema does not attest verified sporting context.
    Declared source names/counts, model estimates, provider labels and copied
    samples are not independent context receipts.
    """
    now = now or datetime.now(UTC)
    key = str(candidate.get("match_key") or candidate.get("canonical_match_id") or "")
    kick = _stamp(candidate.get("commence_time") or candidate.get("kickoff_utc"))
    point = _number(candidate.get("point"))
    family = str(candidate.get("family") or "").lower()
    side = canonical_selection_key(candidate)
    quotes: dict[str, set[float]] = {}
    observations: list[tuple[str, str, datetime, float]] = []
    raw = candidate.get("raw_bucket_offers")
    if (
        key
        and kick is not None
        and now < kick
        and family == "totals"
        and point is not None
        and not is_quarter_total_point(point)
        and side in {"over", "under"}
        and is_full_match_market(candidate)
        and isinstance(raw, list)
    ):
        for row in raw:
            if not isinstance(row, dict):
                continue
            if str(row.get("match_key") or row.get("canonical_match_id") or "") != key:
                continue
            if _stamp(row.get("kickoff_utc") or row.get("commence_time")) != kick:
                continue
            observed = _stamp(row.get("observed_at") or row.get("captured_at_utc"))
            if observed is None or not timedelta(0) <= now - observed <= timedelta(hours=2) or observed >= kick:
                continue
            if not is_full_match_market(row) or str(row.get("family") or "").lower() != family:
                continue
            if canonical_selection_key(row) != side or _number(row.get("point")) != point:
                continue
            source = truth.norm(row.get("source") or row.get("provider"))
            book = normalize_bookmaker_name(str(row.get("bookmaker") or row.get("book") or ""))
            price = _number(row.get("price") or row.get("odds"))
            if (
                source not in truth.LIVE_ODDS_SOURCES
                or not book
                or book
                in {
                    "unknown",
                    "null",
                    "none",
                    "market",
                    "model",
                    "sportlogic",
                    "bzzoiro",
                    "oddsapiio",
                    "sstats",
                    "aggregate",
                    "consensus",
                }
                or price is None
                or price <= 1
            ):
                continue
            quotes.setdefault(book, set()).add(price)
            observations.append((source, book, observed, price))

    valid_books = {book for book, values in quotes.items() if len(values) == 1}
    observations = [row for row in observations if row[1] in valid_books]
    sources = {row[0] for row in observations}
    last = max((row[2] for row in observations), default=None)
    return {
        "scope": "candidate_quote_diagnostic_not_registry_receipt",
        "odds_sources": sources,
        "line_sources": sources.copy(),
        "books": valid_books,
        "price_confirmations": {f"book:{book}" for book in valid_books},
        "context_sources": set(),
        "context_confirmations": set(),
        "fixture_sources": set(),
        "latest_odds_at": last.isoformat() if last else None,
        "latest_context_at": None,
        "samples": [
            {
                "source_file": path_name,
                "provider": source,
                "bookmaker": book,
                "observed_at": stamp.isoformat(),
                "price": price,
            }
            for source, book, stamp, price in observations[:8]
        ],
        "counts": {
            "independent_odds_sources_count": len(sources),
            "books_count": len(valid_books),
            "price_confirmation_sources_count": len(valid_books),
            "context_sources_count": 0,
            "confirmation_sources_count": 0,
        },
    }


def main() -> int:
    date_key = truth.target_date()
    path = DAY_INV_DIR / f"{date_key}.json"
    matches, rejected = truth.valid_inventory_rows(truth.load_json(path, {}), date_key)
    min_odds = max(2, publish_min_odds_sources())
    min_context = max(2, publish_min_context_sources())
    rows = [truth.row_truth(row, min_odds, min_context) for row in matches]
    payload = {
        "status": "partial_invalid_inventory" if rejected else "ok",
        "mode": "read_only_named_inventory_audit",
        "date_local": date_key,
        "updated_at_utc": datetime.now(UTC).isoformat(),
        "inventory_path": str(path),
        "rows_repaired": 0,
        "inventory_changed": False,
        "identity_rejections": rejected,
        "counts": {
            "matches_total": len(rows),
            "matches_with_odds": sum(row["has_odds"] for row in rows),
            "matches_with_context": sum(row["has_context"] for row in rows),
            "matches_with_2plus_odds_sources": sum(row["odds_sources_count"] >= min_odds for row in rows),
            "matches_with_2plus_price_confirmations": sum(row["price_confirmations"] >= min_odds for row in rows),
            "matches_with_2plus_context_sources": sum(row["context_sources_count"] >= min_context for row in rows),
            "matches_strict_coverage_intersection": sum(row["strict_coverage_intersection"] for row in rows),
            "matches_ready_for_publish": 0,
        },
        "notes": [
            "Candidate samples and historical snapshots do not change the dated roster.",
            "Named source coverage is diagnostic; no current publication or refresh inferred.",
        ],
    }
    truth.write_json(OUT, payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
