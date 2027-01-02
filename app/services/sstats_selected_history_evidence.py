"""Read-only status and ID evidence for the actual form samples.

The broad history builder projects away game IDs and status markers. Compare
its selected rows back to the same input batch, not another archive or a later
result. A unique candidate is still not an original row pointer or proof of a
regulation result, freshness, eventual admission, or model feature use.
"""
import math
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from app.services.sstats_history_list_evidence import _FINISHED_MARKERS, _positive_id


def _signature(row: dict[str, Any]) -> tuple[Any, ...] | None:
    start = row.get("start")
    if not isinstance(start, datetime) or start.utcoffset() is None:
        return None
    home = row.get("home")
    if type(home) is not bool:
        return None
    names = tuple(row.get(key) for key in ("team", "opponent", "league"))
    if not all(isinstance(s, str) for s in names) or not all(names[:2]):
        return None
    scores = tuple(row.get(key) for key in ("goals_for", "goals_against"))
    if any(type(s) not in (int, float) or not 0 <= s <= 2**31 - 1 or not math.isfinite(s) or s != int(s) for s in scores):
        return None
    team_id = _positive_id(row.get("team_id"))
    if team_id is None:
        return None
    country = row.get("team_country")
    stamp = row.get("history_observed_at")
    if country is not None and not isinstance(country, str):
        return None
    if stamp is not None and not isinstance(stamp, str):
        return None
    return (start, home, *names, *scores, team_id, country, stamp)


def _status(value: Any) -> str:
    if type(value) is int and 0 <= value <= 2**31 - 1:
        return str(value)
    if isinstance(value, str) and 1 <= len(value) <= 10 and value.isascii() and value.isdecimal():
        number = int(value)
        if str(number) == value and number <= 2**31 - 1:
            return value
    return "unknown"


def _played_exclusion(row: dict[str, Any], status: str, goals: dict[str, Any]) -> str | None:
    # SStats official /Games/{id} status table: 8/9/10 played completions,
    # 14 postponed, 17/18 administrative outcomes; 16 is not documented.
    # An extra-time or shootout total cannot substitute for regulation goals.
    if status not in {"8", "9", "10"}:
        return "not_explicit_played_completion"
    if status in {"9", "10"} and any(row.get(side + "FTResult") in (None, "") for side in ("home", "away")):
        return "extra_time_regulation_score_missing"
    if any(type(s) not in (int, float) or not 0 <= s <= 2**31 - 1 or not math.isfinite(s) or s != int(s)
           for s in goals.values()):
        return "invalid_regulation_score"
    return None


def _played_status_preview(provider: Any, rows: list[dict[str, Any]], contexts: dict[str, Any],
                           stage_matches: list[Any], filtered: list[dict[str, Any]],
                           excluded: Counter[str], excluded_projections: set[tuple[Any, ...]],
                           collect_initial_receipts: bool = False) -> dict[str, Any]:
    """Bounded isolated rebuild, not an outcome or full prediction comparison."""
    affected: set[str] = set()
    affected_samples = 0
    for key, context in contexts.items():
        if context.source != "sstats_form":
            continue
        for side in ("home_recent", "away_recent"):
            for sample in (context.payload or {}).get(side, []):
                if isinstance(sample, dict) and _signature(sample) in excluded_projections:
                    affected.add(key)
                    affected_samples += 1
    report: dict[str, Any] = {
        "spec_id": "played-completion-form-preview-v1",
        "basis": "isolated_stage_rebuild_of_selected_excluded_input_projections_not_predictions",
        "raw_input_rows": len(rows),
        "raw_retained_rows": len(filtered),
        "raw_excluded_reasons": dict(excluded),
        "affected_stage_contexts": len(affected),
        "affected_sample_rows": affected_samples,
        "max_rebuild_contexts": 12,
        "status": "not_needed",
    }
    if not affected:
        return report
    if len(affected) > report["max_rebuild_contexts"]:
        report["status"] = "bounded_preview_not_run"
        return report
    targets = [m for m in stage_matches if m.match_key in affected]
    if len(targets) != len(affected) or {m.match_key for m in targets} != affected:
        report["status"] = "target_binding_unproven"
        return report
    try:
        from app.services.fixture_identity import team_name_cache

        with team_name_cache():
            rebuilt = provider._build_team_form_contexts(
                targets, filtered, {"team_form_examples": [], "skip_goal_history_archive": True}
            )
    except Exception as exc:
        # A diagnostic failure must not change actual context delivery.
        report.update(status="preview_failed", error_type=type(exc).__name__)
        return report
    common = affected.intersection(rebuilt)
    counts_changed = goals_changed = uncomparable = 0
    max_delta = 0.0
    for key in common:
        old, new = contexts[key], rebuilt[key]
        counts_changed += any(old.details.get(side + "_recent_count") != new.details.get(side + "_recent_count")
                              for side in ("home", "away"))
        pairs = [(getattr(old, name), getattr(new, name)) for name in ("expected_home", "expected_away")]
        if any(type(v) not in (int, float) or not 0 <= v <= 2**31 - 1 or not math.isfinite(v)
               for pair in pairs for v in pair):
            uncomparable += 1
            continue
        deltas = [abs(a - b) for a, b in pairs]
        goals_changed += any(delta > 0 for delta in deltas)
        max_delta = max(max_delta, *deltas)
    report.update(
        status="compared",
        compared_contexts=len(common),
        missing_after_filter=len(affected) - len(common),
        recent_counts_changed=counts_changed,
        expected_goals_pair_changed=goals_changed,
        expected_goals_pair_uncomparable=uncomparable,
        max_absolute_expected_goal_delta=round(max_delta, 6),
    )
    if collect_initial_receipts:
        from app.services.sstats_played_form_experiment import collect_receipts

        try:
            report["future_paired_means"] = collect_receipts(
                stage_matches, contexts, rebuilt, affected,
                getattr(provider, "_daily_source_observed_at", None), datetime.now(UTC),
            )
        except Exception as exc:
            report["future_paired_means"] = {"status": "receipt_failed", "error_type": type(exc).__name__}
    return report


