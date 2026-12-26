"""Expose data health separately from statistically established betting readiness."""

from __future__ import annotations


def _count(value) -> int | None:
    """Missing or invalid measurements are not observed zeros."""
    if type(value) is int and value >= 0:
        return value
    return None


def _request_issues(providers):
    """Keep partial HTTP failures visible without labelling them total outages."""
    issues = {}
    for name, stats in providers.items():
        if not isinstance(stats, dict) or stats.get("enabled") is False:
            continue
        errors = _count(stats.get("response_errors")) or 0
        nested = stats.get("v2_native")
        nested = nested if isinstance(nested, dict) else {}
        # Some providers include native-request errors in the top-level count;
        # preserve both levels rather than risk adding them twice.
        native_errors = _count(nested.get("errors")) or 0
        statuses = stats.get("http_statuses")
        statuses = statuses if isinstance(statuses, list) else []
        error_statuses = {s for s in statuses if type(s) is int and 400 <= s <= 599}
        blocked_status = nested.get("blocked_status")
        if type(blocked_status) is int and 400 <= blocked_status <= 599:
            error_statuses.add(blocked_status)
        if errors or native_errors or error_statuses:
            issues[name] = {
                "response_errors": errors,
                "native_response_errors": native_errors,
                "http_error_statuses": sorted(error_statuses),
                "requests": _count(stats.get("requests")),
                "cached_matches": _count(stats.get("cached_matches")),
            }
    return issues


def assess(summary, coverage, *, coverage_scope: str = "unspecified"):
    providers = summary.get("source_stats") or {}
    failures = {
        name: stats["runtime_error"]
        for name, stats in providers.items()
        if isinstance(stats, dict) and stats.get("runtime_error")
    }
    request_issues = _request_issues(providers)
    trial = summary.get("totals_trial") or {}
    validation = summary.get("prospective_validation") or {}
    near = _count(coverage.get("near"))
    ready = _count(coverage.get("near_ready"))
    blockers = []
    if coverage.get("near_runtime_identity_quarantined", 0):
        blockers.append("conflicting_fixture_times")
    shared_identity = (_count(coverage.get("near_shared_provider_id_cards")) or 0) > 0
    if shared_identity:
        blockers.append("unresolved_shared_provider_ids")
    if failures:
        blockers.append("provider_deadline_or_runtime_error")
    if near is None or ready is None or ready > near:
        data_status = "unmeasured"
        blockers.append("invalid_coverage_counters")
    elif near == 0:
        data_status = "no_active_window"
        blockers.append("no_active_window")
    elif ready / near < 0.9:
        data_status = "degraded"
        blockers.append("joint_coverage_below_90_percent")
    else:
        data_status = "degraded" if failures or request_issues or shared_identity else "available"
    if trial.get("settled", 0) and (trial.get("paper_roi_pct") or 0) <= 0:
        blockers.append("native_paper_model_not_profitable")
    if not validation.get("live_ready"):
        blockers.append("independent_forward_validation_incomplete")
    return {
        "data_status": data_status,
        "betting_status": "review_validated_report" if not blockers else "paper_only",
        "near": near,
        "near_ready": ready,
        "coverage_scope": coverage_scope,
        "coverage_as_of_utc": coverage.get("as_of_utc"),
        "provider_failures": failures,
        "provider_request_issues": request_issues,
        "native_paper": {k: trial.get(k) for k in ("tracked", "settled", "paper_roi_pct", "brier", "market_brier")},
        "forward": {k: validation.get(k) for k in ("status", "cohort", "metrics", "live_ready")},
        "blockers": blockers,
        "automatic_live_promotion": False,
        "collection_schedule": "existing_workflow_unchanged",
    }
