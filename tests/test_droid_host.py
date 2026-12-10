"""Factory Droid install target and hook dialect (PARITY-DROID).

Fixtures follow Factory's documented hook payloads (fetched 2026-12-09):
https://docs.factory.com/reference/hooks-reference -- common fields session_id,
transcript_path, cwd, permission_mode, hook_event_name; UserPromptSubmit adds
`prompt`; PreToolUse adds tool_name / tool_input with Droid's tool names
(Execute, Create, ...). Droid was not run: nothing here is a measurement of Droid.
"""
from __future__ import annotations

import json
import os
import pathlib
import shlex
import subprocess
import sys
import time

import pytest

from llm_router import droid_host
from llm_router.hooks import hook_payload

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    return tmp_path


def _hooks(home):
    return json.loads((home / ".factory" / "hooks.json").read_text())


def _commands(doc, event):
    return [h["command"] for g in doc.get(event, []) for h in g["hooks"]]


# ── dialect ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("droid,claude", [
    ("Execute", "Bash"), ("Create", "Write"), ("ApplyPatch", "Edit"), ("Task", "Agent"),
    ("FetchUrl", "WebFetch"), ("Read", "Read"), ("Edit", "Edit"), ("LS", "LS"),
    ("llm_router___llm_route", "mcp__llm_router__llm_route"),
    ("mcp__llm_router__llm_route", "mcp__llm_router__llm_route"),
])
def test_droid_tool_names_map_to_claude_names(droid, claude):
    assert hook_payload.droid_tool_name(droid) == claude


def test_normalize_only_rewrites_for_droid():
    payload = {"tool_name": "Execute", "tool_input": {"command": "ls"}, "session_id": "s"}
    assert hook_payload.normalize(payload, "droid")["tool_name"] == "Bash"
    assert hook_payload.normalize(payload, "codex") is payload
    assert hook_payload.normalize(payload)["tool_name"] == "Execute"
    assert payload["tool_name"] == "Execute"  # input not mutated


# ── install / uninstall ───────────────────────────────────────────────────────

def test_install_writes_mcp_and_hooks(home):
    actions = droid_host.install()
    assert any("mcp.json" in a for a in actions) and any("hooks.json" in a for a in actions)
    mcp = json.loads((home / ".factory" / "mcp.json").read_text())
    assert mcp["mcpServers"]["llm_router"] == {"type": "stdio", "command": "llm-router", "args": []}
    doc = _hooks(home)
    assert set(doc) == {"UserPromptSubmit", "PreToolUse"}
    assert droid_host.ROUTE in _commands(doc, "UserPromptSubmit")[0]
    assert droid_host.PRETOOL in _commands(doc, "PreToolUse")[0]
    hooks_dir = home / ".llm-router" / "hooks"
    for name in (droid_host.ROUTE, droid_host.PRETOOL, droid_host.ENFORCE, droid_host.PAYLOAD):
        assert (hooks_dir / name).exists()
    # the printed text no longer carries the wrong command
    assert not any("factory plugin install" in a for a in actions)


