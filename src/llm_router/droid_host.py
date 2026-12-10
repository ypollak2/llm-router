"""Factory Droid (``droid``) install target: MCP server + routing hooks.

Built from Factory's published docs (Droid is closed source and needs a Factory
login, so it was not run; fetched 2026-12-09):

* MCP: ``~/.factory/mcp.json``, ``{"mcpServers": {name: {type, command, args}}}``
  https://docs.factory.com/cli/configuration/mcp
* Hooks: ``~/.factory/hooks.json``, keyed directly by event name, ``type: command``
  only, Claude-Code-shaped stdin (``session_id``, ``prompt``, ``tool_name``,
  ``tool_input``), ``hookSpecificOutput`` output contract, Droid's own tool names
  https://docs.factory.com/reference/hooks-reference
* Plugins (``droid plugin marketplace add`` + ``droid plugin install``, docs.factory.com/
  cli/configuration/plugins) are NOT used: the repo's plugin ships Claude Code's hook
  file, whose matchers name Claude's tools, and no ``mcp.json``.

Installed: UserPromptSubmit -> a copy of auto-route.py (prompt routing context, as
Codex does), PreToolUse -> droid-pretool.py (tool-name adapter) + a copy of
enforce-route.py. Nothing here was measured inside a real Droid.
"""
from __future__ import annotations

import json
import pathlib
import shlex
import shutil

from llm_router import install_manifest, paths, state_files

MCP_SERVER = "llm_router"
#: Installed script names; the hooks.json entries are recognised (and replaced
#: or removed) by these basenames.
ROUTE = "droid-auto-route.py"
PRETOOL = "droid-pretool.py"
ENFORCE = "droid-enforce-route.py"
PAYLOAD = "droid_hook_payload.py"
_OURS = (ROUTE, PRETOOL)

def factory_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".factory"


def _command(script: pathlib.Path) -> str:
    from llm_router.install_hooks import _python_exe

    return f"{_python_exe()} {shlex.quote(str(script))}"


def _is_ours(cmd: object) -> bool:
    return isinstance(cmd, str) and any(name in cmd for name in _OURS)


