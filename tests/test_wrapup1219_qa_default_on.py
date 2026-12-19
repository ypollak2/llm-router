"""WRAPUP-1219: Q&A routing ON by default, holds that cost at most one retry, honest text, loud check.

Owner answer 1א (2026-12-19) reverses the 2026-10-01 default for installs that never set the flag:
LLM_ROUTER_QA_ROUTING unset = on; an explicit off/0/false/no is kept. Holds stay tolerable:
smart holds a Q&A turn only when the fresh resource map says a cheap backend can serve it.
The rules text and the banner say exactly that. `install --check` exits 1 when settings.json
would let no hook run (A1L-2: it printed "Everything looks good." and exited 0).

The hooks run as subprocesses with an environment built from scratch (no inherited
LLM_ROUTER_QA_ROUTING), the way Claude Code runs them.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_ux_quiet_true_context import QA_LONG
from tests.test_f6_unservable_route import AUTO, CLAUDE_LOGIN, ENFORCE, OLLAMA, SID, _env, bash, held, pending, write_map

ROOT = Path(__file__).resolve().parents[1]
SUBAGENT_START = ROOT / "src" / "llm_router" / "hooks" / "subagent-start.py"
SESSION_START = ROOT / "src" / "llm_router" / "hooks" / "session-start.py"
QA = QA_LONG  # classifies as a strong Q&A turn (a weak method is downgraded to soft)


def _route_default(home: Path, **overrides) -> str:
    """auto-route with LLM_ROUTER_QA_ROUTING NOT set (the fresh-install state)."""
    env = _env(home, **overrides)
    env.pop("LLM_ROUTER_QA_ROUTING", None)
    for k, v in overrides.items():
        env[k] = v
    result = subprocess.run(
        [sys.executable, str(AUTO)], cwd=home, env=env,
        input=json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": QA, "session_id": SID}),
        capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _bash_default(home: Path) -> str:
    return bash(home, LLM_ROUTER_QA_ROUTING=None)


def _write_default(home: Path) -> str:
    """enforce-route's verdict on a Write call ('' when allowed), flag unset."""
    env = _env(home)
    env.pop("LLM_ROUTER_QA_ROUTING", None)
    result = subprocess.run(
        [sys.executable, str(ENFORCE)], cwd=home, env=env,
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write",
                          "tool_input": {"file_path": str(home / "out.txt"), "content": "x"},
                          "session_id": SID}),
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


# ── 1. the default is ON; explicit off is kept ────────────────────────────────

def test_unset_flag_routes_qa_and_holds_when_a_backend_is_known(tmp_path):
    write_map(tmp_path, [dict(OLLAMA)])
    out = _route_default(tmp_path)
    assert "SMART ENFORCEMENT (Q&A turn)" in out, out
    assert pending(tmp_path) is not None, "an unset flag must arm the Q&A hold (fresh install, owner 1א)"


def test_explicit_off_is_respected(tmp_path):
    write_map(tmp_path, [dict(OLLAMA)])
    _route_default(tmp_path, LLM_ROUTER_QA_ROUTING="off")
    assert pending(tmp_path) is None
    assert not held(bash(tmp_path, LLM_ROUTER_QA_ROUTING="off"))


# ── 2. no hold when no cheap backend is known to be reachable ─────────────────

def test_no_map_names_the_route_but_holds_nothing(tmp_path):
    (tmp_path / ".llm-router").mkdir(parents=True, exist_ok=True)   # no resource map: availability unknown
    out = _route_default(tmp_path)
    assert "SMART ENFORCEMENT" not in out, out
    assert pending(tmp_path) is None, "unknown availability must not write a hold"
    assert not held(_write_default(tmp_path))


def test_explicit_on_with_no_map_holds_nothing(tmp_path):
    """Before WRAPUP-1219 an unknown map kept the hold, so a machine with no backend paid holds."""
    (tmp_path / ".llm-router").mkdir(parents=True, exist_ok=True)
    out = _route_default(tmp_path, LLM_ROUTER_QA_ROUTING="on")
    assert "SMART ENFORCEMENT" not in out, out
    assert pending(tmp_path) is None


def test_claude_subscription_alone_holds_nothing(tmp_path):
    """A Claude login is not a cheap backend: routing Q&A to it would cost Claude quota, not save it."""
    write_map(tmp_path, [dict(CLAUDE_LOGIN)])
    out = _route_default(tmp_path, LLM_ROUTER_CLAUDE_SUBSCRIPTION="true")
    assert "SMART ENFORCEMENT" not in out, out
    assert pending(tmp_path) is None


