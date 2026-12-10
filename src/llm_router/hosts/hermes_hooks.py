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
pending record for the session when the prompt is a request (``hold_policy.hold_exempt_reason`` is None),
the mode holds (``smart`` for Q&A task types, ``hard`` / ``strict`` for every task type) and the llm-router
MCP server is configured in this Hermes' ``config.yaml`` (PARITY-HERMES review 1: without it there is no
routing door, and vetoing would strand the session for up to :data:`PENDING_TTL_S`; ``pre_tool_call`` checks
it again, so a record written before the entry was removed or disabled vetoes nothing). While it is pending, ``pre_tool_call`` vetoes the Hermes tools in
:data:`SMART_HELD` (``smart``) or :data:`HARD_HELD` (``hard`` / ``strict``). A call to a routing door that
restates the owner's prompt clears it; so does the next prompt, and the record expires after
:data:`PENDING_TTL_S`. Both entry points fail open: any error prints nothing and Hermes carries on.
"""
from __future__ import annotations

import json
import os
import re
import shutil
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
#: Substrings that identify the llm-router MCP server entry in a Hermes config.yaml.
_MCP_MARKER = "llm_router"


def _mcp_server_configured() -> bool:
    """Is a *routable* llm-router MCP server configured for this Hermes?

    PARITY-HERMES review 1: a ``smart``/``hard`` hold is only releasable through a routing door on
    the router's own MCP server; holding without one strands the session until PENDING_TTL_S. A
    server entry is routable when ``mcp_servers`` (the key ``hermes_cli/mcp_config.py``
    ``_get_mcp_servers`` reads) holds an entry whose name says ``llm_router``, is not
    ``enabled: false``, and whose ``command`` exists -- Hermes raises ImportError for the whole
    server when the command is missing, so the door could never open (``tools/mcp_tool.py``
    ``_run_stdio``). That covers the bare case: a plain ``pip install hermes-agent`` has no MCP
    extra, so the router entry cannot connect either. It does NOT prove a configured extra works
    (a broken extra is still undetectable from here); that stays a Known limit. Missing file,
    unreadable file, no mapping or no usable entry: False -- do not hold.
    """
    try:
        from llm_router.hosts import hermes

        cfg, bad = hermes._read_config(hermes.config_path())
    except Exception:  # noqa: BLE001 -- a broken check must never hold tools
        return False
    if bad:
        return False
    servers = cfg.get("mcp_servers")
    if not isinstance(servers, dict):
        return False
    for name, entry in servers.items():
        if _MCP_MARKER not in str(name) or not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        command = entry.get("command")  # as written in config.yaml; the check runs in the child's env
        if isinstance(command, str) and command.strip() and shutil.which(command.strip()):
            return True
    return False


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

    view = hook_payload.hermes_normalize(payload, hook_payload.DIALECT_HERMES)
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
    if holds and not _mcp_server_configured():
        holds = False  # no routing door available; do not strand the session
    if holds and _pending_path(session_id) is not None:
        _write_pending(session_id, {"ts": time.time(), "prompt": prompt[:4000], "task_type": task})
        held = sorted(HARD_HELD if mode in ("hard", "strict") else SMART_HELD)
        hint += f" Until it is routed, Hermes tools are held: {', '.join(held)}."
    return hook_payload.hermes_render("context", hint)


def pre_tool_call(payload: dict) -> dict | None:
    """Veto a held tool while the session's request is unrouted; release on a door call that carries it."""
    view = hook_payload.hermes_normalize(payload, hook_payload.DIALECT_HERMES)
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
    if name not in held or not _mcp_server_configured():  # a record from before the door went away must not veto
        return None
    return hook_payload.hermes_render(
        "block",
        f"llm-router: route this request first. Call mcp__llm_router__llm (task={pending.get('task_type') or 'query'}) "
        f"with the user's request, then retry {name}. "
        f"To disable enforcement: llm-router set-enforce off  (or LLM_ROUTER_ENFORCE=off).")


def handle(event: str, payload: dict) -> dict | None:
    """Dispatch one Hermes event; an event this module does not own returns None."""
    if event == "pre_llm_call":
        return pre_llm_call(payload)
    if event == "pre_tool_call":
        return pre_tool_call(payload)
    return None
