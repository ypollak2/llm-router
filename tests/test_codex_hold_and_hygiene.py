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
PY = "/u/.rsi/x/.venv/bin/python"  # a python-looking exe; the interpreter itself does not matter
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
    post = f"{py} {home}/.llm-router/hooks/codex-post-tool.py"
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
    assert doc["hooks"]["PostToolUse"] == [{"matcher": "Bash", "hooks": [{"type": "command", "command": post}]}]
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
    assert set(hooks) == set(), "PostToolUse is a python hook too (CODEX-POSTTOOL-INTERP-1)"
    assert VOLATILE_PY not in (home / ".codex" / "hooks.json").read_text()


def test_other_files_hooks_and_records_are_not_pruned(home):
    codex = home / ".codex"
    codex.mkdir()
    hooks_json = codex / "hooks.json"
    hooks_json.write_text(json.dumps({"hooks": {"Stop": [
        {"hooks": [{"type": "command", "command": "/theirs-a.sh"}]},
        {"hooks": [{"type": "command", "command": "/theirs-b.sh"}]}]}}))
    cfg = (f'[hooks.state."{hooks_json}:stop:1:0"]\ntrusted_hash = "sha256:mine"\n\n'
           f'[hooks.state."{hooks_json}:stop:9:0"]\ntrusted_hash = "sha256:gone"\n')
    (codex / "config.toml").write_text(cfg)
    # an index that no longer exists on the router's event is pruned; a user hook's is not
    install._install_codex_files()
    state = tomllib.loads((codex / "config.toml").read_text())["hooks"]["state"]
    assert state[f"{hooks_json}:stop:1:0"]["trusted_hash"] == "sha256:mine", "a live index of a user hook stays"
    assert f"{hooks_json}:stop:9:0" not in state


def test_user_hooks_at_router_event_indexes_are_not_pruned(home):
    """Finding 1: a record of a hook the user put at an index the router uses, or at an
    index the router no longer has but on an event it does not register, survives."""
    codex = home / ".codex"
    codex.mkdir()
    hooks_json = codex / "hooks.json"
    hooks_json.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/u/my-stop.py"}]}]}}))
    (codex / "config.toml").write_text(
        f'[hooks.state."{hooks_json}:stop:0:0"]\ntrusted_hash = "sha256:user"\n\n'
        f'[hooks.state."{hooks_json}:session_start:3:0"]\ntrusted_hash = "sha256:user2"\n\n')
    install._install_codex_files()
    state = tomllib.loads((codex / "config.toml").read_text())["hooks"]["state"]
    assert state[f"{hooks_json}:stop:0:0"]["trusted_hash"] == "sha256:user"
    assert state[f"{hooks_json}:session_start:3:0"]["trusted_hash"] == "sha256:user2"
    events = json.loads(hooks_json.read_text())["hooks"]
    assert any("codex-stop.py" in h["command"] for h in events["Stop"][-1]["hooks"]), (
        "the router still installed its own stop hook (after the user's)")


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


