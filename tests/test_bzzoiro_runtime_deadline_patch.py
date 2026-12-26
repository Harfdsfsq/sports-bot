from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

from app.providers import bzzoiro_v2
from app.services import bzzoiro_runtime_deadline_patch


def test_provider_coroutine_deadline_returns_control(monkeypatch) -> None:
    class FakeProvider:
        async def fetch_context(self, matches):
            await asyncio.sleep(1.0)
            return {"unexpected": True}, {}, {}

    monkeypatch.setattr(bzzoiro_v2, "BzzoiroContextProvider", FakeProvider)
    monkeypatch.setattr(bzzoiro_runtime_deadline_patch, "_deadline_seconds", lambda: 0.01)
    monkeypatch.setattr(bzzoiro_runtime_deadline_patch, "os", SimpleNamespace(environ=dict(os.environ), getenv=os.getenv))
    monkeypatch.setattr(bzzoiro_runtime_deadline_patch, "_write", lambda payload: None)

    result = bzzoiro_runtime_deadline_patch.install()
    contexts, stats, preview = asyncio.run(FakeProvider().fetch_context([]))

    assert result["status"] == "installed"
    assert contexts == {}
    assert stats["budget_exhausted"] is True
    assert stats["hard_budget_stop_reason"] == "provider_coroutine_deadline_exhausted"
    assert preview["deadline_exhausted"] is True


def test_runtime_policy_preserves_lower_deployment_caps(monkeypatch) -> None:
    for key, value in {
        "BZZOIRO_RUNTIME_HARD_REQUEST_CAP": "0",
        "BZZOIRO_RUNTIME_HARD_SECONDS": "75",
        "BZZOIRO_RUNTIME_DETAIL_MATCH_LIMIT": "24",
        "BZZOIRO_RUNTIME_COMPARISON_MATCH_LIMIT": "12",
        "BZZOIRO_RUNTIME_HTTP_TIMEOUT_SECONDS": "5",
        "BZZOIRO_RUNTIME_ABSOLUTE_MAX_REQUESTS": "9999",
    }.items():
        monkeypatch.setenv(key, value)
    policy = bzzoiro_runtime_deadline_patch._effective_policy()
    assert policy["BZZOIRO_RUNTIME_HARD_REQUEST_CAP"] == "0"
    assert policy["BZZOIRO_RUNTIME_HARD_SECONDS"] == "75"
    assert policy["BZZOIRO_RUNTIME_DETAIL_MATCH_LIMIT"] == "24"
    assert policy["BZZOIRO_RUNTIME_COMPARISON_MATCH_LIMIT"] == "12"
    assert policy["BZZOIRO_RUNTIME_HTTP_TIMEOUT_SECONDS"] == "5"
    assert int(policy["BZZOIRO_RUNTIME_ABSOLUTE_MAX_REQUESTS"]) <= 140
    monkeypatch.setenv("BZZOIRO_RUNTIME_PROVIDER_DEADLINE_SECONDS", "5")
    assert bzzoiro_runtime_deadline_patch._deadline_seconds() == 5


def test_zero_legacy_budget_denies_even_first_request(monkeypatch):
    from app.services import bzzoiro_runtime_budget_patch as budget

    monkeypatch.setenv("BZZOIRO_RUNTIME_HARD_REQUEST_CAP", "0")
    monkeypatch.setenv("BZZOIRO_RUNTIME_ABSOLUTE_MAX_REQUESTS", "0")
    monkeypatch.setenv("BZZOIRO_RUNTIME_HARD_SECONDS", "30")
    monkeypatch.setenv("BZZOIRO_RUNTIME_ABSOLUTE_MAX_SECONDS", "30")
    monkeypatch.setenv("BZZOIRO_RUNTIME_DETAIL_MATCH_LIMIT", "0")
    monkeypatch.setenv("BZZOIRO_RUNTIME_ABSOLUTE_DETAIL_MATCH_LIMIT", "0")
    monkeypatch.setattr(budget, "_STATE", {"requests_claimed": 0, "requests_denied": 0})
    assert budget._detail_match_limit() == 0
    assert budget._claim("/events/") == (False, "request_budget_exhausted")
    assert budget.snapshot()["requests_claimed"] == 0


def test_explicit_provider_grant_caps_legacy_budget(monkeypatch):
    from app.services import bzzoiro_runtime_budget_patch as budget

    monkeypatch.setenv("BZZOIRO_RUNTIME_HARD_REQUEST_CAP", "96")
    monkeypatch.setenv("BZZOIRO_RUNTIME_ABSOLUTE_MAX_REQUESTS", "140")
    monkeypatch.setenv("BZZOIRO_REQUEST_BUDGET_GRANTED", "0")
    assert budget._request_cap() == 0
    monkeypatch.setenv("BZZOIRO_REQUEST_BUDGET_GRANTED", "5")
    assert budget._request_cap() == 5
    monkeypatch.setenv("BZZOIRO_REQUEST_BUDGET_GRANTED", "invalid")
    assert budget._request_cap() == 0
