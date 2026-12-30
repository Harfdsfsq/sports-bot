"""Read-only proof of what ESPN injury flags actually mean in two dry-run archives.

Join only original, unchanged cached observations to a same-event receipt.
Neither missing lists nor numeric zero proves an absence of injuries. A weather
overlay carrying the same fields is not a second injury-information source.
"""
from __future__ import annotations

import argparse
import json
import zipfile
from collections import Counter
from typing import Any

from scripts.review_feature_coverage_archive import key, mapping, number, timestamp

INJURY_TERMS = ("injur", "absence", "absences")


def canonical(value: Any) -> str:
    """Compare JSON content and types, rather than Python's bool/int equality."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def read_archive(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        def read(name: str) -> Any:
            return json.loads(archive.read(".data/exports/latest-" + name + ".json"))

        summary = mapping(read("run-summary"))
        if summary.get("dry_run") is not True:
            raise ValueError("Expected explicitly dry-run archives")
        coverage = mapping(mapping(summary.get("daily_quality")).get("coverage"))
        registry = json.loads(archive.read(".data/daily_quality/registry.json"))
        observations, serving = read("context-observations"), read("match-serving")
        if not (isinstance(observations, list) and isinstance(serving, list)
                and isinstance(mapping(registry).get("matches"), dict)):
            raise ValueError("Expected observation, serving and registry exports")
        started, as_of = timestamp(summary.get("started_time_utc")), timestamp(coverage.get("as_of_utc"))
        if started is None or as_of is None or started > as_of:
            raise ValueError("Expected ordered timezone-aware run timestamps")
        receipts = mapping(mapping(summary.get("source_stats")).get("espn")).get("injury_evidence_by_fixture", [])
        if not isinstance(receipts, list):
            raise ValueError("Expected ESPN receipt list")
        return {"started": started, "as_of": as_of, "receipts": receipts,
                "observations": observations, "serving": serving, "registry": registry["matches"]}


def unique_event_registry(archive: dict[str, Any], event_id: str, obs: dict[str, Any],
                          kickoff: Any, source_stamp: Any) -> tuple[Any, ...] | None:
    matches = []
    for mid, raw in archive["registry"].items():
        row = mapping(raw)
        record = mapping(mapping(row.get("evidence")).get("espn:context"))
        payload = mapping(record.get("payload"))
        if mapping(payload.get("details")).get("espn_event_id") == event_id:
            matches.append((mid, mapping(row.get("match")), record, payload))
    if len(matches) != 1:
        return None
    mid, match, record, payload = matches[0]
    if (timestamp(match.get("commence_time")) != kickoff or timestamp(record.get("observed_at")) != source_stamp
            or payload.get("source") != "espn"
            or canonical(payload.get("details")) != canonical(obs.get("details"))
            or canonical(payload.get("payload")) != canonical(obs.get("payload"))):
        return None
    names = tuple(key(match.get(field)) for field in ("home_team", "away_team", "league_name"))
    return (mid, *names, canonical(payload)) if all(names) else None


def fields(observation: dict[str, Any]) -> dict[str, Any]:
    return {f"{group}.{k}": value for group in ("metrics", "details")
            for k, value in mapping(observation.get(group)).items()
            if isinstance(k, str) and any(term in k.lower() for term in INJURY_TERMS)}


def linked_receipt(earlier: dict[str, Any], later: dict[str, Any], match_key: str,
                   current: dict[str, Any]) -> str:
    old = [mapping(x) for x in earlier["observations"]
           if mapping(x).get("provider") == "espn" and mapping(x).get("match_key") == match_key]
    receipts = [mapping(x) for x in earlier["receipts"] if mapping(x).get("match_key") == match_key]
    if len(old) != 1 or len(receipts) != 1:
        return "missing_or_ambiguous_original_observation_or_receipt"
    first, receipt = old[0], receipts[0]
    if any(not isinstance(current.get(k), dict) or canonical(current[k]) != canonical(first.get(k))
           for k in ("metrics", "details", "payload")):
        return "changed_observation_contents"
    event_id = key(receipt.get("provider_event_id"))
    if (event_id is None or not event_id.isascii() or not event_id.isdecimal()
            or not event_id.strip("0") or current["details"].get("espn_event_id") != event_id
            or sum(mapping(x).get("provider_event_id") == event_id for x in earlier["receipts"]) != 1
            or any(sum(mapping(x).get("provider") == "espn"
                       and mapping(mapping(x).get("details")).get("espn_event_id") == event_id
                       for x in archive["observations"]) != 1 for archive in (earlier, later))):
        return "event_identity_unproven"
    kickoff = timestamp(receipt.get("match_kickoff"))
    observed = timestamp(receipt.get("summary_observed_at_utc"))
    source_stamp = timestamp(current["details"].get("daily_evidence_observed_at"))
    if (kickoff is None or observed is None or source_stamp is None
            or receipt.get("summary_pre_exact_kickoff") is not True
            or timestamp(receipt.get("provider_kickoff")) != kickoff
            or not earlier["started"] <= observed <= source_stamp <= earlier["as_of"]
            or source_stamp >= kickoff or source_stamp > later["as_of"]):
        return "original_time_order_unproven"
    before = unique_event_registry(earlier, event_id, first, kickoff, source_stamp)
    after = unique_event_registry(later, event_id, current, kickoff, source_stamp)
    if before is None or after is None or before != after:
        return "registry_binding_unproven"
    counts = mapping(receipt.get("structure_counts"))
    expected = {"contexts": 1, "summary_object_received": 1, "injury_collection_lists": 0,
                "injury_malformed_fields": 0, "injury_coverage_unknown_no_list": 1}
    raw_values = mapping(receipt.get("legacy_numeric_counts"))
    values = [raw_values.get(side) for side in ("home", "away")]
    injury_fields = fields(current)
    if (all(type(counts.get(k)) is int and counts[k] == v for k, v in expected.items())
            and all(number(v) and v == 0 for v in values)
            and injury_fields and all(number(v) and v == 0 for v in injury_fields.values())
            and all(k in injury_fields for k in ("metrics.home_injuries", "metrics.away_injuries"))):
        return "linked_no_injury_list_numeric_zero"
    return "linked_other_structure_not_verified_absence"


def review(earlier: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    if earlier["as_of"] > later["as_of"] or earlier["started"] > later["started"]:
        raise ValueError("Receipt archive must not be later than the reviewed archive")
    flag_rows = [mapping(x) for x in later["serving"] if mapping(x).get("has_injuries") is True]
    flag_keys = Counter(key(x.get("match_key")) for x in flag_rows)
    all_keys = Counter(key(mapping(x).get("match_key")) for x in later["serving"])
    rows: list[dict[str, Any]] = []
    for match_key, n in flag_keys.items():
        if match_key is None or all_keys[match_key] != 1:
            rows.append({"match_key": match_key, "rows": n, "reason": "unkeyed_or_duplicate_serving_rows"})
            continue
        observations = [mapping(x) for x in later["observations"] if mapping(x).get("match_key") == match_key]
        espn = [x for x in observations if x.get("provider") == "espn"]
        reason = "missing_or_ambiguous_current_espn_observation"
        weather_copies = 0
        if len(espn) == 1:
            reason = linked_receipt(earlier, later, match_key, espn[0])
            eps_fields = fields(espn[0])
            weather_copies = sum(x.get("provider") == "weather" and bool(eps_fields)
                                 and canonical(fields(x)) == canonical(eps_fields) for x in observations)
        source_rows = Counter(key(x.get("provider")) or "unknown" for x in observations if fields(x))
        rows.append({"match_key": match_key, "rows": 1, "reason": reason,
                     "injury_key_provider_rows": dict(source_rows), "weather_matching_field_rows": weather_copies})
    counts: Counter[str] = Counter()
    for row in rows:
        counts[row["reason"]] += row["rows"]
    return {
        "basis": "archived_flag_linkage_not_verified_injury_absence_or_model_usage",
        "receipt_as_of_utc": earlier["as_of"].isoformat(), "review_as_of_utc": later["as_of"].isoformat(),
        "serving_rows": len(later["serving"]), "flag_true_rows": len(flag_rows),
        "reason_counts": dict(counts), "weather_matching_field_rows": sum(x.get("weather_matching_field_rows", 0) for x in rows),
        "matches": rows,
    }


def review_archives(receipt_path: str, current_path: str) -> dict[str, Any]:
    return review(read_archive(receipt_path), read_archive(current_path))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt_archive")
    parser.add_argument("review_archive")
    args = parser.parse_args()
    print(json.dumps(review_archives(args.receipt_archive, args.review_archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
