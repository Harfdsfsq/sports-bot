"""Count field presence in existing SStats list rows before archive reuse.

ApiSaGameFull's statistics object is documented for detail responses, not the
list endpoint. This diagnostic can discover unexpected list shapes without
treating field presence (including zero) as measured statistics or feature use.
"""
from collections import Counter
from typing import Any

_FIELDS = ("expectedGoals", "xgOnTarget", "totalShots", "shotsOnGoal", "shotsInsideBox", "bigChances")
_FINISHED_MARKERS = {"8", "9", "10", "17", "18"}


def _positive_id(value: Any) -> int | None:
    if type(value) is int:
        return value if 0 < value <= 2**31 - 1 else None
    if isinstance(value, str) and 1 <= len(value) <= 10 and value.isascii() and value.isdecimal():
        number = int(value)
        return number if str(number) == value and 0 < number <= 2**31 - 1 else None
    return None


def _pair_presence(row: dict[str, Any], counter: Counter[str]) -> None:
    for field in _FIELDS:
        count = sum(row.get(field + side) is not None for side in ("Home", "Away"))
        if count:
            counter[field + (":both_non_null" if count == 2 else ":one_non_null")] += 1


def summarize_initial_history_list(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize returned/cached/partial list rows, not their transport or validity."""
    shapes: Counter[str] = Counter()
    finished_shapes: Counter[str] = Counter()
    flat: Counter[str] = Counter()
    nested: Counter[str] = Counter()
    finished_flat: Counter[str] = Counter()
    finished_nested: Counter[str] = Counter()
    ids: set[int] = set()
    finished_ids: set[int] = set()
    id_rows = finished_id_rows = finished_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            shapes["invalid_row"] += 1
            continue
        finished = str(row.get("status")) in _FINISHED_MARKERS
        sid = _positive_id(row.get("id"))
        if sid is not None:
            ids.add(sid)
            id_rows += 1
        if finished:
            finished_rows += 1
            if sid is not None:
                finished_ids.add(sid)
                finished_id_rows += 1
        stats = row.get("statistics")
        if "statistics" not in row:
            shape = "missing"
        elif stats is None:
            shape = "null"
        elif isinstance(stats, dict):
            shape = "object"
            _pair_presence(stats, nested)
            if finished:
                _pair_presence(stats, finished_nested)
        else:
            shape = "invalid"
        shapes[shape] += 1
        _pair_presence(row, flat)
        if finished:
            finished_shapes[shape] += 1
            _pair_presence(row, finished_flat)
    return {
        "basis": "initial_list_rows_before_result_archive_reuse",
        "rows": len(rows),
        "rows_with_positive_id": id_rows,
        "distinct_positive_ids": len(ids),
        "statistics_shapes": dict(shapes),
        "flat_field_presence": dict(flat),
        "nested_field_presence": dict(nested),
        "finished_status_marker_rows": finished_rows,
        "finished_marker_rows_with_positive_id": finished_id_rows,
        "finished_marker_distinct_positive_ids": len(finished_ids),
        "finished_marker_statistics_shapes": dict(finished_shapes),
        "finished_marker_flat_field_presence": dict(finished_flat),
        "finished_marker_nested_field_presence": dict(finished_nested),
    }
