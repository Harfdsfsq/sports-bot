"""Read-only, digest-checked capture and evaluation of the fixed future form experiment.

Capture the compact manifest from each ordinary dry-run artifact before expiry;
pin its SHA-256 separately. Evaluate only these verified manifests with a later
verified result snapshot. The set of supplied archives is explicitly reported;
missing runs are not evidence of no receipts. No odds, stake, model or state edits.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import zipfile
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.providers.sstats import form_team_key
from app.services.sstats_played_form_experiment import SPEC
from app.utils import build_match_key
from scripts.review_feature_coverage_archive import mapping, timestamp


def digest(path: str) -> str:
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_digest(path: str, expected: str) -> None:
    if re.fullmatch(r"[a-f0-9]{64}", expected) is None or digest(path) != expected:
        raise ValueError("File does not match pinned SHA-256")


def positive(value: Any) -> bool:
    return type(value) is int and 0 < value <= 2**31 - 1


def decimal_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,20}", value) is not None


def label(value: Any) -> str:
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def integer_score(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 30


def source_times(source: dict[str, Any]) -> tuple[datetime, datetime, datetime]:
    started, as_of, created, expires = (timestamp(source.get(k)) for k in (
        "started_at_utc", "as_of_utc", "artifact_created_at_utc", "artifact_expires_at_utc"))
    if (started is None or as_of is None or created is None or expires is None
            or not started <= as_of <= created < expires
            or not decimal_id(source.get("run_id")) or not decimal_id(source.get("artifact_id"))
            or re.fullmatch(r"[a-f0-9]{64}", str(source.get("sha256"))) is None):
        raise ValueError("Unproven archive identity or timing")
    return started, as_of, created


def read_archive(path: str, *, run_id: str, artifact_id: str, sha256: str,
                 created: str, expires: str, include_history: bool = False) -> tuple[dict, dict, dict]:
    checked_digest(path, sha256)
    with zipfile.ZipFile(path, "r") as z:
        def read(name: str) -> dict[str, Any]:
            data = json.loads(z.read(name))
            if not isinstance(data, dict):
                raise ValueError("Missing archive object " + name)
            return data
        s = read(".data/exports/latest-run-summary.json")
        if s.get("dry_run") is not True:
            raise ValueError("Expected explicit dry-run archive")
        source = {
            "run_id": run_id, "artifact_id": artifact_id, "sha256": sha256,
            "started_at_utc": s.get("started_time_utc"),
            "as_of_utc": mapping(mapping(s.get("daily_quality")).get("coverage")).get("as_of_utc"),
            "artifact_created_at_utc": created, "artifact_expires_at_utc": expires,
        }
        source_times(source)
        data = read(".data/daily_quality/goal-history.json" if include_history else ".data/daily_quality/registry.json")
        return source, s, data


def sample_counts(value: Any) -> bool:
    r = mapping(value)
    keys = ("sample_rows", "rows_with_explicit_stamp", "rows_without_explicit_stamp")
    return (all(type(r.get(k)) is int and r[k] >= 0 for k in keys)
            and r["sample_rows"] > 0
            and r["rows_with_explicit_stamp"] + r["rows_without_explicit_stamp"] == r["sample_rows"])


def receipt_valid(r: dict[str, Any], source: dict[str, Any]) -> bool:
    started, as_of, created = source_times(source)
    cutoff = timestamp(SPEC["starts_at_utc"])
    observed, kickoff, stamp = (timestamp(r.get(k)) for k in (
        "recorded_at_utc", "kickoff_utc", "batch_source_stamp_utc"))
    if (cutoff is None or observed is None or kickoff is None or stamp is None
            or not cutoff <= observed or not started <= observed <= as_of
            or stamp > observed or created >= kickoff
            or kickoff - observed < timedelta(minutes=30)
            or not positive(r.get("sstats_id")) or not positive(r.get("league_id"))
            or not label(r.get("league_country")) or not label(r.get("league"))):
        return False
    h, a = mapping(r.get("home")), mapping(r.get("away"))
    if (not all(positive(t.get("id")) and label(t.get("name")) and label(t.get("country")) for t in (h, a))
            or h["id"] == a["id"] or label(h["name"]) == label(a["name"])
            or r.get("match_key") != build_match_key("soccer", h["name"], a["name"], kickoff)):
        return False
    means = mapping(r.get("means"))
    return (all(isinstance(means.get(k), list) and len(means[k]) == 2 and
                all(type(n) in (int, float) and 0 <= n <= 2**31 - 1 and math.isfinite(n) for n in means[k])
                for k in ("baseline", "strict"))
            and sample_counts(r.get("baseline_sample")) and sample_counts(r.get("strict_sample")))


def registry_binding(r: dict[str, Any], entries: list[dict[str, Any]]) -> bool:
    sid, kickoff = r["sstats_id"], timestamp(r["kickoff_utc"])
    matching = []
    for entry in entries:
        m = mapping(entry.get("match"))
        raw = mapping(mapping(m.get("metadata")).get("sstats_fixture"))
        bound = mapping(entry.get("provider_ids")).get("sstats")
        # Count conflicting raw IDs as well as registry IDs.
        if str(bound) == str(sid) or raw.get("id") == sid:
            matching.append((m, raw, bound))
    if len(matching) != 1:
        return False
    m, raw, bound = matching[0]
    league = mapping(mapping(raw.get("season")).get("league"))
    country = mapping(league.get("country"))
    if (str(bound) != str(sid) or raw.get("id") != sid or timestamp(raw.get("date")) != kickoff
            or timestamp(m.get("commence_time")) != kickoff or m.get("sport_key") != "soccer"
            or ("dateUtc" in raw and (kickoff is None or type(raw["dateUtc"]) is not int
                                      or raw["dateUtc"] != kickoff.timestamp()))
            or league.get("id") != r["league_id"] or league.get("name") != r["league"]
            or country.get("code") != r["league_country"]
            or not label(country.get("name"))
            or label(m.get("league_name")) not in {f"{label(country['name'])} - {label(league['name'])}",
                                                    f"{label(country['code'])} - {label(league['name'])}"}):
        return False
    for side in ("home", "away"):
        t = mapping(raw.get(side + "Team"))
        if (t.get("id") != r[side]["id"] or label(t.get("name")) != label(r[side]["name"])
                or mapping(t.get("country")).get("code") != r[side]["country"]
                or label(m.get(side + "_team")) != label(r[side]["name"])):
            return False
    return True


def capture(source: dict[str, Any], summary: dict[str, Any], registry: dict[str, Any]) -> dict[str, Any]:
    source_times(source)
    if summary.get("dry_run") is not True or not isinstance(registry.get("matches"), dict):
        raise ValueError("Expected dry-run registry")
    q = mapping(mapping(summary.get("source_stats")).get("sstats"))
    initial = mapping(mapping(q.get("selected_history_status_evidence")).get("initial_form"))
    preview = mapping(initial.get("played_status_preview"))
    experiment = mapping(preview.get("future_paired_means"))
    result: dict[str, Any] = {"spec": dict(SPEC), "research_only": True, "source": source,
                              "receipts": [], "excluded": {}, "status": "no_receipt_export"}
    if not experiment:
        return result
    if experiment.get("spec") != SPEC or experiment.get("research_only") is not True:
        raise ValueError("Unrecognized prospective protocol")
    rows = experiment.get("receipts")
    if not isinstance(rows, list) or type(preview.get("compared_contexts")) is not int or len(rows) > preview["compared_contexts"]:
        raise ValueError("Invalid bounded receipt export")
    if rows and (experiment.get("status") != "collecting" or preview.get("status") != "compared"):
        raise ValueError("Receipts outside comparison scope")
    counts = Counter(str(mapping(r).get("sstats_id")) for r in rows)
    exclusions: Counter[str] = Counter()
    entries = [mapping(e) for e in registry["matches"].values()]
    for row in rows:
        r = mapping(row)
        if not receipt_valid(r, source):
            exclusions["invalid_receipt_time_or_shape"] += 1
        elif counts[str(r["sstats_id"])] != 1 or not registry_binding(r, entries):
            exclusions["unproven_unique_registry_binding"] += 1
        else:
            result["receipts"].append(r)
    result.update(status=experiment.get("status"), excluded=dict(exclusions))
    return result


def signature(r: dict[str, Any]) -> tuple[str, str, str, datetime | None]:
    return (f"sstats:{r['league_id']}", form_team_key(r["home"]["name"]), form_team_key(r["away"]["name"]),
            timestamp(r["kickoff_utc"]))


def result_signature(r: dict[str, Any]) -> tuple[Any, Any, Any, datetime | None]:
    return r.get("league"), r.get("home"), r.get("away"), timestamp(r.get("kickoff"))


def first_receipts(manifests: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Counter[str]]:
    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    by_sig: dict[tuple, set[int]] = defaultdict(set)
    sources: dict[str, str] = {}
    artifacts: set[str] = set()
    digests: set[str] = set()
    counts: Counter[str] = Counter()
    for m in manifests:
        if m.get("spec") != SPEC or m.get("research_only") is not True or not isinstance(m.get("receipts"), list):
            raise ValueError("Unexpected capture manifest")
        src = mapping(m.get("source"))
        source_times(src)
        rid, sha = src["run_id"], src["sha256"]
        if rid in sources:
            if sources[rid] != sha:
                raise ValueError("Conflicting artifacts for one run")
            # Refuse duplicate run manifestations, even if they claim same digest.
            raise ValueError("Duplicate run manifest")
        if src["artifact_id"] in artifacts or sha in digests:
            raise ValueError("Repeated artifact identity or digest")
        sources[rid] = sha
        artifacts.add(src["artifact_id"])
        digests.add(sha)
        for r in m["receipts"]:
            if not isinstance(r, dict) or not receipt_valid(r, src):
                raise ValueError("Invalid previously pinned manifest receipt")
            by_id[r["sstats_id"]].append(r)
            by_sig[signature(r)].add(r["sstats_id"])
    first = []
    for candidates in by_id.values():
        sigs = {signature(r) for r in candidates}
        scopes = {(label(r["league_country"]), label(r["league"]), r["home"]["id"], r["away"]["id"],
                   label(r["home"]["country"]), label(r["away"]["country"]),
                   label(r["home"]["name"]), label(r["away"]["name"])) for r in candidates}
        if len(sigs) != 1 or len(scopes) != 1 or len(by_sig[next(iter(sigs))]) != 1:
            counts["conflicting_fixture_identity_ids"] += 1
            continue
        ordered = sorted(candidates, key=lambda r: timestamp(r["recorded_at_utc"]))
        earliest = [r for r in ordered if timestamp(r["recorded_at_utc"]) == timestamp(ordered[0]["recorded_at_utc"])]
        if any(r != earliest[0] for r in earliest):
            counts["conflicting_first_receipt_ids"] += 1
            continue
        first.append(earliest[0])
        counts["later_or_repeated_receipts"] += len(candidates) - 1
    return first, counts


def evaluate(manifests: list[dict[str, Any]], source: dict[str, Any], history: dict[str, Any]) -> dict[str, Any]:
    _, as_of, _ = source_times(source)
    if not all(isinstance(history.get(k), dict) for k in ("results", "fixture_ids")):
        raise ValueError("Expected result and fixture ID archive mappings")
    if any(source_times(mapping(m.get("source")))[1] > as_of for m in manifests):
        raise ValueError("Outcome snapshot predates supplied captures")
    first, exclusions = first_receipts(manifests)
    by_id: dict[str, list[dict]] = defaultdict(list)
    by_sig: dict[tuple, list[dict]] = defaultdict(list)
    by_ordered_time: dict[tuple, list[dict]] = defaultdict(list)
    for raw in history["results"].values():
        r = mapping(raw)
        sid = mapping(r.get("provider_ids")).get("sstats")
        if isinstance(sid, str):
            by_id[sid].append(r)
        sig = result_signature(r)
        by_sig[sig].append(r)
        by_ordered_time[sig[1:]].append(r)
    bindings: dict[tuple, list[str]] = defaultdict(list)
    for id_key, value in history["fixture_ids"].items():
        if isinstance(id_key, str) and id_key.startswith("sstats:"):
            bindings[result_signature(mapping(value))].append(id_key)
    pending: Counter[str] = Counter()
    errors: dict[str, list[tuple[float, float]]] = {"baseline": [], "strict": []}
    days = set()
    for r in first:
        sig = signature(r)
        kickoff = sig[3]
        assert kickoff is not None
        sid = str(r["sstats_id"])
        observed = timestamp(r["recorded_at_utc"])
        if kickoff >= as_of:
            pending["not_yet_played"] += 1
            continue
        ids = by_id[sid]
        if (len(ids) != 1 or len(by_sig[sig]) != 1 or ids[0] != by_sig[sig][0]
                or len(by_ordered_time[sig[1:]]) != 1
                or by_ordered_time[(sig[2], sig[1], kickoff)]):
            pending["missing_or_ambiguous_exact_result"] += 1
            continue
        v = ids[0]
        if bindings[sig] != ["sstats:" + sid] or v.get("conflict") or v.get("conflicting_sources"):
            pending["conflicting_result_or_fixture_binding"] += 1
            continue
        # The archive has one observation stamp, not per-provider stamps.
        # Mixed source rows cannot establish the SStats-specific time.
        stamp = timestamp(v.get("observed_at"))
        if (v.get("sources") != ["sstats"] or observed is None or stamp is None
                or not observed < kickoff or not kickoff + timedelta(hours=2) <= stamp <= as_of or result_signature(v) != sig
                or not all(integer_score(v.get(k)) for k in ("hg", "ag"))):
            pending["unproven_regulation_score_or_source_time"] += 1
            continue
        score = (v["hg"], v["ag"])
        for k in errors:
            deltas = [abs(float(n) - x) for n, x in zip(r["means"][k], score, strict=True)]
            errors[k].append((statistics.mean(d ** 2 for d in deltas), statistics.mean(deltas)))
        days.add(kickoff.astimezone(UTC).date().isoformat())
    resolved = len(errors["baseline"])
    assert resolved + sum(pending.values()) == len(first)
    metrics = {k: {"mean_squared_goal_error": statistics.mean(x[0] for x in values),
                   "mean_absolute_goal_error": statistics.mean(x[1] for x in values)}
               for k, values in errors.items() if values}
    return {"spec": dict(SPEC), "research_only": True, "automatic_promotion": False,
            "status": ("manual_review_only" if resolved >= int(str(SPEC["min_resolved_fixtures"]))
                       and len(days) >= int(str(SPEC["min_utc_fixture_days"])) else "collecting"),
            "scope_note": "Only supplied verified run manifests; missing runs are not zero receipts.",
            "capture_sources": [m["source"] for m in manifests], "outcome_source": source,
            "eligible": len(first), "resolved": resolved, "pending": sum(pending.values()),
            "pending_reasons": dict(pending), "excluded": dict(exclusions),
            "utc_fixture_days": len(days), "metrics": metrics}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("capture", "evaluate"))
    p.add_argument("archive")
    p.add_argument("--run-id", required=True)
    p.add_argument("--artifact-id", required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--created", required=True)
    p.add_argument("--expires", required=True)
    p.add_argument("--manifest", action="append", nargs=2, metavar=("PATH", "SHA256"), default=[])
    args = p.parse_args()
    source, summary, data = read_archive(args.archive, run_id=args.run_id, artifact_id=args.artifact_id,
                                        sha256=args.sha256, created=args.created, expires=args.expires,
                                        include_history=args.mode == "evaluate")
    if args.mode == "capture":
        result = capture(source, summary, data)
    else:
        manifests = []
        for path, expected in args.manifest:
            checked_digest(path, expected)
            manifests.append(json.loads(Path(path).read_text()))
        result = evaluate(manifests, source, data)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
