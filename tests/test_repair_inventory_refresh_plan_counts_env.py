from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


def load_module(path: Path):
    spec = importlib.util.spec_from_file_location("repair_inventory_refresh_plan_counts", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_env_helpers_are_safe(monkeypatch):
    module = load_module(Path("scripts/repair_inventory_refresh_plan_counts.py"))
    monkeypatch.delenv("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", raising=False)
    assert module.env_int("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", 360) == 360
    monkeypatch.setenv("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", "bad")
    assert module.env_int("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", 360) == 360
    monkeypatch.setenv("ALLOW_STALE_DEBUG_TIME_FOR_INVENTORY", "true")
    assert module.env_bool("ALLOW_STALE_DEBUG_TIME_FOR_INVENTORY", False) is True


def test_now_utc_from_debug_does_not_raise_without_env(tmp_path, monkeypatch):
    module = load_module(Path("scripts/repair_inventory_refresh_plan_counts.py"))
    monkeypatch.setattr(module, "ROOT", tmp_path)
    (tmp_path / ".logs").mkdir()
    now = datetime.now(UTC)
    (tmp_path / ".logs" / "debug-last-run.json").write_text(
        json.dumps({"summary": {"current_time_utc": now.isoformat()}}),
        encoding="utf-8",
    )
    monkeypatch.delenv("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", raising=False)
    monkeypatch.delenv("ALLOW_STALE_DEBUG_TIME_FOR_INVENTORY", raising=False)
    got = module.now_utc_from_debug()
    assert abs((got - now).total_seconds()) < 5


@pytest.mark.parametrize(
    ("case", "age_minutes", "allow_replay", "expected_from_debug"),
    [
        ("summary", 10, False, True),
        ("top_level", 10, False, True),
        ("summary", 30, False, True),
        ("summary", 31, False, False),
        ("summary", 1440, False, False),
        ("summary", -1, False, False),
        ("summary", -1, True, False),
        ("summary", 1440, True, True),
        ("malformed_time", 10, False, False),
        ("not_mapping", 10, False, False),
        ("absent", 10, False, False),
        ("invalid_json", 10, False, False),
    ],
)
def test_debug_clock_freshness(tmp_path, monkeypatch, case, age_minutes, allow_replay, expected_from_debug):
    module = load_module(Path("scripts/repair_inventory_refresh_plan_counts.py"))
    monkeypatch.setattr(module, "ROOT", tmp_path)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setenv("MAX_TRUSTED_ARTIFACT_NOW_AGE_MINUTES", "30")
    monkeypatch.setenv("ALLOW_STALE_DEBUG_TIME_FOR_INVENTORY", str(allow_replay).lower())
    observed = now - timedelta(minutes=age_minutes)
    payloads = {
        "summary": {"summary": {"current_time_utc": observed.isoformat()}},
        "top_level": {"summary": {"current_time_utc": "bad"}, "current_time_utc": observed.isoformat()},
        "malformed_time": {"summary": {"current_time_utc": "invalid"}},
        "not_mapping": [],
    }
    if case != "absent":
        path = tmp_path / ".logs" / "debug-last-run.json"
        path.parent.mkdir()
        content = "not json" if case == "invalid_json" else json.dumps(payloads[case])
        path.write_text(content, encoding="utf-8")
    assert module.now_utc_from_debug() == (observed if expected_from_debug else now)
