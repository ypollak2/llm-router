#!/usr/bin/env python3
# llm_router-hook-version: 1
"""Qwen Code hook entry: one thin dispatcher in front of the shared routing hooks.

Usage (written into ``~/.qwen/settings.json`` by ``llm-router install --host qwen-code``):

    <python> ~/.llm-router/hooks/qwen-code-hook.py UserPromptSubmit   # auto-route.py
    <python> ~/.llm-router/hooks/qwen-code-hook.py PreToolUse         # enforce-route.py

Qwen Code sends Claude-Code-shaped hook payloads (session_id, prompt, tool_name,
tool_input) and reads ``hookSpecificOutput.additionalContext`` / ``permissionDecision``.
The shared hooks therefore run unchanged; this file only (1) maps Qwen's snake_case
built-in tool names to the names enforce-route.py knows and (2) guarantees stdout is
one JSON object in Qwen's shape, or nothing. Qwen injects any non-JSON stdout into
the model context as text, so a stray log line would reach the model.

Fail open: any error here prints nothing and exits 0, which Qwen treats as "no
opinion". The decision logic is NOT here; see hooks/auto-route.py, hooks/enforce-route.py
and llm_router.hooks.hook_payload (the ``qwen_code`` dialect).
"""
import json
import os
import subprocess
import sys

_TARGETS = {"UserPromptSubmit": "auto-route.py", "PreToolUse": "enforce-route.py"}
# Qwen's default command-hook timeout is 60 s; stay under it so our own error path runs.
_TIMEOUT_S = 50.0


def _script(name):
    try:
        import llm_router.hooks as _pkg
        path = os.path.join(os.path.dirname(os.path.abspath(_pkg.__file__)), name)
    except Exception:  # noqa: BLE001 - package not importable: nothing to run
        return None
    return path if os.path.isfile(path) else None


def run(event, raw):
    """Return the JSON object to print for ``event`` given the host's stdin text, or None."""
    target = _TARGETS.get(event)
    if target is None:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    from llm_router.hooks import hook_payload

    stdin = json.dumps(hook_payload.normalize_input(payload, hook_payload.QWEN_CODE))
    script = _script(target)
    if script is None:
        sys.stderr.write(f"llm-router qwen-code hook: {target} not found; no routing for this event\n")
        return None
    try:
        proc = subprocess.run(
            [sys.executable, script], input=stdin, capture_output=True, text=True,
            timeout=_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (proc.stdout or "").strip()
    if not text:
        return None
    try:
        out = json.loads(text)
    except ValueError:
        return None
    return hook_payload.render_output(out, hook_payload.QWEN_CODE, event)


def main(argv):
    event = argv[1] if len(argv) > 1 else ""
    try:
        out = run(event, sys.stdin.read())
    except Exception:  # noqa: BLE001 - fail open
        out = None
    if out is not None:
        sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
