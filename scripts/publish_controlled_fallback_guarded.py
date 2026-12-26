"""Compatibility entry point for legacy paper-only diagnostics.

The v18-v20 mutation/enrichment chain changed provider budgets, fabricated
context and allowed weak evidence to become publication candidates. Keep the
entry point for callers, but run only the base read/local paper evaluator.
The native daily runner owns real-time data and publication eligibility.
"""
from __future__ import annotations

import os

from scripts import publish_controlled_fallback as base

PAPER_ENV = {
    "PUBLISH_DRY_RUN": "true",
    "CONTROLLED_FALLBACK_DRY_RUN": "true",
    "CONTROLLED_FALLBACK_SEND_TELEGRAM": "false",
    "CONTROLLED_FALLBACK_TELEGRAM_ENABLED": "false",
    "CONTROLLED_FALLBACK_SEND_NO_PICK_REPORT": "false",
    "CONTROLLED_FALLBACK_TELEGRAM_ALLOW_TIER_B": "false",
    "CONTROLLED_FALLBACK_REQUIRE_2_ODDS_SOURCES_FOR_TELEGRAM": "true",
    "CONTROLLED_FALLBACK_REQUIRE_2_CONTEXT_SOURCES_FOR_TELEGRAM": "true",
}


def main() -> int:
    previous = {key: os.environ.get(key) for key in PAPER_ENV}
    os.environ.update(PAPER_ENV)
    try:
        return int(base.main() or 0)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    raise SystemExit(main())
