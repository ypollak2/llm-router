"""Hooks for GitHub Copilot CLI: write, merge and remove ``~/.copilot/hooks/llm-router.json``.

Copilot CLI loads hook files from ``$COPILOT_HOME/hooks`` (default ``~/.copilot/hooks``) — its
hooks-configuration docs (https://docs.github.com/en/copilot/reference/hooks-configuration,
read 2026-12-10) list ``~/.copilot/hooks/*.json`` as a location — so llm-router owns one file
there and never edits a user's own hook files or ``settings.json``.

Events are registered under Claude Code names (``SessionStart``, ``UserPromptSubmit``, ``PreToolUse``):
the docs page says a PascalCase event name gets the VS Code-compatible payload shape, which is what
auto-route.py and enforce-route.py read.  ``UserPromptSubmit`` exists to write the pending route that
``PreToolUse`` enforces; Copilot drops that hook's output (docs), so guidance goes in at ``SessionStart``.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from llm_router import install_manifest, paths, state_files

HOOKS_FILE = "llm-router.json"
ENTRY = "copilot-cli-hook.py"
#: installed name -> source name in llm_router/hooks
SCRIPTS = {
    ENTRY: ENTRY,
    "copilot-cli-auto-route.py": "auto-route.py",
    "copilot-cli-enforce-route.py": "enforce-route.py",
}
_EVENTS = (("SessionStart", "session-start"),
           ("UserPromptSubmit", "prompt"),
           ("PreToolUse", "pre-tool"))


def copilot_home() -> Path:
    base = os.environ.get("COPILOT_HOME", "").strip()
    return Path(base).expanduser() if base else Path.home() / ".copilot"


def hooks_file() -> Path:
    return copilot_home() / "hooks" / HOOKS_FILE


def _command(script: Path, arg: str) -> str:
    from llm_router.install_hooks import _python_exe
    return f'{_python_exe()} "{script}" {arg}'


def _document(hooks_dir: Path) -> dict:
    entry = hooks_dir / ENTRY
    hooks: dict = {}
    for event, arg in _EVENTS:
        hooks[event] = [{"type": "command", "bash": _command(entry, arg), "timeoutSec": 30}]
    return {"version": 1, "hooks": hooks}


def _is_ours(path: Path) -> bool:
    """A hooks file is ours when it parses and its hook entries reference our entry script.

    Checks ``hooks[*][*].bash`` fields rather than a substring match on the whole file text,
    so a user file that merely mentions the script name in a comment or unrelated field is
    not falsely identified as ours.
    """
    try:
        text = path.read_text(encoding="utf-8")
        doc = json.loads(text)
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for _event, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and ENTRY in entry.get("bash", ""):
                return True
    return False


def install() -> list[str]:
    """Copy the hook scripts, write the hooks file.  Idempotent; leaves a foreign file of that name alone."""
    actions: list[str] = []
    src_dir = Path(__file__).parent / "hooks"
    hooks_dir = paths.state_path("hooks")
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for dst_name, src_name in SCRIPTS.items():
        src, dst = src_dir / src_name, hooks_dir / dst_name
        if not src.exists():
            actions.append(f"  Copilot CLI hooks: {src_name} is not shipped; hooks not installed")
            return actions
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        install_manifest.record("file", dst)
    # The stdlib copy the routing hooks fall back to when llm_router is not importable.
    surface = Path(__file__).parent / "tool_surface.py"
    if surface.exists():
        shutil.copy2(surface, hooks_dir / "llm_router_tool_surface.py")
        install_manifest.record("file", hooks_dir / "llm_router_tool_surface.py")

    target = hooks_file()
    if target.exists() and not _is_ours(target):
        actions.append(f"  {target} exists and is not llm-router's -- left alone; Copilot CLI hooks not installed")
        return actions
    doc = _document(hooks_dir)
    new_text = json.dumps(doc, indent=2) + "\n"
    if target.exists() and target.read_text(encoding="utf-8") == new_text:
        actions.append(f"  Copilot CLI hooks already in {target} (skipped)")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with state_files.open_private(target, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        actions.append(f"✓ Registered Copilot CLI hooks (SessionStart, UserPromptSubmit, PreToolUse) in {target}")
    install_manifest.record("file", target)
    return actions


def uninstall() -> list[str]:
    """Remove the hooks file when it is ours (the manifest removes the scripts)."""
    target = hooks_file()
    if not target.exists():
        return []
    if not _is_ours(target):
        return [f"  {target} is not llm-router's -- left alone"]
    target.unlink()
    return [f"✓ Removed {target}"]
