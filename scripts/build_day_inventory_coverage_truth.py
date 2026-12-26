"""Build an auditable per-match coverage truth table for the day inventory.

The Telegram summary is intentionally compact, but debugging the 300-match
contract needs a row-level artifact.  This script does not call external APIs;
it only normalizes the persisted inventory evidence into explicit columns:
independent live odds providers, price confirmations, context sources, and the
remaining gaps before a match can be considered publish-ready.
"""

from __future__ import annotations

import csv
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.publication_thresholds import publish_min_context_sources, publish_min_odds_sources
from app.utils import normalize_bookmaker_name

ROOT = Path(".").resolve()
DAY_INV_DIR = ROOT / ".data" / "day_inventory"
EXPORT_DIR = ROOT / ".data" / "exports"
OUT_JSON = EXPORT_DIR / "latest-day-inventory-coverage-truth.json"
OUT_CSV = EXPORT_DIR / "latest-day-inventory-coverage-truth.csv"
SUMMARY_PATH = EXPORT_DIR / "latest-day-inventory-summary.json"

LIVE_ODDS_SOURCES = {"odds_api_io", "bzzoiro", "sstats_pari"}
CONTEXT_ONLY = {
    "sstats",
    "bzzoiro",
    "clubelo",
    "football_data",
    "thesportsdb",
    "openfootball",
    "openligadb",
    "espn",
    "api_football",
    "highlightly",
}


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def app_tz() -> ZoneInfo:
    try:
        return ZoneInfo(os.getenv("APP_TIMEZONE") or os.getenv("TZ") or "Europe/Moscow")
    except Exception:
        return ZoneInfo("Europe/Moscow")


def target_date() -> str:
    explicit = str(os.getenv("DAY_INVENTORY_TARGET_DATE") or "").strip()
    return explicit or datetime.now(UTC).astimezone(app_tz()).date().isoformat()


def as_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(float(str(value)))
    except Exception:
        return default