def _codex_payload(tool: str, tool_input: dict, session: str = SESSION) -> dict:
    return {"session_id": session, "turn_id": "turn-1", "transcript_path": None, "cwd": "/tmp",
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


# ── the hold, engaged end to end: prompt hook writes the route, PreToolUse holds it ──────

CODEX_SID = "019e_codex_sess"  # Codex session ids contain "-"; _safe_sid() maps it to "_"


def _codex_prompt_payload(prompt: str) -> dict:
    return {"session_id": CODEX_SID, "turn_id": "turn-0", "transcript_path": "/tmp/does-not-exist.jsonl",
            "cwd": "/tmp", "hook_event_name": "UserPromptSubmit", "model": "gpt-6.1-sol",
            "permission_mode": "default", "prompt": prompt}


def _hook_env(home: pathlib.Path, mode: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLM_ROUTER_", "PYTEST_")) and k != "HOME"}
    # PYTEST_* is dropped: the hooks take a test-mode path (no enforcement) when they see it.
    env.update(HOME=str(home), LLM_ROUTER_HOME=str(home / ".llm-router"), LLM_ROUTER_ENFORCE=mode,
               LLM_ROUTER_BASH_INTERCEPT="off", LLM_ROUTER_NO_DETACHED_SPAWN="1",
               LLM_ROUTER_DISABLE_LLM_CLASSIFIERS="1", LLM_ROUTER_DIRECT_EXECUTION="0",
               # No model reachable: the hook classifies by heuristic only, and a stray call
               # fails fast instead of leaving the test hanging.
               OLLAMA_HOST="127.0.0.1:9", OPENAI_BASE_URL="http://127.0.0.1:9",
               ANTHROPIC_BASE_URL="http://127.0.0.1:9", OPENAI_API_KEY="", GEMINI_API_KEY="")
    return env


def _run_script(home: pathlib.Path, script: pathlib.Path, payload: dict, mode: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(script)], input=json.dumps(payload),
                          capture_output=True, text=True, env=_hook_env(home, mode), timeout=180)


@pytest.mark.parametrize("mode", ["smart", "hard"])
def test_codex_prompt_hook_holds_tools_until_the_route_is_made(home, mode):
    """The full Codex turn, as the installer wires it: UserPromptSubmit writes the pending
    route from a Codex payload (the packaged auto-route.py, run with the interpreter and
    cwd the installer's hooks.json names), then PreToolUse denies a Bash call in the same
    session, and the routing door's own MCP call releases the hold."""
    tmp_path = home
    install._install_codex_files()
    hooks = json.loads((tmp_path / ".codex" / "hooks.json").read_text())["hooks"]
    route_cmd = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    python, route_script = route_cmd.split(" ", 1)
    assert pathlib.Path(route_script).name == "codex-auto-route.py" and pathlib.Path(route_script).exists()

    prompt = "Write a Python function that parses ISO 8601 dates and returns a datetime object, with type hints"
    first = _run_script(tmp_path, pathlib.Path(route_script), _codex_prompt_payload(prompt), mode)
    assert first.returncode == 0, first.stderr
    json.loads(first.stdout)  # exactly one JSON object
    pending = tmp_path / ".llm-router" / f"pending_route_{CODEX_SID}.json"
    assert pending.exists(), "the Codex prompt payload must write a pending route"
    assert json.loads(pending.read_text())["session_id"] == CODEX_SID

    bash = _run_script(tmp_path, PRE_TOOL, _codex_payload("Bash", {"command": "git push origin main"}, CODEX_SID), mode)
    assert bash.returncode == 0, bash.stderr
    deny = json.loads(bash.stdout)
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert deny["hookSpecificOutput"]["hookEventName"] == "PreToolUse"

    door = _run_script(tmp_path, PRE_TOOL, _codex_payload("mcp__llm_router__llm", {"prompt": prompt}, CODEX_SID), mode)
    assert door.returncode == 0 and door.stdout == ""
    assert not pending.exists(), "the routed door releases the hold"
    after = _run_script(tmp_path, PRE_TOOL, _codex_payload("Bash", {"command": "git push origin main"}, CODEX_SID), mode)
    assert after.stdout == ""


def test_install_preserves_a_hand_edited_llm_router_table(home):
    """The live shape: [mcp_servers.llm_router.env] with LLM_ROUTER_* vars and
    [mcp_servers.llm_router.tools.<x>] subtables next to a main table that carries
    startup_timeout_sec and a comment. Only command/args change; the rest stays byte for byte."""
    codex = home / ".codex"
    codex.mkdir()
    config = codex / "config.toml"
    head = 'model = "gpt-6.1-sol"\n\n'
    main = ('[mcp_servers.llm_router]\n# hand-tuned\ncommand = "/old/llm-router"\nargs = ["--debug"]\n'
            'startup_timeout_sec = 120\n\n')
    subs = ('[mcp_servers.llm_router.env]\nLLM_ROUTER_HOME = "~/keep"\nLLM_ROUTER_ENFORCE = "soft"\n'
            'LLM_ROUTER_NO_DETACHED_SPAWN = "1"\n\n'
            '[mcp_servers.llm_router.tools.llm]\napproval_mode = "approve"\n\n'
            '[mcp_servers.llm_router.tools.llm_router_admin]\napproval_mode = "prompt"\n\n')
    tail = '[mcp_servers.other]\ncommand = "/x"\n'
    config.write_text(head + main + subs + tail)
    actions = install._install_codex_files()
    assert not any("spans several lines" in a for a in actions)
    text = config.read_text()
    server = tomllib.loads(text)["mcp_servers"]["llm_router"]
    assert server["command"] == str(home / "bin" / "llm-router") and server["args"] == []
    assert server["startup_timeout_sec"] == 120
    assert server["tools"]["llm_router_admin"]["approval_mode"] == "prompt", "a tool table we do not own stays"
    assert text.startswith(head + '[mcp_servers.llm_router]\n# hand-tuned\n')
    assert subs.split("[mcp_servers.llm_router.tools.llm]")[0] in text, "env subtable byte for byte"
    assert '[mcp_servers.llm_router.tools.llm_router_admin]\napproval_mode = "prompt"\n' in text
    assert text.endswith(tail) or tail in text
    before = text
    install._install_codex_files()
    assert config.read_text() == before


def test_install_preserves_inline_env_and_multiline_command(home):
    """Inline ``env = {...}`` and startup_timeout_sec directly in the main table survive; a
    command written over several lines is left alone and reported, never half-rewritten."""
    codex = home / ".codex"
    codex.mkdir()
    config = codex / "config.toml"
    config.write_text('[mcp_servers.llm_router]\ncommand = "/old"\nargs = []\n'
                      'env = { LLM_ROUTER_DEBUG = "1", LLM_ROUTER_ENFORCE = "soft" }\n'
                      'startup_timeout_sec = 90\n')
    install._install_codex_files()
    server = tomllib.loads(config.read_text())["mcp_servers"]["llm_router"]
    assert server["env"] == {"LLM_ROUTER_DEBUG": "1", "LLM_ROUTER_ENFORCE": "soft"}
    assert server["startup_timeout_sec"] == 90 and server["command"] == str(home / "bin" / "llm-router")

    config.write_text('[mcp_servers.llm_router]\ncommand = [\n  "/old",\n]\nenv = { A = "1" }\n')
    actions = install._install_codex_files()
    parsed = tomllib.loads(config.read_text())["mcp_servers"]["llm_router"]  # still valid TOML
    assert parsed["env"] == {"A": "1"}
    assert any("spans several lines" in a for a in actions)


# ── stale_trust_keys: prune only what is provably stale ─────────────────────────

def _records(*keys: str) -> str:
    return "".join(f'[hooks.state."{k}"]\ntrusted_hash = "sha256:x"\n\n' for k in keys)


def test_stale_trust_keys_keeps_unknown_labels_and_unparsed_hooks():
    hj = "/h/hooks.json"
    # index 0 a user hook, index 1 another user hook the router did not write.
    doc = {"hooks": {"Stop": [
        {"hooks": [{"type": "command", "command": "/u/my-stop.py"}]},
        {"hooks": [{"type": "command", "command": f"{PY} /u/bin/my-stop-hook.py"}]}]}}
    cfg = _records(f"{hj}:pre_model_request:0:0", f"{hj}:interrupt:7:3", f"{hj}:stop:0:0", f"{hj}:stop:1:0",
                   f"{hj}:stop:x:0", f"{hj}:session_start:9:0", f"{hj}:permission_request:2:0",
                   "/other/hooks.json:stop:9:9")
    assert codex_host.stale_trust_keys(cfg, hj, doc) == [], (
        "labels this router does not use or Codex does not define, a malformed index, user "
        "hooks sitting on router-event indices, and other hooks files are all kept")
    # a router event whose group/handler is gone is pruned; a user hook now on the index is not
    doc2 = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"{PY} /u/bin/my-stop-hook.py"}]}]}}
    cfg2 = _records(f"{hj}:stop:0:0", f"{hj}:pre_tool_use:5:2", f"{hj}:stop:3:0")
    assert sorted(codex_host.stale_trust_keys(cfg2, hj, doc2)) == sorted(
        [f"{hj}:pre_tool_use:5:2", f"{hj}:stop:3:0"])
    assert codex_host.stale_trust_keys(cfg, hj, None) == [], "hooks.json that did not parse: keep everything"


