"""Read-only status and ID evidence for the actual form samples.

The broad history builder projects away game IDs and status markers. Compare
its selected rows back to the same input batch, not another archive or a later
result. A unique candidate is still not an original row pointer or proof of a
regulation result, freshness, eventual admission, or model feature use.
"""
import math
from collections import Counter, defaultdict
from datetime import datetime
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


def summarize_selected_history_status(provider: Any, rows: list[dict[str, Any]],
                                      contexts: dict[str, Any]) -> dict[str, Any]:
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
    for row in rows:
        if not isinstance(row, dict):
            continue
        start = provider._extract_start(row)
        names = {side: provider._extract_team_name(row, side) for side in ("home", "away")}
        goals = {side: provider._extract_result(row, side) for side in ("home", "away")}
        league = provider._extract_league_name(row)
        sid = _positive_id(row.get("id"))
        status = _status(row.get("status"))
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
    return {
        "basis": "stage_built_form_samples_exact_input_projection_not_original_row_pointer",
        "input_rows": len(rows),
        "form_contexts": form_contexts,
        "sample_rows": sum(samples.values()),
        "distinct_sample_projections": len(samples) - int(None in samples),
        "distinct_unique_candidate_ids": len(ids),
        "sample_status_counts": dict(counts),
        "other_numeric_status_markers": dict(nonfinished_statuses),
    }