def norm(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
    aliases = {
        "oddsapiio": "odds_api_io",
        "odds_api": "odds_api_io",
        "odds_api_io_account1": "odds_api_io",
        "odds_api_io_account2": "odds_api_io",
        "bzzoiro_predictions": "bzzoiro",
        "bzzoiro_current_odds": "bzzoiro",
        "bzzoiro_v2": "bzzoiro",
        "sport_logic": "sportlogic",
        "sportlogic_io": "sportlogic",
        "sstats_form": "sstats",
        "sstats_team_form": "sstats",
        "sstats_direct": "sstats",
        "bzzoiro_native": "bzzoiro",
        "bzzoiro_v2_context": "bzzoiro",
        "sstats_net": "sstats",
        "football_data_org": "football_data",
        "sportsdb": "thesportsdb",
        "the_sports_db": "thesportsdb",
    }
    return aliases.get(text, text)


def list_from_any(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [str(k).strip() for k in value if str(k).strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [v.strip() for v in re.split(r"[,|;/]+", value) if v.strip()]
    return []


def unique_norm(values: list[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        item = norm(value)
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def metadata(row: dict[str, Any]) -> dict[str, Any]:
    return row.get("metadata") if isinstance(row.get("metadata"), dict) else {}


def coverage(row: dict[str, Any]) -> dict[str, Any]:
    return row.get("coverage") if isinstance(row.get("coverage"), dict) else {}


def count_from_metadata(row: dict[str, Any], *keys: str) -> int:
    md = metadata(row)
    best = 0
    for container in (row, md):
        for key in keys:
            best = max(best, as_int(container.get(key)))
    return best


def odds_sources(row: dict[str, Any]) -> list[str]:
    sources = unique_norm(list_from_any(row.get("odds_sources")) + list_from_any(row.get("line_sources")))
    return sorted(x for x in sources if x in LIVE_ODDS_SOURCES)


def context_sources(row: dict[str, Any], extra_sources: list[str] | None = None) -> list[str]:
    md = metadata(row)
    sources = unique_norm(
        list_from_any(row.get("context_sources"))
        + list_from_any(row.get("context_confirmations"))
        + list_from_any(extra_sources)
        + list_from_any(md.get("context_sources"))
        + list_from_any(md.get("context_confirmations"))
    )
    cleaned = [norm(item.removeprefix("provider_")) for item in sources]
    return sorted({item for item in cleaned if item in CONTEXT_ONLY})


def price_confirmations(row: dict[str, Any]) -> int:
    # Provider counts and multiple prices from the same bookmaker are not
    # multiple bookmakers. This is only named inventory depth, not same-line
    # or live quote verification.
    names = {
        normalize_bookmaker_name(name)
        for name in list_from_any(row.get("books"))
        if name.strip().lower() not in {"unknown", "none", "null", "market", "model", "sportlogic", "bzzoiro", "odds_api_io", "sstats"}
    }
    return len(names - {""})


def _aware_dt(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _provider_ids(row: dict[str, Any]) -> set[tuple[str, str]]:
    md = metadata(row)
    ids = row.get("source_ids") or md.get("provider_source_ids") or md.get("source_ids")
    if not isinstance(ids, dict):
        ids = {str(row.get("source") or ""): row.get("source_event_id")}
    return {
        (norm(provider), str(value).strip())
        for provider, value in ids.items()
        if norm(provider) in LIVE_ODDS_SOURCES | CONTEXT_ONLY
        and isinstance(value, (int, str)) and not isinstance(value, bool) and str(value).strip()
    }


def valid_inventory_rows(inv: Any, date: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rejected: Counter[str] = Counter()
    if not isinstance(inv, dict) or inv.get("date_local") != date or not isinstance(inv.get("matches"), list):
        return [], {"inventory_date_or_shape_invalid": 1}
    candidates = []
    identities: Counter[tuple[Any, ...]] = Counter()
    for row in inv["matches"]:
        if not isinstance(row, dict):
            rejected["invalid_row"] += 1
            continue
        key = str(row.get("canonical_match_id") or row.get("match_key") or "").strip()
        home = " ".join(str(row.get("home_team") or row.get("home") or "").casefold().split())
        away = " ".join(str(row.get("away_team") or row.get("away") or "").casefold().split())
        kickoff = _aware_dt(row.get("kickoff_utc") or row.get("commence_time"))
        ids = _provider_ids(row)
        if not key or not home or not away or home == away or not ids:
            rejected["missing_identity"] += 1
            continue
        if kickoff is None or kickoff.astimezone(app_tz()).date().isoformat() != date:
            rejected["wrong_date_or_time"] += 1
            continue
        tokens: set[tuple[Any, ...]] = {("key", key), ("fixture", tuple(sorted((home, away))), kickoff.isoformat())}
        tokens.update(("provider", provider, value) for provider, value in ids)
        identities.update(tokens)
        candidates.append((row, tokens))
    kept = []
    for row, tokens in candidates:
        if any(identities[token] > 1 for token in tokens):
            rejected["duplicate_or_conflicting_identity"] += 1
        else:
            kept.append(row)
    return kept, dict(rejected)


def row_truth(
    row: dict[str, Any],
    min_odds: int,
    min_context: int,
    context_source_index: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    osrc = odds_sources(row)
    match_key = str(row.get("match_key") or row.get("canonical_match_id") or "")
    extra_context = list((context_source_index or {}).get(match_key) or [])
    csrc = context_sources(row, extra_context)
    pc = price_confirmations(row)
    cc = len(csrc)
    has_odds = bool(osrc)
    has_context = bool(csrc)
    missing: list[str] = []
    if pc < min_odds:
        missing.append("price_confirmations")
    if len(osrc) < min_odds:
        missing.append("independent_odds_sources")
    if cc < min_context:
        missing.append("context_sources")
    strict_ready = has_odds and has_context and pc >= min_odds and len(osrc) >= min_odds and cc >= min_context
    return {
        "match_key": match_key,
        "kickoff_utc": row.get("kickoff_utc") or row.get("commence_time") or row.get("kickoff_local") or "",
        "league_name": row.get("league_name") or "",
        "home_team": row.get("home_team") or "",
        "away_team": row.get("away_team") or "",
        "odds_sources": osrc,
        "odds_sources_count": len(osrc),
        "price_confirmations": pc,
        "books_count": pc,
        "context_sources": csrc,
        "context_sources_count": cc,
        "has_odds": has_odds,
        "has_context": has_context,
        "ready_for_model": has_odds and has_context,
        "strict_coverage_intersection": strict_ready,
        "ready_for_publish": False,  # no current exact-market/quality validation in this legacy report
        "tier_a_coverage_ready": strict_ready,
        "tier_b_coverage_ready": strict_ready,
        "tier_b_bookmaker_quorum_ready": strict_ready,
        "tier_b_confirmation_mode": "strict_independent_sources" if strict_ready else "none",
        "need_price_confirmations": max(0, min_odds - pc),
        "need_odds_sources": max(0, min_odds - len(osrc)),
        "need_context_sources": max(0, min_context - cc),
        "missing": missing,
    }


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "match_key",
        "kickoff_utc",
        "league_name",
        "home_team",
        "away_team",
        "odds_sources_count",
        "odds_sources",
        "price_confirmations",
        "books_count",
        "context_sources_count",
        "context_sources",
        "has_odds",
        "has_context",
        "ready_for_model",
        "ready_for_publish",
        "strict_coverage_intersection",
        "need_price_confirmations",
        "need_odds_sources",
        "need_context_sources",
        "missing",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            flat = dict(row)
            for key in ("odds_sources", "context_sources", "missing"):
                flat[key] = "|".join(str(x) for x in flat.get(key) or [])
            writer.writerow({key: flat.get(key, "") for key in fields})


def main() -> int:
    now = datetime.now(UTC).isoformat()
    d = target_date()
    min_odds = max(2, publish_min_odds_sources())
    min_context = max(2, publish_min_context_sources())
    inv_path = DAY_INV_DIR / f"{d}.json"
    inv = load_json(inv_path, {})
    matches, rejected = valid_inventory_rows(inv, d)
    rows = [row_truth(row, min_odds, min_context) for row in matches]
    rows.sort(
        key=lambda x: (str(x.get("kickoff_utc") or ""), str(x.get("league_name") or ""), str(x.get("home_team") or ""))
    )

    counts = {
        "matches_total": len(rows),
        "matches_with_odds": sum(1 for r in rows if r["has_odds"]),
        "matches_with_context": sum(1 for r in rows if r["has_context"]),
        "matches_with_2plus_price_confirmations": sum(1 for r in rows if r["price_confirmations"] >= min_odds),
        "matches_with_2plus_odds_sources": sum(1 for r in rows if r["odds_sources_count"] >= min_odds),
        "matches_with_2plus_context_sources": sum(1 for r in rows if r["context_sources_count"] >= min_context),
        "matches_ready_for_model": sum(1 for r in rows if r["ready_for_model"]),
        "matches_ready_for_publish": 0,
        "matches_strict_coverage_intersection": sum(1 for r in rows if r["strict_coverage_intersection"]),
    }
    counts["matches_missing_price_2plus"] = max(0, len(rows) - counts["matches_with_2plus_price_confirmations"])
    counts["matches_missing_odds_source_2plus"] = max(0, len(rows) - counts["matches_with_2plus_odds_sources"])
    counts["matches_missing_context_2plus"] = max(0, len(rows) - counts["matches_with_2plus_context_sources"])

    gap_examples = [r for r in rows if r["missing"]][:25]
    payload = {
        "status": "partial_invalid_inventory" if rejected else "ok",
        "date_local": d,
        "identity_rejections": rejected,
        "coverage_scope": "legacy_inventory_named_sources_not_current_market_evidence",
        "updated_at_utc": now,
        "inventory_path": str(inv_path),
        "min_odds_sources": min_odds,
        "min_context_sources": min_context,
        "counts": counts,
        "gap_examples": gap_examples,
        "rows": rows,
        "notes": [
            "Named source identities in this dated roster only; no recovery from unscoped sidecars or highwater.",
            "price_confirmations is distinct named bookmaker depth, not a verified same-line price quorum.",
            "strict_coverage_intersection is diagnostic; no row has a final publication decision in this report.",
        ],
    }
    write_json(OUT_JSON, payload)
    write_csv(OUT_CSV, rows)

    summary = load_json(SUMMARY_PATH, {})
    if isinstance(summary, dict):
        sources = summary.setdefault("sources", {})
        if isinstance(sources, dict):
            sources["coverage_truth"] = {
                "updated_at_utc": now,
                "json": str(OUT_JSON),
                "csv": str(OUT_CSV),
                "counts": counts,
            }
        summary["coverage_truth_counts"] = counts
        summary["updated_at_utc"] = now
        write_json(SUMMARY_PATH, summary)
    print(
        json.dumps(
            {k: payload[k] for k in ("status", "date_local", "updated_at_utc", "counts", "gap_examples")},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# Compatibility names for offline coverage diagnostics; never evidence admission.
def generated_match_key_variants(row):
    from app.services.targeted_enrichment_queue import row_key_variants as variants

    return variants(row)


def row_key_variants(row):
    result = generated_match_key_variants(row)
    if row.get("match_key"):
        result.add(str(row["match_key"]))
    return result
