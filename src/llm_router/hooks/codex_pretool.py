"""Codex PreToolUse hold: the Claude Code enforcement policy, behind Codex's wire format.

``codex-pre-tool.py`` (the script Codex runs) calls :func:`main`. The policy is NOT
re-implemented: ``enforce-route.py`` is loaded from this package and run in-process on a
translated payload, so smart / hard / strict hold, advise and off pass, the escape valves
and the pending-route files all behave exactly as on Claude Code. Only the two wire
formats are translated (``hook_payload.codex_pretool_to_enforce`` / ``codex_deny_output``).

Fail-open by construction: any error, a missing payload field or an unreadable policy
file prints nothing and exits 0, which Codex treats as allow. Stdout is exactly one JSON
object (a deny) or nothing.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

from llm_router.hooks import hook_payload

ENFORCE_SCRIPT = Path(__file__).with_name("enforce-route.py")


def decide(payload: dict) -> dict | None:
    """The Codex deny output for ``payload``, or None when the call may run."""
    spec = importlib.util.spec_from_file_location("llm_router_enforce_route", ENFORCE_SCRIPT)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_stdin, real_stdout, real_stderr = sys.stdin, sys.stdout, sys.stderr
    captured = io.StringIO()
    sys.stdin = io.StringIO(json.dumps(hook_payload.codex_pretool_to_enforce(payload)))
    sys.stdout = captured
    sys.stderr = io.StringIO()  # the policy's nudges are for Claude Code's panel, not Codex
    try:
        try:
            module.main()
        except SystemExit:
            pass
    finally:
        sys.stdin, sys.stdout, sys.stderr = real_stdin, real_stdout, real_stderr
    text = captured.getvalue().strip()
    if not text:
        return None
    try:
        return hook_payload.codex_deny_output(json.loads(text))
    except ValueError:
        return None


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, EOFError):
        return
    if not isinstance(payload, dict):
        return
    try:
        out = decide(payload)
    except Exception:  # noqa: BLE001 -- a broken policy must allow the call, never wedge Codex
        return
    if out is not None:
        sys.stdout.write(json.dumps(out))
        sys.stdout.flush()