def summarize_selected_history_status(provider: Any, rows: list[dict[str, Any]],
                                      contexts: dict[str, Any],
                                      stage_matches: list[Any] | None = None, *,
                                      collect_initial_receipts: bool = False) -> dict[str, Any]:
    """Count selected sample rows against the actual input, without modifying it."""
    samples: Counter[tuple[Any, ...] | None] = Counter()
    form_contexts = 0
    for context in contexts.values():
        if context.source != "sstats_form":
            continue
        form_contexts += 1
        payload = context.payload or {}
        for side in ("home_recent", "away_recent"):
            for sample in payload.get(side, []):
                samples[_signature(sample) if isinstance(sample, dict) else None] += 1

    candidates: dict[tuple[Any, ...], set[tuple[int | None, str]]] = defaultdict(set)
    id_signatures: dict[int, set[tuple[Any, ...]]] = defaultdict(set)
    filtered: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    excluded_projections: set[tuple[Any, ...]] = set()
    for row in rows:
        if not isinstance(row, dict):
            excluded["invalid_row"] += 1
            continue
        start = provider._extract_start(row)
        names = {side: provider._extract_team_name(row, side) for side in ("home", "away")}
        goals = {side: provider._extract_result(row, side) for side in ("home", "away")}
        league = provider._extract_league_name(row)
        sid = _positive_id(row.get("id"))
        status = _status(row.get("status"))
        exclusion = _played_exclusion(row, status, goals) if stage_matches is not None else None
        if stage_matches is not None:
            if exclusion:
                excluded[exclusion] += 1
            else:
                filtered.append(row)
        keys = []
        for side, other in (("home", "away"), ("away", "home")):
            team = row.get(side + "Team") or {}
            if not isinstance(team, dict):
                team = {}
            country = team.get("country") or {}
            if not isinstance(country, dict):
                country = {}
            stamp = row.get("_history_observed_at")
            key = _signature({
                "start": start, "home": side == "home", "team": names[side],
                "opponent": names[other], "league": league, "goals_for": goals[side],
                "goals_against": goals[other], "team_id": team.get("id"),
                "team_country": country.get("code"), "history_observed_at": stamp if stamp else None,
            })
            if key is not None:
                keys.append(key)
                if key in samples:
                    candidates[key].add((sid, status))
                    if exclusion:
                        excluded_projections.add(key)
        if sid is not None and len(keys) == 2:
            # A different archive receipt time for the identical fixture is not
            # an identity conflict. Different ordered full projections are.
            id_signatures[sid].add(tuple(key[:-1] for key in keys))

    counts: Counter[str] = Counter()
    ids: set[int] = set()
    nonfinished_statuses: Counter[str] = Counter()
    for key, count in samples.items():
        matches = candidates.get(key, set()) if key is not None else set()
        if key is None:
            reason = "invalid_sample_projection"
        elif not matches:
            reason = "no_exact_input_projection"
        elif any(sid is None for sid, _ in matches):
            reason = "missing_or_invalid_candidate_id"
        elif len(matches) != 1:
            reason = "ambiguous_candidate_id_or_status"
        else:
            sid, status = next(iter(matches))
            assert sid is not None
            if len(id_signatures[sid]) != 1:
                reason = "conflicting_candidate_id"
            else:
                ids.add(sid)
                if status in _FINISHED_MARKERS:
                    reason = "unique_candidate_finished_marker"
                elif status == "unknown":
                    reason = "unique_candidate_status_unknown"
                else:
                    reason = "unique_candidate_other_status"
                    nonfinished_statuses[status] += count
        counts[reason] += count
    report = {
        "basis": "stage_built_form_samples_exact_input_projection_not_original_row_pointer",
        "input_rows": len(rows),
        "form_contexts": form_contexts,
        "sample_rows": sum(samples.values()),
        "distinct_sample_projections": len(samples) - int(None in samples),
        "distinct_unique_candidate_ids": len(ids),
        "sample_status_counts": dict(counts),
        "other_numeric_status_markers": dict(nonfinished_statuses),
    }
    if stage_matches is not None:
        report["played_status_preview"] = _played_status_preview(
            provider, rows, contexts, stage_matches, filtered, excluded, excluded_projections, collect_initial_receipts
        )
    return report