def test_stale_map_holds_nothing(tmp_path):
    write_map(tmp_path, [dict(OLLAMA)], age_h=24)
    _route_default(tmp_path)
    assert pending(tmp_path) is None


# ── 3. the spawned agent and the banner follow the same default ───────────────

def _hook(script: Path, payload: dict, home: Path) -> str:
    env = _env(home)
    env.pop("LLM_ROUTER_QA_ROUTING", None)
    result = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), cwd=home,
                            env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout) if result.stdout.strip() else {}
    return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")


def test_subagent_start_default_teaches_routing(tmp_path):
    ctx = _hook(SUBAGENT_START, {"hook_event_name": "SubagentStart", "agent_id": "a", "agent_type": "general"},
                tmp_path)
    assert "research→" in ctx, ctx


def test_banner_never_claims_a_hold_without_a_backend(tmp_path):
    (tmp_path / "proj").mkdir()
    ctx = _hook(SESSION_START, {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1",
                                "cwd": str(tmp_path / "proj")}, tmp_path)
    if "No external provider found" in ctx:
        assert "nothing is held" in ctx, ctx
    else:
        assert "a retry of any held tool releases it" in ctx, ctx
    assert "Questions and analysis are not routed" not in ctx, ctx


def test_rules_text_states_the_hold_limits():
    rules = (ROOT / "src" / "llm_router" / "rules" / "llm_router.md").read_text(encoding="utf-8")
    head = rules[: rules.index("## Routing guarantees")]
    assert "at most one retry" in head
    assert "Nothing is held when no cheap backend" in head
    assert "LLM_ROUTER_QA_ROUTING=off" in head


# ── 4. install --check fails loudly when no hook can run (A1L-2) ──────────────

@pytest.fixture
def installed(tmp_path, monkeypatch):
    from llm_router import install_hooks as ih

    home = tmp_path / "h"
    claude = home / ".claude"
    (claude / "hooks").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(ih, "settings_path", lambda: claude / "settings.json")
    hooks = {}
    for _src, dst, event, matcher in ih._HOOK_DEFS:
        script = claude / "hooks" / dst
        script.write_text("#\n")
        hooks.setdefault(event, []).append(
            {"matcher": matcher, "hooks": [{"type": "command", "command": ih._hook_command(script, exe=sys.executable)}]})
    return ih, claude / "settings.json", hooks


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_check_passes_when_every_hook_is_registered(installed):
    ih, settings, hooks = installed
    _write(settings, {"hooks": hooks})
    assert ih.settings_hook_problems() == []


def test_check_flags_disable_all_hooks(installed):
    ih, settings, hooks = installed
    _write(settings, {"hooks": hooks, "disableAllHooks": True})
    problems = ih.settings_hook_problems()
    assert len(problems) == 1 and "disableAllHooks" in problems[0]


def test_check_flags_missing_registrations(installed):
    ih, settings, _hooks = installed
    _write(settings, {})
    problems = ih.settings_hook_problems()
    assert len(problems) == len(ih._HOOK_DEFS), problems


def test_check_flags_an_unquoted_spaced_interpreter(installed, tmp_path):
    """The 16.7.0 form on the work Mac: `<…/Application Support/…/python> <script>`, unquoted."""
    ih, settings, hooks = installed
    spaced = tmp_path / "Library" / "Application Support" / "pipx" / "venvs" / "llm-routing" / "bin" / "python"
    first_event = next(iter(hooks))
    entry = hooks[first_event][0]["hooks"][0]
    script = ih._command_script_path(entry["command"])
    entry["command"] = f"{spaced} {script}"
    _write(settings, {"hooks": hooks})
    problems = ih.settings_hook_problems()
    assert any("cannot start" in p for p in problems), problems


def test_install_check_exits_1_when_hooks_are_disabled(installed, monkeypatch, capsys):
    ih, settings, hooks = installed
    _write(settings, {"hooks": hooks, "disableAllHooks": True})
    from llm_router.commands import install as inst

    monkeypatch.setattr(inst, "claude_plugin_root", lambda: None)
    assert inst.cmd_install(["--check"]) == 1
    assert "disableAllHooks" in capsys.readouterr().out
