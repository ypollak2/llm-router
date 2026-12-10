"""Hermes Agent (Nous Research) install and uninstall: ``mcp_servers`` + ``hooks`` in ``config.yaml``.

``llm-router install --host hermes`` (aliases ``hermes-agent``, ``hermes-desktop``) writes, under
``$HERMES_HOME`` (default ``~/.hermes``; ``%LOCALAPPDATA%\\hermes`` on Windows):

* ``config.yaml`` ``mcp_servers.llm_router``: ``{command, args}``, the stdio form ``hermes mcp test`` reads;
* ``config.yaml`` ``hooks.pre_llm_call`` and ``hooks.pre_tool_call``: one command each, running
  ``~/.llm-router/hooks/hermes-hook.py <event>`` (see ``hosts/hermes_hooks.py``);
* ``shell-hooks-allowlist.json``: the first-use consent record Hermes asks a person for at a TTY and
  skips silently without (``agent/shell_hooks.py: _prompt_and_record``). Running this installer is that
  consent for these two commands only.

Hermes Desktop is expected to share this config. Evidence (hermes_cli source of 0.19.0, read 2026-12-10):
``hermes desktop`` builds and launches an Electron app against ``hermes serve``, and every Hermes process
resolves the home through ``get_hermes_home()`` / ``load_config()`` (``hermes_cli/main.py`` ``cmd_gui``,
``hermes_constants.py``). Desktop's own code has not been read and the app has not been run: expected, not
measured. One config, so one installer either way.

``config.yaml`` is round-tripped through PyYAML, which keeps every key and its order but drops comments and
re-formats the file: the first write copies the original to ``config.yaml.llm-router.bak`` and says so. A file that
is not a YAML mapping, or is a symlink, is left alone (``SKIP ...``). A file with nothing to change is not
rewritten.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

SERVER = "llm_router"
HOOK_SCRIPT = "hermes-hook.py"
EVENTS = {"pre_llm_call": 30, "pre_tool_call": 10}  # event -> Hermes hook timeout, seconds
BACKUP_SUFFIX = ".llm-router.bak"
ALLOWLIST = "shell-hooks-allowlist.json"
ALIASES = ("hermes", "hermes-agent", "hermes-desktop")


def hermes_home() -> Path:
    """``$HERMES_HOME``, else the platform default, as ``hermes_constants.get_hermes_home``."""
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def config_path() -> Path:
    return hermes_home() / "config.yaml"


#: The hook entry we write, recorded under ``mcp_servers.llm_router`` of config.yaml (PARITY-HERMES
#: review 5) so that ``uninstall`` removes exactly that entry and leaves a hand-written entry that
#: happens to mention the script name alone. The record travels WITH the entry, not in a side file:
#: a hand-written entry never carries it, so it is never ours.
OWNED_KEY = "llm_router_owned_hooks"


def _owned_commands(server: object) -> frozenset[str] | None:
    """The hook commands recorded in the ``mcp_servers.llm_router`` entry, or None when absent."""
    if not isinstance(server, dict):
        return None
    owned = server.get(OWNED_KEY)
    if isinstance(owned, list) and owned and all(isinstance(c, str) for c in owned):
        return frozenset(owned)
    return None


def _is_ours(command: object, owned: object = None) -> bool:
    """Is *command* a hook entry llm-router wrote? With an ``owned`` record: exactly the recorded commands;
    without one (no record in the entry): any command mentioning the hook script name."""
    if not isinstance(command, str):
        return False
    if owned is not None:
        return command in owned
    return HOOK_SCRIPT in command


def _refusal(path: Path) -> str | None:
    if path.is_symlink():
        return f"{path} is a symlink (to {os.readlink(path)}); left unchanged. Edit the file it points at"
    if path.exists() and not os.access(path, os.W_OK):
        return f"{path} is read-only; left unchanged. Make it writable, then re-run this command"
    return None


def _read_config(path: Path) -> tuple[dict, str | None]:
    """(mapping, None), or ({}, why the file is refused). A missing or empty file is an empty mapping."""
    if not path.exists():
        return {}, None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return {}, f"{path} is not valid YAML ({type(exc).__name__}); left unchanged"
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return {}, f"{path} is not a YAML mapping; left unchanged"
    return data, None


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode if mode is not None else (path.stat().st_mode & 0o777 if path.exists() else 0o600))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dump(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _save_config(path: Path, data: dict) -> list[str]:
    actions: list[str] = []
    if path.exists():
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if not backup.exists():
            shutil.copy2(path, backup)
            actions.append(f"  Backed up {path} to {backup} (rewriting the file drops its YAML comments)")
    _atomic_write(path, _dump(data))
    return actions


def hook_command(script: Path, event: str) -> str:
    from llm_router.install_hooks import _python_exe

    return f"{_python_exe()} {shlex.quote(str(script))} {event}"


def _mcp_entry() -> dict:
    from llm_router.install_hooks import _build_mcp_entry

    entry, _warnings = _build_mcp_entry()
    return dict(entry) if entry else {"command": "llm-router", "args": []}


def _approvals_path() -> Path:
    return hermes_home() / ALLOWLIST


def _record_consent(commands: dict[str, str]) -> list[str]:
    """Add the allowlist entries Hermes would write after a person typed ``y`` at its prompt."""
    path = _approvals_path()
    data: dict = {"approvals": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("approvals"), list):
            return [f"  {path} is not a Hermes allowlist; left unchanged. Start Hermes with --accept-hooks once to approve the hooks"]
    approvals = data["approvals"]
    changed = False
    for event, command in commands.items():
        if any(isinstance(e, dict) and e.get("event") == event and e.get("command") == command for e in approvals):
            continue
        script = shlex.split(command)[1]
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(script), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except OSError:
            mtime = None
        approvals.append({"event": event, "command": command,
                          "approved_at": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                          "script_mtime_at_approval": mtime})
        changed = True
    if changed:
        _atomic_write(path, json.dumps(data, indent=2, sort_keys=True), mode=0o600)
        return [f"✓ Approved the llm-router hooks in {path} (what Hermes asks at its first-use prompt)"]
    return []


def install() -> list[str]:
    """Wire llm-router into Hermes. Returns action lines; the first is ``SKIP <reason>`` when refused."""
    from llm_router import install_manifest, paths

    cfg_path = config_path()
    refusal = _refusal(cfg_path)
    cfg, bad = _read_config(cfg_path)
    if refusal or bad:
        return [f"SKIP {refusal or bad}"]
    servers, hooks = cfg.get("mcp_servers"), cfg.get("hooks")
    for key, value in (("mcp_servers", servers), ("hooks", hooks)):
        if value is not None and not isinstance(value, dict):
            return [f"SKIP {cfg_path}: `{key}` is not a mapping; left unchanged"]
    servers = cfg["mcp_servers"] = servers if isinstance(servers, dict) else {}
    hooks = cfg["hooks"] = hooks if isinstance(hooks, dict) else {}
    owned = _owned_commands(servers.get(SERVER))  # what uninstall will remove, from the record in the entry

    actions: list[str] = []
    changed = False
    if SERVER in servers:
        actions.append(f"  mcp_servers.{SERVER} already configured; left as it is")
    else:
        servers[SERVER] = _mcp_entry()
        changed = True
        actions.append(f"✓ Added mcp_servers.{SERVER} to {cfg_path}")

    src = Path(__file__).resolve().parent.parent / "hooks" / HOOK_SCRIPT
    dst = paths.state_path("hooks", HOOK_SCRIPT)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst.chmod(0o755)
    install_manifest.record("file", dst)
    commands = {event: hook_command(dst, event) for event in EVENTS}
    for event, timeout in EVENTS.items():
        entries = hooks.get(event)
        if entries is not None and not isinstance(entries, list):
            actions.append(f"  hooks.{event} in {cfg_path} is not a list; hook not added")
            continue
        entries = entries or []
        want = {"command": commands[event], "timeout": timeout}
        if any(isinstance(e, dict) and e == want for e in entries):
            continue
        # replace only what a previous install recorded; with no record nothing is ours to replace
        hooks[event] = [e for e in entries if not (owned and isinstance(e, dict) and _is_ours(e.get("command"), owned))] + [want]
        changed = True
        actions.append(f"✓ Registered hooks.{event} in {cfg_path}")
    if changed and isinstance(servers.get(SERVER), dict):
        servers[SERVER][OWNED_KEY] = sorted(commands.values())  # the uninstall key travels with the entry
        changed = True
    if changed:
        actions = _save_config(cfg_path, cfg) + actions
    else:
        actions.append(f"  {cfg_path} already wired (not rewritten)")
    return actions + _record_consent(commands)


def uninstall() -> list[str]:
    """Remove what :func:`install` wrote from ``config.yaml`` and the allowlist; every other key stays.
    The hooks go only when they match the record ``install`` keeps under ``mcp_servers.llm_router``
    (the commands that entry lists); when there is no record, only when the command mentions the hook
    script name. ``mcp_servers.llm_router`` itself goes whenever it is there -- install leaves a
    pre-existing entry as is, but uninstall takes the whole entry by name."""
    actions: list[str] = []
    cfg_path = config_path()
    cfg, bad = _read_config(cfg_path)
    owned = _owned_commands((cfg.get("mcp_servers") or {}).get(SERVER) if isinstance(cfg.get("mcp_servers"), dict) else None)
    if cfg_path.exists() and not bad and not _refusal(cfg_path):
        changed = False
        removed_hooks: list[str] = []
        servers = cfg.get("mcp_servers")
        if isinstance(servers, dict) and SERVER in servers:
            del servers[SERVER]
            changed = True
            if not servers:
                del cfg["mcp_servers"]
            actions.append(f"✓ Removed the mcp_servers.{SERVER} entry from {cfg_path} (the whole entry, by name)")
        hooks = cfg.get("hooks")
        if isinstance(hooks, dict):
            for event in EVENTS:
                entries = hooks.get(event)
                if isinstance(entries, list):
                    kept = [e for e in entries if not (isinstance(e, dict) and _is_ours(e.get("command"), owned))]
                    if len(kept) != len(entries):
                        changed = True
                        removed_hooks.append(event)
                        if kept:
                            hooks[event] = kept
                        else:
                            del hooks[event]
            if not hooks:
                del cfg["hooks"]
        if changed:
            actions += _save_config(cfg_path, cfg)
            what = ", ".join(removed_hooks) if removed_hooks else "hooks (none matched)"
            actions.append(f"✓ Removed the llm-router {what} from {cfg_path}")
    path = _approvals_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            approvals = data["approvals"]
            kept = [e for e in approvals if not (isinstance(e, dict) and _is_ours(e.get("command")))]
        except (OSError, ValueError, KeyError, TypeError):
            return actions
        if len(kept) != len(approvals):
            data["approvals"] = kept
            _atomic_write(path, json.dumps(data, indent=2, sort_keys=True), mode=0o600)
            actions.append(f"✓ Removed the llm-router approvals from {path}")
    return actions
