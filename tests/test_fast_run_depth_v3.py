from pathlib import Path


def test_retired_fast_workflow_inherits_canonical_profile_and_dual_account_budget() -> None:
    import yaml

    wrapper = yaml.load(Path('.github/workflows/run-bot-fast.yml').read_text(), Loader=yaml.BaseLoader)
    assert wrapper['jobs']['daily']['uses'] == './.github/workflows/run-bot-rules.yml'
    canonical = yaml.load(Path('.github/workflows/run-bot-rules.yml').read_text(), Loader=yaml.BaseLoader)
    assert canonical['on']['workflow_call']['inputs']['dry_run']['default'] == 'true'
    steps = canonical['jobs']['run']['steps']
    names = [step.get('name') for step in steps]
    assert names.index('Prepare isolated run') < names.index('Restore shared API budgets for dry and live runs') < names.index('Run daily quality pipeline')
    assert any('config/daily_quality.env' in step.get('run', '') for step in steps)
    profile = dict(line.split('=', 1) for line in Path('config/daily_quality.env').read_text().splitlines() if line and not line.startswith('#'))
    assert profile['LEGACY_RUNTIME_EXTENSIONS_ENABLED'] == 'false'
    assert profile['API_BUDGET_ENABLED'] == 'true'
    assert int(profile['ODDS_API_IO_ACCOUNT1_PER_RUN_MAX']) <= 100
    assert int(profile['ODDS_API_IO_ACCOUNT2_PER_RUN_MAX']) <= 100
    assert profile['DAY_INVENTORY_MAX_MATCHES'] == '300'


def test_fast_budget_writes_sourceable_env_file() -> None:
    text = Path('scripts/apply_fast_run_budget.py').read_text(encoding='utf-8')
    assert 'latest-fast-run-env.sh' in text
    assert "'PUBLISH_WINDOW_HOURS': str(window_hours)" in text
    assert "'ODDS_API_IO_BOOKMAKERS_ACCOUNT2': 'Betfair Exchange,Sbobet'" in text
    assert 'balanced_depth_v3_uses_24h_window_and_dual_account_bookmakers' in text
