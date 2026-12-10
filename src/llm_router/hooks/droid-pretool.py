#!/usr/bin/env python3
# llm_router-hook-version: 1
"""Factory Droid PreToolUse adapter.

Droid sends Claude Code's payload shape but its own tool names (``Execute``,
``Create``, ``Task``, ``server___tool``; docs.factory.com/reference/hooks-reference,
fetched 2026-12-09). This script rewrites the names with
``hook_payload.normalize(payload, "droid")`` and then runs enforce-route.py
unchanged, with the rewritten payload on its stdin. The deny contract
(``hookSpecificOutput.permissionDecision``) is the one Droid documents, so
enforce-route's stdout is passed through untouched; this script prints nothing.
Fail-open: an unreadable payload exits 0.
"""
from __future__ import annotations

import importlib.util
import io
import json
import runpy
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _normalize(payload: dict) -> dict:
    """The payload in Claude Code's tool names. Package import first, then the
    sibling copy the installer places next to this script."""
    try:
        from llm_router.hooks import hook_payload
    except Exception:  # noqa: BLE001 -- package not importable under this interpreter
        path = _HERE / "droid_hook_payload.py"
        if not path.exists():
            path = _HERE / "hook_payload.py"
        if not path.exists():
            return payload
        spec = importlib.util.spec_from_file_location("_droid_hook_payload", path)
        if spec is None or spec.loader is None:
            return payload
        hook_payload = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_payload)
    return hook_payload.normalize(payload, "droid")


def _enforce_script() -> Path | None:
    for name in ("droid-enforce-route.py", "enforce-route.py"):
        if (_HERE / name).exists():
            return _HERE / name
    return None


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        sys.exit(0)
    if not isinstance(payload, dict):
        sys.exit(0)
    target = _enforce_script()
    if target is None:
        sys.exit(0)
    sys.stdin = io.StringIO(json.dumps(_normalize(payload)))
    sys.argv = [str(target)]
    runpy.run_path(str(target), run_name="__main__")


if __name__ == "__main__":
    main()
