"""Count exact reviewed fixture scope evidence on existing SStats detail responses.

This diagnostic neither changes the result matcher nor establishes a settlement.
Only explicit pre-kickoff review receipts and ordered, country-bound raw event
identities can qualify. No raw labels, IDs, scores or payloads are exported.
"""
from datetime import datetime

from app.services.fixture_identity import squad_identity
from app.services.reviewed_fixture_aliases import rules
from app.utils import canonicalize_team_name


def _object(value):
    return value if isinstance(value, dict) else {}


def _positive_id(value):
    if type(value) is int:
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return value if value[0] != "0" else None
    return None


def _aware(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None and dt.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _label_in_scope(value, allowed):
    return isinstance(value, str) and bool(value.strip()) and isinstance(allowed, list) and any(
        isinstance(name, str) and name.strip()
        and squad_identity(value) == squad_identity(name)
        and canonicalize_team_name(value) == canonicalize_team_name(name)
        for name in allowed
    )


def reviewed_result_scope_counts(raw_event, normalized_final, forecasts, requested_id):
    """Report a strict subset of existing targets with matching review evidence."""
    counts = dict(target_rows=len(forecasts), unique_review_scope=False,
                  raw_event_matches_review=False, target_rows_matching_review=0,
                  normalized_final_rows_matching_review=0)
    sid = _positive_id(requested_id)
    raw = _object(raw_event)
    if sid is None or _positive_id(raw.get("id")) != sid:
        return counts
    candidates = []
    for rule in rules():
        review = _object(rule.get("review"))
        scope = _object(rule.get("fixture_scope"))
        if scope and _positive_id(_object(review.get("provider_ids")).get("sstats")) == sid:
            candidates.append((rule, scope, review))
    if len(candidates) != 1:
        return counts
    counts["unique_review_scope"] = True
    rule, scope, review = candidates[0]
    kickoff = _aware(scope.get("kickoff_utc"))
    seen = _aware(review.get("pari_observed_at_utc"))
    home = _object(raw.get("homeTeam"))
    away = _object(raw.get("awayTeam"))
    league = _object(_object(raw.get("season")).get("league"))
    ids = _object(review.get("sstats_team_ids"))
    country = rule.get("country")
    league_names = rule.get("league_names")
    qualified = rule.get("country_qualified_leagues")
    if not (
        kickoff and seen and seen < kickoff and _aware(raw.get("date")) == kickoff
        and isinstance(country, str) and country
        and isinstance(league_names, list) and isinstance(qualified, list)
        and league.get("name") in league_names
        and all(_object(node.get("country")).get("code") == country for node in (home, away, league))
        and all(_positive_id(team.get("id")) is not None
                and _positive_id(team.get("id")) == _positive_id(ids.get(side))
                and _label_in_scope(team.get("name"), scope.get(side + "_names"))
                for side, team in (("home", home), ("away", away)))
    ):
        return counts
    counts["raw_event_matches_review"] = True
    normalized = _object(normalized_final)
    normalized_matches = bool(
        _aware(normalized.get("kickoff")) == kickoff
        and all(_label_in_scope(normalized.get(side), scope.get(side + "_names")) for side in ("home", "away"))
    )
    for forecast in forecasts:
        f = _object(forecast)
        created = _aware(f.get("created_at"))
        if (
            _positive_id(_object(f.get("source_ids")).get("sstats")) == sid
            and _aware(f.get("kickoff")) == kickoff
            and created is not None and seen <= created < kickoff
            and f.get("competition_name") in qualified
            and all(_label_in_scope(f.get(side), scope.get(side + "_names")) for side in ("home", "away"))
        ):
            counts["target_rows_matching_review"] += 1
            counts["normalized_final_rows_matching_review"] += int(normalized_matches)
    return counts
