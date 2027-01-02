from __future__ import annotations

import json
from pathlib import Path

from scripts import apply_ab_tier_bookmaker_contract as contract


def test_ab_tier_contract_keeps_b_paper_only(monkeypatch, tmp_path) -> None:
    env_file = tmp_path / "github_env"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ENV", str(env_file))
    # Capture environment writes so this legacy test cannot contaminate the native suite.
    monkeypatch.setattr(contract.os, "environ", dict(contract.os.environ))
    assert contract.main() == 0
    exported = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
    assert exported["PUBLISH_ALLOW_B_TIER"] == "true"  # ranking/observation, not a send flag
    for key in ("CONTROLLED_FALLBACK_TELEGRAM_ALLOW_TIER_B", "CONTROLLED_FALLBACK_TIER_B_PUBLISH_ENABLED",
                "CONTROLLED_FALLBACK_SEND_TELEGRAM", "CONTROLLED_FALLBACK_TELEGRAM_ENABLED",
                "CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT", "CONTROLLED_FALLBACK_TIER_B_WEIGHTED_SINGLE_LINE_ENABLED"):
        assert exported[key] == "false"
    assert exported["CONTROLLED_FALLBACK_DRY_RUN"] == "true"
    for tier in ("A", "B"):
        for category in ("ODDS_SOURCES", "BOOKS", "CONTEXT_SOURCES"):
            assert exported[f"CONTROLLED_FALLBACK_TIER_{tier}_MIN_{category}"] == "2"
    assert exported["CONTROLLED_FALLBACK_REQUIRE_2_ODDS_SOURCES_FOR_TELEGRAM"] == "true"
    payload = json.loads(Path(".data/exports/latest-ab-tier-bookmaker-contract-policy.json").read_text())
    assert payload["contract"]["B"]["mode"] == "paper_only"
    assert payload["contract"]["legacy_fallback_delivery"] == "disabled"
    assert "value" in payload["contract"]["guards_unchanged"]
    assert "line_movement" in payload["contract"]["guards_unchanged"]
