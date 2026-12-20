"""AUD1218-HOOK-CMD-QUOTING: the hook and statusline commands that `install()` registers
must survive a space in the path and a Windows shell.

Every shell test runs the real `install()` in a sandbox and then replaces each installed
script with a one-line stub that prints a marker. What is under test is the command
STRING: shell -> interpreter -> script file. The real hooks would probe local services
and start background work, and that says nothing about quoting.

Shells: `/bin/sh -c` on POSIX (what the host uses there). On Windows: Git Bash (what
Claude Code uses when it is installed), `cmd /c`, and PowerShell (what Claude Code uses
when Git Bash is absent).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

import llm_router.install_hooks as ih

WINDOWS = sys.platform == "win32"
HOOK_MARK = "HOOK-RAN"
STATUSLINE_MARK = "STATUSLINE-RAN"
STATUSLINE_NAME = "llm_router-statusline.sh"


# ── helpers ──────────────────────────────────────────────────────────────────


def _sandbox(monkeypatch, home: Path) -> Path:
    """Point the installer at ``home``; returns the host config directory."""
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(home / ".llm-router"))
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_DIR", str(home / ".claude"))
    return home / ".claude"


def _spaced_python(base: Path) -> str:
    """A working interpreter under `Program Files (x86)` (the pipx location on Windows)."""
    env_dir = base / "Program Files (x86)" / "venv"
    venv.create(env_dir, with_pip=False, symlinks=not WINDOWS)
    exe = env_dir / ("Scripts/python.exe" if WINDOWS else "bin/python")
    assert exe.exists(), exe
    return str(exe)


def _stub_scripts(claude: Path) -> None:
    hooks = claude / "hooks"
    for _src, dst_name, _event, _matcher in ih._HOOK_DEFS:
        (hooks / dst_name).write_text(f"print({HOOK_MARK!r}, {dst_name!r})\n", encoding="utf-8")
    (hooks / STATUSLINE_NAME).write_text(f"echo {STATUSLINE_MARK}\n", encoding="utf-8")


def _settings(claude: Path) -> dict:
    return json.loads((claude / "settings.json").read_text(encoding="utf-8"))


def _hook_commands(settings: dict) -> list[str]:
    return [
        hook["command"]
        for entries in settings.get("hooks", {}).values()
        for entry in entries
        for hook in entry.get("hooks", [])
    ]


def _install(monkeypatch, tmp_path: Path, *, home: str, spaced_interpreter: bool) -> tuple[list[str], str]:
    """Install for real, stub the scripts; returns (hook commands, statusline command)."""
    claude = _sandbox(monkeypatch, tmp_path / home)
    if spaced_interpreter:
        exe = _spaced_python(tmp_path)
        monkeypatch.setattr(ih, "_python_exe", lambda: exe)
    ih.install()
    _stub_scripts(claude)
    settings = _settings(claude)
    commands = _hook_commands(settings)
    # The check must find something to check: one registered command per hook definition.
    assert len(commands) == len(ih._HOOK_DEFS), commands
    return commands, settings["statusLine"]["command"]


def _git_bash() -> str:
    standard = Path(r"C:\Program Files\Git\bin\bash.exe")
    found = str(standard) if standard.exists() else shutil.which("bash")
    assert found, "Git Bash not found on this Windows machine"
    return found


def _run(shell: str, command: str) -> subprocess.CompletedProcess:
    """Hand the command string to a shell with `{}` on stdin, as a host does."""
    kwargs = dict(input="{}", capture_output=True, text=True, timeout=120)
    if shell == "sh":
        return subprocess.run(["/bin/sh", "-c", command], **kwargs)
    if shell == "git-bash":
        return subprocess.run([_git_bash(), "-c", command], **kwargs)
    if shell == "cmd":  # shell=True on Windows is `cmd.exe /c "<command>"`
        return subprocess.run(command, shell=True, **kwargs)
    assert shell == "powershell", shell
    return subprocess.run(["powershell", "-NoProfile", "-Command", command], **kwargs)


def _failures(shells: list[str], commands: list[str], mark: str) -> list[str]:
    out = []
    for shell in shells:
        for command in commands:
            r = _run(shell, command)
            bad_stderr = "can't open file" in r.stderr or "No such file" in r.stderr
            if r.returncode != 0 or mark not in r.stdout or bad_stderr:
                out.append(f"[{shell}] rc={r.returncode} {command!r} stderr={r.stderr.strip()[:300]!r}")
    return out


SPACED = pytest.mark.parametrize(
    "home, spaced_interpreter",
    [("Jane Doe", False), ("home", True)],
    ids=["space-in-home", "space-in-interpreter"],
)


# ── POSIX: the registered strings run through /bin/sh -c ─────────────────────


@pytest.mark.skipif(WINDOWS, reason="POSIX shell")
@SPACED
def test_posix_registered_commands_run_with_a_space_in_the_path(
    monkeypatch, tmp_path, home, spaced_interpreter
):
    commands, statusline = _install(monkeypatch, tmp_path, home=home, spaced_interpreter=spaced_interpreter)
    failures = _failures(["sh"], commands, HOOK_MARK)
    assert not failures, "\n".join(failures)
    if not spaced_interpreter:
        failures = _failures(["sh"], [statusline], STATUSLINE_MARK)
        assert not failures, "\n".join(failures)


@pytest.mark.skipif(WINDOWS, reason="POSIX string form")
def test_posix_plain_path_gets_the_same_string_as_before(monkeypatch, tmp_path):
    """No special character in either path: the registered string does not change."""
    exe = "/opt/py-3.11/bin/python3"
    monkeypatch.setattr(ih, "_python_exe", lambda: exe)
    claude = _sandbox(monkeypatch, tmp_path / "home")
    ih.install()
    settings = _settings(claude)
    hooks = claude / "hooks"
    expected = sorted(f"{exe} {hooks / dst}" for _s, dst, _e, _m in ih._HOOK_DEFS)
    assert sorted(_hook_commands(settings)) == expected
    assert settings["statusLine"]["command"] == f"bash {hooks / STATUSLINE_NAME}"


# ── Windows string form (runs on every platform) ─────────────────────────────


def test_windows_string_form_uses_forward_slashes_and_quotes_only_when_needed():
    plain = ih._hook_command(
        r"C:\Users\me\.claude\hooks\llm_router-auto-route.py",
        exe=r"C:\Users\me\pipx\venvs\llm-routing\Scripts\python.exe",
        windows=True,
    )
    assert plain == (
        "C:/Users/me/pipx/venvs/llm-routing/Scripts/python.exe "
        "C:/Users/me/.claude/hooks/llm_router-auto-route.py"
    )
    spaced = ih._hook_command(
        r"C:\Users\Jane Doe\.claude\hooks\llm_router-auto-route.py",
        exe=r"C:\Program Files (x86)\pipx\venvs\llm-routing\Scripts\python.exe",
        windows=True,
    )
    assert spaced == (
        '"C:/Program Files (x86)/pipx/venvs/llm-routing/Scripts/python.exe" '
        '"C:/Users/Jane Doe/.claude/hooks/llm_router-auto-route.py"'
    )
    # A non-ASCII letter needs no quotes in Git Bash, cmd or PowerShell.
    assert ih._quote_command_part(r"C:\Users\Jörg\x.py", windows=True) == "C:/Users/Jörg/x.py"
    assert (
        ih._statusline_command(r"C:\Users\Jane Doe\.claude\hooks\llm_router-statusline.sh", windows=True)
        == 'bash "C:/Users/Jane Doe/.claude/hooks/llm_router-statusline.sh"'
    )
    # The standalone binary: `<binary> run-hook <script>`, the binary quoted on its own.
    frozen = ih._hook_command(
        r"C:\Users\Jane Doe\.claude\hooks\x.py",
        exe=r"C:\Program Files\llm-router\llm-router.exe run-hook",
        windows=True,
    )
    assert frozen == '"C:/Program Files/llm-router/llm-router.exe" run-hook "C:/Users/Jane Doe/.claude/hooks/x.py"'


# ── recognition: the installer knows its own entry in both forms ─────────────

_POSIX_SCRIPT = "/Users/Jane Doe/.claude/hooks/llm_router-auto-route.py"
_WIN_SCRIPT = r"C:\Users\Jane Doe\.claude\hooks\llm_router-auto-route.py"
_WIN_SCRIPT_FWD = _WIN_SCRIPT.replace("\\", "/")


@pytest.mark.parametrize(
    "old, new",
    [
        # POSIX, space in the script path / in both paths (what older installs wrote).
        (f"/venv/bin/python3 {_POSIX_SCRIPT}", f"/venv/bin/python3 '{_POSIX_SCRIPT}'"),
        (
            f"/Users/Jane Doe/venv/bin/python3 {_POSIX_SCRIPT}",
            f"'/Users/Jane Doe/venv/bin/python3' '{_POSIX_SCRIPT}'",
        ),
        # Windows: backslashes, with and without a space.
        (
            r"C:\venv\Scripts\python.exe C:\Users\me\.claude\hooks\llm_router-auto-route.py",
            "C:/venv/Scripts/python.exe C:/Users/me/.claude/hooks/llm_router-auto-route.py",
        ),
        (
            rf"C:\Program Files (x86)\pipx\venvs\llm-routing\Scripts\python.exe {_WIN_SCRIPT}",
            f'"C:/Program Files (x86)/pipx/venvs/llm-routing/Scripts/python.exe" "{_WIN_SCRIPT_FWD}"',
        ),
        # A different interpreter is still the same hook.
        (rf"python {_WIN_SCRIPT}", f'C:/other/python.exe "{_WIN_SCRIPT_FWD}"'),
        # The standalone binary.
        (
            rf"C:\Program Files\llm-router\llm-router.exe run-hook {_WIN_SCRIPT}",
            f'"C:/Program Files/llm-router/llm-router.exe" run-hook "{_WIN_SCRIPT_FWD}"',
        ),
    ],
    ids=["posix-script", "posix-both", "win-plain", "win-pipx", "win-other-python", "frozen"],
)
def test_old_unquoted_and_new_quoted_forms_are_the_same_hook(old, new):
    assert ih._command_script_path(old) is not None, old
    assert ih._command_script_path(old) == ih._command_script_path(new)
    assert ih._command_script_path(old).name == "llm_router-auto-route.py"
    assert ih._normalize_command(old) == ih._normalize_command(new)


def _rewrite_to_old_form(claude: Path, interpreter: str) -> list[str]:
    """Rewrite every registered command to the unquoted form older installs wrote."""
    settings = _settings(claude)
    old = []
    for entries in settings["hooks"].values():
        for entry in entries:
            for hook in entry["hooks"]:
                script = ih._command_script_path(hook["command"]) or Path(hook["command"].split()[-1])
                hook["command"] = f"{interpreter} {claude / 'hooks' / script.name}"
                old.append(hook["command"])
    if "statusLine" in settings:  # absent on a Windows machine with no bash
        settings["statusLine"]["command"] = f"bash {claude / 'hooks' / STATUSLINE_NAME}"
    (claude / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return old


@pytest.mark.parametrize("same_interpreter", [True, False], ids=["same-interpreter", "other-interpreter"])
def test_reinstall_on_a_spaced_path_replaces_the_broken_entry(monkeypatch, tmp_path, same_interpreter):
    claude = _sandbox(monkeypatch, tmp_path / "Jane Doe")
    ih.install()
    interpreter = ih._python_exe() if same_interpreter else str(Path(ih._python_exe()).parent / "python3.9")
    old = _rewrite_to_old_form(claude, interpreter)
    assert len(old) == len(ih._HOOK_DEFS)  # the check found something to check

    ih.install()

    settings = _settings(claude)
    commands = _hook_commands(settings)
    assert len(commands) == len(ih._HOOK_DEFS), commands  # replaced, not added next to the old one
    assert not set(commands) & set(old), sorted(set(commands) & set(old))
    statusline = settings.get("statusLine", {}).get("command")
    assert statusline != f"bash {claude / 'hooks' / STATUSLINE_NAME}"


def test_uninstall_removes_entries_written_in_the_old_unquoted_form(monkeypatch, tmp_path):
    claude = _sandbox(monkeypatch, tmp_path / "Jane Doe")
    ih.install()
    old = _rewrite_to_old_form(claude, str(Path(ih._python_exe()).parent / "python3.9"))
    assert len(old) == len(ih._HOOK_DEFS)

    ih.uninstall()

    settings = _settings(claude)
    assert [c for c in _hook_commands(settings) if "llm_router-" in c] == []
    assert STATUSLINE_NAME not in json.dumps(settings.get("statusLine", {}))


# ── real Windows: Git Bash, cmd /c, PowerShell ───────────────────────────────


@pytest.mark.skipif(not WINDOWS, reason="real Windows shells")
def test_windows_plain_path_runs_in_git_bash_cmd_and_powershell(monkeypatch, tmp_path):
    """No space anywhere: the string must run in all three shells."""
    commands, statusline = _install(monkeypatch, tmp_path, home="home", spaced_interpreter=False)
    failures = _failures(["git-bash", "cmd", "powershell"], commands, HOOK_MARK)
    failures += _failures(["git-bash"], [statusline], STATUSLINE_MARK)
    assert not failures, "\n".join(failures)


@pytest.mark.skipif(not WINDOWS, reason="real Windows shells")
@SPACED
def test_windows_spaced_path_runs_in_git_bash_and_cmd(monkeypatch, tmp_path, home, spaced_interpreter):
    commands, statusline = _install(monkeypatch, tmp_path, home=home, spaced_interpreter=spaced_interpreter)
    failures = _failures(["git-bash", "cmd"], commands, HOOK_MARK)
    if not spaced_interpreter:
        failures += _failures(["git-bash"], [statusline], STATUSLINE_MARK)
    assert not failures, "\n".join(failures)


@pytest.mark.skipif(not WINDOWS, reason="real Windows shells")
def test_windows_spaced_interpreter_runs_in_powershell(monkeypatch, tmp_path):
    """FIX1220-WINDOWS: PowerShell does not run a quoted first word, so the registered command
    carries the interpreter's 8.3 short path. Where the volume has no 8.3 names that cannot work
    and the quoted form is what is registered (the documented limit), so the test is skipped."""
    exe = _spaced_python(tmp_path)
    if ih._windows_short_path(exe.replace("\\", "/")) == exe.replace("\\", "/"):
        pytest.skip("8.3 short names are switched off on this volume")
    commands, _statusline = _install(monkeypatch, tmp_path, home="home", spaced_interpreter=True)
    assert '"' not in commands[0].split(".exe")[0], commands[0]  # the first word is not quoted
    failures = _failures(["powershell"], commands[:1], HOOK_MARK)
    assert not failures, "\n".join(failures)
