"""Conservative, read-only diagnosis of a runner's log.

A provider warning is not a crashed runner. A historical fallback sample is
also not evidence that a traceback in the current log was recovered from.
"""
from __future__ import annotations

import re
from pathlib import Path

_TERMINAL_EXCEPTION = re.compile(r"^(?:[\w.]+(?:Error|Exception)|SystemExit|KeyboardInterrupt):\s*.*$")
_PREFLIGHT_MISSING = "AttributeError: 'RuntimePreflight' object has no attribute 'apply_phase_policy'"


def runtime_error_from_log(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    traceback = False
    last_error = ""
    for line in lines:
        # Only unprefixed traceback/terminal lines, not a warning that merely
        # quotes an exception or an asyncio message.
        if line == "Traceback (most recent call last):":
            traceback = True
            last_error = ""
        elif traceback and _TERMINAL_EXCEPTION.fullmatch(line):
            last_error = line
            traceback = False
    terminal = next((line for line in reversed(lines) if line.strip()), "")
    if last_error != terminal:
        # A handled exception followed by more runner output is not proof that
        # the run terminated. This helper never infers an exit status from it.
        last_error = ""
    if last_error == _PREFLIGHT_MISSING:
        return {"reason": "runtime_preflight_apply_phase_policy_missing", "detail": last_error}
    if last_error:
        return {"reason": "runtime_error", "detail": last_error.split(":", 1)[0]}
    # CLI usage is a diagnostic only when there is a specific usage error.
    if any(line.startswith("Usage: python -m app.cli run-once") for line in lines) and any(
        line.startswith("Error:") for line in lines
    ):
        return {"reason": "runtime_cli_usage_error", "detail": "Invalid runner command arguments"}
    return {}
