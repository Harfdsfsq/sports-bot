"""Audit when documented confirmed lineup payloads were actually observed.

Relate exact receipt times to an unchanged recorded trial, never reconstruct a
forecast, infer when a lineup was first published, or use outcomes.
"""
from __future__ import annotations

import argparse
import json
import math
import zipfile
from collections import Counter
from datetime import timedelta
from typing import Any

from scripts.review_feature_coverage_archive import key, mapping, timestamp


def event_id(value: Any) -> str | None:
    result = key(value)
    return result if result and result.isascii() and result.isdecimal() and result.strip("0") else None


def finite_number(value: Any) -> bool:
    return type(value) in (int, float) and not (isinstance(value, int) and value.bit_length() > 1023) and math.isfinite(value)


def exact_confirmed_receipt(row: dict[str, Any], coverage: Any) -> tuple[Any, Any] | None:
    """A missing/predicted/late/identity-unproven response cannot qualify."""
    kickoff = timestamp(row.get("fixture_kickoff"))
    detail, availability, lineup = (mapping(row.get(k)) for k in ("detail", "availability", "lineup"))
    if (kickoff is None or coverage is None or detail.get("identity_admitted") is not True
            or detail.get("provider_kickoff_exact") is not True
            or timestamp(detail.get("provider_kickoff")) != kickoff
            or availability.get("same_event_id") is not True or availability.get("lineups_flag") is not True
            or availability.get("lineup_status") != "confirmed"
            or lineup.get("same_event_id") is not True or lineup.get("lineup_status") != "confirmed"
            or lineup.get("confirmed_payload_nonempty") is not True):
        return None
    stamps = [timestamp(x.get("observed_at_utc")) for x in (detail, availability, lineup)]
    if not all(x.get("transport") in ("network", "cache") and x.get("observed_before_fixture_kickoff") is True
               and stamp is not None and stamp < kickoff and stamp <= coverage
               for x, stamp in zip((detail, availability, lineup), stamps, strict=True)):
        return None
    return kickoff, stamps[-1]


def review_rows(receipts: list[Any], registry: dict[str, Any], history: dict[str, Any],
                coverage: Any) -> dict[str, Any]:
    declaration = mapping(history.get("prospective_validation"))
    declared = timestamp(declaration.get("declared_at"))
    cohort, model = key(declaration.get("cohort_id")), key(declaration.get("code_hash"))
    trials = history.get("priced_totals_trials")
    if declared is None or cohort is None or model is None or not isinstance(trials, list):
        raise ValueError("Missing or invalid original frozen trial declaration")
    eid_counts = Counter(event_id(mapping(r).get("provider_event_id")) for r in receipts)
    key_counts = Counter(key(mapping(r).get("match_key")) for r in receipts)
    rows: list[dict[str, Any]] = []
    for raw in receipts:
        row = mapping(raw)
        eid, match_key = event_id(row.get("provider_event_id")), key(row.get("match_key"))
        out: dict[str, Any] = {"match_key": match_key, "provider_event_id": eid}
        rows.append(out)
        if eid is None or match_key is None or eid_counts[eid] != 1 or key_counts[match_key] != 1:
            out["reason"] = "missing_or_ambiguous_receipt_identity"
            continue
        stamps = exact_confirmed_receipt(row, coverage)
        if stamps is None:
            out["reason"] = "no_exact_prekickoff_confirmed_payload_receipt"
            continue
        kickoff, lineup_time = stamps
        out.update(lineup_observed_at_utc=lineup_time.isoformat(), kickoff_utc=kickoff.isoformat())
        registry_rows = [(mid, mapping(r)) for mid, r in registry.items()
                         if mapping(mapping(r).get("provider_ids")).get("bzzoiro") == eid]
        if len(registry_rows) != 1:
            out["reason"] = "unproven_unique_registry_event_binding"
            continue
        mid, card = registry_rows[0]
        match = mapping(card.get("match"))
        evidence = mapping(mapping(card.get("evidence")).get("bzzoiro:context"))
        details = mapping(mapping(evidence.get("payload")).get("details"))
        confirmed = details.get("bzzoiro_confirmed_lineups")
        if (not key(row.get("home")) or not key(row.get("away"))
                or match.get("home_team") != row.get("home") or match.get("away_team") != row.get("away")
                or timestamp(match.get("commence_time")) != kickoff
                or not isinstance(confirmed, (list, dict)) or not confirmed):
            out["reason"] = "unproven_ordered_registry_fixture_or_stored_payload"
            continue
        context_stamp = timestamp(evidence.get("observed_at"))
        out["registry_context_observed_at_utc"] = context_stamp.isoformat() if context_stamp else None
        out["registry_context_stamp_is_earlier_than_lineup_receipt"] = (
            context_stamp < lineup_time if context_stamp else None
        )
        candidates = [mapping(q) for q in trials if mapping(q).get("match_key") == match_key]
        if len(candidates) != 1:
            out["reason"] = "missing_or_ambiguous_original_trial"
            continue
        trial = candidates[0]
        created = timestamp(trial.get("created_at"))
        anchor = mapping(trial.get("anchor"))
        if (trial.get("id") != mid or trial.get("home") != row["home"] or trial.get("away") != row["away"]
                or timestamp(trial.get("kickoff")) != kickoff or created is None or created < declared
                or created > coverage or kickoff - created < timedelta(minutes=30)
                or trial.get("validation_cohort_id") != cohort or trial.get("model_hash") != model
                or trial.get("protocol") != "priced-totals-v1" or not finite_number(anchor.get("point"))):
            out["reason"] = "original_exact_trial_or_time_unproven"
            continue
        out.update(original_trial_created_at_utc=created.isoformat(), trial_id=mid,
                   seconds_lineup_minus_trial=(lineup_time - created).total_seconds(),
                   seconds_kickoff_minus_lineup=(kickoff - lineup_time).total_seconds(),
                   reason=("observed_after_recorded_trial" if lineup_time > created
                           else "observed_by_recorded_trial_time"))
    return {"basis": "receipt_observation_vs_recorded_trial_not_first_publication_or_feature_use",
            "receipt_rows": len(receipts), "reason_counts": dict(Counter(r["reason"] for r in rows)),
            "rows": rows}


def review_archive(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path, "r") as archive:
        def read(name: str) -> Any:
            return json.loads(archive.read(name))

        run = mapping(read(".data/exports/latest-run-summary.json"))
        if run.get("dry_run") is not True:
            raise ValueError("Expected explicit dry-run archive")
        coverage = timestamp(mapping(mapping(run.get("daily_quality")).get("coverage")).get("as_of_utc"))
        if coverage is None:
            raise ValueError("Missing timezone-aware coverage timestamp")
        history = mapping(read(".data/daily_quality/goal-history.json"))
        registry = mapping(read(".data/daily_quality/registry.json")).get("matches")
        native = mapping(mapping(mapping(run.get("source_stats")).get("bzzoiro")).get("v2_native"))
        receipts = native.get("lineup_evidence_receipts", [])
        if not isinstance(registry, dict) or not isinstance(receipts, list):
            raise ValueError("Expected registry and lineup receipt exports")
        result = review_rows(receipts, registry, history, coverage)
        return {"as_of_utc": coverage.isoformat(), "detail_attempts": native.get("detail_attempts"), **result}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    args = parser.parse_args()
    print(json.dumps(review_archive(args.archive), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
