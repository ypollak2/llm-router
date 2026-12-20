"""FU1220-WINDOWS-FU item 2: the windows-hooks probe must fail on a missing hook and on no statusLine.

The probe (scripts/ci/windows_hooks_probe.py) used to fail only on zero registered hooks. Its
verdict now compares the registration with the installer's own `_HOOK_DEFS`, requires a
statusLine, and requires a marker proving each hook body ran. The verdict and the marker are
unit-tested here with fixtures; the Windows run is the windows-hooks CI job.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

from tests._child_ollama_guard import guard_pythonpath, guarded_sitecustomize

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "ci" / "windows_hooks_probe.py"

_spec = importlib.util.spec_from_file_location("windows_hooks_probe_fu", PROBE)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

DEFS = [
    ("session-start.py", "llm_router-session-start.py", "SessionStart", ""),
    ("enforce-route.py", "llm_router-enforce-route.py", "PreToolUse", "Bash"),
]
STATUS = 'bash "C:/Users/Jane Doe/.claude/hooks/llm_router-statusline.sh"'


def _registered(defs=DEFS, *, prefix="C:/Program Files/Python312/python.exe"):
    return [
        {"event": event, "matcher": matcher, "command": f'"{prefix}" "C:/Users/Jane Doe/.claude/hooks/{dst}"'}
        for _src, dst, event, matcher in defs
    ]


def _run(rc=0, stdout="", stderr="", marked=True, shell="git-bash", event="SessionStart", case="startup"):
    return {"shell": shell, "event": event, "case": case, "marked": marked,
            "rec": {"rc": rc, "stdout": stdout, "stderr": stderr, "timed_out": False, "ms": 1.0}}


# ── the registration ────────────────────────────────────────────────────────


def test_a_complete_registration_with_a_statusline_has_no_problem():
    assert probe.verdict(_registered(), DEFS, STATUS, []) == []


def test_one_registered_hook_out_of_two_is_a_failure():
    problems = probe.verdict(_registered(DEFS[:1]), DEFS, STATUS, [])
    assert problems, "one hook of two must fail"
    assert "registered hook commands: 1, installer defines 2" in problems[0]


def test_no_statusline_is_a_failure():
    problems = probe.verdict(_registered(), DEFS, "", [])
    assert problems == ["no statusLine command registered"]


def test_a_definition_registered_under_the_wrong_event_is_a_failure():
    wrong = [("session-start.py", "llm_router-session-start.py", "PreToolUse", "")] + DEFS[1:]
    problems = probe.verdict(_registered(), wrong, STATUS, [])
    assert any("llm_router-session-start.py is not registered under PreToolUse" in p for p in problems), problems


def test_script_name_takes_the_last_segment_of_a_quoted_or_bare_command():
    assert probe.script_name('"C:/Program Files/py.exe" "C:/Users/Jane Doe/.claude/hooks/x.py"') == "x.py"
    assert probe.script_name("C:/PROGRA~1/py.exe C:/Users/me/.claude/hooks/x.py") == "x.py"
    assert probe.script_name("'/Users/Jane Doe/venv/bin/python3' '/Users/Jane Doe/h/x.py'") == "x.py"
    assert probe.script_name('python "C:/x/y.py"') == "y.py"


# ── each run ────────────────────────────────────────────────────────────────


def test_a_passing_run_has_no_problem():
    assert probe.verdict([], [], "x", [_run(stdout='{"ok": true}')]) == []


def test_a_hook_without_its_marker_is_a_failure_even_with_rc_zero():
    problems = probe.verdict([], [], "x", [_run(rc=0, marked=False)])
    assert len(problems) == 1 and "the hook did not run" in problems[0], problems


def test_a_nonzero_exit_is_a_failure():
    problems = probe.verdict([], [], "x", [_run(rc=1, marked=True)])
    assert len(problems) == 1 and "rc=1" in problems[0], problems


def test_a_shell_that_cannot_find_the_script_is_a_failure():
    problems = probe.verdict([], [], "x", [_run(rc=1, stderr="'C:/x.py' is not recognized as a command")])
    assert len(problems) == 1 and "could not run" in problems[0], problems


def test_a_statusline_that_prints_nothing_is_a_failure():
    run = _run(rc=0, stdout="", marked=None, shell="git-bash", event="statusLine", case="status")
    assert probe.verdict([], [], "x", [run]) == [
        "[git-bash] statusLine status: the statusLine printed nothing"
    ]


def test_a_statusline_that_prints_is_a_pass_without_a_marker():
    run = _run(rc=0, stdout="sonnet | ctx 8%", marked=None, event="statusLine", case="status")
    assert probe.verdict([], [], "x", [run]) == []


def test_the_verdict_reports_each_failing_run_not_only_the_first():
    runs = [_run(marked=False), _run(rc=1, case="Bash"), _run(rc=0, stdout="{}")]
    assert len(probe.verdict([], [], "x", runs)) == 2


# ── the marker mechanism itself, on this machine ────────────────────────────


def _sitecustomize_dir(tmp_path: Path) -> Path:
    """The probe's marker shim, composed with the suite's live-Ollama guard (SUITE-GUARD-2)."""
    d = tmp_path / "sc"
    d.mkdir()
    (d / "sitecustomize.py").write_text(guarded_sitecustomize(probe.SITECUSTOMIZE), encoding="utf-8")
    return d


def _run_script(tmp_path: Path, script: Path, mark: Path) -> subprocess.CompletedProcess:
    import os

    shim = _sitecustomize_dir(tmp_path)
    env = {**os.environ, "PYTHONPATH": guard_pythonpath(ahead=str(shim)), "D4WIN_MARK_FILE": str(mark)}
    return subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=60)


def test_marker_is_written_when_the_registered_script_exists(tmp_path):
    script = tmp_path / "llm_router-hook.py"
    script.write_text("print('hook body ran')\n", encoding="utf-8")
    mark = tmp_path / "case.mark"
    r = _run_script(tmp_path, script, mark)
    assert r.returncode == 0 and "hook body ran" in r.stdout, r.stderr
    assert mark.read_text(encoding="utf-8").split() == ["llm_router-hook.py"]


def test_no_marker_when_the_registered_script_is_missing(tmp_path):
    mark = tmp_path / "case.mark"
    r = _run_script(tmp_path, tmp_path / "missing.py", mark)
    assert r.returncode != 0
    assert not mark.exists()

