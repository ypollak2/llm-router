"""FU1220-WINDOWS-FU item 1: a Windows hook registered with a QUOTED spaced launcher is drift.

PR #1086 writes the launcher of a hook in its 8.3 short form on Windows (PowerShell cannot
run a quoted first word). Before that change, `_runs_the_same_script` compared only the words
after the launcher, so `"C:/Program Files/.../python.exe" <script>` counted as already
registered and `install` never rewrote it, and `install --check` stayed silent.

The Windows form is simulated on any OS by forcing `windows=True` and a fake 8.3 mapping.
POSIX registrations must be byte-for-byte unchanged (tested on both sides).
"""

from __future__ import annotations

import json
from pathlib import Path

import llm_router.install_hooks as ih

def _as_windows(monkeypatch, base: Path) -> tuple[str, str]:
    """Make the installer write Windows commands. Returns (quoted-spaced launcher, its 8.3 form).

    Both launchers exist as files under `base`, so `settings_hook_problems` finds them.
    The 8.3 mapping is faked: `Program Files` -> `PROGRA~1` inside `base`.
    """
    long_exe = base / "Program Files" / "Python312" / "python.exe"
    short_exe = base / "PROGRA~1" / "Python312" / "python.exe"
    for exe in (long_exe, short_exe):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("", encoding="utf-8")
    long_s, short_s = long_exe.as_posix(), short_exe.as_posix()
    real_hook_command = ih._hook_command
    monkeypatch.setattr(ih, "_python_exe", lambda: long_s)
    monkeypatch.setattr(
        ih, "_hook_command",
        lambda script, *, exe=None, windows=None: real_hook_command(script, exe=exe, windows=True),
    )
    monkeypatch.setattr(
        ih, "_windows_short_path",
        lambda p: p.replace((base / "Program Files").as_posix(), (base / "PROGRA~1").as_posix()),
    )
    return long_s, short_s


def _sandbox(monkeypatch, home: Path) -> Path:
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(home / ".llm-router"))
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_DIR", str(home / ".claude"))
    return home / ".claude"


def _settings(claude: Path) -> dict:
    return json.loads((claude / "settings.json").read_text(encoding="utf-8"))


def _rewrite_hook_commands(claude: Path, new_launcher: str) -> list[str]:
    """Replace the launcher of every registered hook; returns the new commands."""
    settings = _settings(claude)
    out = []
    for entries in settings["hooks"].values():
        for entry in entries:
            for hook in entry["hooks"]:
                script = ih._command_script_path(hook["command"])
                hook["command"] = f"{new_launcher} {ih._quote_command_part(str(script), True)}"
                out.append(hook["command"])
    (claude / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return out


# ── the comparison itself ───────────────────────────────────────────────────


def test_quoted_spaced_launcher_is_not_the_same_registration_as_the_short_form():
    script = "C:/Users/me/.claude/hooks/llm_router-auto-route.py"
    quoted = f'"C:/Program Files/Python312/python.exe" {script}'
    short = f"C:/PROGRA~1/Python312/python.exe {script}"
    assert ih._runs_the_same_script(quoted, short) is False


def test_posix_quoted_launcher_is_the_same_registration():
    """shlex.quote on POSIX: a spaced launcher is single-quoted in both forms. Not drift."""
    script = "'/Users/Jane Doe/.claude/hooks/llm_router-auto-route.py'"
    quoted = f"'/Users/Jane Doe/venv/bin/python3' {script}"
    plain = f"/Users/Jane Doe/venv/bin/python3 {script}"
    assert ih._runs_the_same_script(quoted, quoted) is True
    assert ih._runs_the_same_script(quoted, f"/other/bin/python3 {script}") is True
    assert ih._runs_the_same_script(f"'/opt/py/bin/python3' {script}", f"/opt/py/bin/python3 {script}") is True
    assert ih._runs_the_same_script(plain, quoted) is False  # the old broken form still differs


def test_same_launcher_quoted_or_not_on_the_quoted_side_only_is_drift():
    """Drift is the quoted registered form against the unquoted one the installer now writes."""
    script = "C:/Users/me/.claude/hooks/llm_router-auto-route.py"
    short = "C:/PROGRA~1/Python312/python.exe"
    assert ih._runs_the_same_script(f"{short} {script}", f"{short} {script}") is True
    assert ih._runs_the_same_script(f'"{short}" {script}', f"{short} {script}") is False
    assert ih._runs_the_same_script(f'"{short}" {script}', f'"{short}" {script}') is True


# ── install() re-registers the quoted entry ─────────────────────────────────


def test_windows_install_rewrites_a_quoted_spaced_launcher_to_the_short_form(monkeypatch, tmp_path):
    claude = _sandbox(monkeypatch, tmp_path / "home")
    long_exe, short_exe = _as_windows(monkeypatch, tmp_path)
    ih.install()
    written = _rewrite_hook_commands(claude, f'"{long_exe}"')
    assert len(written) == len(ih._HOOK_DEFS)
    assert all(c.startswith(f'"{long_exe}" ') for c in written)

    ih.install()

    commands = [h["command"] for entries in _settings(claude)["hooks"].values() for e in entries for h in e["hooks"]]
    assert len(commands) == len(ih._HOOK_DEFS), commands
    assert all(c.startswith(f"{short_exe} ") for c in commands), commands


def test_windows_install_check_reports_the_quoted_launcher_as_drift(monkeypatch, tmp_path):
    claude = _sandbox(monkeypatch, tmp_path / "home")
    long_exe, _short = _as_windows(monkeypatch, tmp_path)
    ih.install()
    _rewrite_hook_commands(claude, f'"{long_exe}"')
    problems = ih.settings_hook_problems()
    assert problems, "install --check must report the quoted entry"
    assert all("install" in p for p in problems), problems


def test_windows_install_check_is_silent_when_the_registration_is_current(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path / "home")
    _as_windows(monkeypatch, tmp_path)
    ih.install()
    assert ih.settings_hook_problems() == []


def test_posix_reinstall_leaves_a_spaced_registration_unchanged(monkeypatch, tmp_path):
    """macOS/Linux: a spaced interpreter registered with shlex quoting is not rewritten."""
    exe_path = tmp_path / "Jane Doe" / "venv" / "bin" / "python3"
    exe_path.parent.mkdir(parents=True)
    exe_path.write_text("", encoding="utf-8")
    exe = exe_path.as_posix()
    claude = _sandbox(monkeypatch, tmp_path / "home")
    monkeypatch.setattr(ih, "_python_exe", lambda: exe)
    ih.install()
    before = sorted(h["command"] for es in _settings(claude)["hooks"].values() for e in es for h in e["hooks"])
    ih.install()
    after = sorted(h["command"] for es in _settings(claude)["hooks"].values() for e in es for h in e["hooks"])
    assert before == after
    assert all(c.startswith(f"'{exe}' ") for c in after), after  # shlex-quoted, as before
    assert ih.settings_hook_problems() == []
