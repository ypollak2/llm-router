"""Install llm_router hooks and rules globally into Claude Code.

Copies hook scripts to ``~/.claude/hooks/``, registers them in
``~/.claude/settings.json``, and installs routing rules to
``~/.claude/rules/``.

Can be run as:
  - CLI: ``llm_router-install-hooks``
  - MCP tool: ``llm_setup(action='install_hooks')``
  - Python: ``from llm_router.install_hooks import install; install()``
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import NamedTuple
from llm_router.text_job_bind import PLACEHOLDER
from llm_router.text_job_bind.limits import HOOK_TIMEOUT_SEC as _TEXT_JOB_BIND_HOOK_TIMEOUT_SEC
from llm_router.tool_surface import localize  # CHZ-SURF-01

from llm_router import paths, state_files


def is_frozen() -> bool:
    """True when running from a PyInstaller build rather than a Python install."""
    return bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")


def _python_exe() -> str:
    """Return the command prefix that will run a hook script.

    Under a standalone binary this is NOT an interpreter. sys.executable is the
    binary itself, and handing it a .py path would be an unknown argument — so
    the prefix becomes `<binary> run-hook`, the internal entry point that
    executes a hook in-process. That is what lets a machine with no Python
    installed still get auto-routing rather than only the MCP tools.

    Otherwise, preference order:
    1. The interpreter currently running this code (same venv/pipx env).
    2. ``python3`` on PATH (Linux/macOS standard).
    3. ``python`` on PATH (Windows fallback).
    """
    import shutil as _shutil

    if is_frozen():
        return f"{sys.executable} run-hook"

    current = sys.executable
    if current and Path(current).exists():
        return current
    if _shutil.which("python3"):
        return "python3"
    return "python"


# A Windows path part that needs no quotes in Git Bash, cmd or PowerShell. Unicode
# `\w` on purpose: a non-ASCII letter in a user name is not special in any of them.
_WINDOWS_PART_IS_PLAIN = re.compile(r"[\w@%+=:,./-]+")
_RUN_HOOK = " run-hook"


def _quote_command_part(part: str, windows: bool | None = None, *, shorten: bool = False) -> str:
    """One word of a registered command, quoted for the shell the host hands it to.

    AUD1218-HOOK-CMD-QUOTING. The commands were written unquoted, so a space in the
    home directory made every hook exit 2 (`can't open file '.../Jane'`), which is
    the BLOCKING exit code for UserPromptSubmit and PreToolUse.

    POSIX: ``shlex.quote``. It adds quotes only when they are needed, so a path with
    no special character gives the same string as before.

    Windows: forward slashes, because Git Bash (the shell Claude Code uses for hooks
    and the statusline when it is installed) eats an unquoted backslash; and double
    quotes only around a part that holds a space or a shell-special character. This
    form runs in Git Bash and in ``cmd /c``.

    PowerShell does not run a command whose FIRST word is quoted (it needs ``& "..."``,
    which Git Bash and cmd reject). So the LAUNCHER (``shorten=True``), when its path has a space, gets the 8.3 short form of
    its directory (``C:/PROGRA~1/.../python.exe``), which has no space and runs in all three
    shells. The file name stays long, and so does the script path (a quoted script is fine
    as a later word): the installer finds its own entries again by the script's name.
    Only where the volume has no 8.3 names does the quoted form remain, and then an
    interpreter path with a space still fails in PowerShell (a quoted script path is
    fine). A path that holds ``$``, a backtick or ``%VAR%`` is expanded inside double
    quotes by Git Bash or cmd.
    """
    if windows is None:
        windows = sys.platform == "win32"
    if not windows:
        return shlex.quote(part)
    part = part.replace("\\", "/")
    if _WINDOWS_PART_IS_PLAIN.fullmatch(part):
        return part
    short = _windows_short_path(part) if shorten else part
    if short != part and _WINDOWS_SHORT_PART_IS_PLAIN.fullmatch(short):
        return short
    return f'"{part}"'


_WINDOWS_SHORT_PART_IS_PLAIN = re.compile(r"[\w@%+=:,./~-]+")


def _windows_short_path(path: str) -> str:
    """``path`` with its directory in 8.3 short form and forward slashes, else ``path``.

    Only the directory is shortened; the file name is kept (``python.exe`` stays readable).

    A no-op off Windows, for a path that does not exist, and on a volume where 8.3 names
    are switched off (the API then returns the long path unchanged).
    """
    if sys.platform != "win32":
        return path
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(32768)
        directory, _sep, name = path.replace("\\", "/").rpartition("/")
        n = ctypes.windll.kernel32.GetShortPathNameW(directory.replace("/", "\\"), buf, len(buf))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return path
    return f"{buf.value.replace(chr(92), '/')}/{name}" if 0 < n < len(buf) else path


def _hook_command(script: Path | str, *, exe: str | None = None, windows: bool | None = None) -> str:
    """The command string registered for a hook script: ``<launcher> <script>``.

    The one place that builds it (install, uninstall, claw-code), so the string a
    host runs and the string the installer looks for cannot drift apart. ``exe``
    defaults to ``_python_exe()``; under the standalone binary that is
    ``<binary> run-hook``, and only the binary is quoted.
    """
    launcher = _python_exe() if exe is None else exe
    suffix = ""
    if launcher.endswith(_RUN_HOOK):
        launcher, suffix = launcher[: -len(_RUN_HOOK)], _RUN_HOOK
    return f"{_quote_command_part(launcher, windows, shorten=True)}{suffix} {_quote_command_part(str(script), windows)}"


def _statusline_command(script: Path | str, windows: bool | None = None) -> str:
    """The statusLine command: ``bash <script>``, the path quoted like a hook's."""
    return f"bash {_quote_command_part(str(script), windows)}"


# Where bundled hook scripts and rules live inside the package
_PACKAGE_DIR = Path(__file__).resolve().parent
_HOOKS_SRC = _PACKAGE_DIR / "hooks"
_RULES_SRC = _PACKAGE_DIR / "rules"