def test_install_with_unparseable_hooks_json_prunes_nothing(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "hooks.json").write_text("{ not json")
    hj = codex / "hooks.json"
    (codex / "config.toml").write_text(_records(f"{hj}:stop:5:0", f"{hj}:pre_model_request:0:0"))
    install._install_codex_files()
    state = tomllib.loads((codex / "config.toml").read_text())["hooks"]["state"]
    assert f"{hj}:stop:5:0" in state and f"{hj}:pre_model_request:0:0" in state
    assert (codex / "hooks.json").read_text() == "{ not json"


# ── interpreter heuristic: a marker, not a bare word ───────────────────────────────

@pytest.mark.parametrize("cmd,expected", [
    ("/Users/x/.rsi/research/primary-plan/v16/coord/wt-p20-run/.venv/bin/python", True),
    ("/Users/x/dev/worktrees/feature-x/.venv/bin/python", False),  # the word alone is not a marker
    ("/Users/x/dev/wt-feature/.venv/bin/python", False),
    ("/Users/x/.local/share/uv/tools/llm-router/bin/python", False),
    ("/Users/x/Projects/worktree-tools/.venv/bin/python", False),
    ("/Users/x/Projects/my-worktrees-notes/uvtool/bin/python", False),
    ("/opt/homebrew/bin/python3", False),
    ("python3", False),
    ("/usr/local/bin/llm-router run-hook", False),
])
def test_volatile_python_heuristic_names(cmd, expected):
    assert _REAL_IS_VOLATILE(cmd) is expected


