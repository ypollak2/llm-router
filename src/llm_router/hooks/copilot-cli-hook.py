#!/usr/bin/env python3
# llm_router-hook-version: 1
"""GitHub Copilot CLI hook entry: one thin adapter, three events.

    copilot-cli-hook.py session-start   SessionStart      -> routing guidance as additionalContext
    copilot-cli-hook.py prompt          UserPromptSubmit  -> runs auto-route (writes the pending
                                                             route that PreToolUse enforces)
    copilot-cli-hook.py pre-tool        PreToolUse        -> runs enforce-route, prints a Copilot deny

The routing logic stays in auto-route.py and enforce-route.py (the same files Claude Code and Codex
run); this file only translates Copilot's payload in and Copilot's output back
(``llm_router.hooks.hook_payload`` dialect ``copilot_cli``).  Contract, from the GitHub docs page
https://docs.github.com/en/copilot/reference/hooks-configuration (read 2026-12-10): stdout is one JSON
object; a command preToolUse hook that exits non-zero DENIES the tool call, so every path here exits 0.
Copilot drops the output of a config-file userPromptSubmitted hook (same page), so routing guidance goes
in at SessionStart and enforcement through PreToolUse.  Not run against a live Copilot session.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

try:  # .env -> os.environ, as the sibling hooks do; a no-op without the package
    from llm_router.env_loader import load_dotenv_files as _apply_dotenv
    _apply_dotenv()
except Exception:  # noqa: BLE001
    pass

_CHILD_TIMEOUT_S = 25  # Copilot's own hook timeout is 30 s (timeoutSec); a timeout lets the call run

_EVENT_NAME = {"session-start": "SessionStart", "prompt": "UserPromptSubmit", "pre-tool": "PreToolUse"}


def _sibling(*names: str) -> Path | None:
    here = Path(__file__).resolve().parent
    for name in names:
        for base in (here, here.parent / "hooks"):
            cand = base / name
            if cand.is_file():
                return cand
    return None


def _run_child(script: Path, payload: dict, extra_env: dict | None = None) -> dict:
    """Run a Claude Code hook script with a Claude-shaped payload; its stdout as a dict ({} on any failure)."""
    env = dict(os.environ)
    env.update(extra_env or {})
    try:
        proc = subprocess.run(
            [sys.executable, str(script)], input=json.dumps(payload), capture_output=True,
            text=True, timeout=_CHILD_TIMEOUT_S, env=env, check=False,
        )
        text = (proc.stdout or "").strip()
    except Exception:  # noqa: BLE001 -- timeout, crash: no decision, never a deny
        return {}
    return _last_object(text)


def _last_object(text: str) -> dict:
    """The decision a child printed: the whole text, else its last line that is a JSON object.

    A stray log line ahead of the decision must not void a hold; Copilot itself would then see
    only the one object this hook prints."""
    for cand in [text, *reversed(text.splitlines())]:
        cand = cand.strip()
        if not cand:
            continue
        try:
            out = json.loads(cand)
        except ValueError:
            continue
        if isinstance(out, dict):
            return out
    return {}


def _guidance() -> str:
    """The routing guidance injected once per session."""
    try:
        from llm_router.enforce_config import resolve_enforce_mode
        mode = resolve_enforce_mode()
    except Exception:  # noqa: BLE001
        mode = "smart"
    try:
        from llm_router.tool_surface import route_tool
        door = route_tool("llm_query")
    except Exception:  # noqa: BLE001
        door = "llm"
    lines = [
        "llm-router routing is active in this session (enforcement mode: %s)." % mode,
        "The llm_router MCP server routes a task to the cheapest capable model.",
        "For questions, research, writing and analysis, call the routing tool on the user's request"
        " before answering it yourself, e.g. %s (task: query, research, generate, analyze or code)." % door,
        "If a tool call is held with a llm-router reason, call the routing tool it names, then continue.",
    ]
    return "\n".join(lines)


def handle(event: str, raw: object) -> dict:
    """The JSON object to print for ``event`` (``{}`` for no action)."""
    from llm_router.hooks import hook_payload as hp

    payload = hp.copilot_cli_to_claude(raw)
    name = _EVENT_NAME.get(event)
    if name is None:
        return {}
    if event == "session-start":
        return hp.copilot_cli_context(name, _guidance())
    if event == "prompt":
        script = _sibling("copilot-cli-auto-route.py", "auto-route.py")
        if script is None:
            return {}
        # A pushed answer cannot be delivered (Copilot drops this hook's output), so do not spend a
        # model call on one.  The hook still writes the pending route that preToolUse enforces.
        out = _run_child(script, payload, {"LLM_ROUTER_DIRECT_EXECUTION": "false"})
        return hp.claude_output_to_copilot_cli(name, out)
    script = _sibling("copilot-cli-enforce-route.py", "enforce-route.py")
    if script is None:
        return {}
    return hp.claude_output_to_copilot_cli(name, _run_child(script, payload))


def main(argv: list[str]) -> int:
    try:
        event = argv[1] if len(argv) > 1 else ""
        try:
            raw = json.load(sys.stdin)
        except Exception:  # noqa: BLE001
            return 0
        out = handle(event, raw)
        if out:
            sys.stdout.write(json.dumps(out))
            sys.stdout.flush()
    except Exception as exc:  # noqa: BLE001 -- a hook bug must never deny a tool call
        print(f"llm-router copilot hook: {type(exc).__name__} (ignored)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