# Global Claude Code directories
def claude_dir() -> Path:
    """The host config directory, resolved on EVERY call.

    T-15 (audit 2026-09-22). This was four module-level constants built from
    `Path.home()` at import time — the same import-time path binding the T00b
    sweep removed everywhere else. It survived because that sweep targeted
    `~/.llm-router` STATE paths, and this is host CONFIG.

    The consequence was measured, not theorised: `llm-router update` wrote 15
    hook files, a rules file and a statusline script into the operator's real
    `~/.claude/` while `LLM_ROUTER_HOME` pointed at a tmp directory. Content was
    byte-identical, so nothing broke loudly — but any isolated test or CI job
    running `install` / `update` / `dev-refresh` touches the real config, and
    that is what flipped three config tests during the audit.

    Resolution order:

    1. ``LLM_ROUTER_CLAUDE_DIR`` — explicit, wins outright.
    2. ``LLM_ROUTER_HOME`` — if the process declared itself sandboxed for state,
       it is sandboxed for host config too. A safety mechanism that covers some
       of the writes is the kind that gets relied on and then surprises someone.
    3. ``CLAUDE_CONFIG_DIR`` — the directory Claude Code itself reads when the
       user set one (AUD1218-CLAUDE-CONFIG-DIR: an install into ``~/.claude`` on
       such a machine reported success and was never read). Behind the sandbox
       on purpose: a sandboxed run on a machine that sets it must not escape.
    4. ``~/.claude`` — the default.
    """
    patched = globals().get("_CLAUDE_DIR")
    if isinstance(patched, Path):
        return patched
    override = os.environ.get("LLM_ROUTER_CLAUDE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    from llm_router import paths as _paths
    if _paths.is_isolated():
        return _paths.state_path("claude-home")
    return _paths.claude_config_dir()


#: Access-time resolution for the four names this module has always exported.
#:
#: PEP 562 module `__getattr__`, so all ~118 existing references — including the
#: ones in tests that monkeypatch these names — keep working unchanged, while
#: each read re-resolves. Rewriting every call site to a function call would
#: have been the same fix with a much larger diff and more places to get wrong.
def _override(name: str) -> Path | None:
    """A real ``Path`` a caller has monkeypatched onto this module, or None.

    Dozens of tests do `monkeypatch.setattr(install_hooks, "_HOOKS_DST", tmp)`,
    and that is the supported way to point an install at a scratch directory.
    The resolvers check it first so the module attribute and the in-module call
    sites cannot disagree — a disagreement here means an "isolated" install
    writes to the real `~/.claude` anyway, which is T-15 wearing a different hat.

    The `isinstance` check is what distinguishes a patch from the module's own
    `_LazyHostPath` placeholder, which would otherwise recurse.
    """
    v = globals().get(name)
    return v if isinstance(v, Path) else None


def hooks_dst() -> Path:
    return _override("_HOOKS_DST") or (claude_dir() / "hooks")


def rules_dir() -> Path:
    return _override("_RULES_DST") or (claude_dir() / "rules")


def settings_path() -> Path:
    return _override("_SETTINGS_PATH") or (claude_dir() / "settings.json")


def claude_json_path() -> Path:
    """`~/.claude.json`, resolved on EVERY call.

    T-15 made four host-config constants lazy and MISSED this one, because it is
    a sibling of `~/.claude` rather than a child of it, so the sweep that found
    the others walked straight past. `_CLAUDE_JSON_PATH = Path.home() /
    ".claude.json"` stayed frozen at import, and `_install_claude_code_cli()`
    merged into the operator's real file even with `LLM_ROUTER_HOME` pointing at
    a sandbox.

    Found 2026-09-23 by gating the suite under an empty HOME: three tests
    reported writing `home:.claude.json` outside their sandbox, one of them the
    very test written to prove install() does not escape (`T-15`). Its
    parametrised list covers exactly the four names the original fix touched,
    which is why it could not see the fifth.

    Same resolution order as `claude_dir()`, deliberately: a sandbox that covers
    some of the writes is the kind that gets relied on and then surprises
    someone.

    AUD1218-CLAUDE-CONFIG-DIR: with ``CLAUDE_CONFIG_DIR`` set, Claude Code keeps
    this file INSIDE that directory (measured on 2.1.339, also when the variable
    names ``~/.claude`` itself); it is a sibling of ``~/.claude`` only when the
    variable is unset or empty.
    """
    patched = _override("_CLAUDE_JSON_PATH")
    if patched is not None:
        return patched
    base = _sandbox_claude_dir()
    if base:
        return base.parent / ".claude.json"
    if os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
        return paths.claude_config_dir() / ".claude.json"
    return Path.home() / ".claude.json"


def _sandbox_claude_dir() -> Path | None:
    """The sandboxed host-config dir, or None when this process is not sandboxed.

    "Sandboxed" is broader than the environment, and that breadth is the point.
    Dozens of tests isolate an install by monkeypatching `_HOOKS_DST` /
    `_SETTINGS_PATH` / `_RULES_DST` and never touch `LLM_ROUTER_HOME` — that is
    the supported idiom, documented in `_override()`. Checking only the env vars
    left those tests writing the operator's real `~/.claude.json`, which is the
    exact shape of T-15: a sandbox that covers some of the writes.

    The dir is derived from whichever name the caller actually patched, so
    siblings land beside it rather than beside the real `~/.claude`.
    """
    for name, is_dir in (
        ("_CLAUDE_DIR", True),
        ("_SETTINGS_PATH", False),
        ("_HOOKS_DST", False),
        ("_RULES_DST", False),
    ):
        v = _override(name)
        if v is not None:
            return v if is_dir else v.parent
    if os.environ.get("LLM_ROUTER_CLAUDE_DIR", "").strip():
        return claude_dir()
    from llm_router import paths as _paths

    return claude_dir() if _paths.is_isolated() else None


class _LazyHostPath(os.PathLike):
    """A ``Path`` that re-resolves every time it is used.

    T-15. `_CLAUDE_DIR` and its three derivatives were plain module constants
    built from `Path.home()` at import, so `LLM_ROUTER_HOME` could not redirect
    them and a "sandboxed" install wrote to the operator's real `~/.claude`.

    A module-level `__getattr__` fixes the timing but not the tests: dozens of
    them do `monkeypatch.setattr(install_hooks, "_HOOKS_DST", tmp)`, and
    monkeypatch's undo does `setattr(module, name, old_value)` — which, for a
    name served by `__getattr__`, BINDS a real global frozen at whatever it
    resolved to during that test, often a tmp_path that is then deleted. The
    leak outlives the test.

    A proxy round-trips safely: monkeypatch saves and restores this object
    unchanged, and every read of it still resolves afresh. Attribute access,
    `/`, `str()` and `os.fspath()` all delegate to the current real Path, so the
    ~118 existing call sites and every existing patch keep working.
    """

    __slots__ = ("_resolve",)

    def __init__(self, resolve) -> None:
        object.__setattr__(self, "_resolve", resolve)

    def _now(self) -> Path:
        return object.__getattribute__(self, "_resolve")()

    def __getattr__(self, name: str):
        return getattr(self._now(), name)

    def __truediv__(self, other):
        return self._now() / other

    def __rtruediv__(self, other):
        return other / self._now()

    def __fspath__(self) -> str:
        return str(self._now())

    def __str__(self) -> str:
        return str(self._now())

    def __repr__(self) -> str:
        return f"<lazy {self._now()}>"

    def __eq__(self, other) -> bool:
        return self._now() == (other._now() if isinstance(other, _LazyHostPath) else other)

    def __hash__(self) -> int:
        return hash(self._now())


_CLAUDE_DIR = _LazyHostPath(claude_dir)
_HOOKS_DST = _LazyHostPath(hooks_dst)
_RULES_DST = _LazyHostPath(rules_dir)
_SETTINGS_PATH = _LazyHostPath(settings_path)

# The router's own state lives here, and so — as of the first-run fixes — do the
# backups. Writing them next to the destination is what let ~/.claude/hooks and
# ~/.claude/rules grow to 697 files / 17 MB on a real host (issue #94).
def _state_dir():
    return paths.llm_router_home()

# How many timestamped backups to retain per file. The plain `<name>.bak`, which
# holds the FIRST captured hand-edit, is kept forever and does not count against
# this budget (RED1-8-03).
MAX_BACKUPS_PER_FILE = 3


def seed_usage_json() -> Path:
    """Write a placeholder usage.json so quota never renders as a fabricated 0%.

    Quota pressure is the headline of subscription mode, and it is populated by a
    PostToolUse hook that has not run yet at install time. Without this seed the
    statusline had no file to read and silently reported zeros next to hardcoded
    'remaining' strings. The `pending` flag lets every reader say "not measured
    yet" instead of inventing a number.
    """
    _state_dir().mkdir(parents=True, exist_ok=True)
    path = _state_dir() / "usage.json"
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and not existing.get("pending"):
                return path  # real data already present — never clobber it
        except (json.JSONDecodeError, OSError):
            pass
    tmp = path.with_suffix(f".json.{os.getpid()}.tmp")  # unique: a stale 0644 temp is never reopened
    with state_files.open_private(tmp, "w") as fh:
        fh.write(
            json.dumps(
                {
                    "pending": True,
                    "seeded_at": time.time(),
                    "note": "placeholder written by `llm-router install`; "
                    "replaced on the first usage refresh",
                }
            )
        )
    os.replace(tmp, path)
    return path


def _prune_backups(stem: str) -> None:
    """Keep at most MAX_BACKUPS_PER_FILE timestamped backups for one file."""
    backups_dir = _state_dir() / "backups"
    try:
        existing = sorted(
            backups_dir.glob(f"{stem}.*.bak"),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError:
        return
    for stale in existing[:-MAX_BACKUPS_PER_FILE] if len(existing) > MAX_BACKUPS_PER_FILE else []:
        try:
            stale.unlink()
        except OSError:
            pass


def _legacy_llm_router_paths() -> list[Path]:
    """RED2-4-01: pre-rebrand 'llm-router' artifacts that shipped before the
    LLM Router rename. The orphaned rules file contradicts the current advise-mode
    llm_router.md (it declares routing a HARD CONSTRAINT / forbids using your own
    tools), so it must be removed on install (migration) and uninstall. Never
    referenced by the current codebase; safe to delete."""
    paths = [rules_dir() / "llm-router.md"]
    hooks_dir = hooks_dst()
    if hooks_dir.exists():
        paths.extend(sorted(hooks_dir.glob("llm-router-*.py")))
    return paths


def _orphaned_managed_hooks() -> list[Path]:
    """Installed ``llm_router-*.py`` hooks this version no longer defines.

    Three generations of hook script were observed coexisting in ~/.claude/hooks
    on a real host: the current ``llm_router-*`` set, the pre-rebrand
    ``llm-router-*`` set, and a third-party router's. The pre-rebrand set was
    already reaped; hooks dropped from _HOOK_DEFS between versions were not, so
    they lingered forever — still on disk, referenced by nothing, and
    indistinguishable to the user from the live set.

    Only files this installer owns are considered. A hook belonging to another
    product is never a candidate, no matter how similar its name.
    """
    if not hooks_dst().exists():
        return []
    current = {installed for _src, installed, _ev, _m in _HOOK_DEFS}
    current |= {dst for _src, dst in _HOOK_SUPPORT_FILES}
    current |= {"llm_router-statusline.sh"}
    orphans = []
    for path in sorted(hooks_dst().glob("llm_router-*")):
        if path.name not in current and path.suffix in {".py", ".sh"}:
            orphans.append(path)
    return orphans


def _competing_router_hooks(settings: dict) -> list[str]:
    """Hook commands from a DIFFERENT router that are registered alongside ours.

    Two routers both firing UserPromptSubmit means every prompt is classified and
    held twice. We report it and let the user decide — silently deleting another
    product's files is precisely the overreach that produced issue #94.
    """
    found: list[str] = []
    for _event, groups in (settings.get("hooks") or {}).items():
        for group in groups or []:
            for hook in group.get("hooks", []) or []:
                cmd = hook.get("command", "")
                low = cmd.lower()
                if "llm_router" in low or "llm-router" in low:
                    continue
                # Another router is one that routes: it registers a prompt or
                # tool gate whose script name advertises routing.
                if any(k in low for k in ("auto-route", "enforce-route", "-route.py")):
                    found.append(cmd)
    return found


def _migrate_remove_legacy_llm_router() -> list[str]:
    """Remove the conflicting pre-rebrand llm-router.md/hooks on install/upgrade."""
    actions: list[str] = []
    for p in _legacy_llm_router_paths():
        if p.exists():
            try:
                p.unlink()
                actions.append(f"Removed conflicting legacy artifact {p}")
            except OSError:
                pass
    for p in _orphaned_managed_hooks():
        try:
            p.unlink()
            actions.append(f"Removed orphaned hook no longer shipped: {p.name}")
        except OSError:
            pass
    return actions


#: Files an earlier product name left in the host config. Nothing writes them any more and nothing
#: removed them (UX-13): the rules file was loaded into 166 of 187 sessions beside `llm_router.md`
#: and names a CLI that does not exist; the agent file names `mcp__<old name>__*` tools that do not
#: exist. Exactly these two paths, nothing matched by pattern. The old name is assembled from parts
#: because scripts/ci/check_identity.py forbids it as a literal in runtime code.
_OLD_NAME = "".join(("chu", "zom"))
_LEFTOVERS: tuple[tuple[str, str], ...] = (("rules", f"{_OLD_NAME}.md"), ("agents", f"{_OLD_NAME}-worker.md"))


def _leftover_path(kind: str, name: str) -> Path:
    base = rules_dir() if kind == "rules" else claude_dir() / kind
    return base / name


def remove_old_name_leftovers() -> list[str]:
    """Remove the old product's rules file and agent file from the host config, backing each up first.

    Only those two exact files, only when the content mentions the old name (so a file a user wrote
    under that name is left alone), and never when the backup cannot be written. The backup goes to
    ``<state>/backups/<name>.<date>.bak`` (``LLM_ROUTER_HOME`` honoured). Returns one line per file
    it looked at; an absent file produces no line.
    """
    actions: list[str] = []
    for kind, name in _LEFTOVERS:
        path = _leftover_path(kind, name)
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            actions.append(f"Left {path}: unreadable ({exc.__class__.__name__})")
            continue
        if _OLD_NAME not in text.lower():
            actions.append(f"Left {path}: it does not look like the old pre-rename install")
            continue
        try:
            backups = _state_dir() / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            backup = backups / f"{name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
            n = 0
            while backup.exists():
                n += 1
                backup = backups / f"{name}.{time.strftime('%Y%m%d-%H%M%S')}-{n}.bak"
            shutil.copy2(path, backup)
            path.unlink()
        except OSError as exc:
            actions.append(f"Left {path}: could not back it up and remove it ({exc.__class__.__name__})")
            continue
        actions.append(f"Removed old pre-rename file {path} (backup: {backup})")
    return actions


def _claw_code_dir() -> Path | None:
    """Return the claw-code config directory, or None if not detected.

    Detection order:
    1. ``~/.claw-code/`` (primary — same as Claude Code uses ``~/.claude/``)
    2. ``$XDG_CONFIG_HOME/claw-code/`` (Linux XDG fallback)
    """
    primary = Path.home() / ".claw-code"
    if primary.exists():
        return primary
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg:
        xdg_path = Path(xdg) / "claw-code"
        if xdg_path.exists():
            return xdg_path
    return None


def claw_code_settings_path() -> Path | None:
    """Return the claw-code settings.json path if claw-code is installed."""
    d = _claw_code_dir()
    return d / "settings.json" if d is not None else None

# Provider API keys — post-install validation reads the ONE catalog the resolver and the router use
# (``resolver.inventory.API_KEY_ENV``, same names as ``Config._PROVIDER_MAP``). UX-21: a private
# seven-entry copy here said "No external provider API keys found" on a machine with OPENROUTER_API_KEY
# and XAI_API_KEY set. ``PERPLEXITY_API_KEY`` is also read (the on-disk ``perplexity.key`` name).
_PERPLEXITY_ALIAS = "PERPLEXITY_API_KEY"
_SUBSCRIPTION_VAR = "LLM_ROUTER_CLAUDE_SUBSCRIPTION"

_RULES_VERSION_RE = re.compile(r"<!--\s*llm_router-rules-version:\s*(\d+)\s*-->")
_HOOK_VERSION_RE = re.compile(r"#\s*llm_router-hook-version:\s*(\d+)")


def _rules_version(path: Path) -> int:
    """Return the version number embedded in a rules file, or 0 if absent."""
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        m = _RULES_VERSION_RE.match(first_line)
        return int(m.group(1)) if m else 0
    except (OSError, IndexError):
        return 0


def _hook_version(path: Path) -> int:
    """Return the version number from a hook's second comment line, or 0 if absent."""
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[:5]:
            m = _HOOK_VERSION_RE.search(line)
            if m:
                return int(m.group(1))
        return 0
    except OSError:
        return 0


def _files_differ(src: Path, dst: Path) -> bool:
    """True if the two files' contents differ (byte comparison).

    Used by the content-aware update path (RED2-6-01) to detect a hook/rules
    file whose behaviour drifted from the bundled copy without a version bump.
    On any read error, report 'differ' so the safer action (re-copy) is taken.
    """
    try:
        return src.read_bytes() != dst.read_bytes()
    except OSError:
        return True


def _is_python(launcher: str) -> bool:
    """True when the last path component (either separator) starts with ``python``."""
    return re.split(r"[\\/]", launcher)[-1].startswith("python")


def _script_word(words: list[str]) -> str | None:
    """The script in ``<python> <script>.py ...`` or ``<binary> run-hook <script>.py ...``."""
    if len(words) >= 2 and _is_python(words[0]) and words[1].endswith(".py"):
        return words[1]
    if len(words) >= 3 and words[1] == _RUN_HOOK.strip() and words[2].endswith(".py"):
        return words[2]
    return None


# In an unquoted command, the launcher ends where an absolute script path begins.
_UNQUOTED_SCRIPT_START = re.compile(r" (run-hook )?(?=[/~]|[A-Za-z]:[\\/])")


def _command_script_path(command: str) -> Path | None:
    """Extract the script path from a hook command, if present.

    Reads both forms (AUD1218-HOOK-CMD-QUOTING): the quoted one ``_hook_command``
    writes, and the unquoted one older installs wrote, where a space in a path or a
    Windows backslash makes a shell-style split return the wrong words. Without the
    second, a re-install could not find its own broken entry and added a second one.
    """
    script: str | None = None
    quoted = '"' in command or "'" in command
    windows_style = re.search(r"[A-Za-z]:\\", command) is not None
    if quoted or not windows_style:
        try:
            script = _script_word(shlex.split(command))
        except ValueError:
            return None
    if script is None and not quoted:
        # Nothing is quoted. Split on spaces as written (shlex eats the backslashes
        # of a Windows path), then allow for a space inside a path.
        script = _script_word(command.split()) if windows_style else None
        if script is None:
            for match in _UNQUOTED_SCRIPT_START.finditer(command):
                launcher, rest = command[: match.start()], command[match.end():]
                if rest.endswith(".py") and (match.group(1) or _is_python(launcher)):
                    script = rest
                    break
    if script is None:
        return None
    if re.match(r"[A-Za-z]:\\", script):
        script = script.replace("\\", "/")  # one spelling for a Windows path, on any OS
    return Path(os.path.expanduser(script))


def _backup_before_overwrite(dst: Path) -> Path | None:
    """RED1-7-02: preserve the file about to be overwritten, so a hand-edited
    managed hook/rules file is never SILENTLY and PERMANENTLY destroyed.

    Returns the backup path or None if the backup could not be written (the
    caller MUST NOT overwrite when None is returned — RED1-8-02).

    RED1-8-03/RED2-8-02: never clobber an existing backup. The plain ``<dst>.bak``
    is written only if absent (it holds the FIRST captured edit) and is kept
    forever, so no user's original hand-edit is ever lost.

    Issue #94: subsequent drift events used to write a timestamped
    ``<dst>.<ts>.bak`` NEXT TO the destination and never pruned them, which grew
    ~/.claude/hooks and ~/.claude/rules to 697 files / 17 MB on a real host. Those
    now go to ``~/.llm-router/backups/`` and are capped at MAX_BACKUPS_PER_FILE,
    keeping the user's own directories clean and the history bounded.
    """
    try:
        primary = dst.with_suffix(dst.suffix + ".bak")
        if not primary.exists():
            shutil.copy2(dst, primary)
            return primary

        backups_dir = _state_dir() / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        alt = backups_dir / f"{dst.name}.{ts}.bak"
        # Guard the sub-second collision case so we still never clobber.
        n = 0
        while alt.exists():
            n += 1
            alt = backups_dir / f"{dst.name}.{ts}-{n}.bak"
        shutil.copy2(dst, alt)
        _prune_backups(dst.name)
        return alt
    except OSError:
        return None


# CHZ-SURF-01: stdlib-only support modules copied ALONGSIDE the hooks, so a hook
# running under an interpreter without `llm_router` importable can still load them by
# path. `tool_surface` answers "which tool name is actually registered?" — without
# it a hook has to guess, and guessing is what made every routing hint 404 under
# the consolidated default. (src relative to the package dir, dst under ~/.claude/hooks/)
_HOOK_SUPPORT_FILES: tuple[tuple[str, str], ...] = (
    ("tool_surface.py", "llm_router_tool_surface.py"),
    # The one reader of Claude's OAuth credentials (P1.8-c); the usage hooks load it by path.
    ("claude_creds.py", "llm_router_claude_creds.py"),
    # The status line's per-tick renderer (statusline-command.sh execs it).
    ("statusline_tick.py", "llm_router_statusline_tick.py"),
    # The full status line's segments (quota, context, money, health, last route),
    # computed by a detached refresher into the cache the script reads (P0.9-c).
    ("statusline_segments.py", "llm_router_statusline_segments.py"),
)


def _sync_hook_support_files() -> list[str]:
    """Copy the stdlib-only support modules next to the installed hooks.

    Content-addressed like the hooks themselves: re-copied whenever the bytes
    differ. These are generated artifacts (never hand-edited), so no backup dance
    is needed — but a failure is reported rather than swallowed, because a missing
    support module silently degrades routing hints.
    """
    msgs: list[str] = []
    for src_name, dst_name in _HOOK_SUPPORT_FILES:
        src = _PACKAGE_DIR / src_name
        dst = hooks_dst() / dst_name
        if not src.exists():
            continue
        try:
            if dst.exists() and not _files_differ(src, dst):
                continue
            hooks_dst().mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            msgs.append(f"Synced hook support module {dst_name}")
        except OSError as e:
            msgs.append(f"Failed to sync {dst_name}: {e} (routing hints may name unregistered tools)")
    return msgs


def check_and_update_hooks() -> list[str]:
    """Re-copy bundled hooks to ~/.claude/hooks/ if the installed versions are stale.

    Returns a list of human-readable update messages (one per updated hook).
    Called automatically on MCP server startup so existing users get hook updates
    after ``pip install --upgrade llm-routing`` without re-running install.
    Missing managed hooks are also restored.

    Existing files are overwritten when the bundled version is newer OR when the
    version stamps match but the installed bytes have drifted from the bundled
    copy (RED2-6-01: content changes without a stamp bump must still propagate).
    Before ANY such overwrite, the existing file is backed up to ``<name>.bak``
    and the backup path is reported (RED1-7-02: a user who hand-edited a managed
    hook must never silently lose that edit — it is recoverable and announced).
    """
    updates: list[str] = []
    updates.extend(_sync_hook_support_files())
    try:
        settings = _load_settings()
    except SettingsUnreadable:
        settings = {}  # read-only here (legacy-alias lookup); this function never saves settings
    for src_name, dst_name, _event, _matcher in _HOOK_DEFS:
        src = _HOOKS_SRC / src_name
        dst = hooks_dst() / dst_name
        if not src.exists():
            continue

        src_v = _hook_version(src)
        if not dst.exists():
            try:
                hooks_dst().mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                if sys.platform != "win32":
                    dst.chmod(0o755)
                updates.append(f"Restored missing {dst_name} v{src_v}")
            except OSError as e:
                updates.append(f"Failed to restore {dst_name}: {e}")
        else:
            dst_v = _hook_version(dst)
            # RED2-6-01: content-aware, not purely version-stamp-gated. We never
            # downgrade (src_v < dst_v is left alone).
            _drifted = src_v == dst_v and _files_differ(src, dst)
            if src_v > dst_v or _drifted:
                # RED1-8-02: if the backup cannot be written, do NOT overwrite —
                # a hand-edited file must never be destroyed with no recovery path.
                backup = _backup_before_overwrite(dst)  # RED1-7-02
                if backup is None:
                    updates.append(
                        f"SKIPPED {dst_name}: could not back up existing file — "
                        f"update NOT applied (previous content preserved)"
                    )
                else:
                    try:
                        shutil.copy2(src, dst)
                        if sys.platform != "win32":
                            dst.chmod(0o755)
                        _where = f" (previous saved to {backup.name})"
                        if _drifted:
                            updates.append(f"Refreshed {dst_name} (content drift at v{src_v}){_where}")
                        else:
                            updates.append(f"Updated {dst_name} v{dst_v} → v{src_v}{_where}")
                    except OSError as e:
                        updates.append(f"Failed to update {dst_name}: {e}")

        legacy_msg = _sync_legacy_hook_alias(hooks_dst(), settings, src_name, dst_name, src)
        if legacy_msg:
            updates.append(legacy_msg)
    return updates


# The rules section that teaches the text-job placeholder (`git commit -m "${LLM_TEXT:?}"`, and for a pull
# request `gh pr create ... --body "${LLM_TEXT:?}"`) is marked up in the template and rendered per part.
# The commit part is rendered only when ALL hold:
#   (a) settings.json registers the text-job-bind hook. Why: pip upgrades refresh the rules but never
#       register hooks, and a model taught the placeholder without the hook writes commands the shell
#       aborts (`LLM_TEXT: parameter not set`);
#   (b) a passed local-check lane exists for commit_message. Why: without one the hook denies every
#       placeholder commit (`no_lane`) right away, and nothing tells the model to stop;
#   (c) LLM_ROUTER_LOCAL_TEXT_JOBS is not set to an "off" value, the same test the hook makes (`flag_off`).
# The pull-request part also needs a passed pr_description lane. Otherwise the plain text-job guidance is
# what the file says; with only a commit lane it says pull request bodies are written normally.
#
# Marker lines in the template (each on a line of its own, never shown to the model):
#   <!-- llm_router-text-job-bind:begin commit -->   kept when the commit part is wanted
#   <!-- llm_router-text-job-bind:begin pr -->       kept when the pull-request part is wanted too
#   <!-- llm_router-text-job-bind:begin no-pr -->    kept when only the commit part is wanted
#   <!-- llm_router-text-job-bind:end -->            closes the innermost region; regions nest
_TEXT_JOB_BIND_HOOK = "llm_router-text-job-bind.py"
_TEXT_JOB_BIND_LANE_JOB = "commit_message"
_TEXT_JOB_BIND_PR_LANE_JOB = "pr_description"
#: A typical job input, for the lane's "input fits" guard (a lane measured on small prompts only is not one).
_TEXT_JOB_BIND_TYPICAL_INPUT_CHARS = 8000
#: The hook's own switch (text_job_bind.engine): set to anything but these, local text jobs are off.
_TEXT_JOB_BIND_FLAG = "LLM_ROUTER_LOCAL_TEXT_JOBS"
_TEXT_JOB_BIND_FLAG_ON = frozenset({"1", "true", "on", "yes"})
#: What only the pull-request part of the rules contains (the example line).
_TEXT_JOB_BIND_PR_EXAMPLE = "gh pr create"
_BIND_MARKER_LINE_RE = re.compile(r"^<!-- llm_router-text-job-bind:(?:begin (?P<cond>[a-z-]+)|end) -->$", re.M)


def text_job_bind_registered() -> bool:
    """True when the Claude settings file registers the text-job-bind PreToolUse hook. Read-only.

    Looks at the file the installer itself writes (``settings_path()``, so LLM_ROUTER_CLAUDE_DIR /
    LLM_ROUTER_HOME / HOME are honoured exactly as ``install()`` honours them). Anything unreadable or
    malformed counts as "not registered": the safe answer for a rules file that must not teach what
    cannot run.
    """
    try:
        settings = _load_settings()
        entries = (settings.get("hooks") or {}).get("PreToolUse") or []
        for entry in entries:
            for handler in (entry.get("hooks") or []) if isinstance(entry, dict) else []:
                command = handler.get("command") if isinstance(handler, dict) else None
                if isinstance(command, str) and command.strip().rstrip("'\"").endswith(_TEXT_JOB_BIND_HOOK):
                    return True
    except Exception:  # noqa: BLE001 — a settings file we cannot read is "not registered"
        pass
    return False


def text_job_bind_flag_off() -> bool:
    """True when LLM_ROUTER_LOCAL_TEXT_JOBS is set to anything but 1/true/on/yes (the hook's own test).

    The real process environment wins; when it does not set the variable, the user's own ``$LLM_ROUTER_HOME/.env`` is
    read for it (and nothing else of that file is applied). The MCP server renders the rules while it is being imported,
    BEFORE it loads that file into its environment, so an off switch kept only there would otherwise be invisible here
    and the rules would teach a placeholder the hook then refuses (``flag_off``).
    """
    if _TEXT_JOB_BIND_FLAG in os.environ:
        raw = os.environ[_TEXT_JOB_BIND_FLAG]
    else:
        try:
            from llm_router.env_loader import user_dotenv_value

            raw = user_dotenv_value(_TEXT_JOB_BIND_FLAG) or ""
        except Exception:  # noqa: BLE001 -- an unreadable .env is "no setting here", never a failed render
            raw = ""
    raw = raw.strip().lower()
    return bool(raw) and raw not in _TEXT_JOB_BIND_FLAG_ON


def text_job_bind_lane_available(job: str = _TEXT_JOB_BIND_LANE_JOB) -> bool:
    """True when local text jobs are not switched off and a passed local-check lane for ``job`` is usable now.

    Read-only. The lane test is the router's own (``eligibility_routing.passed_lane_available``): files only
    (``local_routing.json``, ``local_eligibility.json``, the discovery cache's digests), no HTTP and no model
    call. It imports the router's provider module only when an enabled passed lane exists to be checked
    against the router's context settings. Any failure counts as "no lane": plain guidance, never an exception.
    """
    if text_job_bind_flag_off():
        return False
    try:
        from llm_router import eligibility_routing

        return bool(
            eligibility_routing.passed_lane_available(job, _TEXT_JOB_BIND_TYPICAL_INPUT_CHARS, time.time())
        )
    except Exception:  # noqa: BLE001 — a lane check that fails is "no lane"
        return False


def text_job_bind_parts() -> tuple[bool, bool]:
    """(commit part, pull-request part) of the placeholder rules to render now.

    The commit part needs the hook registered and a passed commit_message lane (and the off switch not set);
    the pull-request part needs a passed pr_description lane as well. A hook that is not registered decides
    it before any lane is looked up.
    """
    if not text_job_bind_registered() or not text_job_bind_lane_available(_TEXT_JOB_BIND_LANE_JOB):
        return False, False
    return True, text_job_bind_lane_available(_TEXT_JOB_BIND_PR_LANE_JOB)


def _render_text_job_bind_blocks(text: str, *, commit: bool, pr: bool) -> str:
    """Apply the marker regions of the template. Pure; marker lines never reach the output.

    A dropped region leaves no extra blank line behind. A marker line it does not know drops its region.
    """
    keep = {"commit": commit, "pr": commit and pr, "no-pr": commit and not pr}
    out: list[str] = []
    stack: list[bool] = []
    dropped = False
    for line in text.splitlines(keepends=True):
        m = _BIND_MARKER_LINE_RE.match(line.rstrip("\r\n"))
        if m:
            if m.group("cond"):
                stack.append(keep.get(m.group("cond"), False))
            elif stack:
                stack.pop()
            continue
        if not all(stack):
            dropped = True
            continue
        if dropped and not line.strip() and out and not out[-1].strip():
            dropped = False
            continue
        dropped = False
        out.append(line)
    return "".join(out)


def _render_text_job_bind_section(text: str) -> str:
    """The template with its placeholder regions kept or dropped by ``text_job_bind_parts``.

    A template without markers (every other host's rules) is returned untouched, without reading settings
    or checking a lane.
    """
    if not _BIND_MARKER_LINE_RE.search(text):
        return text
    commit, pr = text_job_bind_parts()
    return _render_text_job_bind_blocks(text, commit=commit, pr=pr)


def _localized_rules_text(src: Path) -> str:
    """Bundled rules text with every tool name resolved for the ACTIVE tier.

    CHZ-SURF-01: the rules file is loaded into EVERY session and is the single
    strongest teacher of which tool to call. Shipping it with the legacy names
    while the default tier registers only the doors trained the model, in every
    session, to make a call that fails. Localizing at install/refresh time is the
    right boundary: the file is re-synced on upgrade and by the server at startup.

    The text-job placeholder section is rendered per part (``text_job_bind_parts``): the commit part only
    while the text-job-bind hook is registered AND a passed commit_message lane exists AND the off switch
    is not set; the pull-request part also needs a passed pr_description lane. The result therefore depends
    on settings.json, the local-check state and the environment, which is why callers compare the rendered
    text with the installed text rather than a version number. This function only reads; it never writes.
    """
    text = _render_text_job_bind_section(src.read_text(encoding="utf-8"))
    try:
        return localize(text)
    except Exception:  # noqa: BLE001 — never fail an install over cosmetics
        return text


class TextJobBindGap(NamedTuple):
    """A mismatch between the installed rules and the text-job-bind hook registration."""

    level: str  # "danger": the model is taught a placeholder nothing replaces; "info": the reverse
    message: str
    fix: str


def text_job_bind_rules_gap() -> TextJobBindGap | None:
    """Compare the installed rules file with the hook registration, the switch and the lanes. Read-only.

    None when they agree and nothing is left to do.
    danger: the rules teach a placeholder (either part) but the hook is not registered or its file is
            missing, so every placeholder commit or PR aborts with ``LLM_TEXT: parameter not set``.
    info:   the hook is registered but the rules differ from what would be rendered now, or render the
            commit part only. Nothing aborts: a placeholder the hook cannot serve is denied at once
            (``no_lane`` / ``flag_off``) and the model writes the text itself.
    """
    rules = rules_dir() / "llm_router.md"
    try:
        text = rules.read_text(encoding="utf-8")
    except OSError:
        return None  # no rules installed: a different finding, reported elsewhere
    teaches = PLACEHOLDER in text
    teaches_pr = teaches and _TEXT_JOB_BIND_PR_EXAMPLE in text
    registered = text_job_bind_registered()
    hook_file = hooks_dst() / _TEXT_JOB_BIND_HOOK
    if teaches and not (registered and hook_file.is_file()):
        why = (
            f"is not registered in {settings_path()}"
            if not registered
            else f"is registered but its file {hook_file} is missing"
        )
        return TextJobBindGap(
            "danger",
            f"{rules} teaches the commit/PR placeholder {PLACEHOLDER} but the text-job-bind hook {why}: "
            "every placeholder `git commit` / `gh pr create` aborts with 'LLM_TEXT: parameter not set'",
            "run `llm-router install` (registers the hook and re-renders the rules); or restart the "
            "MCP server, which re-renders the rules without the placeholder section",
        )
    if not registered:
        return None
    refresh = "restart the MCP server or run `llm-router install` to refresh the rules"
    job = _TEXT_JOB_BIND_LANE_JOB
    pr_job = _TEXT_JOB_BIND_PR_LANE_JOB
    if text_job_bind_flag_off():
        off = f"{_TEXT_JOB_BIND_FLAG} turns local text jobs off here"
        if teaches:
            return TextJobBindGap(
                "info",
                f"{rules} teaches the placeholder but {off}, so each placeholder command is denied (flag_off)",
                f"{refresh} without the section, or unset {_TEXT_JOB_BIND_FLAG}",
            )
        return TextJobBindGap(
            "info",
            f"hook registered, rules plain: {off}, so the model writes commit messages and PR bodies itself",
            f"unset {_TEXT_JOB_BIND_FLAG}; the rules add the placeholder section at the next MCP server start",
        )
    if not text_job_bind_lane_available(job):
        if teaches:
            return TextJobBindGap(
                "info",
                f"{rules} teaches the placeholder but no passed lane for {job} exists now, so "
                "each placeholder command is denied (no_lane)",
                f"{refresh} without the section; `llm-router local-check` creates the lane",
            )
        return TextJobBindGap(
            "info",
            f"hook registered, rules plain: no passed lane for {job} yet, so the model "
            "still writes commit messages and PR bodies itself",
            "run `llm-router local-check`; the rules add the placeholder section at the next MCP server start",
        )
    if not teaches:
        return TextJobBindGap(
            "info",
            f"the text-job-bind hook is registered and a passed lane for {job} exists, but "
            f"{rules} does not teach the placeholder yet, so the model still writes commit messages itself",
            refresh,
        )
    if text_job_bind_lane_available(pr_job):
        if not teaches_pr:
            return TextJobBindGap(
                "info",
                f"a passed lane for {pr_job} exists but {rules} teaches the commit placeholder only, so the "
                "model still writes PR bodies itself",
                refresh,
            )
        return None
    if teaches_pr:
        return TextJobBindGap(
            "info",
            f"{rules} teaches the PR placeholder but no passed lane for {pr_job} exists now, so each "
            "`gh pr create` placeholder is denied (no_lane)",
            f"{refresh} without the PR part; `llm-router local-check` creates the lane",
        )
    return TextJobBindGap(
        "info",
        f"rules teach commit messages only: no passed lane for {pr_job} yet, so PR bodies are written normally",
        "run `llm-router local-check`; the rules add the PR part at the next MCP server start",
    )


def _rules_content_differs(src: Path, dst: Path, rendered: str | None = None) -> bool:
    """Compare the INSTALLED file against what we would install now.

    Must compare against the localized text, not the raw bundle — otherwise the
    two never match and every startup reports a spurious rules refresh. That text
    depends on settings.json and the lane state (the text-job placeholder section), so
    registering or removing the hook, or a lane appearing or going, changes the answer. ``rendered`` lets a caller that will also
    write the text compare and write the same string.
    """
    try:
        return dst.read_text(encoding="utf-8") != (_localized_rules_text(src) if rendered is None else rendered)
    except OSError:
        return True


def check_and_update_rules() -> str | None:
    """Re-copy bundled rules to ~/.claude/rules/ if the installed version is stale.

    Returns a status message if an update was applied, None if already up-to-date.
    Called automatically on MCP server startup so existing users get rule updates
    after ``pip install --upgrade llm-routing`` without re-running install.
    """
    rules_src = _RULES_SRC / "llm_router.md"
    rules_dst = rules_dir() / "llm_router.md"

    if not rules_src.exists():
        return None

    src_version = _rules_version(rules_src)
    dst_version = _rules_version(rules_dst)

    # RED2-6-03: content-aware, same as check_and_update_hooks. Re-copy when the
    # bundled version is newer OR the versions match but the installed rules drifted
    # from bundled (a content change that forgot to bump the version stamp). Never
    # downgrade. Without this, a reworded rules file silently never reaches users.
    # The rendered text depends on settings.json and the local-check state (the text-job
    # placeholder section is present only while the hook is registered AND a passed
    # commit_message lane exists), so this comparison, not the version number, is what adds
    # the section once both hold and removes it when either stops. Same state, same text:
    # repeated refreshes return None.
    if src_version < dst_version:
        return None
    rendered = _localized_rules_text(rules_src)
    _drifted = src_version == dst_version and _rules_content_differs(rules_src, rules_dst, rendered)
    if src_version == dst_version and not _drifted:
        return None

    rules_dir().mkdir(parents=True, exist_ok=True)
    # RED1-7-02 / RED1-8-02: back up a possibly hand-edited rules file before
    # overwriting; if the backup cannot be written, skip the overwrite so the
    # user's content is never destroyed without a recovery path.
    _where = ""
    _before = ""
    if rules_dst.exists():
        try:
            _before = rules_dst.read_text(encoding="utf-8")
        except OSError:
            pass
        backup = _backup_before_overwrite(rules_dst)
        if backup is None:
            return (
                "SKIPPED routing rules update: could not back up existing file "
                "— update NOT applied (previous content preserved)"
            )
        _where = f" (previous saved to {backup.name})"
    rules_dst.write_text(rendered, encoding="utf-8")
    if _drifted:
        if (PLACEHOLDER in rendered) != (PLACEHOLDER in _before):
            _why = (
                "added: hook registered and a passed commit_message lane"
                if PLACEHOLDER in rendered
                else "removed: hook not registered, no passed commit_message lane, or local text jobs off"
            )
            return f"Refreshed routing rules (text-job placeholder section {_why}){_where}"
        if (_TEXT_JOB_BIND_PR_EXAMPLE in rendered) != (_TEXT_JOB_BIND_PR_EXAMPLE in _before):
            _why = (
                "added: a passed pr_description lane"
                if _TEXT_JOB_BIND_PR_EXAMPLE in rendered
                else "removed: no passed pr_description lane"
            )
            return f"Refreshed routing rules (text-job PR placeholder {_why}){_where}"
        return f"Refreshed routing rules (content drift at v{src_version}){_where}"
    return f"Updated routing rules v{dst_version} → v{src_version}{_where}"


# Hook definitions: (source_filename, dest_filename, event, matcher)
_HOOK_DEFS = [
    ("session-start.py", "llm_router-session-start.py", "SessionStart", ""),
    ("auto-route.py", "llm_router-auto-route.py", "UserPromptSubmit", ""),
    ("status-bar.py", "llm_router-status-bar.py", "UserPromptSubmit", ""),
    ("enforce-route.py", "llm_router-enforce-route.py", "PreToolUse", ""),
    ("agent-route.py", "llm_router-agent-route.py", "PreToolUse", "Agent"),
    # D-360 / W7: binds `git commit -m "${LLM_TEXT:?}"` and `gh pr create --body "${LLM_TEXT:?}"` to the
    # local text job: it writes the checked text to a file and rewrites the command to read it. It waits
    # on a local model, so it registers its own timeout (_HOOK_TIMEOUTS below). Claude Code only.
    ("text-job-bind.py", "llm_router-text-job-bind.py", "PreToolUse", "Bash"),
    ("subagent-start.py", "llm_router-subagent-start.py", "SubagentStart", ""),
    ("usage-refresh.py", "llm_router-usage-refresh.py", "PostToolUse", "llm_|mcp__llm_router__llm"),
    ("cc-usage-track.py", "llm_router-cc-usage-track.py", "PostToolUse", "Agent"),
    # F5: releases the agent-depth slot agent-route.py's PreToolUse[Agent] took,
    # so depth is a LIVE nesting count. Without it, 3 lifetime spawns block all
    # further agents for the session.
    ("agent-depth-release.py", "llm_router-agent-depth-release.py", "PostToolUse", "Agent"),
    ("playwright-compress.py", "llm_router-playwright-compress.py", "PostToolUse", ""),
    ("bash-compress.py", "llm_router-bash-compress.py", "PostToolUse", ""),
    ("context-capture.py", "llm_router-context-capture.py", "PostToolUse", ""),
    ("session-end.py", "llm_router-session-end.py", "Stop", ""),
    # P0.1: the same script on SessionEnd is the only place the session context
    # store is archived. Stop fires after every turn, so archiving there wiped
    # the context after turn 1 (docs/BUGS.md).
    ("session-end.py", "llm_router-session-end.py", "SessionEnd", ""),
]

# Codex delegation inside agent-route.py can run `codex exec` for up to five
# minutes (LLM_ROUTER_SUBAGENT_CLI_TIMEOUT, default 300s — measured: median 91s,
# 7/17 real tasks over 120s, max 223s). Claude Code's own PreToolUse wall-clock
# kill is silent on expiry (no output, indistinguishable from "declined to route"). The host's
# documented default for a command hook is 600s, 30s on UserPromptSubmit
# (code.claude.com/docs/en/hooks.md, "Common fields"); this comment used to say 60s, and a
# hook registered without a timeout is not covered by the 60s that hook_latency.DEFAULT_TIMEOUT_MS
# still assumes. Without a per-hook override on a hook whose event has the short default, a 300s
# codex subprocess would be killed before it can finish. 320s gives the subprocess 20s of margin to exit and report.
#
# Keyed by installed_name (not source name) rather than added as a 5th _HOOK_DEFS
# column: _HOOK_DEFS's 4-tuple shape is destructured in ~10 other call sites
# (verify.py, doctor.py, build_plugin_bundle.py, several tests that monkeypatch
# or unpack it directly) that have nothing to do with timeouts. A side table
# keeps this change local to the two places that actually register hooks.
#
# _DELEGATION_MARGIN_SEC is the gap agent-route.py's own delegation budget must
# leave below this: the codex subprocess has to finish AND the hook has to read
# its output and exit, inside this gap, before Claude Code's wall-clock kill
# fires. agent-route.py imports both constants (fail-open to the same literals
# if the import itself fails) so a LLM_ROUTER_SUBAGENT_CLI_TIMEOUT override can
# never ask for more delegation time than the installed hook timeout allows —
# that combination is a silent kill with no trace of why.
_AGENT_ROUTE_HOOK_TIMEOUT_SEC = 320
_DELEGATION_MARGIN_SEC = 20
_HOOK_TIMEOUTS: dict[str, int] = {
    "llm_router-agent-route.py": _AGENT_ROUTE_HOOK_TIMEOUT_SEC,
    # The text-job-bind hook waits on a local model for up to BUDGET_SEC and must answer (even
    # with a deny) before the host's SILENT kill, which would let the placeholder command run.
    # The two numbers live in text_job_bind.limits; a test pins them together.
    "llm_router-text-job-bind.py": _TEXT_JOB_BIND_HOOK_TIMEOUT_SEC,
}

# Handlers that run only for matching tool calls. Claude Code (2.1.x) takes an optional ``"if"`` on a hook
# handler, written in permission-rule syntax: the hook process is not spawned unless the call matches, so a
# hang or a crash in it cannot touch any other Bash call. Keyed by installed_name like _HOOK_TIMEOUTS, for
# the same reason (the _HOOK_DEFS 4-tuple is destructured in ~10 other places). ``Bash(*LLM_TEXT*)``: a
# command containing the text-job placeholder anywhere, in any subcommand of a compound command; Claude Code
# also spawns the hook, whatever the pattern, for a command it cannot read statically ($VAR, $(...)), and the
# hook's own fast path then exits at once. A host that predates the field runs the hook for every Bash call.
_HOOK_IF: dict[str, str] = {
    "llm_router-text-job-bind.py": "Bash(*LLM_TEXT*)",
}

# Hooks that work on Claude Code only, keyed by installed_name like the two tables above. The plugin
# bundle for any other host (Codex) leaves them out. ``text-job-bind``: the ``LLM_TEXT`` placeholder
# convention and the PreToolUse ``updatedInput`` protocol that rewrites the Bash command are Claude Code's;
# on another host the hook would never rewrite anything and the placeholder would abort the shell.
_CLAUDE_ONLY_HOOKS: frozenset[str] = frozenset({"llm_router-text-job-bind.py"})

# Sidecar shell scripts session-start.py shells out to (start-ollama.sh,
# start-pxpipe.sh) — not hook-event scripts themselves (no event/matcher to
# register), just plain files that must land next to it. These were never
# wired into install() at all: same-named source/dest, so no llm_router- prefix
# rename like the Python hooks above get.
_SIDECAR_SCRIPTS = ["start-ollama.sh", "start-pxpipe.sh"]

# claw-code hook definitions: same as above except:
#   - cc-usage-track.py omitted (no Anthropic OAuth subscription in claw-code)
#   - session-end and status-bar use claw-code variants (no CC pressure sections)
_CLAW_CODE_HOOK_DEFS = [
    ("session-start.py",            "llm_router-session-start.py",  "SessionStart",     ""),
    ("auto-route.py",               "llm_router-auto-route.py",     "UserPromptSubmit", ""),
    ("status-bar-clawcode.py",      "llm_router-status-bar.py",     "UserPromptSubmit", ""),
    ("enforce-route.py",            "llm_router-enforce-route.py",  "PreToolUse",       ""),
    ("agent-route.py",              "llm_router-agent-route.py",    "PreToolUse",       "Agent"),
    ("subagent-start.py",           "llm_router-subagent-start.py", "SubagentStart",    ""),
    ("usage-refresh.py",            "llm_router-usage-refresh.py",      "PostToolUse",  "llm_|mcp__llm_router__llm"),
    # F5: release the agent-depth slot (claw-code also uses the agent-route.py incrementer).
    ("agent-depth-release.py",      "llm_router-agent-depth-release.py", "PostToolUse",  "Agent"),
    ("playwright-compress.py",      "llm_router-playwright-compress.py", "PostToolUse",  ""),
    ("bash-compress.py",            "llm_router-bash-compress.py",       "PostToolUse",  ""),
    ("context-capture.py",          "llm_router-context-capture.py",     "PostToolUse",  ""),
    ("session-end-clawcode.py",     "llm_router-session-end.py",         "Stop",         ""),
]


class SettingsUnreadable(Exception):
    """An existing Claude settings file that cannot be read as a JSON object.

    AUD1218-SETTINGS-ENCODING. ``str()`` of it is the one plain line a command
    prints before it exits non-zero: the file, the error, and what to do.
    """

    def __init__(self, path: Path, error: object) -> None:
        self.path = path
        self.error = error
        super().__init__(
            f"llm-router: cannot read {path}: {error}. Nothing was changed. "
            "The file must be UTF-8 JSON with an object at the top level: "
            "fix it or move it aside, then run the command again."
        )


def _load_settings() -> dict:
    """Claude's settings.json as a dict; ``{}`` when the file is missing or empty.

    AUD1218-SETTINGS-ENCODING. The file is read as UTF-8 with an optional BOM,
    never in the machine's default encoding (cp1252 on Western Windows turned
    ``José`` into ``JosÃ©``). An existing file that does not decode or parse
    raises ``SettingsUnreadable``: this used to return ``{}``, and the caller
    then saved a file holding only llm_router's own entries over the user's
    settings (a UTF-8 BOM was enough to get there).
    """
    path = settings_path()
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text) if text.strip() else {}
    except (OSError, ValueError) as exc:  # ValueError: JSONDecodeError and UnicodeDecodeError
        raise SettingsUnreadable(path, exc) from exc
    if not isinstance(data, dict):
        raise SettingsUnreadable(path, f"the top level is a JSON {type(data).__name__}, not an object")
    return data


def _save_settings(settings: dict) -> None:
    """Write settings.json atomically, backing up an unparseable existing file.

    CHZ-PKG-008: ``_load_settings`` silently returns ``{}`` when the existing
    settings.json can't be parsed, so a malformed-but-user-authored file was
    then overwritten and lost with no backup. Before overwriting, if the current
    file exists and does NOT parse as JSON, copy it to a timestamped ``.bak`` so
    the user can recover it. The write itself is atomic (tmp + os.replace).

    AUD1218-SETTINGS-ENCODING: ``_load_settings`` now raises on such a file, so
    the backup branch is only reached by a caller that saves without loading.
    The file is written as UTF-8, whatever the machine's default encoding is.
    """
    import time

    settings_path().parent.mkdir(parents=True, exist_ok=True)
    if settings_path().exists():
        try:
            json.loads(settings_path().read_text(encoding="utf-8-sig"))
        except (ValueError, OSError):
            try:
                backup = settings_path().with_name(
                    f"settings.json.corrupt.{int(time.time())}.bak"
                )
                backup.write_bytes(settings_path().read_bytes())
            except OSError:
                pass
    tmp = settings_path().with_name("settings.json.tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, settings_path())


def _legacy_alias_path(hooks_dir: Path, src_name: str, dst_name: str) -> Path | None:
    """Return the legacy unprefixed hook path for a managed hook, if any."""
    if src_name == dst_name or not dst_name.startswith("llm_router-"):
        return None
    return hooks_dir / src_name


def _settings_reference_path(settings: dict, hook_path: Path) -> bool:
    """Return True when any configured hook command targets ``hook_path``."""
    normalized_target = Path(os.path.expanduser(str(hook_path)))
    for event_entries in settings.get("hooks", {}).values():
        for entry in event_entries:
            if not isinstance(entry, dict):
                continue
            for hook in entry.get("hooks", []):
                command_path = _command_script_path(hook.get("command", ""))
                if command_path == normalized_target:
                    return True
    return False


def _sync_legacy_hook_alias(
    hooks_dir: Path,
    settings: dict,
    src_name: str,
    dst_name: str,
    src: Path,
) -> str | None:
    """Keep an existing llm_router legacy alias in sync with the canonical hook.

    We only sync unprefixed hook aliases when they are clearly managed by
    llm_router already, or when settings explicitly reference the alias path and
    the alias file is missing. This avoids overwriting unrelated third-party
    hook files with generic names like ``auto-route.py``.
    """
    alias_path = _legacy_alias_path(hooks_dir, src_name, dst_name)
    if alias_path is None:
        return None

    alias_exists = alias_path.exists()
    alias_managed = alias_exists and _hook_version(alias_path) > 0
    alias_referenced = _settings_reference_path(settings, alias_path)
    if not alias_managed and not (alias_referenced and not alias_exists):
        return None

    src_v = _hook_version(src)
    alias_v = _hook_version(alias_path) if alias_exists else 0
    if alias_exists and alias_v >= src_v:
        return None

    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, alias_path)
        if sys.platform != "win32":
            alias_path.chmod(0o755)
    except OSError as e:
        return f"Failed to sync legacy alias {src_name}: {e}"

    if alias_exists:
        return f"Updated legacy alias {src_name} v{alias_v} → v{src_v}"
    return f"Restored legacy alias {src_name} v{src_v}"


def _remove_legacy_hook_alias(hooks_dir: Path, src_name: str, dst_name: str) -> str | None:
    """Remove a managed legacy alias if it exists."""
    alias_path = _legacy_alias_path(hooks_dir, src_name, dst_name)
    if alias_path is None or not alias_path.exists() or _hook_version(alias_path) == 0:
        return None
    try:
        alias_path.unlink()
    except OSError as e:
        return f"Failed to remove legacy alias {src_name}: {e}"
    return f"Removed legacy alias {alias_path}"


def _normalize_command(command: str) -> str:
    """Normalize a hook command for comparison.

    Python hook commands are compared by script path rather than interpreter
    path so repeated installs with ``python`` vs ``python3`` or different venv
    shim paths do not create duplicate registrations.
    """
    try:
        script_path = _command_script_path(command)
    except ValueError:
        script_path = None

    if script_path is not None:
        return f"python::{script_path}"
    return command


def _existing_hook_timeout(
    settings: dict, event: str, matcher: str, command: str
) -> int | None:
    """The ``"timeout"`` already registered for ``command``, or ``None``.

    Looked up BEFORE calling ``_register_hook`` (which mutates in place), so an
    upgrade-in-place can report what it changed, old → new, instead of just
    "normalized".
    """
    normalized_cmd = _normalize_command(command)
    hooks = settings.get("hooks", {})
    event_hooks = hooks.get(event, []) if isinstance(hooks, dict) else []
    for entry in event_hooks:
        if not isinstance(entry, dict) or entry.get("matcher", "") != matcher:
            continue
        for hook in entry.get("hooks", []):
            if isinstance(hook, dict) and _normalize_command(hook.get("command", "")) == normalized_cmd:
                return hook.get("timeout")
    return None


def _existing_hook_if(settings: dict, event: str, matcher: str, command: str) -> str | None:
    """The ``"if"`` rule already registered for ``command``, or ``None`` (the twin of
    :func:`_existing_hook_timeout`, for the report of what an upgrade changed)."""
    normalized_cmd = _normalize_command(command)
    hooks = settings.get("hooks", {})
    event_hooks = hooks.get(event, []) if isinstance(hooks, dict) else []
    for entry in event_hooks:
        if not isinstance(entry, dict) or entry.get("matcher", "") != matcher:
            continue
        for hook in entry.get("hooks", []):
            if isinstance(hook, dict) and _normalize_command(hook.get("command", "")) == normalized_cmd:
                return hook.get("if")
    return None


def _hook_is_registered(
    settings: dict, event: str, matcher: str, command: str, timeout: int | None = None,
    if_rule: str | None = None,
) -> bool:
    """Return True when the nested Claude Code hook settings contain a command.

    ``timeout``, when given, must also match the registered entry's
    ``"timeout"`` field — otherwise a hook whose command is unchanged but whose
    required wall-clock override has drifted (e.g. after a code update raises
    ``_AGENT_ROUTE_HOOK_TIMEOUT_SEC``) is wrongly reported as already correct
    and the install() fast path skips re-registering it.
    """
    normalized_cmd = _normalize_command(command)
    hooks = settings.get("hooks", {})
    event_hooks = hooks.get(event, []) if isinstance(hooks, dict) else []
    for entry in event_hooks:
        if not isinstance(entry, dict) or entry.get("matcher", "") != matcher:
            continue
        for hook in entry.get("hooks", []):
            if isinstance(hook, dict) and _normalize_command(hook.get("command", "")) == normalized_cmd:
                if timeout is not None and hook.get("timeout") != timeout:
                    return False
                if if_rule is not None and hook.get("if") != if_rule:
                    return False
                if not _runs_the_same_script(hook.get("command", ""), command):
                    return False
                return True
    return False


def _runs_the_same_script(registered: str, command: str) -> bool:
    """True when a shell hands the launcher the same words for both commands.

    ``_normalize_command`` recognises an entry an older install wrote unquoted on a
    path with a space (or, on Windows, with backslashes) as ours. That entry cannot
    run. This is what tells install() to rewrite it instead of reporting it as
    already correct (AUD1218-HOOK-CMD-QUOTING). A different interpreter in front of
    the same, intact script path is still the same registration.

    FU1220-WINDOWS-FU: on Windows the installer writes a spaced launcher in its 8.3 form
    (unquoted, for PowerShell). A registration that still QUOTES that launcher is drift,
    so it is rewritten. POSIX never writes double quotes, so this does not touch it.
    """
    try:
        if shlex.split(registered)[1:] != shlex.split(command)[1:]:
            return False
    except ValueError:
        return False
    return not _quoted_launcher_is_stale(registered, command)


def _quoted_launcher_is_stale(registered: str, command: str) -> bool:
    """FU1220-WINDOWS-FU: the registered launcher is double-quoted, the one install writes is not.

    Only the launcher's quoting is compared here, not the script path, so a hook that points
    at another hooks directory is not reported by this check.
    """
    return registered.startswith('"') and not command.startswith('"')


def settings_hook_problems(*, plugin_provides_hooks: bool = False) -> list[str]:
    """Why Claude Code would NOT run the installed hooks, read from settings.json (A1L-2).

    ``install --check`` used to look only at the hook files on disk, so a settings.json with
    ``disableAllHooks: true``, with no ``hooks`` key, or with a command whose interpreter is
    gone (the unquoted ``<python with a space> <script>`` form of 16.7.0 and older) printed
    "Everything looks good." and exited 0 while no hook could run. Empty list = no problem.
    With ``plugin_provides_hooks`` the registrations live in the plugin, not in settings.json.
    """
    settings = _load_settings()
    problems: list[str] = []
    if settings.get("disableAllHooks") is True:
        problems.append(f"disableAllHooks is true in {settings_path()}: Claude Code runs no hook")
    if plugin_provides_hooks:
        return problems
    hooks = settings.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    for _src, dst_name, event, _matcher in _HOOK_DEFS:
        commands = [
            h.get("command", "")
            for entry in (hooks.get(event) or []) if isinstance(entry, dict)
            for h in (entry.get("hooks") or []) if isinstance(h, dict)
        ]
        mine = [c for c in commands if (_command_script_path(c) or Path()).name == dst_name]
        if not mine:
            problems.append(f"{dst_name} ({event}) is not registered in {settings_path()}")
            continue
        for command in mine:
            if re.search(r"[A-Za-z]:\\", command) and '"' not in command:
                continue  # an unquoted Windows path: no shell-style split is reliable here
            if _quoted_launcher_is_stale(command, _hook_command(hooks_dst() / dst_name)):
                # FU1220-WINDOWS-FU: install would rewrite this entry; say so (install --check).
                problems.append(f"{dst_name} ({event}) is registered as {command!r}: run llm-router install to re-register it")
            try:
                words = shlex.split(command)
            except ValueError:
                words = []
            launcher = words[0] if words else ""
            if not launcher or (os.sep in launcher or "/" in launcher) and not os.path.exists(
                    os.path.expanduser(launcher)):
                problems.append(
                    f"{dst_name} ({event}) cannot start: launcher {launcher or '(none)'!r} does not exist")
    return problems


def _register_hook(
    settings: dict, event: str, matcher: str, command: str, timeout: int | None = None,
    if_rule: str | None = None,
) -> str:
    """Add or normalize a hook registration.

    ``timeout`` (seconds), when given, is written as the hook's ``"timeout"``
    field, overriding the host's default wall-clock kill for this hook alone.
    When ``None``, any existing ``"timeout"`` field on the entry is left as-is.

    ``if_rule``, when given, is written as the handler's ``"if"`` field (a permission
    rule: the host spawns the hook only for a matching call); an entry that has none,
    or another one, is updated. When ``None`` an existing ``"if"`` is left as-is.

    Returns ``"added"``, ``"updated"``, or ``"existing"``.
    """
    hooks = settings.setdefault("hooks", {})
    event_hooks = hooks.setdefault(event, [])

    # Normalize the incoming command for comparison
    normalized_cmd = _normalize_command(command)

    matches: list[tuple[int, int]] = []
    for entry_idx, entry in enumerate(event_hooks):
        if not isinstance(entry, dict):
            continue
        if entry.get("matcher", "") != matcher:
            continue
        for hook_idx, hook in enumerate(entry.get("hooks", [])):
            existing_cmd = hook.get("command", "")
            if _normalize_command(existing_cmd) == normalized_cmd:
                matches.append((entry_idx, hook_idx))

    if not matches:
        new_hook: dict = {"type": "command", "command": command}
        if timeout is not None:
            new_hook["timeout"] = timeout
        if if_rule is not None:
            new_hook["if"] = if_rule
        event_hooks.append({
            "matcher": matcher,
            "hooks": [new_hook],
        })
        return "added"

    first_entry_idx, first_hook_idx = matches[0]
    first_entry = event_hooks[first_entry_idx]
    first_hook = first_entry["hooks"][first_hook_idx]
    timeout_changed = timeout is not None and first_hook.get("timeout") != timeout
    if_changed = if_rule is not None and first_hook.get("if") != if_rule
    changed = (
        first_hook.get("type") != "command"
        or first_hook.get("command", "") != command
        or len(matches) > 1
        or timeout_changed
        or if_changed
    )
    first_hook["type"] = "command"
    first_hook["command"] = command
    if timeout is not None:
        first_hook["timeout"] = timeout
    if if_rule is not None:
        first_hook["if"] = if_rule

    for entry_idx, hook_idx in reversed(matches[1:]):
        entry = event_hooks[entry_idx]
        hook_list = entry.get("hooks", [])
        if hook_idx < len(hook_list):
            del hook_list[hook_idx]
        if not hook_list:
            del event_hooks[entry_idx]

    return "updated" if changed else "existing"


def claude_desktop_config_path() -> Path | None:
    """Return the Claude Desktop config path for the current OS, or None.

    Honours the sandbox for the same reason `claude_json_path()` does — this was
    the other writer T-15 missed. On macOS it resolves under
    `~/Library/Application Support/`, which no `~/.claude`-shaped check covers,
    so an isolated `install()` wrote the operator's real Claude Desktop config.
    That is also why CI never caught it: the path only exists on darwin.
    """
    base = _sandbox_claude_dir()
    if base is not None:
        return base.parent / "claude-desktop" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        # C2: LOCALAPPDATA is the fallback when APPDATA is unset (common in
        # some CI, Docker, and non-standard Windows environments).
        appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA", "")
        return Path(appdata) / "Claude" / "claude_desktop_config.json" if appdata else None
    # Linux / other
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "Claude" / "claude_desktop_config.json"


def _load_desktop_config(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


# Path that `claude mcp add --scope user` writes to (Claude Code CLI global config).
# Lazy, like the four T-15 converted — see `claude_json_path()`.
_CLAUDE_JSON_PATH = _LazyHostPath(claude_json_path)


def _install_claude_code_cli(mcp_entry: dict) -> list[str]:
    """Register llm_router in ~/.claude.json so `claude -p` (non-interactive) picks it up.

    Claude Code CLI reads mcpServers from ~/.claude.json (user scope), while
    ~/.claude/settings.json is used by Claude Desktop. We try two approaches:
    1. Shell out to `claude mcp add --scope user` — canonical, handles edge cases.
    2. Direct JSON merge into ~/.claude.json as fallback (no claude CLI required).
    """
    import subprocess as _sp

    # A sandboxed install must not shell out to the real `claude` binary.
    #
    # `claude mcp add --scope user` writes ITS OWN `~/.claude.json`, resolved
    # from the subprocess's HOME. No path constant on this side can redirect
    # that — the child reads its own environment, the same reason
    # test_m12_documented_commands_exist had to hand HOME over as env.
    #
    # Found 2026-09-23 gating the suite under an empty HOME: with every host
    # path correctly sandboxed, `install()` still produced `.claude.json` in the
    # operator's home, because a subprocess put it there. The direct JSON merge
    # below honours `claude_json_path()` and needs no external binary, so a
    # sandboxed install takes that path and touches nothing global.
    #
    # Unsandboxed installs are unaffected: `_sandbox_claude_dir()` is None for a
    # real install and the CLI is still preferred.
    claude_bin = None if _sandbox_claude_dir() is not None else shutil.which("claude")
    if claude_bin:
        cmd_str = mcp_entry["command"]
        args = mcp_entry.get("args", [])
        try:
            result = _sp.run(
                [claude_bin, "mcp", "add", "--scope", "user", "llm_router", cmd_str] + args,
                capture_output=True, text=True, timeout=15,
                stdin=_sp.DEVNULL,  # P212-4: never read the MCP stdio stream
            )
            if result.returncode == 0:
                return [f"Registered llm_router MCP server in {_CLAUDE_JSON_PATH} (via claude mcp add)"]
        except Exception:
            pass  # fall through to direct JSON approach

    # Direct JSON merge fallback (works without the claude CLI — Docker/CI/headless)
    try:
        data: dict = {}
        # GH#42: remember whether WE created this file. Uninstall previously left
        # behind a `{"mcpServers": {}}` husk for users who never had a
        # ~/.claude.json — residue from a tool they had just removed.
        _preexisting = _CLAUDE_JSON_PATH.exists()
        if _preexisting:
            try:
                data = json.loads(_CLAUDE_JSON_PATH.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("the top level is not a JSON object")
            except (ValueError, OSError) as exc:
                # AUD1218-SETTINGS-ENCODING: this file holds all of Claude Code's own
                # state. One we cannot read (a BOM was enough) used to be replaced by
                # a file holding only this entry, with no backup. Leave it alone.
                return [f"WARNING: could not register MCP in {_CLAUDE_JSON_PATH}: {exc} (file left unchanged)"]
        servers = data.setdefault("mcpServers", {})
        if "llm_router" in servers:
            return [f"MCP server already in {_CLAUDE_JSON_PATH}: llm_router"]
        servers["llm_router"] = mcp_entry
        _CLAUDE_JSON_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if not _preexisting:
            try:
                from llm_router import install_manifest as _im
                _im.record("created_file", _CLAUDE_JSON_PATH)
            except Exception:
                pass  # a manifest write must never break install
        return [f"Registered llm_router MCP server in {_CLAUDE_JSON_PATH} (direct merge)"]
    except OSError as e:
        return [f"WARNING: could not register MCP in {_CLAUDE_JSON_PATH}: {e}"]


def _uninstall_claude_code_cli() -> list[str]:
    """Remove llm_router from ~/.claude.json."""
    import subprocess as _sp

    claude_bin = shutil.which("claude")
    if claude_bin:
        try:
            result = _sp.run(
                [claude_bin, "mcp", "remove", "--scope", "user", "llm_router"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                return [f"Removed llm_router from {_CLAUDE_JSON_PATH} (via claude mcp remove)"]
        except Exception:
            pass

    try:
        if not _CLAUDE_JSON_PATH.exists():
            return []
        data = json.loads(_CLAUDE_JSON_PATH.read_text(encoding="utf-8-sig"))
        if "llm_router" not in data.get("mcpServers", {}):
            return []
        del data["mcpServers"]["llm_router"]
        # GH#42: prune the empty container too, and drop the file entirely when
        # install is the only reason it exists. An empty mcpServers map holds no
        # information; leaving it is residue, not caution.
        if not data["mcpServers"]:
            del data["mcpServers"]
        if not data:
            from llm_router import install_manifest as _im
            if _im.find("created_file", _CLAUDE_JSON_PATH) is not None:
                _CLAUDE_JSON_PATH.unlink()
                return [f"Removed {_CLAUDE_JSON_PATH} (created by install)"]
        _CLAUDE_JSON_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return [f"Removed llm_router from {_CLAUDE_JSON_PATH}"]
    except OSError:
        return []


def _router_bin() -> str | None:
    """Locate the installed llm-router console script.

    GH#41: `[project.scripts]` declares only the HYPHENATED `llm-router`, so
    `shutil.which("llm_router")` never matched on ANY install type — pipx, pip
    or uv. The underscore is still tried second so a dev checkout that exposes
    a legacy alias keeps working.
    """
    return shutil.which("llm-router") or shutil.which("llm_router")


def _build_mcp_entry() -> tuple[dict | None, list[str]]:
    """Build the MCP server entry, or (None, warnings) if it cannot be resolved.

    GH#41: the old code fell back to `uv run --directory <dir>` whenever the
    binary lookup failed. Because the lookup ALWAYS failed, every packaged
    install got a uv invocation pointed at its site-packages directory, which
    is not a project root — hence CONNECTION_CLOSED. The uv fallback is now
    gated on actually being a source checkout, and an unresolvable binary
    warns instead of writing a command that cannot run.
    """
    router_bin = _router_bin()
    if router_bin:
        return {"command": router_bin, "args": []}, []

    project_dir = _PACKAGE_DIR.parent.parent
    uv_path = shutil.which("uv")
    if uv_path and (project_dir / "pyproject.toml").exists():
        return {
            "command": uv_path,
            "args": ["run", "--directory", str(project_dir), "llm-router"],
        }, []

    return None, [
        "WARN could not locate the 'llm-router' executable; skipping MCP "
        "registration. Ensure the install's bin directory is on PATH "
        "(pipx: `pipx ensurepath`), then re-run `llm-router install`."
    ]


def _install_claude_desktop() -> list[str]:
    """Add llm_router to Claude Desktop's claude_desktop_config.json.

    Safe merge — never overwrites unrelated entries. Returns actions taken.
    """
    config_path = claude_desktop_config_path()
    if config_path is None:
        return ["SKIP Claude Desktop: unsupported platform"]

    entry, warnings = _build_mcp_entry()
    if entry is None:
        return warnings

    config = _load_desktop_config(config_path)
    servers = config.setdefault("mcpServers", {})

    if "llm_router" in servers:
        return ["Claude Desktop: llm_router already registered"]

    servers["llm_router"] = entry
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return [f"Registered llm_router in Claude Desktop → {config_path}"]


def _uninstall_claude_desktop() -> list[str]:
    """Remove llm_router from Claude Desktop config. Returns actions taken."""
    config_path = claude_desktop_config_path()
    if config_path is None or not config_path.exists():
        return []

    config = _load_desktop_config(config_path)
    if "llm_router" not in config.get("mcpServers", {}):
        return []

    del config["mcpServers"]["llm_router"]
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return [f"Removed llm_router from Claude Desktop → {config_path}"]


def check_api_keys() -> list[str]:
    """Return human-readable lines describing which provider keys are set.

    Used by --check and post-install output to warn when no external providers
    are configured (router will still work via Claude subscription, but users
    should know the fallback chain will be limited).
    """
    lines: list[str] = []
    from llm_router import claude_subscription

    subscription_on = claude_subscription.is_enabled()
    gemini_subscription_on = os.environ.get("LLM_ROUTER_GEMINI_SUBSCRIPTION", "").lower() in ("1", "true", "yes")

    found: list[str] = []
    missing: list[str] = []
    from llm_router.resolver.inventory import API_KEY_ENV

    for label, var in API_KEY_ENV.items():
        if os.environ.get(var) or (var == "PERPLEXITYAI_API_KEY" and os.environ.get(_PERPLEXITY_ALIAS)):
            found.append(label)
        else:
            missing.append(label)

    if subscription_on:
        lines.append(f"  ✓  Claude subscription mode active ({_SUBSCRIPTION_VAR}=true)")
    if gemini_subscription_on:
        lines.append("  ✓  Gemini subscription mode active (LLM_ROUTER_GEMINI_SUBSCRIPTION=true)")

    if not subscription_on and not gemini_subscription_on:
        lines.append(f"  ⬜  Claude subscription mode off (set {_SUBSCRIPTION_VAR}=true to enable)")

    if found:
        lines.append(f"  ✓  API keys set: {', '.join(found)}")
    else:
        lines.append("  ⬜  No external provider API keys found in environment")

    if not subscription_on and not gemini_subscription_on and not found:
        lines.append(
            "  ⚠️   No providers configured — set at least one API key or"
            " subscription mode"
        )

    return lines


def install(force: bool = False, via_plugin: bool = False) -> list[str]:
    """Install hooks and rules globally. Returns list of actions taken.
    
    Args:
        force: If True, overwrite existing hooks even if they appear up to date.
        via_plugin: The Claude Code plugin already provides the hooks and the MCP entry
            (P212-3): write neither into settings.json / ~/.claude.json, or every hook
            fires twice. Rules, statusline and the rest are installed as usual.
    """
    actions: list[str] = []

    # AUD1218-SETTINGS-ENCODING: an existing settings.json that does not decode
    # or parse stops the install here, before the first write (raises
    # SettingsUnreadable). It used to be replaced by llm_router's own entries.
    _load_settings()
    # AUD1218-CLAUDE-CONFIG-DIR: say which directory this install writes to.
    actions.append(f"Claude config directory: {settings_path().parent}")

    # ── Snapshot settings.json BEFORE touching it ────────────────────────
    # This backup used to be taken from the statusLine branch far below, which
    # runs after the hook registrations and the mcpServers entry have already
    # been written and saved. `settings.json.bak` therefore held llm_router's
    # own hooks and MCP server — POST-install state under a pre-install name.
    # A user who reached for it after a bad install and copied it back would
    # have silently reinstated every hook they were trying to remove.
    #
    # install() always rewrites settings.json, so the snapshot is taken
    # unconditionally here. _backup_before_overwrite never clobbers an existing
    # .bak, so the first capture is preserved and later runs get timestamped
    # copies.
    _settings_backup: Path | None = None
    if settings_path().exists():
        _settings_backup = _backup_before_overwrite(settings_path())

    # ── Copy hook scripts ────────────────────────────────────────────────
    hooks_dst().mkdir(parents=True, exist_ok=True)
    if not via_plugin:
        actions.extend(_sync_hook_support_files())  # CHZ-SURF-01
    settings = _load_settings()

    for src_name, dst_name, event, matcher in ([] if via_plugin else _HOOK_DEFS):
        src = _HOOKS_SRC / src_name
        dst = hooks_dst() / dst_name
        timeout = _HOOK_TIMEOUTS.get(dst_name)
        if_rule = _HOOK_IF.get(dst_name)

        if not src.exists():
            actions.append(f"SKIP {src_name}: source not found at {src}")
            continue

        # Check if we should skip based on same-content (unless forced)
        if not force and dst.exists():
            try:
                if src.read_bytes() == dst.read_bytes():
                    # Check if registration is also correct
                    command = _hook_command(dst)
                    already_registered = _hook_is_registered(settings, event, matcher, command, timeout, if_rule)
                    if already_registered:
                        continue
            except OSError:
                pass

        # RED1-9-01 / RED1-11-02: back up a hand-edited managed hook before install
        # overwrites it, and if the backup CANNOT be written, SKIP the overwrite —
        # never destroy a user's edit with no recovery path (parity with the
        # auto-update path). Only when the installed file differs from bundled.
        if dst.exists() and _files_differ(src, dst):
            _b = _backup_before_overwrite(dst)
            if _b is None:
                actions.append(
                    f"SKIPPED {src_name}: could not back up existing file — not overwritten"
                )
                continue
            actions.append(f"Backed up existing {dst_name} → {_b.name}")
        shutil.copy2(src, dst)
        if sys.platform != "win32":
            dst.chmod(0o755)
        actions.append(f"Copied {src_name} → {dst}")

        command = _hook_command(dst)
        old_timeout = _existing_hook_timeout(settings, event, matcher, command)
        old_if = _existing_hook_if(settings, event, matcher, command)
        status = _register_hook(settings, event, matcher, command, timeout, if_rule)
        if status == "added":
            actions.append(f"Registered {event} hook: {dst_name}")
        elif status == "updated":
            if timeout is not None and old_timeout != timeout:
                actions.append(
                    f"Normalized {event} hook: {dst_name} "
                    f"(timeout {old_timeout if old_timeout is not None else 'none'} → {timeout})"
                )
            elif if_rule is not None and old_if != if_rule:
                actions.append(
                    f"Normalized {event} hook: {dst_name} (if {old_if if old_if is not None else 'none'} → {if_rule})"
                )
            else:
                actions.append(f"Normalized {event} hook: {dst_name}")
        else:
            actions.append(f"Hook already registered: {dst_name}")

        legacy_msg = _sync_legacy_hook_alias(hooks_dst(), settings, src_name, dst_name, src)
        if legacy_msg:
            actions.append(legacy_msg)

    # ── Copy sidecar scripts (not hook-event scripts, just files
    # session-start.py shells out to) ──────────────────────────────────────
    for name in ([] if via_plugin else _SIDECAR_SCRIPTS):
        src = _HOOKS_SRC / name
        dst = hooks_dst() / name
        if not src.exists():
            actions.append(f"SKIP {name}: source not found at {src}")
            continue
        if not force and dst.exists() and src.read_bytes() == dst.read_bytes():
            continue
        shutil.copy2(src, dst)
        if sys.platform != "win32":
            dst.chmod(0o755)
        actions.append(f"Copied {name} → {dst}")

    _save_settings(settings)

    # ── Register MCP server globally ─────────────────────────────────────
    # Build the entry using the installed llm_router binary when available
    # (pip install), falling back to uv run for development installs.
    mcp_entry, _mcp_warnings = _build_mcp_entry() if not via_plugin else (None, [])
    actions.extend(_mcp_warnings)

    # GH#41: skip registration entirely rather than write a command that cannot
    # resolve. A missing server is diagnosable; a dead one reports CONNECTION_CLOSED.
    if via_plugin:
        actions.append("Hooks and MCP server come from the Claude Code plugin; settings.json not touched for them")
    elif mcp_entry is None:
        actions.append("SKIP MCP registration — no runnable llm-router command")
    else:
        # ~/.claude/settings.json — Claude Desktop / interactive Claude Code
        settings2 = _load_settings()
        mcp_servers = settings2.setdefault("mcpServers", {})
        if "llm_router" not in mcp_servers:
            mcp_servers["llm_router"] = mcp_entry
            _save_settings(settings2)
            actions.append("Registered llm_router MCP server in ~/.claude/settings.json")
        else:
            actions.append("MCP server already in ~/.claude/settings.json: llm_router")

        # ~/.claude.json — Claude Code CLI (`claude -p`, non-interactive, agent mode)
        actions.extend(_install_claude_code_cli(mcp_entry))

    # ── Copy routing rules ───────────────────────────────────────────────
    # Must stay AFTER the hook registration above has been saved: the rendered text includes the
    # text-job placeholder section only while settings.json registers the text-job-bind hook, so a fresh
    # install ends with rules and registration consistent.
    rules_dir().mkdir(parents=True, exist_ok=True)

    rules_src = _RULES_SRC / "llm_router.md"
    rules_dst = rules_dir() / "llm_router.md"

    if rules_src.exists():
        # RED1-11-01: back up a hand-edited rules file before overwriting; if the
        # backup can't be written, skip the overwrite (never destroy user content
        # with no recovery path) — parity with the auto-update path.
        # CHZ-SURF-01: write the LOCALIZED text (tool names resolved for the active
        # tier), and compare against it — comparing against the raw bundle would
        # report drift on every run.
        if rules_dst.exists() and _rules_content_differs(rules_src, rules_dst):
            _rb = _backup_before_overwrite(rules_dst)
            if _rb is None:
                actions.append(
                    "SKIPPED routing rules: could not back up existing file — not overwritten"
                )
            else:
                actions.append(f"Backed up existing llm_router.md → {_rb.name}")
                rules_dst.write_text(_localized_rules_text(rules_src), encoding="utf-8")
                actions.append(f"Installed routing rules → {rules_dst}")
        else:
            rules_dst.write_text(_localized_rules_text(rules_src), encoding="utf-8")
            actions.append(f"Installed routing rules → {rules_dst}")
    else:
        actions.append(f"SKIP rules: source not found at {rules_src}")

    # RED2-4-01: heal the pre-rebrand conflict on every install/upgrade — remove
    # the orphaned llm-router.md (which declares routing a HARD CONSTRAINT and
    # contradicts the advise-mode llm_router.md just written above) and its dormant
    # llm-router-*.py hooks.
    actions.extend(_migrate_remove_legacy_llm_router())
    actions.extend(remove_old_name_leftovers())

    # ── Install statusLine command ──────────────────────────────────────
    statusline_src = _HOOKS_SRC / "statusline-command.sh"
    statusline_dst = hooks_dst() / "llm_router-statusline.sh"
    if statusline_src.exists():
        shutil.copy2(statusline_src, statusline_dst)
        if sys.platform != "win32":
            statusline_dst.chmod(0o755)
        actions.append(f"Installed statusline → {statusline_dst}")

        # Register statusLine in settings.json
        # C1: On Windows, bash may not be available. Only register if bash is
        # found in PATH (covers WSL/Git Bash users); skip gracefully otherwise.
        import shutil as _shutil_sl
        settings3 = _load_settings()
        if sys.platform == "win32" and not _shutil_sl.which("bash"):
            actions.append("statusLine skipped on Windows (bash not in PATH — install Git Bash or WSL)")
        else:
            statusline_cmd = _statusline_command(statusline_dst)
            current_sl = settings3.get("statusLine")
            _already_ours = (
                isinstance(current_sl, dict) and current_sl.get("command") == statusline_cmd
            )
            if not _already_ours:
                # RED4-01 (P0): this used to assign straight over settings.json's
                # statusLine. A user's own status line — Powerline, a custom
                # script, anything — was destroyed silently: no backup, no
                # warning, and uninstall did not put it back. "We only touch one
                # key" is not a defence when that key IS the feature the user
                # configured.
                #
                # Three things happen before the write and all three are load
                # bearing: CAPTURE so uninstall can undo it, BACKUP so the file is
                # recoverable even if the manifest is lost, and WARN so the user
                # learns at install time instead of by noticing it is gone.
                from llm_router import install_manifest as _im

                _is_ours = isinstance(current_sl, dict) and "llm_router-statusline.sh" in str(
                    current_sl.get("command", "")
                )
                if not _is_ours and _im.find("json_key", settings_path(), key="statusLine") is None:
                    # Captured once, by the first install that sees a foreign
                    # value. A re-install finds llm_router's own command in the key,
                    # and re-capturing would overwrite the user's original with
                    # llm_router's replacement — destroying precisely what the record
                    # exists to preserve.
                    _im.record(
                        "json_key",
                        settings_path(),
                        key="statusLine",
                        had_key=current_sl is not None,
                        previous=current_sl,
                    )
                    if current_sl is not None:
                        # Point at the snapshot taken at the TOP of install(),
                        # rather than capturing a fresh one here — by this line
                        # settings.json already carries llm_router's own hooks
                        # and MCP entry, so a backup taken now is not a backup
                        # of anything the user would want restored.
                        _b = _settings_backup
                        _where = f"; backup at {_b.name}" if _b else ""
                        actions.append(
                            "WARNING: replacing an existing statusLine in "
                            f"settings.json{_where}. The original is recorded and "
                            "`llm-router uninstall` restores it."
                        )

                settings3["statusLine"] = {
                    "type": "command",
                    "command": statusline_cmd,
                }
                _save_settings(settings3)
                actions.append("Registered statusLine command in settings.json")
            else:
                actions.append("statusLine already configured")

    # ── Register in Claude Desktop ────────────────────────────────────────
    actions.extend(_install_claude_desktop())

    # ── Warn about a second router on the same events ─────────────────────
    # Not removed: another product's hooks are not ours to delete. But two
    # routers both gating UserPromptSubmit classify and hold every prompt twice,
    # and the user cannot see that from the statusline.
    try:
        rival = _competing_router_hooks(_load_settings())
        if rival:
            actions.append(
                f"WARNING: {len(rival)} hook(s) from another router are still "
                "registered — every prompt will be routed twice. Remove them from "
                "settings.json to avoid double-classification:"
            )
            for cmd in rival[:5]:
                actions.append(f"    {cmd}")
    except Exception:
        pass

    # ── Seed the quota placeholder ────────────────────────────────────────
    # Quota pressure is populated by a PostToolUse hook that has not run yet, so
    # without this the statusline has no file to read on a brand-new install and
    # previously rendered a fabricated 0%. See seed_usage_json().
    try:
        seeded = seed_usage_json()
        actions.append(f"Seeded quota placeholder → {seeded} (refreshes on first session)")
    except OSError:
        actions.append("WARNING: could not seed usage.json — quota will show as unmeasured")

    # ── Populate the agentic-model registry (Fix #3) ──────────────────────
    # Probe which installed Ollama models can actually drive the tool-loop, so
    # the dynamic model picker has verified verdicts without a cold-probe stall
    # on first agentic use. Runs detached (best-effort) — never blocks install.
    try:
        from llm_router.agentic_registry import populate_in_background
        if populate_in_background():
            actions.append("Probing local models for agentic capability (background; see `llm-router probe`)")
    except Exception:
        pass

    return actions


def uninstall() -> list[str]:
    """Remove hooks and rules. Returns list of actions taken."""
    actions: list[str] = []
    settings = _load_settings()

    # Remove hook files and settings entries
    for src_name, dst_name, event, _matcher in _HOOK_DEFS:
        dst = hooks_dst() / dst_name

        if dst.exists():
            # GH#42: this unlink was unguarded. A single OSError here — a
            # permission problem, a file held open, a read-only mount — aborted
            # uninstall() partway through, so everything AFTER this loop (the
            # statusLine restore, the Claude Desktop deregistration, the sidecar
            # cleanup) silently never ran. The user sees "uninstall left things
            # behind" with no error explaining why. Report and keep going.
            try:
                dst.unlink()
                actions.append(f"Removed {dst}")
            except OSError as e:
                actions.append(f"WARN could not remove {dst}: {e}")

        legacy_msg = _remove_legacy_hook_alias(hooks_dst(), src_name, dst_name)
        if legacy_msg:
            actions.append(legacy_msg)

        # Remove from settings (normalize commands for matching)
        hooks = settings.get("hooks", {})
        event_hooks = hooks.get(event, [])
        # Build expected normalized command for this hook
        expected_cmd = _hook_command(dst)
        normalized_expected = _normalize_command(expected_cmd)
        
        filtered = [
            entry for entry in event_hooks
            if not any(
                _normalize_command(h.get("command", "")) == normalized_expected
                for h in entry.get("hooks", [])
            )
        ]
        if len(filtered) < len(event_hooks):
            hooks[event] = filtered
            actions.append(f"Unregistered {event} hook: {dst_name}")

    # GH#42: prune the scaffold, not just its contents. The loop above empties
    # each event list but leaves the keys, so a user who had no "hooks" section
    # before install was left with
    #   "hooks": {"SessionStart": [], "UserPromptSubmit": [], ...}
    # after uninstall — residue from a tool they just removed. An empty event
    # list carries no information, and an empty "hooks" map carries none either;
    # anything the user owns has entries and survives untouched.
    _hooks = settings.get("hooks")
    if isinstance(_hooks, dict):
        for _event in [k for k, v in _hooks.items() if isinstance(v, list) and not v]:
            del _hooks[_event]
        if not _hooks:
            del settings["hooks"]
            actions.append("Removed empty hooks section from settings.json")

    _save_settings(settings)

    # Remove MCP server registration (settings.json + .claude.json)
    settings2 = _load_settings()
    mcp_servers = settings2.get("mcpServers", {})
    if "llm_router" in mcp_servers:
        del mcp_servers["llm_router"]
        _save_settings(settings2)
        actions.append("Removed llm_router MCP server from ~/.claude/settings.json")
    actions.extend(_uninstall_claude_code_cli())

    # Remove rules
    rules_dst = rules_dir() / "llm_router.md"
    if rules_dst.exists():
        # GH#42: unguarded, same as the hook unlink above — one OSError here
        # aborted every remaining cleanup step.
        try:
            rules_dst.unlink()
            actions.append(f"Removed {rules_dst}")
        except OSError as e:
            actions.append(f"WARN could not remove {rules_dst}: {e}")

    # RED2-4-01: also remove PRE-REBRAND "llm-router" artifacts that earlier
    # versions installed under the old identity. They are never referenced by the
    # current codebase, so uninstall previously left them behind forever — and the
    # orphaned llm-router.md rules file actively contradicts the current advise-mode
    # llm_router.md (it declares routing a HARD CONSTRAINT), silently overriding intent
    # in every session. Clean them up on uninstall, and on install (see
    # _migrate_remove_legacy_llm_router below) so an upgrade heals the conflict.
    for _legacy in _legacy_llm_router_paths():
        if _legacy.exists():
            try:
                _legacy.unlink()
                actions.append(f"Removed legacy pre-rebrand artifact {_legacy}")
            except OSError:
                pass

    # RED2-5-01: remove the statusLine script + its settings.json registration.
    # install() copies llm_router-statusline.sh and registers a `bash <path>`
    # statusLine command; uninstall previously left both, so Claude Code kept
    # executing the llm_router script on every render after the user uninstalled.
    statusline_dst = hooks_dst() / "llm_router-statusline.sh"
    if statusline_dst.exists():
        try:
            statusline_dst.unlink()
            actions.append(f"Removed {statusline_dst}")
        except OSError as e:
            # GH#42: this was `except OSError: pass`. A failure here leaves the
            # script on disk while uninstall reports success, which is exactly
            # how "uninstall left things behind" stays invisible to the user
            # and unreproducible for us.
            actions.append(f"WARN could not remove statusline script {statusline_dst}: {e}")
    settings_sl = _load_settings()
    current_sl = settings_sl.get("statusLine")
    if isinstance(current_sl, dict) and "llm_router-statusline.sh" in str(
        current_sl.get("command", "")
    ):
        # RED4-01: restore rather than delete. Deleting leaves a user who HAD a
        # status line with none at all, which is the same loss as the original
        # defect — just discovered at uninstall instead of install.
        from llm_router import install_manifest as _im

        _rec = _im.find("json_key", settings_path(), key="statusLine")
        if _rec is not None:
            actions += _im._restore_json_key(
                settings_path(), "statusLine", bool(_rec.get("had_key")), _rec.get("previous")
            )
        else:
            del settings_sl["statusLine"]
            _save_settings(settings_sl)
            actions.append("Removed statusLine command from ~/.claude/settings.json")

    # RED4-08: the hook support modules copied by _sync_hook_support_files()
    # carry no event/matcher, so the _HOOK_DEFS removal loop never saw them and
    # they were left behind in ~/.claude/hooks/ after uninstall.
    for _src_name, _dst_name in _HOOK_SUPPORT_FILES:
        _support = hooks_dst() / _dst_name
        if _support.exists():
            try:
                _support.unlink()
                actions.append(f"Removed hook support module {_support}")
            except OSError as e:
                actions.append(f"  could not remove {_support}: {e}")

    # RED2-5-02: remove the sidecar helper scripts install() copied into the
    # hooks dir. They carry no event/matcher so the _HOOK_DEFS removal loop above
    # never touched them, leaving them orphaned on disk after uninstall.
    for _name in _SIDECAR_SCRIPTS:
        _sidecar = hooks_dst() / _name
        if _sidecar.exists():
            try:
                _sidecar.unlink()
                actions.append(f"Removed sidecar script {_sidecar}")
            except OSError:
                pass

    # Remove from Claude Desktop
    actions.extend(_uninstall_claude_desktop())

    return actions


def install_claw_code() -> list[str]:
    """Install hooks and MCP server into claw-code's settings.json.

    Detects ``~/.claw-code/settings.json`` (or XDG fallback).  Uses
    claw-code-adapted hooks that omit the Claude Code subscription sections.
    Returns a list of human-readable actions taken.
    """
    actions: list[str] = []

    cc_dir = _claw_code_dir()
    if cc_dir is None:
        return ["SKIP claw-code: ~/.claw-code/ not found (claw-code may not be installed)"]

    hooks_dst = cc_dir / "hooks"
    settings_path = cc_dir / "settings.json"

    # ── Copy hook scripts ────────────────────────────────────────────────
    hooks_dst.mkdir(parents=True, exist_ok=True)

    settings: dict = {}
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except (json.JSONDecodeError, OSError):
            pass

    for src_name, dst_name, event, matcher in _CLAW_CODE_HOOK_DEFS:
        src = _HOOKS_SRC / src_name
        dst = hooks_dst / dst_name
        timeout = _HOOK_TIMEOUTS.get(dst_name)

        if not src.exists():
            actions.append(f"SKIP {src_name}: source not found at {src}")
            continue

        shutil.copy2(src, dst)
        if sys.platform != "win32":
            dst.chmod(0o755)
        actions.append(f"Copied {src_name} → {dst}")

        command = _hook_command(dst)
        old_timeout = _existing_hook_timeout(settings, event, matcher, command)
        status = _register_hook(settings, event, matcher, command, timeout)
        if status == "added":
            actions.append(f"Registered {event} hook: {dst_name}")
        elif status == "updated":
            if timeout is not None and old_timeout != timeout:
                actions.append(
                    f"Normalized {event} hook: {dst_name} "
                    f"(timeout {old_timeout if old_timeout is not None else 'none'} → {timeout})"
                )
            else:
                actions.append(f"Normalized {event} hook: {dst_name}")
        else:
            actions.append(f"Hook already registered: {dst_name}")

        legacy_msg = _sync_legacy_hook_alias(hooks_dst, settings, src_name, dst_name, src)
        if legacy_msg:
            actions.append(legacy_msg)

    # ── Copy sidecar scripts (see install() for why) ────────────────────────
    for name in _SIDECAR_SCRIPTS:
        src = _HOOKS_SRC / name
        dst = hooks_dst / name
        if not src.exists():
            actions.append(f"SKIP {name}: source not found at {src}")
            continue
        shutil.copy2(src, dst)
        if sys.platform != "win32":
            dst.chmod(0o755)
        actions.append(f"Copied {name} → {dst}")

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2) + "\n")

    # ── Set LLM_ROUTER_CLAW_CODE=true in ~/.claw-code/.env ───────────────
    # Ensures Ollama is always tried first for every chain (not just BUDGET),
    # because in claw-code every cloud API call costs money.
    env_path = cc_dir / ".env"
    claw_flag = "LLM_ROUTER_CLAW_CODE=true"
    try:
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        if "LLM_ROUTER_CLAW_CODE" not in existing:
            with env_path.open("a", encoding="utf-8") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write(f"{claw_flag}\n")
            actions.append(f"Set {claw_flag} in {env_path}")
        else:
            actions.append(f"LLM_ROUTER_CLAW_CODE already set in {env_path}")
    except OSError as e:
        actions.append(f"WARN could not write {env_path}: {e}")

    # ── Register MCP server in claw-code settings ────────────────────────
    mcp_entry, _mcp_warnings = _build_mcp_entry()
    if mcp_entry is None:
        return actions + _mcp_warnings
    actions.extend(_mcp_warnings)
    mcp_servers = settings.setdefault("mcpServers", {})
    if "llm_router" not in mcp_servers:
        mcp_servers["llm_router"] = mcp_entry
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")
        actions.append(f"Registered llm_router MCP server in {settings_path}")
    else:
        actions.append("MCP server already registered in claw-code")

    return actions


def uninstall_claw_code() -> list[str]:
    """Remove llm_router hooks and MCP registration from claw-code. Returns actions taken."""
    actions: list[str] = []

    cc_dir = _claw_code_dir()
    if cc_dir is None:
        return []

    hooks_dst = cc_dir / "hooks"
    settings_path = cc_dir / "settings.json"

    settings: dict = {}
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except (json.JSONDecodeError, OSError):
            pass

    for src_name, dst_name, event, _matcher in _CLAW_CODE_HOOK_DEFS:
        dst = hooks_dst / dst_name
        if dst.exists():
            dst.unlink()
            actions.append(f"Removed {dst}")

        legacy_msg = _remove_legacy_hook_alias(hooks_dst, src_name, dst_name)
        if legacy_msg:
            actions.append(legacy_msg)

        hooks = settings.get("hooks", {})
        event_hooks = hooks.get(event, [])
        # Build expected normalized command for this hook
        expected_cmd = _hook_command(dst)
        normalized_expected = _normalize_command(expected_cmd)
        
        filtered = [
            entry for entry in event_hooks
            if not any(
                _normalize_command(h.get("command", "")) == normalized_expected
                for h in entry.get("hooks", [])
            )
        ]
        if len(filtered) < len(event_hooks):
            hooks[event] = filtered
            actions.append(f"Unregistered {event} hook: {dst_name}")

    # Remove MCP server
    mcp_servers = settings.get("mcpServers", {})
    if "llm_router" in mcp_servers:
        del mcp_servers["llm_router"]
        actions.append("Removed llm_router MCP server from claw-code")

    # RED2-5-02: remove the sidecar helper scripts install_claw_code() copied in.
    for _name in _SIDECAR_SCRIPTS:
        _sidecar = hooks_dst / _name
        if _sidecar.exists():
            try:
                _sidecar.unlink()
                actions.append(f"Removed sidecar script {_sidecar}")
            except OSError:
                pass

    # RED2-5-02: strip the LLM_ROUTER_CLAW_CODE=true marker install_claw_code() wrote
    # into ~/.claw-code/.env, so the claw-code host stops believing llm_router is
    # active after uninstall. Parse-and-rewrite, dropping only that line.
    env_path = cc_dir / ".env"
    if env_path.exists():
        try:
            _lines = env_path.read_text(encoding="utf-8").splitlines()
            _kept = [ln for ln in _lines if not ln.strip().startswith("LLM_ROUTER_CLAW_CODE")]
            if len(_kept) != len(_lines):
                _body = "\n".join(_kept)
                env_path.write_text(_body + ("\n" if _body else ""), encoding="utf-8")
                actions.append(f"Removed LLM_ROUTER_CLAW_CODE flag from {env_path}")
        except OSError:
            pass

    if settings_path.exists():
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")

    return actions


# ── IDE config installation (pull-routing: VS Code/Copilot, Windsurf, Cursor) ──

# GH#41: the command is the HYPHENATED console script. `llm_router` is not one
# — see _router_bin(). These files are written verbatim to a user's project, so
# they must also be VALID JSON, and they were not: localize() rewrites the old
# tool names to the 1.0 surface (`llm_code` → `llm(task="code")`), and running
# that over a raw JSON document injected unescaped double quotes straight into
# the "description" string literal. Building the document with json.dumps means
# the description is escaped by the serializer and cannot corrupt the file,
# whatever localize() substitutes into it.
_MCP_DESCRIPTION = localize(
    "LLM Router smart LLM router — routes tasks to the cheapest capable model "
    "(Ollama → Gemini Flash → GPT-4o-mini → Claude). Call llm_code for coding "
    "tasks, llm_query for questions, llm_analyze for analysis, llm_research for "
    "web search. Each call routes to a cheaper capable model before using "
    "Claude quota."
)

_VSCODE_MCP_CONTENT = json.dumps(
    {
        "servers": {
            "llm_router": {
                "type": "stdio",
                "command": "llm-router",
                "args": [],
                "description": _MCP_DESCRIPTION,
            }
        }
    },
    indent=2,
    ensure_ascii=False,
) + "\n"

_WINDSURF_MCP_CONTENT = json.dumps(
    {
        "mcpServers": {
            "llm_router": {
                "command": "llm-router",
                "args": [],
                "description": _MCP_DESCRIPTION,
            }
        }
    },
    indent=2,
    ensure_ascii=False,
) + "\n"

_CURSOR_RULE_CONTENT = localize("""\
---
description: Route tasks through LLM Router to save tokens and cost
globs: ["**/*"]
alwaysApply: true
---

# LLM Router routing — use MCP tools before answering directly

LLM Router MCP tools route each task to the cheapest model that can handle it.
Calling them before generating your own answer routes to a cheaper capable model,
conserving Claude quota.

> **Important — pull routing:** Unlike Claude Code (which intercepts prompts
> automatically via hooks), Cursor uses pull routing: YOU must call the tool.
> The tool returns the response; relay it to the user instead of generating
> your own answer.

## When to call which tool

| User request type | Tool to call first |
|---|---|
| Write / refactor / fix code | `llm_code(prompt=..., complexity="moderate")` |
| Quick question / definition / how-to | `llm_query(prompt=..., complexity="simple")` |
| Debug / analyze / review code | `llm_analyze(prompt=...)` |
| Research / current events / docs | `llm_research(prompt=...)` |
| Write prose / docs / email | `llm_generate(prompt=...)` |
| Deep reasoning / proofs / root cause | `llm_reason(prompt=...)` |

## Rules

1. Call the matching tool **before** generating your own response.
2. Return the tool's output to the user **as-is** (don't paraphrase).
3. Only use native Cursor intelligence for file navigation, terminal commands,
   or when all LLM Router MCP servers are unavailable.
4. If `llm_code` or similar is unavailable, proceed normally and note it.
""")


def install_ide_configs(project_dir: Path | None = None) -> list[str]:
    """Write pull-routing IDE config files into the given project directory.

    Creates:
      <project_dir>/.vscode/mcp.json          — VS Code / GitHub Copilot Chat
      <project_dir>/.windsurf/mcp.json        — Windsurf / Cascade
      <project_dir>/.cursor/rules/use-llm_router.mdc — Cursor agent rules

    Pull routing note: these IDEs call LLM Router tools only when the model decides
    to (unlike Claude Code's UserPromptSubmit hooks which intercept every prompt
    automatically). The Cursor rule file nudges the model to call LLM Router first,
    approximating push routing without a true hook mechanism.

    Args:
        project_dir: Root of the target project. Defaults to the current directory.

    Returns:
        List of human-readable action strings describing what was written.
    """
    root = Path(project_dir) if project_dir else Path.cwd()
    actions: list[str] = []

    configs: list[tuple[Path, str]] = [
        (root / ".vscode" / "mcp.json", _VSCODE_MCP_CONTENT),
        (root / ".windsurf" / "mcp.json", _WINDSURF_MCP_CONTENT),
        (root / ".cursor" / "rules" / "use-llm_router.mdc", _CURSOR_RULE_CONTENT),
    ]

    for path, content in configs:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if existing == content:
                actions.append(f"Already up-to-date: {path}")
                continue
        path.write_text(content, encoding="utf-8")
        actions.append(f"Wrote {path}")

    return actions


def uninstall_ide_configs(project_dir: Path | None = None) -> list[str]:
    """Remove LLM Router-managed IDE config from the given project directory.

    RED2-11-01/02: ``.vscode/mcp.json`` and ``.windsurf/mcp.json`` are SHARED
    config files — a user keeps their own MCP servers there. Wholesale-unlinking
    them (the previous behaviour) destroyed unrelated user config. Remove ONLY the
    llm_router entry surgically. Only a dedicated llm_router-authored file
    (``.cursor/rules/use-llm_router.mdc``) is safe to delete outright.

    RED2-9-03: the project-scoped .github/copilot-instructions.md and Trae .rules
    are written via _append_routing_rules → recorded in the install manifest
    (created-vs-appended aware), so the manifest replay removes them correctly.
    """
    root = Path(project_dir) if project_dir else Path.cwd()
    actions: list[str] = []
    from llm_router import install_manifest as _im

    # Shared MCP config — surgical removal of the llm_router entry only.
    actions += _im._remove_json_key(root / ".vscode" / "mcp.json", "servers", "llm_router")
    actions += _im._remove_json_key(root / ".windsurf" / "mcp.json", "mcpServers", "llm_router")

    # Dedicated llm_router-authored rule file — safe to remove entirely.
    mdc = root / ".cursor" / "rules" / "use-llm_router.mdc"
    if mdc.exists():
        try:
            mdc.unlink()
            actions.append(f"Removed {mdc}")
        except OSError:
            pass

    return actions


def main() -> None:
    """CLI entry point for llm_router-install-hooks."""
    from llm_router.cli import _make_output_encoding_safe

    _make_output_encoding_safe()  # AUD1218 A2-12: a cp1252 console must not kill the wizard

    args = sys.argv[1:]
    cmd = args[0] if args else "install"

    if cmd == "uninstall":
        # RED2-7-01: delegate to the single uninstall implementation so this
        # frozen public entry point (`llm_router-install-hooks uninstall`) cleans up
        # everything install could have created — claw-code + IDE configs
        # included — exactly like `llm_router uninstall`. Previously main() called
        # only uninstall(), leaving a full parallel claw-code install behind.
        from llm_router.commands.uninstall import _run_uninstall
        _run_uninstall(args[1:])
        return

    if cmd == "ide":
        # Install pull-routing configs into the current project directory
        project_dir = Path(args[1]) if len(args) > 1 else Path.cwd()
        print("\n╔══════════════════════════════════════════╗")
        print( "║   LLM Router — Install IDE Configs       ║")
        print( "╚══════════════════════════════════════════╝\n")
        print(f"  Target: {project_dir}\n")
        ide_actions = install_ide_configs(project_dir)
        for a in ide_actions:
            print(f"  {a}")
        print()
        _print_pull_routing_notice()
        return

    if cmd in ("--help", "-h", "help"):
        _print_help()
        return

    # Default: install Claude Code hooks + IDE configs
    print("\n╔══════════════════════════════════════════╗")
    print("║   LLM Router — Install Global Hooks      ║")
    print("╚══════════════════════════════════════════╝\n")

    try:
        actions = install()
    except SettingsUnreadable as exc:  # AUD1218-SETTINGS-ENCODING: one plain line, nothing written
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    for a in actions:
        print(f"  {a}")

    print("\n✓ LLM Router hooks installed globally.")
    print("  Every Claude Code session will now auto-route tasks.")
    print("  Restart Claude Code to activate.\n")

    # Also write IDE configs into cwd if it looks like a project root
    cwd = Path.cwd()
    if (cwd / "pyproject.toml").exists() or (cwd / "package.json").exists() or (cwd / ".git").exists():
        print("  Installing pull-routing IDE configs for this project...\n")
        ide_actions = install_ide_configs(cwd)
        for a in ide_actions:
            print(f"  {a}")
        print()
        _print_pull_routing_notice()

    print("  To uninstall: llm_router-install-hooks uninstall\n")


def _print_pull_routing_notice() -> None:
    print("  ╔──────────────────────────────────────────────────────────────╗")
    print("  │  Push vs Pull routing — important difference                │")
    print("  │                                                              │")
    print("  │  Claude Code (push):  hooks intercept EVERY prompt          │")
    print("  │    → routing is automatic, transparent, zero effort         │")
    print("  │                                                              │")
    print("  │  Copilot / Cursor / Windsurf (pull):  the model DECIDES     │")
    print("  │    → tools appear in the model's tool list; it calls them   │")
    print("  │    → the Cursor rule nudges the model to call LLM Router first  │")
    print("  │    → NOT guaranteed on every turn (model may skip)          │")
    print("  │                                                              │")
    print("  │  For guaranteed routing, use Claude Code.                   │")
    print("  ╚──────────────────────────────────────────────────────────────╝")
    print()


def _print_help() -> None:
    print(localize("""
llm_router-install-hooks — Install LLM Router routing into your dev environment

USAGE
  llm_router-install-hooks               Install Claude Code hooks + IDE configs (default)
  llm_router-install-hooks uninstall     Remove Claude Code hooks
  llm_router-install-hooks ide [DIR]     Install pull-routing IDE configs into DIR (default: cwd)
  llm_router-install-hooks --help        Show this help

WHAT GETS INSTALLED

  Claude Code (push routing — automatic, every prompt):
    ~/.claude/hooks/         UserPromptSubmit + PostToolUse hooks
    ~/.claude/settings.json  MCP server registration + statusLine
    ~/.claude/rules/         Routing rules (llm_router.md)

  VS Code / GitHub Copilot (pull routing — model decides):
    .vscode/mcp.json         MCP server config for Copilot Chat agent mode
    Requires: VS Code ≥ 1.99, Copilot subscription, agent mode enabled

  Windsurf / Cascade (pull routing — model decides):
    .windsurf/mcp.json       MCP server config for Cascade agent

  Cursor (pull routing with nudge — model usually calls):
    .cursor/rules/use-llm_router.mdc  Agent rule that instructs Cursor to call
                                  llm_code / llm_query / llm_analyze first

PUSH vs PULL — THE KEY DIFFERENCE

  Push (Claude Code):  LLM Router suggests a route on every prompt BEFORE the LLM
    sees it, with no extra effort from you. In advise mode nothing is ever
    blocked — Claude keeps the final call — so how much you save depends on
    your task mix, not a guarantee.

  Pull (Copilot/Cursor/Windsurf):  The LLM sees the prompt, then DECIDES
    whether to call a LLM Router tool. The Cursor .mdc rule makes this more
    likely, but it is not guaranteed.
    → For the highest savings, use Claude Code.
    → For Cursor: the rule approximates push routing in agent mode.
    → For Copilot: explicitly invoke tools (@llm_router) or use agent mode.

SUPPORTED PROVIDERS (after keys are set)
  Ollama (free, local) · Gemini Flash · GPT-4o-mini · Claude Haiku ···

EXAMPLES
  # Install everything (Claude Code + IDE configs for this project)
  cd my-project && llm_router-install-hooks

  # Only write IDE configs (no Claude Code hooks)
  llm_router-install-hooks ide

  # Write IDE configs to a specific project
  llm_router-install-hooks ide ~/projects/my-app
""".strip()))


if __name__ == "__main__":
    main()
