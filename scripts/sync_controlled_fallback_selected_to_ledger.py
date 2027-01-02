"""Repair publication ledger sync for controlled-fallback selected rows.

`sync_publication_ledger` already normalizes/merges bet rows, but its generic
container scanner reads list fields and misses the controlled fallback report's
`selected` dict / `selected_all` list shape.  When fallback publishes a Telegram
pick, this helper explicitly feeds those selected rows through the same semantic
ledger normalizer so settlement, daily reports and duplicate policy see the pick.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.legacy_fallback_publication_evidence import aware_timestamp, confirmed_selected_rows
from scripts import sync_publication_ledger as ledger

ROOT = Path(".").resolve()
EXPORT_DIR = ROOT / ".data" / "exports"
REPORT_PATH = EXPORT_DIR / "latest-controlled-fallback-selected-ledger-sync.json"


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        pass
    return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def selected_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return confirmed_selected_rows(payload)


def main() -> int:
    fallback = _load_json(EXPORT_DIR / "latest-controlled-fallback-report.json", {})
    selected = selected_rows(fallback) if isinstance(fallback, dict) else []
    if not selected:
        report: dict[str, Any] = {"status": "skipped", "reason": "no_confirmed_controlled_fallback_rows", "created_at_utc": datetime.now(UTC).isoformat()}
        _write_json(REPORT_PATH, report)
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    existing = ledger.iter_jsonl(ledger.PUBLISHED_JSONL) + ledger.iter_jsonl(ledger.SETTLED_JSONL)
    # Do not silently rewrite ambiguous durable historical records or normalize
    # diagnostic exports into bets. Retain all original files for manual audit.
    if any(not (ledger.is_sent(row) and aware_timestamp(row.get("published_at_utc") or row.get("sent_at") or row.get("published_at"))) for row in existing):
        _write_json(REPORT_PATH, {"status": "skipped", "reason": "existing_ledger_requires_audit",
                                  "created_at_utc": datetime.now(UTC).isoformat()})
        return 0
    rows = [ledger.normalize_bet(row) for row in selected]
    merged, stats = ledger.merge_by_key(existing, rows)
    pending, pending_stats = ledger.merge_by_key([], [row for row in merged if ledger.is_pending(row)])
    settled, settled_stats = ledger.merge_by_key([], [row for row in merged if not ledger.is_pending(row)])

    if merged:
        ledger.write_jsonl(ledger.PUBLISHED_JSONL, merged)
        ledger.write_json(ledger.PENDING_JSON, pending)
        ledger.write_jsonl(ledger.SETTLED_JSONL, settled)
        ledger.write_json(EXPORT_DIR / "latest-pending-bets.json", pending)
        ledger.write_json(EXPORT_DIR / "latest-picks.json", merged)
        ledger.write_json(EXPORT_DIR / "latest-settled-bets.json", settled)
        # The legacy report reader still uses latest-bets.json in some paths.
        ledger.write_json(EXPORT_DIR / "latest-bets.json", pending)

    state_stats = ledger.mirror_to_state(merged) if merged else {"state_bets": 0, "state_added": 0, "state_updated": 0, "state_open_exposure": 0.0}
    report = {
        "status": "ok",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "selected_rows_seen": len(selected),
        "rows_added_to_merge": len(rows),
        "published_ledger_rows": len(merged),
        "pending_unique_rows": pending_stats.get("unique_rows", len(pending)),
        "settled_unique_rows": settled_stats.get("unique_rows", len(settled)),
        "duplicates_removed": stats.get("duplicates_removed", 0),
        "state_mirror": state_stats,
        "selected_keys": [row.get("ledger_semantic_key") or row.get("dedupe_key") for row in rows],
    }
    _write_json(REPORT_PATH, report)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
