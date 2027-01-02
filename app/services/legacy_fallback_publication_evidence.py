"""Admission of explicitly confirmed legacy fallback rows to historical ledgers."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any


def aware_timestamp(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _receipt_time(payload: dict[str, Any]) -> datetime | None:
    receipt = payload.get("telegram_result")
    if isinstance(receipt, str):
        try:
            receipt = json.loads(receipt)
        except (TypeError, ValueError):
            return None
    if not isinstance(receipt, dict) or receipt.get("ok") is not True:
        return None
    result = receipt.get("result")
    if not isinstance(result, dict) or type(result.get("message_id")) is not int or result["message_id"] <= 0:
        return None
    try:
        seconds = result["date"]
        if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
            return None
        return datetime.fromtimestamp(seconds, UTC)
    except (KeyError, ValueError, OverflowError, OSError):
        return None


def _amount(value: Any, minimum: float) -> bool:
    try:
        number = float(value)
        return not isinstance(value, bool) and math.isfinite(number) and number > minimum
    except (TypeError, ValueError):
        return False


def confirmed_selected_rows(payload: Any) -> list[dict[str, Any]]:
    """Never infer publication from a selected count, dry run or creation time."""
    if not isinstance(payload, dict) or not (
        payload.get("published") is True
        and payload.get("dry_run") is False
        and payload.get("status") == "published"
    ):
        return []
    receipt_at = _receipt_time(payload)
    selected_all = payload.get("selected_all")
    # selected is a compatibility alias only when no list was written.
    candidates = selected_all if isinstance(selected_all, list) else [payload.get("selected")]
    confirmed: list[dict[str, Any]] = []
    for row in candidates:
        if not isinstance(row, dict) or row.get("telegram_sent") is not True:
            continue
        if row.get("dry_run") is True or row.get("published") is False:
            continue
        if row.get("publication_lifecycle_status") not in {"telegram_sent", "published", "sent"}:
            continue
        if row.get("status") not in {"pending", "open", "published", "telegram_sent", "sent"}:
            continue
        sent_at = next(
            (stamp for field in ("published_at_utc", "published_at", "sent_at")
             if (stamp := aware_timestamp(row.get(field))) is not None),
            receipt_at,
        )
        kickoff = aware_timestamp(row.get("commence_time") or row.get("kickoff_utc") or row.get("kickoff"))
        if sent_at is None or kickoff is None or sent_at >= kickoff or sent_at > datetime.now(UTC):
            continue
        if not all(str(row.get(key) or "").strip() for key in ("match_key", "family", "selection")):
            continue
        if not _amount(row.get("odds"), 1.0) or not _amount(row.get("stake") or row.get("stake_amount"), 0.0):
            continue
        confirmed.append({
            **row, "published": True, "published_at_utc": sent_at.isoformat(),
            "publication_lifecycle_stage": "telegram_sent",
            "source": row.get("source") or "controlled_fallback",
            "ledger_source_file": "latest-controlled-fallback-report.json:selected",
        })
    return confirmed