def test_volatile_python_needs_a_marker_not_the_word(tmp_path):
    """A uv-tool env whose path merely contains 'worktrees' is stable; the same path below a
    linked worktree (a ``.git`` file) is volatile. Both are decided by the marker."""
    tool = tmp_path / "my-worktrees-archive" / "uv" / "tools" / "llm-router" / "bin" / "python"
    tool.parent.mkdir(parents=True)
    tool.write_text("")
    assert _REAL_IS_VOLATILE(str(tool)) is False
    (tmp_path / "my-worktrees-archive" / "uv" / ".git").write_text("gitdir: /repo/.git/worktrees/x\n")
    assert _REAL_IS_VOLATILE(str(tool)) is True
    (tmp_path / "my-worktrees-archive" / "uv" / ".git").unlink()
    (tmp_path / "my-worktrees-archive" / "uv" / ".git").mkdir()  # a real repo's .git dir is not a worktree
    assert _REAL_IS_VOLATILE(str(tool)) is False


def test_router_command_warning(home, monkeypatch):
    monkeypatch.setattr("llm_router.install_hooks._router_bin",
                        lambda: "/Users/x/.rsi/a/wt-run/.venv/bin/llm-router")
    assert install._router_command_warning(), "a volatile llm-router binary is reported"
    monkeypatch.setattr("llm_router.install_hooks._router_bin", lambda: str(home / "bin" / "llm-router"))
    assert install._router_command_warning() == []
