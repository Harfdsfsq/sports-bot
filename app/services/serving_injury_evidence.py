"""Serving export diagnostics only; never supply these fields to the model."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

_TERMS = ("injur", "absence", "absences")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stamp(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def _number(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _injury_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {
        f"{group}.{key}": value
        for group in ("metrics", "details")
        for key, value in _dict(row.get(group)).items()
        if isinstance(key, str) and any(term in key.lower() for term in _TERMS)
    }


def _pair(row: dict[str, Any]) -> str:
    fields = _dict(row.get("metrics"))
    home, away = fields.get("home_injuries"), fields.get("away_injuries")
    if not (_number(home) and _number(away)):
        return "missing_or_invalid"
    return "numeric_zero_unverified" if home == away == 0 else "numeric_nonzero_unverified"


def _fresh_no_list(
    row: dict[str, Any], receipt: dict[str, Any], kickoff: datetime | None,
    started: datetime | None, as_of: datetime | None,
) -> bool:
    details = _dict(row.get("details"))
    event = receipt.get("provider_event_id")
    observed = _stamp(receipt.get("summary_observed_at_utc"))
    source_stamp = _stamp(details.get("daily_evidence_observed_at"))
    counts = _dict(receipt.get("structure_counts"))
    raw_counts = _dict(receipt.get("legacy_numeric_counts"))
    fields = _injury_fields(row)
    required_counts = {"contexts": 1, "summary_object_received": 1, "injury_collection_lists": 0,
                       "injury_malformed_fields": 0, "injury_coverage_unknown_no_list": 1}
    return bool(
        isinstance(event, str) and event.isascii() and event.isdecimal() and event.strip("0")
        and details.get("espn_event_id") == event and details.get("daily_evidence_provider") == "espn"
        and receipt.get("summary_pre_exact_kickoff") is True
        and kickoff is not None and _stamp(receipt.get("match_kickoff")) == kickoff
        and _stamp(receipt.get("provider_kickoff")) == kickoff
        and started is not None and as_of is not None and observed is not None and source_stamp is not None
        and started <= observed <= source_stamp <= as_of and source_stamp < kickoff
        and all(type(counts.get(k)) is int and counts[k] == v for k, v in required_counts.items())
        and all(_number(raw_counts.get(side)) and raw_counts[side] == 0 for side in ("home", "away"))
        and _pair(row) == "numeric_zero_unverified" and fields
        and all(_number(value) and value == 0 for value in fields.values())
    )


def annotate_serving_injury_evidence(
    serving_rows: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    match_kickoffs: list[tuple[str, datetime]],
    receipts: Any,
    *,
    started: datetime,
    as_of: datetime,
) -> list[dict[str, Any]]:
    """Append conservative status to exported copies, retaining legacy flags.

    Fresh receipt consistency is not confirmation of no injuries, completeness,
    or feature use. Cached or unmatched receipt coverage remains unknown.
    """
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_receipt: dict[str, list[dict[str, Any]]] = defaultdict(list)
    kicks: dict[str, list[datetime]] = defaultdict(list)
    obs_events: Counter[str] = Counter()
    receipt_events: Counter[str] = Counter()
    serving_keys = Counter(row.get("match_key") for row in serving_rows)
    for row in observations:
        key = row.get("match_key")
        if isinstance(key, str):
            by_key[key].append(row)
        event_id = _dict(row.get("details")).get("espn_event_id")
        if row.get("provider") == "espn" and isinstance(event_id, str):
            obs_events[event_id] += 1
    for raw in receipts if isinstance(receipts, list) else []:
        receipt = _dict(raw)
        key, event = receipt.get("match_key"), receipt.get("provider_event_id")
        if isinstance(key, str):
            by_receipt[key].append(receipt)
        if isinstance(event, str):
            receipt_events[event] += 1
    for key, kickoff in match_kickoffs:
        kicks[key].append(kickoff)
    result = []
    for serving in serving_rows:
        key = serving.get("match_key")
        rows = by_key.get(key, []) if isinstance(key, str) else []
        sources: Counter[str] = Counter()
        pairs: Counter[str] = Counter()
        weather = 0
        for row in rows:
            if not _injury_fields(row):
                continue
            provider = row.get("provider")
            if provider in ("weather", "weatherapi", "openweathermap", "open_meteo"):
                weather += 1
                continue
            sources[provider if isinstance(provider, str) and provider else "unknown"] += 1
            pairs[_pair(row)] += 1
        fresh = "unproven_or_missing"
        eps = [row for row in rows if row.get("provider") == "espn"]
        rec = by_receipt.get(key, []) if isinstance(key, str) else []
        kick = kicks.get(key, []) if isinstance(key, str) else []
        if len(eps) == len(rec) == len(kick) == 1 and serving_keys[key] == 1:
            event = rec[0].get("provider_event_id")
            if (isinstance(event, str) and obs_events[event] == receipt_events[event] == 1
                    and _fresh_no_list(eps[0], rec[0], _stamp(kick[0]), _stamp(started), _stamp(as_of))):
                fresh = "consistent_fresh_no_list_numeric_zero"
        result.append({**serving, "injury_evidence": {
            "coverage_status": "unknown_not_verified",
            "legacy_flag_basis": "injury_related_field_name_presence",
            "non_weather_injury_field_rows_by_provider": dict(sources),
            "non_weather_numeric_pair_rows": dict(pairs),
            "weather_inherited_field_rows": weather,
            "espn_fresh_receipt_status": fresh,
        }})
    return result
