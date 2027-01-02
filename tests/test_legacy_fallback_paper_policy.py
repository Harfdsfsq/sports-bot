from __future__ import annotations

import json

import pytest

from scripts import apply_provider_request_budget as budget
from scripts import publish_controlled_fallback as fallback


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", ""])
@pytest.mark.parametrize("toggle", [None, "true", "invalid"])
def test_budget_dry_run_never_relaxes_timing_or_enables_delivery(monkeypatch, event, toggle):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.delenv("HARIZON_MANUAL_DRY_RUN", raising=False)
    monkeypatch.delenv("RUN_MODE", raising=False)
    monkeypatch.setenv("MIN_KICKOFF_LEAD_MINUTES", "45")
    if toggle is None:
        monkeypatch.delenv("PUBLISH_DRY_RUN", raising=False)
    else:
        monkeypatch.setenv("PUBLISH_DRY_RUN", toggle)
    env = budget.final_market_integrity_env()
    assert env["PUBLISH_DRY_RUN"] == "true"
    assert env["MIN_KICKOFF_LEAD_MINUTES"] == "45"
    for key in ("CONTROLLED_FALLBACK_SEND_TELEGRAM", "CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT",
                "EMERGENCY_MIN_KICKOFF_LEAD_ENABLED", "FORCE_RELAXED_MIN_KICKOFF_LEAD_ENABLED",
                "MANUAL_LATE_MODE_ENABLED"):
        assert env[key] == "false"
    assert budget.market_integrity_check(env, "test")["status"] == "ok"


def test_old_provider_policy_cannot_reactivate_retired_sportlogic(monkeypatch):
    monkeypatch.setenv("SPORTLOGIC_API_KEY", "dummy")
    env, decisions, _ = budget.compute({
        "version": "old",
        "providers": {"sportlogic": {"grant": 40, "secret_env_keys": ["SPORTLOGIC_API_KEY"],
                                     "env": {"SPORTLOGIC_ENABLED": "true", "SPORTLOGIC_PER_RUN_MAX": "40"}}},
    })
    assert decisions[0]["status"] == "removed"
    assert decisions[0]["grant"] == 0
    assert env["SPORTLOGIC_ENABLED"] == "false"
    assert env["SPORTLOGIC_PER_RUN_MAX"] == env["SPORTLOGIC_REQUEST_BUDGET_GRANTED"] == "0"


@pytest.mark.parametrize("overrides", [
    {"PUBLISH_DRY_RUN": "true"},
    {"CONTROLLED_FALLBACK_DRY_RUN": "true"},
    {"CONTROLLED_FALLBACK_SEND_TELEGRAM": "false"},
    {"CONTROLLED_FALLBACK_TELEGRAM_ENABLED": "false"},
    {"HARIZON_MANUAL_DRY_RUN": "true"},
    {"RUN_MODE": "dry_run"},
    {"PUBLISH_DRY_RUN": None},
    {"CONTROLLED_FALLBACK_DRY_RUN": None},
])
def test_fallback_does_not_send_no_pick_or_direct_message_when_not_explicitly_live(
    monkeypatch, tmp_path, overrides,
):
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "PUBLISH_DRY_RUN": "false",
        "CONTROLLED_FALLBACK_DRY_RUN": "false",
        "CONTROLLED_FALLBACK_SEND_TELEGRAM": "true",
        "CONTROLLED_FALLBACK_TELEGRAM_ENABLED": "true",
        "CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT": "true",
        "CONTROLLED_FALLBACK_ENABLED": "true",
        "HARIZON_MANUAL_DRY_RUN": "false",
        "RUN_MODE": "normal",
    }.items():
        monkeypatch.setenv(key, value)
    for key, value in overrides.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("TELEGRAM_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    monkeypatch.setattr(fallback.request, "urlopen", lambda *a, **k: pytest.fail("unexpected HTTP call"))
    assert fallback.send_telegram("local test") == (False, "dry_run_or_delivery_disabled")
    monkeypatch.setattr(fallback, "send_telegram", lambda *a: pytest.fail("unexpected send attempt"))
    monkeypatch.setattr(fallback, "already_has_picks", lambda: False)
    monkeypatch.setattr(fallback, "load_candidate_pool", lambda: ([], {}))
    monkeypatch.setattr(fallback, "load_sent_index", lambda: {})
    assert fallback.main() == 0
    payload = json.loads((tmp_path / ".data/exports/latest-controlled-fallback-report.json").read_text())
    assert payload["dry_run"] is True
    assert payload["published"] is False
    assert not payload.get("no_pick_report_sent")