def test_install_merges_and_is_idempotent(home):
    fdir = home / ".factory"
    fdir.mkdir()
    (fdir / "mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    user_hook = {"matcher": "Execute", "hooks": [{"type": "command", "command": "/opt/mine.sh"}]}
    (fdir / "hooks.json").write_text(json.dumps({"PreToolUse": [user_hook], "hooksDisabled": False}))
    droid_host.install()
    first = ((fdir / "mcp.json").read_text(), (fdir / "hooks.json").read_text())
    second_actions = droid_host.install()
    assert ((fdir / "mcp.json").read_text(), (fdir / "hooks.json").read_text()) == first
    assert all("skipped" in a for a in second_actions)
    mcp = json.loads(first[0])
    assert set(mcp["mcpServers"]) == {"other", "llm_router"}
    doc = json.loads(first[1])
    assert doc["PreToolUse"][0] == user_hook and doc["hooksDisabled"] is False
    assert len(_commands(doc, "PreToolUse")) == 2 and len(_commands(doc, "UserPromptSubmit")) == 1


def test_install_replaces_a_stale_entry_not_duplicates(home):
    droid_host.install()
    path = home / ".factory" / "hooks.json"
    doc = json.loads(path.read_text())
    doc["PreToolUse"][0]["hooks"][0]["command"] = "/old/python /old/state/" + droid_host.PRETOOL
    path.write_text(json.dumps(doc))
    droid_host.install()
    cmds = _commands(_hooks(home), "PreToolUse")
    assert len(cmds) == 1 and "/old/" not in cmds[0]


def test_unparseable_config_is_left_alone(home):
    fdir = home / ".factory"
    fdir.mkdir()
    (fdir / "hooks.json").write_text("{not json")
    (fdir / "mcp.json").write_text("[1]")
    actions = droid_host.install()
    assert (fdir / "hooks.json").read_text() == "{not json"
    assert (fdir / "mcp.json").read_text() == "[1]"
    assert sum("left alone" in a for a in actions) == 2


def test_uninstall_removes_ours_keeps_the_users(home):
    fdir = home / ".factory"
    fdir.mkdir()
    (fdir / "mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    user_hook = {"matcher": "Execute", "hooks": [{"type": "command", "command": "/opt/mine.sh"}]}
    (fdir / "hooks.json").write_text(json.dumps({"PreToolUse": [user_hook]}))
    droid_host.install()
    droid_host.uninstall()
    assert json.loads((fdir / "mcp.json").read_text())["mcpServers"] == {"other": {"command": "x"}}
    assert json.loads((fdir / "hooks.json").read_text()) == {"PreToolUse": [user_hook]}
    assert not any((home / ".llm-router" / "hooks" / n).exists()
                   for n in (droid_host.ROUTE, droid_host.PRETOOL, droid_host.ENFORCE, droid_host.PAYLOAD))


def test_uninstall_deletes_a_hooks_file_it_emptied(home):
    droid_host.install()
    droid_host.uninstall()
    assert not (home / ".factory" / "hooks.json").exists()
    assert droid_host.uninstall() == []  # second run is a no-op


def test_cli_install_host_factory_and_droid_alias_and_uninstall(home, capsys):
    from llm_router.commands import install as inst

    for name in ("factory", "droid"):
        inst._run_install(["--host", name])
    out = capsys.readouterr().out
    assert "Unknown host" not in out and "factory plugin install" not in out
    assert (home / ".factory" / "mcp.json").exists() and (home / ".factory" / "hooks.json").exists()
    actions = inst.uninstall_host_integrations()
    assert any("hooks.json" in a for a in actions)
    assert not (home / ".factory" / "hooks.json").exists()
    assert "llm_router" not in json.loads((home / ".factory" / "mcp.json").read_text()).get("mcpServers", {})


def test_install_writes_no_unrelated_files(home):
    droid_host.install()
    top = {p.name for p in home.iterdir()}
    assert top <= {".factory", ".llm-router"}


# ── hooks in a real subprocess ────────────────────────────────────────────────

def _env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLM_ROUTER_", "CLAUDE"))}
    env.update(HOME=str(home), LLM_ROUTER_HOME=str(home / ".llm-router"),
               LLM_ROUTER_DB_PATH=str(home / "t.db"), **extra)
    return env


def _run_registered(home, event, payload, **extra):
    """Run the command Droid would run (as registered in hooks.json), payload on stdin."""
    cmd = shlex.split(_commands(_hooks(home), event)[0])
    return subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True,
                          env=_env(home, **extra), timeout=60)


def _pending(home, sid):
    d = home / ".llm-router"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"pending_route_{sid}.json").write_text(json.dumps({
        "expected_tool": "llm_code", "task_type": "code", "complexity": "moderate",
        "issued_at": time.time(), "session_id": sid}))


def _pre(sid, tool, tool_input):
    return {"session_id": sid, "transcript_path": "/tmp/s.jsonl", "cwd": "/tmp",
            "permission_mode": "auto-low", "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_input": tool_input}


def test_pretool_denies_droid_execute_under_strict(home):
    droid_host.install()
    _pending(home, "sess-droid-1")
    r = _run_registered(home, "PreToolUse", _pre("sess-droid-1", "Execute", {"command": "git log -5"}),
                        LLM_ROUTER_ENFORCE="strict")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse" and hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"]


def test_the_adapter_is_what_makes_execute_count(home):
    """Without the rename, enforce-route sees an unknown tool and lets it through."""
    droid_host.install()
    _pending(home, "sess-droid-2")
    raw = subprocess.run(
        [sys.executable, str(home / ".llm-router" / "hooks" / droid_host.ENFORCE)],
        input=json.dumps(_pre("sess-droid-2", "Execute", {"command": "git log -5"})),
        capture_output=True, text=True, env=_env(home, LLM_ROUTER_ENFORCE="strict"), timeout=60)
    assert raw.stdout.strip() == ""


