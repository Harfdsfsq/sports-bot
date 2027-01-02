"""Report fixture-only probes without modifying the sporting-context index.

A fixture identity, even when exact, is not proof of team form, standings,
statistics, or another independent context source.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path('.').resolve()
EXPORT = ROOT / '.data' / 'exports'
PROBE = EXPORT / 'latest-targeted-secondary-provider-probe.json'
INDEX = EXPORT / 'latest-context-source-index.json'
OUT = EXPORT / 'latest-targeted-secondary-context-merge.json'

ALLOWED_CONTEXT_PROVIDERS = {'highlightly', 'api_football', 'allsportsapi'}


def load_json(path: Path, default: Any = None) -> Any:
    try:
        if path.exists() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default
    return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def normalize_sources(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip().lower() for x in value if str(x).strip()]
    if isinstance(value, set):
        return sorted(str(x).strip().lower() for x in value if str(x).strip())
    if isinstance(value, tuple):
        return [str(x).strip().lower() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip().lower()]
    return []


def index_by_match(index: dict[str, Any]) -> dict[str, list[str]]:
    raw = index.get('by_match') or index.get('matches') or {}
    out: dict[str, list[str]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                sources = value.get('sources') or value.get('context_sources') or value.get('providers') or []
            else:
                sources = value
            out[str(key)] = normalize_sources(sources)
    return out


def source_counts(by_match: dict[str, list[str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for sources in by_match.values():
        for source in set(normalize_sources(sources)):
            counts[source] = counts.get(source, 0) + 1
    return dict(sorted(counts.items()))


def fixture_observation_count(probe: dict[str, Any]) -> int:
    providers = probe.get('providers')
    if not isinstance(providers, dict):
        return 0
    return sum(
        sum(isinstance(row, dict) for row in payload.get(field, []))
        for provider, payload in providers.items()
        if provider in ALLOWED_CONTEXT_PROVIDERS and isinstance(payload, dict)
        for field in ('matched_contexts', 'matched_fixtures')
        if isinstance(payload.get(field), list)
    )


def main() -> int:
    probe = load_json(PROBE, {})
    index = load_json(INDEX, {})
    if not isinstance(index, dict):
        index = {}
    by = index_by_match(index)
    current_2plus = sum(1 for sources in by.values() if len(set(sources)) >= 2)
    report = {
        'status': 'diagnostic_only',
        'created_at_utc': datetime.now(UTC).isoformat(),
        'probe_status': probe.get('status') if isinstance(probe, dict) else None,
        'fixture_observations_not_context': fixture_observation_count(probe) if isinstance(probe, dict) else 0,
        'additions': 0,
        'bridge_additions': 0,
        'matches_touched': 0,
        'matches_touched_sample': [],
        'context_2plus_before': current_2plus,
        'context_2plus_after': current_2plus,
        'source_counts': source_counts(by),
        'index_modified': False,
        'reason': 'fixture_identity_is_not_sporting_context',
    }
    write_json(OUT, report)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
