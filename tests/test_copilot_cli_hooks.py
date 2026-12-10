"""PARITY-COPILOT-CLI-HOOKS: push adapter for GitHub Copilot CLI.

Payload and output shapes below follow https://docs.github.com/en/copilot/reference/hooks-configuration
(read 2026-12-10); the Copilot binary was never run.  Copilot needs a GitHub login to run a turn, so
these tests prove the adapter against the documented contract, not a live Copilot session.  The
MCP tool-name form ``<server>-<tool>`` is an assumption (not on that page): door-call release is
unmeasured.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_router import copilot_cli_hooks
from llm_router.hooks import hook_payload as hp

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "src" / "llm_router" / "hooks" / "copilot-cli-hook.py"

# Documented inputs (camelCase event name -> camelCase fields; PascalCase -> Claude's snake_case).
PRE_CAMEL = {"sessionId": "s1", "timestamp": 1760000000000, "cwd": "/repo",
             "toolName": "bash", "toolArgs": {"command": "rm -rf build"}}
PRE_PASCAL = {"hook_event_name": "PreToolUse", "session_id": "s1", "timestamp": "2026-12-09T00:00:00Z",
              "cwd": "/repo", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}
START_CAMEL = {"sessionId": "s1", "timestamp": 1760000000000, "cwd": "/repo", "source": "startup"}


# ── dialect ──────────────────────────────────────────────────────────────────

def test_dialect_reads_both_spellings_to_one_shape():
    a, b = hp.copilot_cli_to_claude(PRE_CAMEL), hp.copilot_cli_to_claude(PRE_PASCAL)
    for out in (a, b):
        assert out["session_id"] == "s1"
        assert out["tool_name"] == "Bash"
        assert out["tool_input"] == {"command": "rm -rf build"}


def test_dialect_parses_json_string_tool_args_and_maps_runtime_names():
    out = hp.copilot_cli_to_claude({"sessionId": "s", "toolName": "create", "toolArgs": '{"path": "a.py"}'})
    assert out["tool_name"] == "Write" and out["tool_input"] == {"path": "a.py"}
    assert hp.copilot_cli_tool_name("task") == "Agent"
    assert hp.copilot_cli_tool_name("view") == "Read"
    assert hp.copilot_cli_to_claude("not a dict") == {}


@pytest.mark.parametrize("raw", ["llm_router-llm", "llm-router-llm", "mcp__llm_router__llm", "llm_router__llm"])
def test_dialect_maps_the_routing_door(raw):
    assert hp.copilot_cli_tool_name(raw) == "mcp__llm_router__llm"


def test_dialect_leaves_other_mcp_servers_alone():
    assert hp.copilot_cli_tool_name("github-mcp-server-get_issue") == "github-mcp-server-get_issue"
    # a server whose name merely ends in the router's, or a tool named like a door, is not the door
    for raw in ("notllm-router-llm", "other-llm", "other-server-llm_query", "mcp__other__llm"):
        assert hp.copilot_cli_tool_name(raw) == raw


def test_deny_shape_matches_documented_contract():
    out = hp.copilot_cli_deny("held")
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"] == "held"
    assert hp.copilot_cli_deny("")["permissionDecisionReason"]  # Required when decision is "deny"


def test_claude_output_translation():
    claude_deny = {"decision": "block", "reason": "r", "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "why"}}
    assert hp.claude_output_to_copilot_cli("PreToolUse", claude_deny)["permissionDecisionReason"] == "why"
    assert hp.claude_output_to_copilot_cli("PreToolUse", {}) == {}
    ctx = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "hint"}}
    assert hp.claude_output_to_copilot_cli("UserPromptSubmit", ctx)["additionalContext"] == "hint"
    # a Claude-only block of a prompt has no Copilot meaning
    assert hp.claude_output_to_copilot_cli("UserPromptSubmit", {"decision": "block", "reason": "x"}) == {}
    assert hp.claude_output_to_copilot_cli("PreToolUse", ["junk"]) == {}


# ── subprocess hook ──────────────────────────────────────────────────────────

def _env(home: Path, mode: str = "hard") -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_ROUTER_")}
    env.update({"HOME": str(home), "LLM_ROUTER_HOME": str(home / ".llm-router"),
                "LLM_ROUTER_ENFORCE": mode, "OLLAMA_HOST": "127.0.0.1:9"})
    return env


def _run(event: str, payload, home: Path, mode: str = "hard", raw: str | None = None):
    return subprocess.run([sys.executable, str(HOOK), event],
                          input=raw if raw is not None else json.dumps(payload),
                          capture_output=True, text=True, env=_env(home, mode), timeout=60)


def _pending(home: Path, session: str = "s1") -> None:
    d = home / ".llm-router"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"pending_route_{session}.json").write_text(json.dumps({
        "expected_tool": "llm_code", "task_type": "code", "complexity": "moderate",
        "issued_at": time.time(), "session_id": session, "original_prompt": "refactor the auth module"}))


def test_session_start_emits_one_json_object_with_context(tmp_path):
    r = _run("session-start", START_CAMEL, tmp_path)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert "llm-router" in out["additionalContext"] and "hard" in out["additionalContext"]


@pytest.mark.parametrize("payload", [PRE_CAMEL, PRE_PASCAL])
def test_pre_tool_holds_a_generative_call_in_hard_mode(tmp_path, payload):
    _pending(tmp_path)
    r = _run("pre-tool", {**payload, "toolName": "edit", "toolArgs": {"path": "a.py"}} if "toolName" in payload
             else {**payload, "tool_name": "Edit", "tool_input": {"file_path": "a.py"}}, tmp_path)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"].strip()


def test_pre_tool_allows_when_no_route_is_pending(tmp_path):
    r = _run("pre-tool", PRE_CAMEL, tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == ""


@pytest.mark.parametrize("mode", ["off", "advise", "soft"])
def test_pre_tool_never_holds_outside_smart_and_hard(tmp_path, mode):
    _pending(tmp_path)
    r = _run("pre-tool", {**PRE_PASCAL, "tool_name": "Edit", "tool_input": {"file_path": "a.py"}}, tmp_path, mode)
    assert r.returncode == 0 and r.stdout.strip() == ""


def test_pre_tool_releases_on_a_routing_door_call(tmp_path):
    _pending(tmp_path)
    door = {**PRE_CAMEL, "toolName": "llm_router-llm", "toolArgs": {"task": "code", "prompt": "refactor the auth module"}}
    r = _run("pre-tool", door, tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == ""
    assert not (tmp_path / ".llm-router" / "pending_route_s1.json").exists()


@pytest.mark.parametrize("event", ["pre-tool", "prompt", "session-start", "nonsense"])
@pytest.mark.parametrize("raw", ["", "not json", "[]", '"x"', "123"])
def test_bad_input_exits_zero_and_prints_nothing_or_one_object(tmp_path, event, raw):
    r = _run(event, None, tmp_path, raw=raw)
    assert r.returncode == 0  # a non-zero preToolUse exit would DENY the tool call
    if r.stdout.strip():
        assert isinstance(json.loads(r.stdout), dict)


def test_prompt_event_writes_the_pending_route_and_never_runs_a_pushed_answer(tmp_path):
    prompt = "refactor the authentication module so that token refresh handles expiry and retries cleanly"
    r = _run("prompt", {"hook_event_name": "UserPromptSubmit", "session_id": "s9", "cwd": str(tmp_path),
                        "prompt": prompt}, tmp_path, mode="smart")
    assert r.returncode == 0
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    assert "decision" not in out  # a Claude-only block of the prompt has no Copilot meaning
    pending = tmp_path / ".llm-router" / "pending_route_s9.json"
    assert pending.is_file(), (r.stdout, r.stderr)
    assert json.loads(pending.read_text())["session_id"] == "s9"


def test_pre_tool_holds_in_smart_mode_when_a_route_is_pending(tmp_path):
    _pending(tmp_path)
    r = _run("pre-tool", {**PRE_PASCAL, "tool_name": "Edit", "tool_input": {"file_path": "a.py"}}, tmp_path, "smart")
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"].strip()


def test_session_start_pascalcase_payload(tmp_path):
    payload = {"hook_event_name": "SessionStart", "session_id": "s1", "timestamp": "2026-12-09T00:00:00Z",
               "cwd": "/repo", "source": "startup"}
    r = _run("session-start", payload, tmp_path)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert set(out) == {"additionalContext"} and "llm-router" in out["additionalContext"]


def test_other_servers_tool_is_not_the_door_and_the_hold_stays(tmp_path):
    """An MCP tool from another server must not release the hold (the router's own name is unproven)."""
    _pending(tmp_path)
    other = {**PRE_CAMEL, "toolName": "other-server-llm", "toolArgs": {"task": "code", "prompt": "x"}}
    r = _run("pre-tool", other, tmp_path)
    assert r.returncode == 0
    assert (tmp_path / ".llm-router" / "pending_route_s1.json").exists()


def test_pre_tool_deny_with_child_stdout_noise_is_exactly_one_json_object(tmp_path):
    """A log line ahead of the child's decision must not void the hold, and stdout stays one object."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("copilot_cli_hook_mod", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    decision = {"decision": "block", "reason": "r", "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "why"}}
    assert mod._last_object("INFO routing started\n" + json.dumps(decision) + "\n") == decision
    assert mod._last_object("garbage") == {} and mod._last_object("") == {} and mod._last_object("[1]") == {}
    noisy = tmp_path / "noisy.py"
    noisy.write_text("import json,sys\nsys.stdin.read()\nprint('stray log line')\n"
                     f"print(json.dumps({decision!r}))\n")
    mod._sibling = lambda *names: noisy
    out = mod.handle("pre-tool", PRE_PASCAL)
    assert out == {"permissionDecision": "deny", "permissionDecisionReason": "why"}
    assert json.loads(json.dumps(out)) == out


# ── install / uninstall ──────────────────────────────────────────────────────

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    return tmp_path


def test_install_writes_documented_hook_file_shape(home):
    actions = copilot_cli_hooks.install()
    assert any("Registered" in a for a in actions)
    doc = json.loads((home / ".copilot" / "hooks" / "llm-router.json").read_text())
    assert doc["version"] == 1
    assert set(doc["hooks"]) == {"SessionStart", "UserPromptSubmit", "PreToolUse"}
    for entries in doc["hooks"].values():
        assert len(entries) == 1 and entries[0]["type"] == "command"
        assert "copilot-cli-hook.py" in entries[0]["bash"] and entries[0]["timeoutSec"] == 30
    for name in copilot_cli_hooks.SCRIPTS:
        assert (home / ".llm-router" / "hooks" / name).is_file()


def test_install_is_idempotent_and_honours_copilot_home(home, monkeypatch):
    custom = home / "cp"
    monkeypatch.setenv("COPILOT_HOME", str(custom))
    copilot_cli_hooks.install()
    first = (custom / "hooks" / "llm-router.json").read_text()
    again = copilot_cli_hooks.install()
    assert (custom / "hooks" / "llm-router.json").read_text() == first
    assert any("already" in a for a in again)
    assert not (home / ".copilot").exists()


def test_install_never_touches_a_foreign_file_or_users_other_hooks(home):
    hooks = home / ".copilot" / "hooks"
    hooks.mkdir(parents=True)
    mine = hooks / "mine.json"
    mine.write_text('{"version": 1, "hooks": {"sessionStart": []}}')
    foreign = hooks / "llm-router.json"
    foreign.write_text('{"version": 1, "hooks": {"stop": []}}')
    actions = copilot_cli_hooks.install()
    assert foreign.read_text() == '{"version": 1, "hooks": {"stop": []}}'
    assert any("left alone" in a for a in actions)
    assert mine.read_text() == '{"version": 1, "hooks": {"sessionStart": []}}'
    assert any("left alone" in a for a in copilot_cli_hooks.uninstall())
    assert foreign.exists() and mine.exists()


def test_a_user_file_that_only_mentions_our_script_name_is_left_alone(home):
    hooks = home / ".copilot" / "hooks"
    hooks.mkdir(parents=True)
    foreign = hooks / "llm-router.json"
    text = json.dumps({"version": 1, "note": "copilot-cli-hook.py is not used here",
                       "hooks": {"stop": [{"type": "command", "bash": "echo mine"}]}})
    foreign.write_text(text)
    assert not copilot_cli_hooks._is_ours(foreign)
    assert any("left alone" in a for a in copilot_cli_hooks.install())
    assert foreign.read_text() == text
    assert any("left alone" in a for a in copilot_cli_hooks.uninstall())
    assert foreign.read_text() == text


def test_uninstall_removes_the_file_and_the_manifest_removes_scripts(home):
    from llm_router import install_manifest
    copilot_cli_hooks.install()
    target = home / ".copilot" / "hooks" / "llm-router.json"
    assert target.exists()
    install_manifest.apply_uninstall()
    assert not target.exists()
    for name in copilot_cli_hooks.SCRIPTS:
        assert not (home / ".llm-router" / "hooks" / name).exists()
    assert copilot_cli_hooks.uninstall() == []


def test_install_host_copilot_cli_writes_hooks_and_uninstall_clears_them(home, capsys):
    from llm_router.commands.install import _install_host, uninstall_host_integrations
    _install_host("copilot-cli")
    assert (home / ".copilot" / "hooks" / "llm-router.json").is_file()
    assert "Registered Copilot CLI hooks" in capsys.readouterr().out
    assert any("Removed" in a for a in uninstall_host_integrations())
    assert not (home / ".copilot" / "hooks" / "llm-router.json").exists()