def test_pretool_hard_block_is_one_json_object_and_logged(home):
    """Droid's contract: exactly one JSON object on stdout for a hard violation."""
    droid_host.install()
    _pending(home, "sess-droid-hard")
    r = _run_registered(home, "PreToolUse", _pre("sess-droid-hard", "Execute", {"command": "rm -rf /tmp/scratch"}),
                        LLM_ROUTER_ENFORCE="hard")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)  # exactly one JSON object, as Droid's contract needs
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "BLOCKED" in (home / ".llm-router" / "enforcement.log").read_text()


def test_pretool_soft_violation_is_logged_and_allowed(home):
    """Soft mode: violation is logged but the tool is allowed (empty stdout)."""
    droid_host.install()
    _pending(home, "sess-droid-soft")
    r = _run_registered(home, "PreToolUse", _pre("sess-droid-soft", "Execute", {"command": "rm -rf /tmp/scratch"}),
                        LLM_ROUTER_ENFORCE="soft")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == ""  # allowed: no JSON deny object
    assert "VIOLATION" in (home / ".llm-router" / "enforcement.log").read_text()


def test_pretool_allows_the_routing_door_and_without_pending(home):
    droid_host.install()
    r = _run_registered(home, "PreToolUse", _pre("sess-droid-3", "Execute", {"command": "ls"}),
                        LLM_ROUTER_ENFORCE="strict")
    assert r.returncode == 0 and r.stdout.strip() == ""
    _pending(home, "sess-droid-3")
    r = _run_registered(home, "PreToolUse",
                        _pre("sess-droid-3", "llm_router___llm_code", {"prompt": "write a function"}),
                        LLM_ROUTER_ENFORCE="strict")
    assert r.returncode == 0 and r.stdout.strip() == ""


@pytest.mark.parametrize("stdin", ["", "not json", "[]", "123"])
def test_pretool_fails_open_on_bad_stdin(home, stdin):
    droid_host.install()
    cmd = shlex.split(_commands(_hooks(home), "PreToolUse")[0])
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=_env(home), timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == ""


def test_prompt_hook_stdout_is_one_json_object_or_nothing(home):
    droid_host.install()
    payload = {"session_id": "sess-droid-4", "transcript_path": "/tmp/s.jsonl", "cwd": "/tmp",
               "permission_mode": "off", "hook_event_name": "UserPromptSubmit",
               "prompt": "Explain the difference between a mutex and a semaphore in detail", "has_images": False}
    r = _run_registered(home, "UserPromptSubmit", payload, LLM_ROUTER_ENFORCE="smart")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)  # a prompt this long always yields context; empty stdout would fail here
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "UserPromptSubmit" and hso["additionalContext"].strip()


@pytest.mark.parametrize("flags", [["-S"], ["-I", "-S"]], ids=["no_site", "isolated_no_site"])
def test_pretool_fails_open_when_llm_router_is_not_importable(home, flags):
    """The registered interpreter may have no llm_router (another venv). The PreToolUse
    adapter must still run, through the sibling hook_payload copy, and still deny.
    (The prompt hook is NOT covered: auto-route.py imports llm_router.grounding
    unconditionally, so it exits non-zero there. See docs/bugs/PARITY-DROID.md.)"""
    droid_host.install()
    script = str(home / ".llm-router" / "hooks" / droid_host.PRETOOL)
    probe = subprocess.run([sys.executable, *flags, "-c", "import llm_router"],
                           capture_output=True, text=True)
    assert probe.returncode != 0, "test environment unexpectedly has llm_router importable"
    _pending(home, "sess-droid-nopkg")
    r = subprocess.run([sys.executable, *flags, script],
                       input=json.dumps(_pre("sess-droid-nopkg", "Execute", {"command": "git log -5"})),
                       capture_output=True, text=True,
                       env=_env(home, LLM_ROUTER_ENFORCE="strict"), timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hook_host_label_is_droid():
    from llm_router.hook_latency import detect_host

    assert detect_host("/x/.llm-router/hooks/droid-auto-route.py") == "droid"
    assert detect_host("/x/.llm-router/hooks/droid-pretool.py") == "droid"
    assert detect_host("/x/.llm-router/hooks/codex-auto-route.py") == "codex"


def test_plugin_manifest_makes_no_enforcement_claim():
    text = (ROOT / ".factory-plugin" / "plugin.json").read_text() + (ROOT / ".factory-plugin" / "marketplace.json").read_text()
    assert "enforces routing policy" not in text
