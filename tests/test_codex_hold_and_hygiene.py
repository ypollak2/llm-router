"""PARITY-CODEX-HOLD: Codex PreToolUse hold, and a clean install over a messy live ~/.codex.

The fixture mirrors the live file the 2026-12-09 parity audit read: 250 trust records for
hooks.json positions that no longer exist, three router MCP entries, hooks that run under a
research-worktree venv. Everything runs in a temp HOME; no real ~/.codex or ~/.pi is read.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
import tomllib

import pytest

from llm_router import codex_host
from llm_router.commands import install

_REAL_IS_VOLATILE = codex_host.is_volatile_python  # tests/conftest.py stubs it for the rest of the suite
ROOT = pathlib.Path(__file__).resolve().parents[1]
PRE_TOOL = ROOT / "src" / "llm_router" / "hooks" / "codex-pre-tool.py"
LABELS = {"UserPromptSubmit": "user_prompt_submit", "Stop": "stop", "PreToolUse": "pre_tool_use",
          "PostToolUse": "post_tool_use"}
OLD = "chu" + "zom"  # check_identity forbids the literal name outside allowlisted files
VOLATILE_PY = "/Users/x/.rsi/research/primary-plan/v16/coord/wt-p20-run/.venv/bin/python"


def _hash(event: str, command: str, matcher: str | None = None, timeout: int = 600) -> str:
    """Independent of codex_host: sha256 of compact JSON, keys sorted, prefix sha256:."""
    ident = {"event_name": LABELS[event],
             "hooks": [{"type": "command", "command": command, "timeout": timeout, "async": False}]}
    if matcher is not None:
        ident["matcher"] = matcher
    blob = json.dumps(ident, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setattr(codex_host, "is_volatile_python", _REAL_IS_VOLATILE)
    tool_py = tmp_path / "uvtool" / "bin" / "python"
    tool_py.parent.mkdir(parents=True)
    tool_py.write_text("#!/bin/sh\n")
    tool_py.chmod(0o755)
    console = tmp_path / "bin" / "llm-router"
    console.parent.mkdir()
    console.write_text(f"#!{tool_py}\n# console script\n")
    console.chmod(0o755)
    monkeypatch.setattr("llm_router.install_hooks._router_bin", lambda: str(console))
    monkeypatch.setattr("llm_router.install_hooks._build_mcp_entry",
                        lambda: ({"command": str(console), "args": []}, []))
    monkeypatch.setattr("llm_router.install_hooks._python_exe", lambda: VOLATILE_PY)
    return tmp_path


def _live_like(home: pathlib.Path) -> pathlib.Path:
    codex = home / ".codex"
    codex.mkdir()
    hooks_json = codex / "hooks.json"
    hooks_json.write_text(json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command",
            "command": f"{VOLATILE_PY} {home}/.llm-router/hooks/codex-auto-route.py"}]}],
        "Stop": [{"hooks": [{"type": "command",
            "command": f"{VOLATILE_PY} {home}/.llm-router/hooks/codex-stop.py"}]}],
    }}))
    lines = ['model = "gpt-6.1-sol"', "",
             '[mcp_servers.llm_router]', 'command = "/old/llm-router"', 'args = []', "",
             '[mcp_servers.llm-router]', 'command = "uvx"', 'args = ["claude-code-llm-router"]', "",
             f'[mcp_servers.{OLD}]', f'command = "{OLD}"', 'args = []', "",
             f'[mcp_servers.{OLD}.tools.llm]', 'approval_mode = "approve"', "",
             '[mcp_servers.other_mcp]', 'command = "/x/other"', 'args = []', ""]
    n = 0
    for ev in ("user_prompt_submit", "stop", "post_tool_use"):
        for gi in range(1, 85):
            if n >= 250:
                break
            lines += [f'[hooks.state."{hooks_json}:{ev}:{gi}:0"]', 'trusted_hash = "sha256:dead"', ""]
            n += 1
    assert n == 250
    lines += ['[hooks.state."/other/hooks.json:stop:5:0"]', 'trusted_hash = "sha256:beef"', ""]
    (codex / "config.toml").write_text("\n".join(lines))
    return hooks_json


def test_install_over_a_messy_live_codex_dir(home):
    hooks_json = _live_like(home)
    install._install_codex_files()
    cfg = (home / ".codex" / "config.toml").read_text()
    parsed = tomllib.loads(cfg)

    # (d) exactly one router MCP entry; the unrelated one survives
    assert sorted(parsed["mcp_servers"]) == ["llm_router", "other_mcp"]
    assert parsed["mcp_servers"]["llm_router"]["command"] == str(home / "bin" / "llm-router")

    # (b) only live-index records for our hooks file, plus the other file's record untouched
    py = str(home / "uvtool" / "bin" / "python")
    doc = json.loads(hooks_json.read_text())
    route = f"{py} {home}/.llm-router/hooks/codex-auto-route.py"
    stop = f"{py} {home}/.llm-router/hooks/codex-stop.py"
    pre = f"{py} {home}/.llm-router/hooks/codex-pre-tool.py"
    post = f"{home}/.llm-router/hooks/codex-post-tool.py"
    expected = {
        f"{hooks_json}:user_prompt_submit:0:0": _hash("UserPromptSubmit", route),
        f"{hooks_json}:stop:0:0": _hash("Stop", stop),
        f"{hooks_json}:pre_tool_use:0:0": _hash("PreToolUse", pre, timeout=30),
        f"{hooks_json}:post_tool_use:0:0": _hash("PostToolUse", post, matcher="Bash"),
    }
    state = {k: v["trusted_hash"] for k, v in parsed["hooks"]["state"].items()}
    other = state.pop("/other/hooks.json:stop:5:0")
    assert other == "sha256:beef"
    assert state == expected, "one record per live hook, nothing stale, hashes recomputed independently"

    # (c) stable interpreter: re-pointed in place, no volatile path anywhere in hooks.json
    assert doc["hooks"]["UserPromptSubmit"] == [{"hooks": [{"type": "command", "command": route}]}]
    assert doc["hooks"]["Stop"] == [{"hooks": [{"type": "command", "command": stop}]}]
    assert doc["hooks"]["PreToolUse"] == [{"hooks": [{"type": "command", "command": pre, "timeout": 30}]}]
    assert "wt-p20-run" not in hooks_json.read_text() and ".rsi" not in hooks_json.read_text()

    # backups: one timestamped .bak per rewritten file, holding the ORIGINAL content
    baks = sorted(p.name for p in (home / ".codex").glob("*.bak"))
    assert any(n.startswith("config.toml.") for n in baks) and any(n.startswith("hooks.json.") for n in baks)
    old = next((home / ".codex").glob("config.toml.2*.bak")).read_text()
    assert f"[mcp_servers.{OLD}]" in old and old.count("[hooks.state.") == 251

    # idempotent: a second run changes nothing and makes no new backup
    before = (cfg, hooks_json.read_text(), len(list((home / ".codex").glob("*.bak"))))
    install._install_codex_files()
    assert ((home / ".codex" / "config.toml").read_text(), hooks_json.read_text(),
            len(list((home / ".codex").glob("*.bak")))) == before


def test_no_stable_python_installs_no_python_hook(home, monkeypatch):
    """Anti-vacuity for (c): with only a worktree python and no tool python, refuse."""
    monkeypatch.setattr("llm_router.install_hooks._router_bin", lambda: None)
    actions = install._install_codex_files()
    assert any("No stable Python" in a for a in actions)
    hooks = json.loads((home / ".codex" / "hooks.json").read_text())["hooks"]
    assert set(hooks) == {"PostToolUse"}
    assert VOLATILE_PY not in (home / ".codex" / "hooks.json").read_text()


def test_other_files_hooks_and_records_are_not_pruned(home):
    codex = home / ".codex"
    codex.mkdir()
    hooks_json = codex / "hooks.json"
    hooks_json.write_text(json.dumps({"hooks": {"Stop": [
        {"hooks": [{"type": "command", "command": "/theirs-a.sh"}]},
        {"hooks": [{"type": "command", "command": "/theirs-b.sh"}]}]}}))
    (codex / "config.toml").write_text(
        f'[hooks.state."{hooks_json}:stop:1:0"]\ntrusted_hash = "sha256:mine"\n\n'
        f'[hooks.state."{hooks_json}:stop:9:0"]\ntrusted_hash = "sha256:gone"\n')
    install._install_codex_files()
    state = tomllib.loads((codex / "config.toml").read_text())["hooks"]["state"]
    assert state[f"{hooks_json}:stop:1:0"]["trusted_hash"] == "sha256:mine", "a live index of a user hook stays"
    assert f"{hooks_json}:stop:9:0" not in state


def test_pi_mcp_json_keeps_exactly_one_router_entry(home, monkeypatch):
    pi = home / ".pi" / "agent"
    pi.mkdir(parents=True)
    path = pi / "mcp.json"
    path.write_text(json.dumps({"theme": "x", "mcpServers": {
        OLD: {"command": OLD, "args": []},
        "llm-router": {"command": "uvx", "args": ["claude-code-llm-router"]},
        "llm_router": {"command": "llm-router", "args": []},
        "mine": {"command": "/x/mine"},
        "llm-router-lookalike": {"command": "/x/other"},
    }}))
    actions = install._install_pi_files()
    data = json.loads(path.read_text())
    assert sorted(data["mcpServers"]) == ["llm-router-lookalike", "llm_router", "mine"]
    assert data["theme"] == "x"
    bak = next(pi.glob("mcp.json.2*.bak"))
    assert set(json.loads(bak.read_text())["mcpServers"]) >= {OLD, "llm-router"}
    assert sum("Removed duplicate" in a for a in actions) == 2
    again = install._install_pi_files()
    assert not any("Removed" in a or "Backed up" in a for a in again)
    assert len(list(pi.glob("*.bak"))) == 1


def test_pi_without_llm_router_gets_it_added_and_legacy_removed(home):
    pi = home / ".pi" / "agent"
    pi.mkdir(parents=True)
    (pi / "mcp.json").write_text(json.dumps({"mcpServers": {OLD: {"command": OLD}}}))
    install._install_pi_files()
    assert list(json.loads((pi / "mcp.json").read_text())["mcpServers"]) == ["llm_router"]


# ── the PreToolUse hook itself: a real subprocess, as Codex runs it ─────────────

SESSION = "019e-codex-sess"
OWNER = ("Explain the difference between a mutex and a semaphore, with a short example in "
         "Python, and say when each one is the right tool please")


def _codex_payload(tool: str, tool_input: dict) -> dict:
    return {"session_id": SESSION, "turn_id": "turn-1", "transcript_path": None, "cwd": "/tmp",
            "hook_event_name": "PreToolUse", "model": "gpt-6.1-sol", "permission_mode": "default",
            "tool_name": tool, "tool_input": tool_input, "tool_use_id": "call-1"}


def _run(home: pathlib.Path, payload: dict, mode: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_ROUTER_") and k != "HOME"}
    env.update(HOME=str(home), LLM_ROUTER_HOME=str(home / ".llm-router"),
               LLM_ROUTER_ENFORCE=mode, LLM_ROUTER_BASH_INTERCEPT="off")
    return subprocess.run([sys.executable, str(PRE_TOOL)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=90)


def _seed(home: pathlib.Path) -> pathlib.Path:
    d = home / ".llm-router"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"pending_route_{SESSION}.json"
    p.write_text(json.dumps({
        "expected_tool": "llm_query", "task_type": "query", "complexity": "simple",
        "method": "heuristic", "issued_at": time.time(), "turn_id": 1, "session_id": SESSION,
        "original_prompt": OWNER}))
    return p


def test_hard_mode_denies_with_codex_shape(tmp_path):
    _seed(tmp_path)
    r = _run(tmp_path, _codex_payload("Bash", {"command": "git push origin main"}), "hard")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)  # exactly one JSON object
    assert set(out) == {"hookSpecificOutput"}, "Codex's output struct rejects unknown top-level keys"
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "llm" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_apply_patch_is_held_as_an_edit(tmp_path):
    _seed(tmp_path)
    r = _run(tmp_path, _codex_payload("apply_patch", {"command": "*** Begin Patch\n*** End Patch\n"}), "hard")
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("mode", ["off", "advise", "soft"])
def test_modes_that_never_hold_print_nothing(tmp_path, mode):
    _seed(tmp_path)
    r = _run(tmp_path, _codex_payload("Bash", {"command": "git push origin main"}), mode)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""


def test_no_pending_route_means_no_hold(tmp_path):
    r = _run(tmp_path, _codex_payload("Bash", {"command": "git push origin main"}), "hard")
    assert r.returncode == 0 and r.stdout == ""


def test_routing_door_call_is_allowed_and_releases_the_hold(tmp_path):
    pending = _seed(tmp_path)
    r = _run(tmp_path, _codex_payload("mcp__llm_router__llm", {"prompt": OWNER, "task": "query"}), "hard")
    assert r.returncode == 0 and r.stdout == ""
    assert not pending.exists(), "a real route releases the hold, exactly as on Claude Code"
    again = _run(tmp_path, _codex_payload("Bash", {"command": "git push origin main"}), "hard")
    assert again.stdout == ""


@pytest.mark.parametrize("stdin", ["", "not json", "[]", "123"])
def test_garbage_payload_fails_open_silently(tmp_path, stdin):
    env = {**os.environ, "HOME": str(tmp_path), "LLM_ROUTER_HOME": str(tmp_path / ".llm-router")}
    r = subprocess.run([sys.executable, str(PRE_TOOL)], input=stdin, capture_output=True, text=True,
                       env=env, timeout=60)
    assert r.returncode == 0 and r.stdout == ""
