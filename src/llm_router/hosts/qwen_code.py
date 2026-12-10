"""Qwen Code host target: ``~/.qwen/settings.json`` MCP server + routing hooks.

Qwen Code (QwenLM/qwen-code) reads one user settings file for both surfaces:

    mcpServers.llm_router        pull: the llm_router MCP server (stdio)
    hooks.UserPromptSubmit       push: auto-route (injects the ROUTE hint as additionalContext)
    hooks.PreToolUse             push: enforce-route (permissionDecision deny while a hold is open)

Both are written by merging into the existing file, never replacing it: other
servers, other hooks and every other key stay as the user left them. Re-running is a
no-op, and every artifact is recorded in the install manifest so ``llm-router
uninstall`` removes exactly what was added (the ``json_mcp``, ``host_hooks`` and
``file`` record kinds). Payload and output contract: ``llm_router.hooks.hook_payload``
(``qwen_code`` dialect) and ``hooks/qwen-code-hook.py``.
"""
from __future__ import annotations

import json
import shlex
import shutil
from pathlib import Path

from llm_router import install_manifest, paths

HOST_ID = "qwen-code"
HOOK_SCRIPT = "qwen-code-hook.py"
SERVER = "llm_router"
# event -> (hook name shown by `/hooks`, timeout in seconds; Qwen's default is 60)
HOOK_EVENTS = {
    "UserPromptSubmit": ("llm-router-auto-route", 60),
    "PreToolUse": ("llm-router-enforce-route", 60),
}


def settings_path() -> Path:
    return Path.home() / ".qwen" / "settings.json"


def _hook_command(dst: Path, event: str) -> str:
    from llm_router.install_hooks import _python_exe

    return f"{_python_exe()} {shlex.quote(str(dst))} {event}"


def _is_ours(group: object, hooks_dir: Path) -> bool:
    handlers = group.get("hooks") if isinstance(group, dict) else None
    return any(
        isinstance(h, dict) and str(hooks_dir) in str(h.get("command", ""))
        for h in (handlers or [])
    )


def install_files() -> list[str]:
    """Wire Qwen Code. Returns action lines; a line starting ``SKIP `` means nothing was written."""
    from llm_router.hosts.base import routing_env
    from llm_router.install_hooks import _build_mcp_entry

    path = settings_path()
    doc: dict = {}
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [f"SKIP {path} is not valid JSON; fix or move it, then re-run (nothing written)"]
        if not isinstance(doc, dict):
            return [f"SKIP {path} is not a JSON object (nothing written)"]
    actions: list[str] = []
    changed = False

    # 1. MCP server ----------------------------------------------------------
    entry, warnings = _build_mcp_entry()
    if entry is None:
        actions.extend(f"  {w}" for w in warnings)
    else:
        server = {"command": entry["command"], "args": list(entry.get("args") or [])}
        env = routing_env()
        if env:
            server["env"] = env
        servers = doc.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            return [f"SKIP mcpServers in {path} is not an object (nothing written)"]
        if servers.get(SERVER) != server:
            servers[SERVER] = server
            changed = True
        install_manifest.record("json_mcp", path, root_key="mcpServers", server=SERVER)
        actions.append(f"✓ Registered llm_router MCP server in {path} ({server['command']})")

    # 2. Hooks ---------------------------------------------------------------
    hooks_dir = paths.state_path("hooks")
    src = Path(__file__).resolve().parent.parent / "hooks" / HOOK_SCRIPT
    if not src.exists():
        actions.append(f"  {HOOK_SCRIPT} missing from the package; hooks not installed")
    else:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        dst = hooks_dir / HOOK_SCRIPT
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        install_manifest.record("file", dst)
        hooks = doc.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            return [f"SKIP hooks in {path} is not an object (nothing written)"]
        for event, (name, timeout) in HOOK_EVENTS.items():
            groups = hooks.get(event)
            groups = groups if isinstance(groups, list) else []
            ours = {"hooks": [{
                "type": "command", "command": _hook_command(dst, event),
                "name": name, "timeout": timeout,
            }]}
            kept = [g for g in groups if not _is_ours(g, hooks_dir)]
            if kept + [ours] != groups:
                hooks[event] = kept + [ours]
                changed = True
        install_manifest.record("host_hooks", path)
        actions.append(f"✓ Registered {', '.join(HOOK_EVENTS)} hooks in {path}")

    if changed or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    else:
        actions.append(f"  {path} already up to date (skipped)")
    return actions


def doctor_lines() -> tuple[list[str], list[str]]:
    """Read-only state of the Qwen Code wiring: (report lines, problems). Never raises."""
    path = settings_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return [f"{path} is not valid JSON"], [f"Qwen Code settings {path} is not valid JSON"]
    if not isinstance(doc, dict):
        doc = {}
    hooks_dir = paths.state_path("hooks")
    mcp_ok = isinstance(doc.get("mcpServers"), dict) and SERVER in doc["mcpServers"]
    hooks = doc.get("hooks") if isinstance(doc.get("hooks"), dict) else {}
    wired = [e for e in HOOK_EVENTS if any(_is_ours(g, hooks_dir) for g in (hooks.get(e) or []))]
    script_ok = (hooks_dir / HOOK_SCRIPT).is_file()
    lines = [
        f"MCP server llm_router: {'registered' if mcp_ok else 'not registered'}",
        f"hooks: {', '.join(wired) if wired else 'none'}"
        + ("" if script_ok else f" ({HOOK_SCRIPT} missing)"),
    ]
    if mcp_ok and len(wired) == len(HOOK_EVENTS) and script_ok:
        return lines, []
    if not mcp_ok and not wired:
        return lines + ["not wired: run `llm-router install --host qwen-code`"], []
    return lines, ["Qwen Code is partly wired; re-run `llm-router install --host qwen-code`"]
