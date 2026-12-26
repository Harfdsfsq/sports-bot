"""Read-only, run-scoped supplemental legacy diagnostics.

A provider merge, a bookmaker overlap and final selection are different
cohorts. Never infer one from another or reconstruct a model quality score.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

EXPORT = Path(".data/exports")


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _show(value: Any) -> str:
    count = _count(value)
    return str(count) if count is not None else "н/д"


def scoped_read(export: Path, name: str, scope: dict[str, Any]) -> dict[str, Any] | None:
    row = _load(export / name)
    if not isinstance(row, dict):
        return None
    cutoff = _time(scope.get("created_at_utc"))
    start = _time(scope.get("started_at_utc"))
    stamp = _time(row.get("created_at_utc") or row.get("updated_at_utc") or row.get("created_at"))
    if cutoff is None or stamp is None or not timedelta(0) <= cutoff - stamp <= timedelta(hours=2):
        return None
    for field in ("github_run_id", "github_run_attempt"):
        if row.get(field) is not None and str(row[field]) != str(scope.get(field)):
            return None
    same_run = all(
        scope.get(k) is not None and str(scope[k]) == str(row.get(k)) for k in ("github_run_id", "github_run_attempt")
    )
    if not same_run and (start is None or not timedelta(0) <= cutoff - start <= timedelta(hours=2) or stamp < start):
        return None
    return row


def movement_evidence(row: dict[str, Any]) -> dict[str, Any]:
    total = _count(row.get("candidates_dropped"))
    files = row.get("files")
    samples: list[Any] = []
    if isinstance(files, list):
        for file in files:
            if isinstance(file, dict) and isinstance(file.get("dropped_sample"), list):
                samples.extend(file["dropped_sample"])
    waiting = only = other = removed = 0
    classified = 0
    for sample in samples:
        guard = sample.get("guard") if isinstance(sample, dict) else None
        if not isinstance(guard, dict):
            continue
        reasons = guard.get("reasons")
        if not isinstance(reasons, list) or not reasons:
            continue
        status = guard.get("line_movement_lifecycle_status")
        if status == "awaiting_next_run":
            waiting += 1
            if set(reasons) == {"needs_next_cron_line_movement_recheck"}:
                only += 1
            else:
                other += 1
        elif status == "movement_failed":
            removed += 1
        else:
            continue
        classified += 1
    # A truncated sample cannot prove full-run totals.
    return {
        "dropped_total": total,
        "sample_classified": classified,
        "complete_sample": total is not None and total == classified == len(samples),
        "waiting_in_sample": waiting,
        "movement_only_in_sample": only,
        "with_other_in_sample": other,
        "removed_after_snapshot_in_sample": removed,
    }


def patch(payload: dict[str, Any], text: str, *, export: Path | None = None) -> tuple[dict[str, Any], str]:
    export = EXPORT if export is None else export
    diagnostics: dict[str, Any] = {}
    lines: list[str] = []
    merge = scoped_read(export, "latest-sstats-bzzoiro-odds-merge.json", payload)
    bridge = scoped_read(export, "latest-bzzoiro-overlap-bridge.json", payload)
    if merge is not None:
        diagnostics["bzzoiro_odds_merge"] = merge
        provider = merge.get("bzzoiro")
        provider = provider if isinstance(provider, dict) else {}
        v2 = provider.get("v2_primary")
        v2 = v2 if isinstance(v2, dict) else {}
        lines.append(
            f"• Bzzoiro runtime merge: batch odds rows {_show(v2.get('odds_best_rows'))}; "
            f"matches with offers {_show(provider.get('matches_with_offers'))}; "
            f"secondary offers {_show(provider.get('offers_added_to_pool'))}; "
            f"2+ source matches {_show(merge.get('after_2plus_sources'))}."
        )
    if bridge is not None:
        diagnostics["bzzoiro_overlap_bridge"] = bridge
        lines.append(
            f"• Bzzoiro overlap bridge: offers {_show(bridge.get('bzzoiro_offer_rows'))}; "
            f"match-overlap {_show(bridge.get('unique_overlap_match_count'))}; "
            f"same-bucket overlap {_show(bridge.get('unique_overlap_same_bucket_match_count'))}."
        )
    movement = scoped_read(export, "latest-line-movement-guard-report.json", payload)
    if movement is not None:
        e = movement_evidence(movement)
        diagnostics["movement_sample"] = e
        lines.append(
            f"• Line movement: в {'полной' if e['complete_sample'] else 'частичной'} выборке "
            f"{e['sample_classified']}/{_show(e['dropped_total'])}; ждут снимок {e['waiting_in_sample']}; "
            f"только ожидание {e['movement_only_in_sample']}; другие блокеры {e['with_other_in_sample']}; "
            f"после снимка снято {e['removed_after_snapshot_in_sample']}."
        )
    prep = scoped_read(export, "latest-runbot-discovery-first-prepare.json", payload)
    deep = scoped_read(export, "latest-sstats-deep-inventory-enrichment.json", payload)
    step = next(
        (
            s
            for s in (prep or {}).get("steps", [])
            if isinstance(s, dict) and s.get("name") == "apply_sstats_deep_inventory_enrichment_v4"
        ),
        {},
    )
    if step.get("status") == "skipped":
        deep_status = {"deep_enriched": 0, "status": "current_run_skipped"}
    elif (
        step.get("status") in {"ok", "success"}
        and deep is not None
        and _count(deep.get("enriched_matches")) is not None
    ):
        deep_status = {"deep_enriched": deep["enriched_matches"], "status": "fresh"}
    else:
        deep_status = {"deep_enriched": None, "status": "unmeasured"}
    diagnostics["sstats_deep"] = deep_status
    api = payload.get("api")
    if isinstance(api, dict) and isinstance(api.get("sstats"), dict):
        api["sstats"]["deep_enriched"] = deep_status["deep_enriched"]
        api["sstats"]["deep_status"] = deep_status["status"]
    text = re.sub(r"(?i)(deep-enriched[ :]+)\d+", lambda m: m[1] + _show(deep_status["deep_enriched"]), text)
    lines.append(f"• SStats deep-enriched: {_show(deep_status['deep_enriched'])} ({deep_status['status']}).")
    for key, name in (
        ("a_tier_enrichment_queue", "latest-a-tier-targeted-enrichment-queue.json"),
        ("bzzoiro_targeted", "latest-bzzoiro-targeted-odds-confirmation.json"),
        ("bzzoiro_trace", "latest-bzzoiro-report-source-trace.json"),
        ("bzzoiro_detail", "latest-bzzoiro-targeted-odds-detail.json"),
        ("last_chance_relief", "latest-last-chance-line-recheck-relief.json"),
        ("line_movement_diagnostics", "latest-line-movement-diagnostics.json"),
    ):
        evidence = scoped_read(export, name, payload)
        if evidence is not None:
            diagnostics[key] = evidence
    # Ledger row count is historical storage size, not successful predictions.
    ledger = _load(export / "latest-autonomous-prediction-ledger.json")
    if isinstance(ledger, list):
        diagnostics["historical_prediction_ledger_rows"] = len(ledger)
        lines.append(
            f"• Автономное накопление (исторический архив): Prediction ledger: {len(ledger)} строк; не число публикаций."
        )
    matrix = scoped_read(export, "latest-autonomous-coverage-matrix.json", payload)
    if matrix is not None and isinstance(matrix.get("summary"), dict):
        counts = matrix["summary"]
        diagnostics["autonomous_coverage"] = counts
        lines.append(
            f"• Автономное покрытие текущего запуска: {_show(counts.get('matches_full_2plus_coverage'))}/{_show(counts.get('matches_total'))}; не готовность публикации."
        )
    payload["scoped_runtime_diagnostics"] = diagnostics
    return payload, text.rstrip() + "\n\n🔎 Дополнительная диагностика (не итог отбора)\n" + "\n".join(lines)
