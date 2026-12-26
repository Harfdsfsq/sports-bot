from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path


def test_inventory_priority_ignores_stale_debug_timestamp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".logs").mkdir()
    (tmp_path / ".logs" / "debug-last-run.json").write_text(
        json.dumps({"summary": {"current_time_utc": "2026-04-26T22:32:01+00:00"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HARIZON_RUN_NOW_UTC", "2026-05-22T15:11:00+00:00")

    mod = importlib.import_module("scripts.update_day_inventory_priority_and_line_state")
    now = mod.now_utc_from_debug()

    assert now == datetime(2026, 5, 22, 15, 11, tzinfo=UTC)


def test_inventory_priority_recomputes_near_kickoff_minutes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARIZON_RUN_NOW_UTC", "2026-05-22T15:11:00+00:00")
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-22")
    (tmp_path / ".data" / "day_inventory").mkdir(parents=True)
    inv = {
        "date_local": "2026-05-22",
        "matches": [
            {
                "match_key": "soccer|qarabag|sumqayit|2026-05-22",
                "home_team": "Sumqayit FK",
                "away_team": "Qarabag FK",
                "league_name": "Azerbaijan - Premier League",
                "kickoff_utc": "2026-05-22T15:30:00+00:00",
                "coverage": {"odds": True, "context": False},
                "refresh": {"last_odds_refresh_utc": None},
            }
        ],
    }
    (tmp_path / ".data" / "day_inventory" / "2026-05-22.json").write_text(json.dumps(inv), encoding="utf-8")

    mod = importlib.import_module("scripts.update_day_inventory_priority_and_line_state")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "EXPORT_DIR", tmp_path / ".data" / "exports")
    monkeypatch.setattr(mod, "DAY_INV_DIR", tmp_path / ".data" / "day_inventory")
    monkeypatch.setattr(mod, "LINE_HISTORY_DIR", tmp_path / ".data" / "line_history")
    monkeypatch.setattr(mod, "OUT_PATH", mod.EXPORT_DIR / "latest-day-inventory-priority-and-line-state.json")
    monkeypatch.setattr(mod, "REFRESH_PLAN_PATH", mod.EXPORT_DIR / "latest-day-inventory-refresh-plan.json")
    monkeypatch.setattr(mod, "LINE_GUARD_REPORT_PATH", mod.EXPORT_DIR / "latest-line-movement-guard-report.json")
    report = mod.update_inventory_priority("2026-05-22", mod.now_utc_from_debug())
    out = json.loads((tmp_path / ".data" / "day_inventory" / "2026-05-22.json").read_text(encoding="utf-8"))
    row = out["matches"][0]

    assert row["minutes_to_kickoff"] == 19.0
    assert row["pre_kickoff_status"] == "too_soon"
    assert report["top_priority_matches"][0]["minutes_to_kickoff"] == 19.0


def _workflow(name):
    import yaml

    return yaml.load(Path('.github/workflows', name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def test_workflow_uses_native_daily_pipeline_not_legacy_fallback():
    wrapper = _workflow('run-bot.yml')
    job = wrapper['jobs']['daily']
    assert job['uses'] == './.github/workflows/run-bot-rules.yml'
    assert job['with']['dry_run'] == '${{ inputs.dry_run }}'
    assert job['with']['price_watch_only'] == '${{ inputs.price_watch_only }}'
    canonical = _workflow('run-bot-rules.yml')
    steps = canonical['jobs']['run']['steps']
    script = next(step['run'] for step in steps if step.get('name') == 'Run daily quality pipeline')
    assert 'unset TELEGRAM_BOT_TOKEN TELEGRAM_TOKEN TELEGRAM_CHAT_ID' in script
    assert 'run_daily_quality_pipeline.py' in script
    assert 'run_daily_price_watch.py' in script
    assert all('publish_controlled_fallback' not in step.get('run', '') for step in steps)
    profile = dict(line.split('=', 1) for line in Path('config/daily_quality.env').read_text().splitlines() if line and not line.startswith('#'))
    assert profile['CONTROLLED_FALLBACK_ENABLED'] == 'false'
    assert profile['FORCE_PUBLISH_WHEN_EMPTY_ENABLED'] == 'false'
    assert profile['DAILY_LIVE_A_ONLY'] == 'true'
    assert profile['LEGACY_RUNTIME_EXTENSIONS_ENABLED'] == 'false'


def test_run_bot_backfills_inventory_after_dependencies():
    canonical = _workflow('run-bot-rules.yml')
    steps = canonical['jobs']['run']['steps']
    names = [step.get('name') for step in steps]
    assert names.index('Install dependencies') < names.index('Restore shared API budgets for dry and live runs') < names.index('Verify critical pipeline tests') < names.index('Build or complete today\'s inventory') < names.index('Run daily quality pipeline')
    build = steps[names.index('Build or complete today\'s inventory')]
    assert 'daily_inventory_refresh_due.py' in build['run']
    assert 'build_day_inventory_core_v3.py' in build['run']
    assert build['if'] == 'inputs.price_watch_only != true'


def test_remote_cronjob_owns_regular_and_inventory_schedules():
    for workflow_name in ("run-bot.yml", "build-day-inventory.yml"):
        workflow = Path(".github/workflows", workflow_name).read_text(encoding="utf-8")
        assert "  schedule:" not in workflow
        assert "cron:" not in workflow
        assert "workflow_dispatch:" in workflow


def test_inventory_workflow_uses_core_rule_providers():
    workflow = Path(".github/workflows/build-day-inventory.yml").read_text(encoding="utf-8")
    assert 'DAY_INVENTORY_ENABLE_BZZOIRO: "true"' in workflow
    assert 'DAY_INVENTORY_ENABLE_SSTATS: "true"' in workflow
    assert 'DAY_INVENTORY_ENABLE_SPORTLOGIC: "false"' in workflow
    assert 'ENABLE_ODDS_API_IO: "true"' in workflow
    assert 'SPORTLOGIC_MAX_HTTP_REQUESTS_PER_RUN: "0"' in workflow
    assert "secrets.SPORTLOGIC_API_KEY" not in workflow


def test_run_bot_workflow_has_safe_defaults_and_propagates_pipeline_failure():
    wrapper = _workflow('run-bot.yml')
    canonical = _workflow('run-bot-rules.yml')
    assert wrapper['on']['workflow_dispatch']['inputs']['dry_run']['default'] == 'true'
    assert canonical['on']['workflow_call']['inputs']['dry_run']['default'] == 'true'
    env = canonical['jobs']['run']['env']
    assert env['PUBLICATION_PROFILE'] == 'daily_quality'
    assert env['PUBLISH_DRY_RUN'] == "${{ inputs.dry_run && 'true' || 'false' }}"
    steps = canonical['jobs']['run']['steps']
    check = next(step for step in steps if step.get('name') == 'Check pipeline and delivery')
    assert check['if'] == 'always()'
    assert check['env']['PIPELINE_OUTCOME'] == '${{ steps.pipeline.outcome }}'
    assert 'test "$PIPELINE_OUTCOME" = "success"' in check['run']