def _read_json(path: pathlib.Path) -> dict | None:
    """The parsed object, {} for a missing file, None when the file is not a JSON object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _dump(path: pathlib.Path, doc: dict) -> None:
    """Write a host config at 0600 (mcp.json can carry tokens in `env`/`headers`)."""
    with state_files.open_private(path, "w") as fh:
        fh.write(json.dumps(doc, indent=2) + "\n")


def _install_mcp(fdir: pathlib.Path) -> list[str]:
    path = fdir / "mcp.json"
    doc = _read_json(path)
    if doc is None:
        return [f"  {path} is not a JSON object -- left alone; MCP server not registered"]
    servers = doc.setdefault("mcpServers", {})
    if MCP_SERVER in servers:
        return [f"  llm_router already in {path} (skipped)"]
    # Bare command name, as the other hosts do (install.py): Droid must have it on PATH.
    servers[MCP_SERVER] = {"type": "stdio", "command": "llm-router", "args": []}
    _dump(path, doc)
    install_manifest.record("json_mcp", path, root_key="mcpServers", server=MCP_SERVER)
    return [f"✓ Added llm_router MCP server to {path}"]


def _copy(src: pathlib.Path, dst: pathlib.Path) -> bool:
    if not src.exists():
        return False
    shutil.copy2(src, dst)
    dst.chmod(0o755)
    install_manifest.record("file", dst)
    return True


def _install_hooks(fdir: pathlib.Path) -> list[str]:
    pkg = pathlib.Path(__file__).resolve().parent / "hooks"
    hooks_dir = paths.state_path("hooks")
    hooks_dir.mkdir(parents=True, exist_ok=True)
    if not (pkg / "auto-route.py").exists() or not (pkg / "enforce-route.py").exists():
        return ["  hook sources missing from this install -- Droid hooks not installed"]
    for src, name in (("auto-route.py", ROUTE), ("droid-pretool.py", PRETOOL),
                      ("enforce-route.py", ENFORCE), ("hook_payload.py", PAYLOAD)):
        _copy(pkg / src, hooks_dir / name)
    # What droid-pretool.py / the enforce copy load when llm_router is not importable under the
    # registered interpreter. droid-auto-route.py (a copy of auto-route.py) still needs the package.
    _copy(pkg.parent / "tool_surface.py", hooks_dir / "llm_router_tool_surface.py")

    path = fdir / "hooks.json"
    doc = _read_json(path)
    if doc is None:
        return [f"  {path} is not a JSON object -- left alone; hooks not registered"]
    wanted = {"UserPromptSubmit": _command(hooks_dir / ROUTE), "PreToolUse": _command(hooks_dir / PRETOOL)}
    current = sorted(c for c in _our_commands(doc))
    if current == sorted(wanted.values()) and all(
            wanted[e] in _event_commands(doc, e) for e in wanted):
        return [f"  Hooks already in {path} (skipped)"]
    _strip_ours(doc)  # a stale entry (moved interpreter or state dir) is replaced, not duplicated
    for event, cmd in wanted.items():
        # No timeout/onFailure set: Factory documents a 60s default and fail-open on error
        # (hooks-reference, fetched 2026-12-09); the hook scripts finish well inside that.
        doc.setdefault(event, []).append({"hooks": [{"type": "command", "command": cmd}]})
    _dump(path, doc)
    return [f"✓ Registered UserPromptSubmit + PreToolUse hooks in {path}"]


def _event_commands(doc: dict, event: str) -> list[str]:
    out: list[str] = []
    groups = doc.get(event)
    for group in groups if isinstance(groups, list) else []:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        for h in hooks if isinstance(hooks, list) else []:
            if isinstance(h, dict) and isinstance(h.get("command"), str):
                out.append(h["command"])
    return out


def _our_commands(doc: dict) -> list[str]:
    return [c for event in doc for c in _event_commands(doc, event) if _is_ours(c)]


def _strip_ours(doc: dict) -> bool:
    """Remove our hook commands from a hooks.json document; empty groups and events go too."""
    changed = False
    for event in list(doc):
        groups = doc[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            hooks = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(hooks, list):
                left = [h for h in hooks if not (isinstance(h, dict) and _is_ours(h.get("command")))]
                if len(left) != len(hooks):
                    changed = True
                    if not left:
                        continue
                    group = {**group, "hooks": left}
            kept.append(group)
        if kept:
            doc[event] = kept
        else:
            del doc[event]
    return changed


def install() -> list[str]:
    """Write the MCP server and hooks into ``~/.factory``; merged and idempotent."""
    fdir = factory_dir()
    fdir.mkdir(parents=True, exist_ok=True)
    return _install_mcp(fdir) + _install_hooks(fdir)


def uninstall() -> list[str]:
    """Inverse of install(): our MCP entry, hook entries and copied scripts; user entries stay."""
    fdir = factory_dir()
    actions: list[str] = []
    from llm_router.commands.install import _remove_json_mcp_block

    actions += _remove_json_mcp_block(fdir / "mcp.json", MCP_SERVER, "mcpServers")
    path = fdir / "hooks.json"
    doc = _read_json(path)
    if doc and _strip_ours(doc):
        if any(k != "hooksDisabled" for k in doc):
            _dump(path, doc)
        else:
            path.unlink()
        actions.append(f"✓ Removed llm_router hooks from {path}")
    hooks_dir = paths.state_path("hooks")
    for name in (ROUTE, PRETOOL, ENFORCE, PAYLOAD):
        f = hooks_dir / name
        if f.exists():
            f.unlink()
            install_manifest.forget(f)
            actions.append(f"✓ Removed {f}")
    return actions
