"""Qwen Code: hook dialect, hook entry (real subprocess), install/uninstall, and the host itself.

Fixtures in tests/fixtures/qwen_code_*.json are real payloads captured from
qwen-code 0.29.7 (`qwen -o json` against a local stub server, 2026-12-09), with paths
and ids scrubbed. No model is called anywhere in this file.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

from llm_router import install_manifest
from llm_router.commands import install
from llm_router.hooks import hook_payload
from tests._bind_support import hook_env

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIX = pathlib.Path(__file__).parent / "fixtures"
HOOK = ROOT / "src" / "llm_router" / "hooks" / "qwen-code-hook.py"


def _fx(name: str) -> dict:
    return json.loads((FIX / f"qwen_code_{name}.json").read_text())


# ── dialect ─────────────────────────────────────────────────────────────────

def test_real_payload_keys_are_the_ones_the_shared_hooks_read():
    ups, pre = _fx("user_prompt_submit"), _fx("pre_tool_use")
    assert ups["hook_event_name"] == "UserPromptSubmit" and ups["prompt"] == "say hello"
    assert ups["session_id"] and pre["tool_name"] == "run_shell_command"
    assert pre["tool_input"]["command"] == "echo stub-tool-ran"


def test_normalize_maps_builtin_tool_names_and_keeps_everything_else():
    pre = _fx("pre_tool_use")
    out = hook_payload.normalize_input(pre, "qwen_code")
    assert out["tool_name"] == "Bash" and out["host_tool_name"] == "run_shell_command"
    assert {k: v for k, v in out.items() if k not in ("tool_name", "host_tool_name")} == {
        k: v for k, v in pre.items() if k != "tool_name"}
    assert pre["tool_name"] == "run_shell_command", "input must not be mutated"


@pytest.mark.parametrize("qwen,claude", [("read_file", "Read"), ("write_file", "Write"), ("edit", "Edit"),
                                         ("grep_search", "Grep"), ("glob", "Glob"), ("agent", "Task")])
def test_normalize_other_builtin_tools(qwen, claude):
    assert hook_payload.normalize_input({"tool_name": qwen}, "qwen_code")["tool_name"] == claude


def test_mcp_tool_names_are_left_alone():
    p = {"tool_name": "mcp__llm_router__llm_route"}
    assert hook_payload.normalize_input(p, "qwen_code") == p


def test_render_output_renames_context_and_stamps_the_event():
    out = hook_payload.render_output(
        {"hookSpecificOutput": {"hookEventName": "x", "contextForAgent": "hi"}}, "qwen_code", "UserPromptSubmit")
    assert out == {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "hi"}}


def test_render_output_nothing_to_say():
    assert hook_payload.render_output({}, "qwen_code", "PreToolUse") is None
    assert hook_payload.render_output("plain text", "qwen_code", "PreToolUse") is None


def test_unknown_dialect_is_refused():
    with pytest.raises(ValueError):
        hook_payload.normalize_input({}, "nope")
    with pytest.raises(ValueError):
        hook_payload.render_output({"a": 1}, "nope", "Stop")


# ── hook entry, as Qwen runs it: a real subprocess, stdin JSON in, one JSON object out ──

def _hook_env(home: pathlib.Path, **env_extra) -> dict:
    # Same blanking as tests/test_auto_route_hook.py:_hook_env: no provider key may reach the hook.
    blank = {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}
    return hook_env(home, **{**blank, **env_extra})


def _run(event: str, payload: dict, home: pathlib.Path, **env_extra):
    env = _hook_env(home, **env_extra)
    return subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(payload), capture_output=True,
                          text=True, env=env, cwd=str(home), timeout=120)


def test_prompt_hook_prints_one_json_object_in_qwens_shape(tmp_path):
    proc = _run("UserPromptSubmit", _fx("user_prompt_submit"), tmp_path)
    assert proc.returncode == 0, proc.stderr[-400:]
    out = json.loads(proc.stdout)  # exactly one object, nothing else on stdout
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert isinstance(out["hookSpecificOutput"]["additionalContext"], str)
    assert out["hookSpecificOutput"]["additionalContext"].strip()


def test_pretool_hook_denies_a_held_tool_in_qwens_deny_shape(tmp_path):
    sid = _fx("pre_tool_use")["session_id"]
    state = tmp_path / ".llm-router"
    state.mkdir(parents=True, exist_ok=True)
    (state / f"pending_route_{sid}.json").write_text(json.dumps({
        "expected_tool": "llm_query", "task_type": "query", "complexity": "simple", "method": "heuristic",
        "issued_at": time.time(), "turn_id": 1, "session_id": sid,
        "original_prompt": "Explain the difference between a mutex and a semaphore, with a short example",
    }))
    pre = _fx("pre_tool_use")
    pre["tool_input"]["command"] = "python -c 'print(1)'"
    proc = _run("PreToolUse", pre, tmp_path, LLM_ROUTER_ENFORCE="hard", LLM_ROUTER_BASH_INTERCEPT="off")
    assert proc.returncode == 0, proc.stderr[-400:]
    out = json.loads(proc.stdout)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse" and hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"].strip()


def test_pretool_hook_with_nothing_pending_prints_nothing_parseable(tmp_path):
    proc = _run("PreToolUse", _fx("pre_tool_use"), tmp_path)
    assert proc.returncode == 0
    out = json.loads(proc.stdout) if proc.stdout.strip() else None
    assert out is None


@pytest.mark.parametrize("event,stdin", [("PostToolUse", "{}"), ("UserPromptSubmit", "not json"),
                                         ("UserPromptSubmit", "[]"), ("", "")])
def test_hook_fails_open_and_silent(event, stdin, tmp_path):
    proc = subprocess.run([sys.executable, str(HOOK), event], input=stdin, capture_output=True, text=True,
                          env=_hook_env(tmp_path), cwd=str(tmp_path), timeout=60)
    assert proc.returncode == 0 and proc.stdout == ""


# ── install / uninstall in a temp HOME ──────────────────────────────────────

@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setattr("llm_router.install_hooks._build_mcp_entry",
                        lambda: ({"command": "/opt/llm/bin/llm-router", "args": []}, []))
    monkeypatch.setattr("llm_router.install_hooks._python_exe", lambda: "/opt/py/bin/python3")
    return tmp_path


def _settings(home):
    return json.loads((home / ".qwen" / "settings.json").read_text())


def test_install_writes_mcp_server_and_both_hooks(home):
    actions = install._install_qwen_code_files()
    assert not any(a.startswith("SKIP") for a in actions), actions
    s = _settings(home)
    srv = s["mcpServers"]["llm_router"]
    assert srv["command"] == "/opt/llm/bin/llm-router" and srv["args"] == []
    dst = home / ".llm-router" / "hooks" / "qwen-code-hook.py"
    assert dst.is_file()
    for event in ("UserPromptSubmit", "PreToolUse"):
        (group,) = s["hooks"][event]
        (h,) = group["hooks"]
        assert h["type"] == "command" and h["command"] == f"/opt/py/bin/python3 {dst} {event}"
        assert h["name"].startswith("llm-router-") and h["timeout"] == 60


def test_install_merges_without_clobbering_and_is_idempotent(home):
    (home / ".qwen").mkdir()
    mine = {"theme": "dark", "mcpServers": {"other": {"command": "x"}},
            "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}],
                      "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
    (home / ".qwen" / "settings.json").write_text(json.dumps(mine))
    install._install_qwen_code_files()
    first = (home / ".qwen" / "settings.json").read_text()
    s = json.loads(first)
    assert s["theme"] == "dark" and s["mcpServers"]["other"] == {"command": "x"}
    assert s["hooks"]["Stop"] == mine["hooks"]["Stop"]
    assert s["hooks"]["UserPromptSubmit"][0] == mine["hooks"]["UserPromptSubmit"][0]
    assert len(s["hooks"]["UserPromptSubmit"]) == 2
    install._install_qwen_code_files()
    assert (home / ".qwen" / "settings.json").read_text() == first


def test_reinstall_with_another_interpreter_replaces_our_group_not_adds(home, monkeypatch):
    install._install_qwen_code_files()
    monkeypatch.setattr("llm_router.install_hooks._python_exe", lambda: "/other/python3")
    install._install_qwen_code_files()
    groups = _settings(home)["hooks"]["PreToolUse"]
    assert len(groups) == 1 and groups[0]["hooks"][0]["command"].startswith("/other/python3 ")


def test_invalid_settings_json_is_left_alone(home):
    (home / ".qwen").mkdir()
    bad = home / ".qwen" / "settings.json"
    bad.write_text("{ not json")
    actions = install._install_qwen_code_files()
    assert actions[0].startswith("SKIP ") and bad.read_text() == "{ not json"


@pytest.mark.parametrize("bad_key", ["hooks", "mcpServers"])
def test_skip_on_non_object_container_records_and_writes_nothing(home, bad_key):
    (home / ".qwen").mkdir()
    bad = home / ".qwen" / "settings.json"
    bad.write_text(json.dumps({bad_key: ["not", "an", "object"]}))
    before = bad.read_text()
    actions = install._install_qwen_code_files()
    assert actions[0].startswith("SKIP ") and bad.read_text() == before
    assert not (home / ".llm-router" / "hooks" / "qwen-code-hook.py").exists()
    assert not any("qwen" in a.lower() for a in install_manifest.apply_uninstall())


def test_uninstall_removes_only_ours(home):
    (home / ".qwen").mkdir()
    mine = {"mcpServers": {"other": {"command": "x"}},
            "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
    (home / ".qwen" / "settings.json").write_text(json.dumps(mine))
    install._install_qwen_code_files()
    actions = install_manifest.apply_uninstall()
    assert actions, "the manifest recorded nothing"
    s = _settings(home)
    assert s["mcpServers"] == {"other": {"command": "x"}}
    assert s["hooks"]["UserPromptSubmit"] == mine["hooks"]["UserPromptSubmit"]
    assert not s["hooks"].get("PreToolUse")
    assert not (home / ".llm-router" / "hooks" / "qwen-code-hook.py").exists()


def test_install_host_cli_path_and_alias(home, capsys):
    install._install_host("qwen-code")
    assert "llm_router" in _settings(home)["mcpServers"]
    assert install._HOST_ALIASES["qwen"] == "qwen-code"
    assert "qwen-code" in install._HOST_SNIPPETS


def test_doctor_lines_before_and_after_install(home):
    from llm_router.hosts import qwen_code

    lines, issues = qwen_code.doctor_lines()
    assert issues == [] and any("not wired" in ln for ln in lines)
    install._install_qwen_code_files()
    lines, issues = qwen_code.doctor_lines()
    assert issues == [] and "registered" in lines[0] and "UserPromptSubmit, PreToolUse" in lines[1]
    (home / ".qwen" / "settings.json").write_text(json.dumps({"mcpServers": {"llm_router": {}}}))
    assert qwen_code.doctor_lines()[1], "MCP without hooks must be reported as partly wired"


def test_host_detect_knows_qwen_code(home, monkeypatch):
    from llm_router import host_detect

    monkeypatch.setattr(host_detect, "_config_dir", lambda rel, h, platform, environ: home / rel)
    assert not host_detect.detect_hosts(home=home, which=lambda b: None, environ={})["qwen-code"].present
    install._install_qwen_code_files()  # only our own settings.json: not "the host is installed"
    assert not host_detect.detect_hosts(home=home, which=lambda b: None, environ={})["qwen-code"].present
    (home / ".qwen" / "tmp").mkdir()
    assert host_detect.detect_hosts(home=home, which=lambda b: None, environ={})["qwen-code"].present


# ── the host itself loads it (skipped without the binary) ───────────────────

QWEN = shutil.which("qwen")


@pytest.mark.skipif(QWEN is None, reason="qwen binary not installed")
def test_qwen_mcp_list_shows_llm_router_after_install(home):
    help_text = subprocess.run([QWEN, "--help"], capture_output=True, text=True, timeout=60,
                               env={"HOME": str(home), "PATH": os.environ["PATH"]}).stdout
    if " mcp " not in help_text:
        pytest.skip("this qwen has no `mcp` subcommand in --help")
    install._install_qwen_code_files()
    # A stdio server that exits at once is enough to be LISTED; a connection verdict needs a live server.
    s = _settings(home)
    s["mcpServers"]["llm_router"] = {"command": sys.executable, "args": ["-c", "pass"]}
    (home / ".qwen" / "settings.json").write_text(json.dumps(s))
    env = {"HOME": str(home), "PATH": os.environ["PATH"],
           "OLLAMA_HOST": "127.0.0.1:9", "OPENAI_BASE_URL": "http://127.0.0.1:9",
           "ANTHROPIC_BASE_URL": "http://127.0.0.1:9"}
    proc = subprocess.run([QWEN, "mcp", "list"], capture_output=True, text=True, env=env, cwd=str(home), timeout=90)
    assert "llm_router" in proc.stdout + proc.stderr
