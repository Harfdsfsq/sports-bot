"""Read-only exact selected-price diagnostics for retired fallback callers.

No fuzzy fixture matching, book substitution, price/EV rewriting, or removal
of previous rejection reasons is allowed. Only the native runner determines
eligibility based on current, verified market and context evidence.
"""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.utils import normalize_bookmaker_name
from scripts.publish_controlled_fallback import canonical_selection_key

ROOT = Path(".").resolve()
OFFER_PATHS = (ROOT / ".data/exports/latest-odds-api-io-offer-snapshot.json",)
MAX_AGE = timedelta(hours=2)
PRICE_SOURCES = {"odds_api_io", "sstats_pari", "bzzoiro"}


def _dt(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo else None
    except (ValueError, TypeError):
        return None


def _number(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _value(row: dict[str, Any], *fields: str) -> Any:
    for field in fields:
        if row.get(field) not in (None, ""):
            return row[field]
    return None


def _name(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _fixture(row: dict[str, Any]) -> tuple[str, str, str, datetime] | None:
    key = _name(_value(row, "match_key", "canonical_match_id"))
    home = _name(_value(row, "home_team", "home"))
    away = _name(_value(row, "away_team", "away"))
    time = _dt(_value(row, "kickoff_utc", "commence_time"))
    if not key or not home or not away or home == away or time is None:
        return None
    return key, home, away, time


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("metadata")
    return value if isinstance(value, dict) else {}


def _market(row: dict[str, Any]) -> tuple[str, float] | None:
    if _name(_value(row, "family", "market_family")) != "totals":
        return None
    if row.get("team_side") or "team" in _name(row.get("market_name")):
        return None
    period = _name(row.get("market_period") or _metadata(row).get("market_period"))
    if period not in {"full_match", "full_time", "match", "full"}:
        return None
    side = canonical_selection_key(row)
    if side not in {"under", "over"}:
        return None
    point = _number(row.get("point"))
    if point is None or point <= 0 or point * 2 != int(point * 2):
        return None
    return side, point


def _source(row: dict[str, Any]) -> str:
    source = _name(_value(row, "source", "selected_source", "provider", "api"))
    return source if source in PRICE_SOURCES else ""


def _book(row: dict[str, Any]) -> str:
    return normalize_bookmaker_name(str(_value(row, "bookmaker", "selected_bookmaker", "book") or ""))


def _price(row: dict[str, Any]) -> float | None:
    value = _number(_value(row, "odds", "price", "decimal_odds", "selected_odds"))
    return value if value is not None and value > 1 else None


def semantic_integrity_reasons(candidate: dict[str, Any], metrics: dict[str, Any] | None = None, *, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(UTC)
    diag: dict[str, Any] = {"publication_authority": False, "matching_offers": 0}
    if metrics is not None:
        metrics["semantic_current_price_guard"] = diag
    identity = _fixture(candidate)
    market = _market(candidate)
    book, source, selected = _book(candidate), _source(candidate), _price(candidate)
    if identity is None or market is None or identity[3] <= now:
        return ["semantic_exact_fixture_market_missing"]
    if not book or not source or selected is None:
        return ["semantic_selected_quote_identity_missing"]
    diag.update(selected_bookmaker=book, selected_source=source, selected_price=selected)
    prices: set[float] = set()
    for path in OFFER_PATHS:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("offers"), list):
            continue
        created = _dt(payload.get("created_at_utc"))
        if created is None or not now - MAX_AGE <= created <= now:
            continue
        for row in payload["offers"]:
            if not isinstance(row, dict) or _fixture(row) != identity or _market(row) != market or _book(row) != book or _source(row) != source:
                continue
            observed = _dt(row.get("observed_at_utc") or _metadata(row).get("fetched_at_utc"))
            if observed is None or not now - MAX_AGE <= observed <= now or observed >= identity[3]:
                continue
            price = _price(row)
            if price is not None:
                prices.add(price)
                diag["matching_offers"] += 1
    if not prices:
        return ["semantic_current_exact_selected_quote_missing"]
    if len(prices) != 1:
        return ["semantic_conflicting_selected_quotes"]
    current = next(iter(prices))
    diag["current_price"] = current
    if abs(selected - current) > 1e-8:
        return [f"semantic_selected_price_not_current:{selected:.3f}/{current:.3f}"]
    return []


def sanitize_rescue_pool() -> dict[str, Any]:
    # The legacy helper must not rewrite/rescue candidates.
    return {"status": "diagnostic_only", "modified": 0, "publication_contract_relaxed": False}


def install(base: Any) -> dict[str, Any]:
    if getattr(base, "_harizon_semantic_movement_current_price_guard", False):
        return {"status": "already_installed"}
    old = getattr(base, "hard_reject_reasons", None)
    if callable(old):
        def hard_reject(candidate: dict[str, Any], metrics: dict[str, Any], sent_index: dict[str, Any]) -> list[str]:
            reasons = list(old(candidate, metrics, sent_index) or [])
            reasons.extend(semantic_integrity_reasons(candidate, metrics))
            reasons.append("legacy_semantic_diagnostics_not_publication_authority")
            return list(dict.fromkeys(reasons))
        base.hard_reject_reasons = hard_reject
    base._harizon_semantic_movement_current_price_guard = True
    return {"status": "diagnostic_only", "publication_contract_relaxed": False}
