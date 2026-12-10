"""Copied hook files that no longer match the release that is installed.

``llm-router install`` copies hook scripts out of the package into directories the host
reads (``~/.llm-router/hooks`` for Codex / Gemini CLI / OpenCode, ``~/.claude/hooks`` for
Claude Code). Upgrading the package never touched those copies, so a host kept running the
old script: on 2026-12-09 the live ``~/.llm-router/hooks/codex-auto-route.py`` was a stale
Oct-17 copy and wrote a Codex session tag without ``host``.

* ``find_drifted()``: read-only. ``doctor`` calls it and only reports.
* ``refresh_drifted()``: ``install`` calls it. Each drifted copy is backed up
  (``install_hooks._backup_before_overwrite``) and then replaced; a copy that cannot be
  backed up is left alone. Files that do not exist are never created here (installing a
  host's hooks stays the host installer's job), and files with no packaged counterpart are
  never touched.
"""
from __future__ import annotations

import shutil
from pathlib import Path

#: Installed name -> packaged source name, where the two differ (state hooks dir).
_STATE_ALIASES = {
    "codex-auto-route.py": "auto-route.py",
    "llm_router_tool_surface.py": "../tool_surface.py",
}


def managed_copies() -> list[tuple[Path, Path]]:
    """``(installed copy, packaged source)`` for every copied hook file that exists on disk."""
    from llm_router import install_hooks as ih
    from llm_router import paths

    pairs: list[tuple[Path, Path]] = []
    state_hooks = paths.state_path("hooks")
    if state_hooks.is_dir():
        for dst in sorted(state_hooks.iterdir()):
            if not dst.is_file() or dst.suffix not in (".py", ".sh"):
                continue
            src = ih._HOOKS_SRC / _STATE_ALIASES.get(dst.name, dst.name)
            if src.is_file():
                pairs.append((dst, src.resolve()))
    claude_hooks = ih.hooks_dst()
    for src_name, dst_name, _event, _matcher in ih._HOOK_DEFS:
        dst, src = claude_hooks / dst_name, ih._HOOKS_SRC / src_name
        if dst.is_file() and src.is_file():
            pairs.append((dst, src))
    for src_name, dst_name in ih._HOOK_SUPPORT_FILES:
        dst, src = claude_hooks / dst_name, ih._PACKAGE_DIR / src_name
        if dst.is_file() and src.is_file():
            pairs.append((dst, src))
    return pairs


def find_drifted() -> list[tuple[Path, Path]]:
    """Installed hook copies whose bytes differ from the packaged release copy. Read-only.

    Same version rule as ``install_hooks.check_and_update_hooks`` (RED2-6-01): a copy
    stamped NEWER than the packaged one is not "drift" — refresh_drifted would
    DOWNGRADE it, so it is skipped. Version stamps are read with
    ``install_hooks._hook_version``; a copy with no stamp (older hooks) is v0 and
    refreshes by bytes.
    """
    from llm_router.install_hooks import _files_differ, _hook_version

    return [(dst, src) for dst, src in managed_copies()
            if _hook_version(dst) <= _hook_version(src) and _files_differ(src, dst)]


def refresh_drifted() -> list[str]:
    """Back up and replace every drifted hook copy; return one message per file."""
    from llm_router.install_hooks import _backup_before_overwrite

    msgs: list[str] = []
    for dst, src in find_drifted():
        backup = _backup_before_overwrite(dst)
        if backup is None:
            msgs.append(f"Left drifted hook {dst} alone: could not back it up first")
            continue
        try:
            shutil.copy2(src, dst)
            dst.chmod(0o755)
        except OSError as exc:
            msgs.append(f"Failed to refresh drifted hook {dst}: {exc}")
            continue
        msgs.append(f"Refreshed drifted hook {dst} (old copy saved at {backup})")
    return msgs
