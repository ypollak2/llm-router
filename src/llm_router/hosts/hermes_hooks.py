"""Hermes Agent lifecycle hooks: routing context (``pre_llm_call``) and tool hold (``pre_tool_call``).

Hermes runs the command from ``hooks:`` in ``~/.hermes/config.yaml`` once per event, pipes the
event as JSON to stdin and reads one JSON object from stdout (``agent/shell_hooks.py``; wire format in
``llm_router.hooks.hook_payload``, dialect ``hermes``). The script ``hooks/hermes-hook.py`` is a thin
entry over :func:`handle`; every rule below is an existing library, none is copied:

* the route and its complexity: ``engine.compute`` (no model, no network, no ledger row);
* the tool names to print: ``tool_surface``;
* the enforcement mode: ``enforce_config.resolve_enforce_mode``;
* which prompts may hold a tool, which door call releases it: ``hold_policy``.

The hold is smaller than Claude Code's (``enforce-route.py``), on purpose. ``pre_llm_call`` writes a
pending record for the session when the prompt is a request (``hold_policy.hold_exempt_reason`` is None)
and the mode holds: ``smart`` for Q&A task types, ``hard`` / ``strict`` for every task type. While it is
pending, ``pre_tool_call`` vetoes the Hermes tools in :data:`SMART_HELD` (``smart``) or :data:`HARD_HELD`
(``hard`` / ``strict``). A call to a routing door that restates the owner's prompt clears it; so does the
next prompt, and the record expires after :data:`PENDING_TTL_S`. Both entry points fail open: any error
prints nothing and Hermes carries on.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from llm_router import enforce_config, hold_policy, paths, state_files
from llm_router.hooks import hook_payload

PENDING_TTL_S = 3600
PENDING_DIR = "hermes_pending"
QA_TASK_TYPES = frozenset({"query", "research", "generate", "analyze"})
HOLD_MODES = frozenset({"smart", "hard", "strict"})
#: Hermes built-in tool names (tools/*.py ``registry.register(name=...)``, hermes-agent 0.19.0).
SMART_HELD = frozenset({"web_search", "web_extract", "delegate_task"})
HARD_HELD = SMART_HELD | {"terminal", "execute_code", "write_file", "patch"}
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_LOGICAL = {"research": "llm_research", "code": "llm_code", "generate": "llm_generate",
            "query": "llm_query", "analyze": "llm_analyze"}


def _pending_path(session_id: str) -> Path | None:
    return paths.state_path(PENDING_DIR, f"{session_id}.json") if _SAFE_ID.fullmatch(session_id) else None


def _read_pending(session_id: str) -> dict | None:
    path = _pending_path(session_id)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    stamp = data.get("ts") if isinstance(data, dict) else None
    if not isinstance(stamp, (int, float)) or time.time() - stamp > PENDING_TTL_S:
        return None  # unreadable, or no timestamp to trust: not a hold
    return data


def _clear_pending(session_id: str) -> None:
    path = _pending_path(session_id)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


def _write_pending(session_id: str, record: dict) -> None:
    path = _pending_path(session_id)
    if path is None:
        return
    state_files.private_dir(path.parent)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with state_files.open_private(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(record))
    os.replace(tmp, path)


def pre_llm_call(payload: dict) -> dict | None:
    """Routing hint for this turn, and the hold when the mode and the prompt call for one."""
    from llm_router import engine, tool_surface

    view = hook_payload.normalize(payload, hook_payload.DIALECT_HERMES)
    session_id, prompt = view["session_id"], view["prompt"]
    _clear_pending(session_id)  # a new prompt starts a new decision
    mode = enforce_config.resolve_enforce_mode()
    if mode == "off" or not prompt.strip() or hold_policy.hold_exempt_reason(prompt):
        return None
    decision = engine.compute(prompt, cache=False)
    task, complexity = decision.task_type, decision.complexity
    call = tool_surface.route_call_with_complexity(_LOGICAL.get(task, "llm_analyze"), complexity)
    hint = (f"⚡ ROUTE: {task}/{complexity} → call {call} on the llm_router MCP server "
            f"(Hermes lists its tools as mcp__llm_router__<tool>), passing the user's request.")
    holds = mode in HOLD_MODES and (mode != "smart" or task in QA_TASK_TYPES)
    if holds and _pending_path(session_id) is not None:
        _write_pending(session_id, {"ts": time.time(), "prompt": prompt[:4000], "task_type": task})
        held = sorted(HARD_HELD if mode in ("hard", "strict") else SMART_HELD)
        hint += f" Until it is routed, Hermes tools are held: {', '.join(held)}."
    return hook_payload.render("context", hint)


def pre_tool_call(payload: dict) -> dict | None:
    """Veto a held tool while the session's request is unrouted; release on a door call that carries it."""
    view = hook_payload.normalize(payload, hook_payload.DIALECT_HERMES)
    session_id, name = view["session_id"], view["tool_name"]
    pending = _read_pending(session_id)
    if pending is None:
        return None
    if hold_policy.is_route_door(name):
        if hold_policy.forwards_owner_prompt(pending.get("prompt"), view["tool_input"]) is not False:
            _clear_pending(session_id)
        return None
    mode = enforce_config.resolve_enforce_mode()
    if mode not in HOLD_MODES:
        return None
    held = HARD_HELD if mode in ("hard", "strict") else SMART_HELD
    if name not in held:
        return None
    return hook_payload.render(
        "block",
        f"llm-router: route this request first. Call mcp__llm_router__llm (task={pending.get('task_type') or 'query'}) "
        f"with the user's request, then retry {name}.")


def handle(event: str, payload: dict) -> dict | None:
    """Dispatch one Hermes event; an event this module does not own returns None."""
    if event == "pre_llm_call":
        return pre_llm_call(payload)
    if event == "pre_tool_call":
        return pre_tool_call(payload)
    return None
