from pathlib import Path
import importlib.util


def load_probe_module():
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'probe_targeted_secondary_sources.py'
    spec = importlib.util.spec_from_file_location('probe_targeted_secondary_sources_test', path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_highlightly_nested_names_are_matched_as_fixtures_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = load_probe_module()
    t = {'home_team': 'Cork City FC', 'away_team': 'Finn Harps FC', 'kickoff_utc': '2026-05-30T00:00:00+00:00'}
    row = {'id': 42, 'homeTeam': {'name': 'Cork City FC'}, 'awayTeam': {'name': 'Finn Harps FC'}, 'date': '2026-05-30T00:00:00Z'}
    match = m.matched_fixtures([row], [t], 'highlightly')
    assert len(match) == 1
    assert match[0]['evidence_kind'] == 'fixture_only'
    assert match[0]['sporting_context_verified'] is False
    assert m.matched_contexts([row], [t], 'highlightly') == []
    for invalid in (
        {**row, 'id': None},
        {**row, 'date': '2026-05-30T00:00:00'},
        {**row, 'date': '2026-05-30T01:00:00Z'},
        {**row, 'awayTeam': {'name': 'Cork City FC'}, 'homeTeam': {'name': 'Finn Harps FC'}},
        {**row, 'homeTeam': {'name': 'Cork City Reserves'}},
    ):
        assert m.matched_fixtures([invalid], [t], 'highlightly') == []
    assert m.matched_fixtures([row, {**row, 'id': 43}], [t], 'highlightly') == []


def test_target_dates_use_local_candidate_kickoffs(monkeypatch):
    monkeypatch.setenv('APP_TIMEZONE', 'Europe/Moscow')
    m = load_probe_module()
    targets = [
        {'home_team': 'A', 'away_team': 'B', 'kickoff_utc': '2026-05-30T00:00:00+00:00'},
        {'home_team': 'C', 'away_team': 'D', 'commence_time': '2026-05-29T21:00:00+00:00'},
    ]
    assert [m.row_date(t) for t in targets] == ['2026-05-30', '2026-05-30']
    assert all(m.target_match_key(t).endswith('|2026-05-30') for t in targets)


def test_response_rows_unwraps_common_provider_payloads():
    m = load_probe_module()
    assert m.extract_rows({'data': [{'id': 1}]}) == [{'id': 1}]
    assert m.extract_rows({'response': [{'id': 2}]}) == [{'id': 2}]
    assert m.extract_rows({'result': [{'id': 3}]}) == [{'id': 3}]


def test_legacy_probe_flags_do_not_start_network(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.chdir(tmp_path)
    m = load_probe_module()
    monkeypatch.setenv('EXTERNAL_SIGNAL_PROBES_ENABLED', 'true')
    monkeypatch.delenv('SECONDARY_PROVIDER_FIXTURE_DIAGNOSTICS_ENABLED', raising=False)
    monkeypatch.setattr(m.httpx, 'AsyncClient', lambda **kw: (_ for _ in ()).throw(AssertionError('network')))
    assert asyncio.run(m.main_async()) == 0
    assert m.load_json(m.OUT)['status'] == 'disabled'
    assert not m.ProbeBudget('highlightly', 0).can()
