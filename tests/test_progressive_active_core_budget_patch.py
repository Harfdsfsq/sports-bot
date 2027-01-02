from __future__ import annotations

import json
from pathlib import Path


def test_progressive_active_core_excludes_zero_budget_sportlogic(tmp_path, monkeypatch):
    from app.services import progressive_active_core_budget_patch as patch

    # In this case the zero grant, not leaked global disabled flags, is the reason.
    for key in ('ENABLE_SPORTLOGIC', 'SPORTLOGIC_ENABLED', 'ENABLE_BZZOIRO', 'BZZOIRO_ENABLED', 'ENABLE_ODDS_API_IO', 'ODDS_API_IO_ENABLED'):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path
    export = root / ".data" / "exports"
    export.mkdir(parents=True)
    (export / "latest-per-run-api-quota-contract.json").write_text(
        json.dumps({"per_run_grants": {"odds_api_io": 200, "bzzoiro": 100, "sportlogic": 0, "sstats": 100}}),
        encoding="utf-8",
    )
    (export / "latest-progressive-coverage-plan.json").write_text(
        json.dumps({"contract": {"core_odds_providers": ["bzzoiro", "odds_api_io", "sportlogic"], "core_context_providers": ["bzzoiro", "sstats"]}, "diagnostics": {}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(patch, "ROOT", root)
    monkeypatch.setattr(patch, "EXPORT_DIR", export)
    monkeypatch.setattr(patch, "PLAN_PATH", export / "latest-progressive-coverage-plan.json")
    monkeypatch.setattr(patch, "CONTRACT_PATH", export / "latest-per-run-api-quota-contract.json")
    monkeypatch.setattr(patch, "REPORT_PATH", export / "latest-progressive-active-core-budget-patch.json")

    result = patch.patch_plan_file()
    plan = json.loads((export / "latest-progressive-coverage-plan.json").read_text(encoding="utf-8"))

    assert result["status"] == "applied"
    assert plan["contract"]["core_odds_providers"] == ["bzzoiro", "odds_api_io"]
    assert any(row["provider"] == "sportlogic" and row["reason"] == "zero_budget" for row in plan["contract"]["excluded_core_providers"])

    # Explicitly disabled state takes precedence even if an old quota artifact grants requests.
    monkeypatch.setenv('SPORTLOGIC_ENABLED', 'false')
    (export / 'latest-per-run-api-quota-contract.json').write_text(json.dumps({'per_run_grants': {'odds_api_io': 200, 'bzzoiro': 100, 'sportlogic': 30, 'sstats': 100}}))
    patch.patch_plan_file()
    plan = json.loads((export / 'latest-progressive-coverage-plan.json').read_text())
    assert 'sportlogic' not in plan['contract']['core_odds_providers']
    assert any(row['provider'] == 'sportlogic' and row['reason'] == 'disabled' for row in plan['contract']['excluded_core_providers'])
