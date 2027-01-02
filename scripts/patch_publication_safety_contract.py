"""Additional strict legacy coverage diagnostics; B-tier remains paper-only."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OUT = Path(".data/exports/latest-publication-safety-contract.json")
ART = Path("artifacts/run-bot/latest-publication-safety-contract.json")

WEAK_QUALITY_TOKENS = {
    "proxy",
    "raw_missing",
    "unknown_quality",
    "controlled_fallback",
    "reserve",
    "restored_movement_proxy_quality",
}
LOW_QUALITY_TEXT_RE = re.compile(
    r"\b(?:u[- ]?(?:17|18|19|20|21|23)|under[- ]?(?:17|18|19|20|21|23)|reserve|reserves|youth|academy|development|women|friendly|friendlies|club friendly|second team|\bii\b|\biii\b|b team)\b",
    re.I,
)
HARD_CONTEXT_TOKENS = (
    "bzzoiro_stats",
    "bzzoiro_prediction",
    "bzzoiro_odds_comparison",
    "odds_comparison",
    "event_stats",
    "event_prediction",
    "sstats_xg",
    "sstats_form",
    "pre_match_home_xg",
    "pre_match_away_xg",
    "actual_home_xg",
    "actual_away_xg",
    "home_xg",
    "away_xg",
    "xg_live",
)
HARD_XG_TOKENS = (
    "bzzoiro_stats",
    "sstats_xg",
    "pre_match_home_xg",
    "pre_match_away_xg",
    "actual_home_xg",
    "actual_away_xg",
    "context_home_away",
    "context_total_split",
    "xg_live",
)
MARKET_IMPLIED_XG_TOKENS = (
    "market_implied_total_xg",
    "market_probability_from_candidate",
    "market_implied_replaces_proxy_placeholder",
    "proxy_default_xg_replaced",
)


def _truthy(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "force"}


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(str(value).replace(",", "."))
    except Exception:
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(float(str(value).replace(",", ".")))
    except Exception:
        return default


def _quality_source(candidate: dict[str, Any], metrics: dict[str, Any]) -> str:
    parts: list[str] = []
    for obj in (
        metrics,
        candidate,
        candidate.get("source_summary") if isinstance(candidate.get("source_summary"), dict) else {},
        candidate.get("diagnostics") if isinstance(candidate.get("diagnostics"), dict) else {},
    ):
        if not isinstance(obj, dict):
            continue
        for key in (
            "quality_score_source",
            "quality_source",
            "selected_source",
            "_candidate_source",
            "candidate_source",
            "published_by",
        ):
            value = obj.get(key)
            if value not in (None, ""):
                parts.append(str(value).strip().lower())
    return " ".join(parts)


def _payload_text(candidate: dict[str, Any], metrics: dict[str, Any]) -> str:
    return json.dumps({"candidate": candidate, "metrics": metrics}, ensure_ascii=False, sort_keys=True).lower()


def _xg_payload(metrics: dict[str, Any]) -> dict[str, Any]:
    return metrics.get("xg_sanity") if isinstance(metrics.get("xg_sanity"), dict) else {}


def _is_proxy_default_xg(metrics: dict[str, Any]) -> bool:
    xg = _xg_payload(metrics)
    reason = str(xg.get("reason") or "").lower()
    return bool(xg.get("proxy_default_xg_guard")) or "proxy_default_1_1_xg_placeholder" in reason


def _proxy_default_xg_was_replaced(candidate: dict[str, Any], metrics: dict[str, Any]) -> bool:
    if bool(candidate.get("proxy_default_xg_replaced")):
        return True
    xg = _xg_payload(metrics)
    if bool(xg.get("proxy_default_xg_replaced_guard_respected")):
        return True
    text = _payload_text(candidate, metrics)
    return any(token in text for token in MARKET_IMPLIED_XG_TOKENS)


def _has_hard_xg(candidate: dict[str, Any], metrics: dict[str, Any]) -> bool:
    text = _payload_text(candidate, metrics)
    return any(token in text for token in HARD_XG_TOKENS)


def _is_market_implied_xg(candidate: dict[str, Any], metrics: dict[str, Any]) -> bool:
    text = _payload_text(candidate, metrics)
    if any(token in text for token in MARKET_IMPLIED_XG_TOKENS):
        return True
    xg = _xg_payload(metrics)
    return str(xg.get("xg_source") or xg.get("source") or "").strip().lower() == "market_implied_total_xg"


def _has_hard_context(candidate: dict[str, Any], metrics: dict[str, Any]) -> bool:
    text = _payload_text(candidate, metrics)
    if any(token in text for token in HARD_CONTEXT_TOKENS):
        return True
    xg = _xg_payload(metrics)
    if bool(xg.get("enabled")) and not _is_proxy_default_xg(metrics):
        total = _f(xg.get("xg_total"), -1.0)
        xg_prob = _f(xg.get("xg_probability"), 0.0)
        return total > 0 and (abs(total - 2.0) > 1e-6 or xg_prob > 0)
    return False


def _looks_weak_quality(candidate: dict[str, Any], metrics: dict[str, Any]) -> bool:
    text = _quality_source(candidate, metrics)
    if not text:
        return True
    return any(token in text for token in WEAK_QUALITY_TOKENS)


def _low_quality_competition(candidate: dict[str, Any]) -> bool:
    text = " ".join(
        str(candidate.get(key) or "")
        for key in ("league_name", "league", "home_team", "away_team", "home", "away", "competition", "tournament")
    )
    return bool(LOW_QUALITY_TEXT_RE.search(text))


def _odds_sources(metrics: dict[str, Any]) -> int:
    return _i(metrics.get("independent_odds_sources_count", metrics.get("odds_sources_count")))


def _context_sources(metrics: dict[str, Any]) -> int:
    return _i(metrics.get("independent_context_sources_count", metrics.get("confirmation_sources_count")))


def _write_report(payload: dict[str, Any]) -> None:
    for path in (OUT, ART):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except Exception:
            pass


def install(base: Any) -> None:
    old = getattr(base, "tier_reasons", None)
    if not callable(old) or getattr(base, "_publication_safety_contract_installed", False):
        return
    counters: dict[str, int] = {}

    def add(reason: str, reasons: list[str]) -> None:
        reasons.append(reason)
        counters[reason] = counters.get(reason, 0) + 1

    def wrapped(tier: str, candidate: dict[str, Any], metrics: dict[str, Any]) -> list[str]:
        reasons = list(old(tier, candidate, metrics) or [])
        t = str(tier or "").strip().upper()
        if t in {"A", "B"}:
            odds = _odds_sources(metrics)
            ctx = _context_sources(metrics)
            if odds < 2:
                add(f"tier_{t.lower()}_two_plus_odds_sources_required:{odds}/2", reasons)
            if ctx < 2:
                add(f"tier_{t.lower()}_two_plus_context_sources_required:{ctx}/2", reasons)
        if _is_proxy_default_xg(metrics):
            add(f"tier_{t.lower()}_proxy_default_xg_placeholder", reasons)
        xg = _xg_payload(metrics)
        hard_xg_flag = xg.get("xg_hard_confirmation")
        market_implied_without_hard_direction = _is_market_implied_xg(candidate, metrics) and (
            hard_xg_flag is False or (hard_xg_flag is None and not _has_hard_xg(candidate, metrics))
        )
        # Market-derived xG is not independent confirmation at either tier.
        if market_implied_without_hard_direction:
            add(f"tier_{t.lower()}_market_implied_xg_not_hard_confirmation", reasons)
        if (
            t == "B"
            and _truthy("CONTROLLED_FALLBACK_B_TIER_REQUIRE_HARD_CONTEXT", False)
            and (_looks_weak_quality(candidate, metrics) and not _has_hard_context(candidate, metrics))
        ):
            add("tier_b_hard_context_required_for_proxy_quality", reasons)
        if (
            t == "B"
            and _truthy("CONTROLLED_FALLBACK_B_TIER_BLOCK_LOW_QUALITY_COMPETITIONS", True)
            and _low_quality_competition(candidate)
        ):
            add("tier_b_low_quality_competition_requires_a_tier", reasons)
        return reasons

    base.tier_reasons = wrapped
    base._publication_safety_contract_installed = True
    _write_report(
        {
            "status": "installed",
            "created_at_utc": datetime.now(UTC).isoformat(),
            "policy": "A/B=2 independent odds/2 books/2 context; B paper-only; market-implied xG is not independent confirmation",
            "env": {
                "CONTROLLED_FALLBACK_BLOCK_MARKET_IMPLIED_XG_AS_HARD": "true (mandatory)",
                "CONTROLLED_FALLBACK_BLOCK_PROXY_DEFAULT_XG_ALL_TIERS": "true (mandatory)",
                "CONTROLLED_FALLBACK_B_TIER_REQUIRE_HARD_CONTEXT": str(
                    os.getenv("CONTROLLED_FALLBACK_B_TIER_REQUIRE_HARD_CONTEXT") or "false"
                ),
                "CONTROLLED_FALLBACK_B_TIER_BLOCK_LOW_QUALITY_COMPETITIONS": str(
                    os.getenv("CONTROLLED_FALLBACK_B_TIER_BLOCK_LOW_QUALITY_COMPETITIONS") or "true"
                ),
            },
            "runtime_counters": counters,
        }
    )
