from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app.services.runtime_preflight import SAFE_RUNTIME_DEFAULTS, setdefault_env


def test_setdefault_env_does_not_clobber_existing_values(monkeypatch):
    monkeypatch.setenv("MIN_SOURCES_PUBLISH", "3")
    monkeypatch.delenv("PUBLISH_MIN_CONTEXT_SOURCES", raising=False)
    applied = setdefault_env({key: SAFE_RUNTIME_DEFAULTS[key] for key in (
        "MIN_SOURCES_PUBLISH", "PUBLISH_MIN_CONTEXT_SOURCES",
    )})
    assert applied == 1
    assert os.getenv("MIN_SOURCES_PUBLISH") == "3"
    assert os.getenv("PUBLISH_MIN_CONTEXT_SOURCES") == "2"


def test_preflight_defaults_keep_strict_global_guards_with_legacy_ab_fields():
    # The legacy B-tier fields remain as compatibility settings. They must not
    # reduce the global requirements for two independent sources/contexts.
    assert SAFE_RUNTIME_DEFAULTS["MIN_BOOKS_PUBLISH"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["MIN_SOURCES_PUBLISH"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_MIN_ODDS_SOURCES"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_MIN_CONTEXT_SOURCES"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_TIER_A_MIN_ODDS_SOURCES"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_TIER_A_MIN_CONTEXT_SOURCES"] == "2"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_TIER_B_MIN_ODDS_SOURCES"] == "1"
    assert SAFE_RUNTIME_DEFAULTS["PUBLISH_TIER_B_MIN_CONTEXT_SOURCES"] == "1"
    assert SAFE_RUNTIME_DEFAULTS["CONTROLLED_FALLBACK_REQUIRE_2_ODDS_SOURCES_FOR_TELEGRAM"] == "true"
    assert SAFE_RUNTIME_DEFAULTS["CONTROLLED_FALLBACK_REQUIRE_2_CONTEXT_SOURCES_FOR_TELEGRAM"] == "true"
    assert SAFE_RUNTIME_DEFAULTS["CONTROLLED_FALLBACK_REQUIRE_INDEPENDENT_SOURCES"] == "true"
    assert SAFE_RUNTIME_DEFAULTS["FORCE_PUBLISH_WHEN_EMPTY_ENABLED"] == "false"
    assert SAFE_RUNTIME_DEFAULTS["FINAL_ENRICHMENT_FALLBACK_NEAREST_MATCH_LIMIT"] == "0"


def test_preflight_can_run_without_legacy_extensions_or_discovery(tmp_path):
    # Earlier integration tests intentionally install process-wide wrappers.
    # Exercise unwrapped startup in a new interpreter, just as a new CLI run does.
    repo = Path(__file__).resolve().parents[1]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(repo),
        "APP_TIMEZONE": "Europe/Moscow",
        "LEGACY_RUNTIME_EXTENSIONS_ENABLED": "false",
        "RUNBOT_DISCOVERY_FIRST_PREPARE_ENABLED": "false",
    }
    proc = subprocess.run(
        [sys.executable, "-c", """
from app.services.runtime_preflight import RuntimePreflight
from unittest.mock import patch

with patch('scripts.runbot_discovery_first_prepare.main', side_effect=AssertionError('discovery ran')) as discovery, \
     patch.object(RuntimePreflight, '_run_installer', side_effect=AssertionError('legacy hook ran')) as installer:
    report = RuntimePreflight(export_dir='exports').run_before_prediction(stage='test')
    assert report.discovery_first == {'enabled': False, 'reason': 'disabled'}
    assert report.legacy_extensions == {'enabled': False, 'reason': 'disabled'}
    discovery.assert_not_called()
    installer.assert_not_called()
"""], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads((tmp_path / "exports/latest-runtime-preflight.json").read_text(encoding="utf-8"))
    assert payload["stage"] == "test"
    assert payload["safe_defaults_applied"] >= 0
    assert payload["legacy_extensions"] == {"enabled": False, "reason": "disabled"}
