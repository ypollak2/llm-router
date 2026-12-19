"""UX-CONTEXT-1 -- hook context that is quiet and true (UX-11..15, 17, 20, 29, 33).

Every hook test runs the real script as a subprocess against a temporary HOME in subscription +
smart mode (the owner's live setup), the way Claude Code runs it, and asserts what a host reads:
stdout is exactly one JSON object. No model is called; prompts are synthetic.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._child_ollama_guard import guard_pythonpath

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "src" / "llm_router" / "hooks"
SESSION_START = HOOKS / "session-start.py"
AUTO_ROUTE = HOOKS / "auto-route.py"
ENFORCE = HOOKS / "enforce-route.py"
USAGE_REFRESH = HOOKS / "usage-refresh.py"

QA_LONG = (
    "Explain in detail how Python's asyncio event loop schedules coroutines, how tasks differ from "
    "futures, what happens when a coroutine awaits a blocking call, and give a short example "
    "comparing asyncio.gather with asyncio.TaskGroup, including how exceptions propagate."
)
CODE = "Refactor the parse_args function in cli.py to use argparse subparsers."


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".llm-router").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / "tmp").mkdir()
    (tmp_path / "proj").mkdir()
    (tmp_path / ".llm-router" / "routing.yaml").write_text("enforce: smart\n", encoding="utf-8")
    return tmp_path


def _env(home: Path, **extra) -> dict:
    env = {
        "HOME": str(home), "LLM_ROUTER_HOME": str(home / ".llm-router"), "CODEX_HOME": str(home / ".codex"),
        "PATH": "/usr/bin:/bin", "PYTHONPATH": guard_pythonpath(str(ROOT / "src")), "LANG": "en_US.UTF-8",
        "LITELLM_MODE": "PROD", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(home / "tmp"),
        "LLM_ROUTER_CLAUDE_SUBSCRIPTION": "true", "LLM_ROUTER_ENFORCE": "smart",
        "LLM_ROUTER_BASH_INTERCEPT": "off", "LLM_ROUTER_OLLAMA_URL": "http://127.0.0.1:9",
    }
    env.update(extra)
    return env


def _run(script: Path, payload: dict, home: Path, **extra) -> dict:
    proc = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), capture_output=True,
                          text=True, env=_env(home, **extra), cwd=str(home / "proj"), timeout=90)
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        return {}
    return json.loads(proc.stdout)            # exactly one JSON object: a stray line raises here


def _context(out: dict) -> str:
    return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")


# -- SessionStart (UX-12, UX-11) ------------------------------------------------------------------------------

def _session_start(home: Path, **extra) -> str:
    out = _run(SESSION_START, {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1",
                               "cwd": str(home / "proj")}, home, **extra)
    return _context(out)


def test_session_start_is_short_true_and_names_no_unconfigured_provider(home):
    ctx = _session_start(home, LLM_ROUTER_QA_ROUTING="on")
    assert ctx, "the SessionStart hook produced no context"
    assert len(ctx) < 520, (len(ctx), ctx)                      # was 1,039 chars in this setup
    assert "Every task routes" not in ctx and "Optional providers" not in ctx
    assert "routing is advisory" not in ctx
    for absent in ("Gemini", "GPT-4o", "o3", "Perplexity", "OpenAI"):
        assert absent not in ctx, (absent, ctx)                 # no key for any of them in this env
    assert "p50" not in ctx
    # WRAPUP-1219: no cheap backend in this env, so the banner says nothing is held (the resolved mode, as it is).
    assert "Enforce smart: nothing is held: no cheap backend found" in ctx, ctx


def test_session_start_names_a_provider_only_when_its_key_is_set(home):
    ctx = _session_start(home, LLM_ROUTER_QA_ROUTING="on", GEMINI_API_KEY="k", PERPLEXITY_API_KEY="k")
    assert "Gemini Flash" in ctx and "Perplexity" in ctx
    assert "GPT-4o" not in ctx and "o3" not in ctx


def test_session_start_enforce_sentence_follows_the_resolved_mode(home):
    assert "Enforce hard" in _session_start(home, LLM_ROUTER_ENFORCE="hard")
    assert "nothing is held" in _session_start(home, LLM_ROUTER_ENFORCE="off")
    off = _session_start(home, LLM_ROUTER_QA_ROUTING="off")      # an explicit off is respected
    assert "answer them directly" in off and "nothing is held" in off
    default = _session_start(home)                              # WRAPUP-1219: Q&A routing on by default
    assert "answer them directly" not in default and "no cheap backend found" in default


def _load(path: Path, name: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_latency_hint_says_avg_not_p50(tmp_path, monkeypatch):
    import sqlite3

    mod = _load(SESSION_START, "ss_ux_ctx_latency")
    db = tmp_path / "usage.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE usage (model TEXT, latency_ms REAL, success INT, timestamp TEXT)")
    for model, ms in (("a/m1", 1000), ("a/m1", 3000), ("b/m2", 2000), ("b/m2", 2000)):
        conn.execute("INSERT INTO usage VALUES (?,?,1,datetime('now'))", (model, ms))
    conn.commit()
    conn.close()
    monkeypatch.setattr(mod, "_db_path", lambda: str(db))
    monkeypatch.setattr(mod, "_priv_sqlite", lambda p: sqlite3.connect(p))
    line = mod._latency_hint()
    assert "avg latency" in line and "p50" not in line, line
    assert "m1 2.0s" in line                                    # AVG(1000, 3000)


def test_preflight_prints_nothing_for_a_missing_optional_provider(monkeypatch):
    import types

    mod = _load(SESSION_START, "ss_ux_ctx_preflight")
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "LLM_ROUTER_ENFORCE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    assert mod._preflight_check() == ""


# -- UserPromptSubmit (UX-11, UX-14, UX-17, UX-29) -----------------------------------------------------------

def _ups(home: Path, prompt: str, **extra) -> str:
    out = _run(AUTO_ROUTE, {"hook_event_name": "UserPromptSubmit", "prompt": prompt, "session_id": "s1",
                            "cwd": str(home / "proj"), "transcript_path": ""}, home,
               LLM_ROUTER_QA_ROUTING="on", **extra)
    return _context(out)


def _cheap_backend_map(home: Path) -> None:
    """A fresh resource map with a connected Ollama model: a cheap backend that can serve Q&A (WRAPUP-1219)."""
    from datetime import datetime, timezone
    row = {"resource": "qwen2.5:7b", "kind": "local", "chain_id": "ollama/qwen2.5:7b", "status": "connected",
           "capabilities": ["generate"], "effective_priority": 1}
    (home / ".llm-router" / "resource_map.json").write_text(json.dumps(
        {"schema": 1, "generated_at": datetime.now(timezone.utc).isoformat(), "policy": "balanced",
         "resources": [row]}), encoding="utf-8")


def test_hold_box_is_three_lines_titled_by_mode_and_names_the_real_binary(home):
    _cheap_backend_map(home)                                    # WRAPUP-1219: smart holds only with one
    ctx = _ups(home, QA_LONG)
    assert "ROUTE DIRECTIVE" in ctx and "SMART ENFORCEMENT (Q&A turn)" in ctx, ctx
    assert len(ctx.splitlines()) == 3, ctx
    assert len(ctx) < 700, len(ctx)                              # was 1,817 chars
    assert "`llm-router set-enforce off`" in ctx
    assert "llm_router set-enforce" not in ctx
    assert not re.search(r"CHZ-AUD|NS3|ATTRIBUTION|saves", ctx), ctx
    assert "llm(task=" in ctx or "llm_query" in ctx            # names the tool to call


def test_hard_mode_box_is_titled_hard(home):
    ctx = _ups(home, QA_LONG, LLM_ROUTER_ENFORCE="hard")
    assert "HARD ENFORCEMENT" in ctx and "SMART" not in ctx, ctx
    assert len(ctx.splitlines()) == 3, ctx


def test_a_turn_that_holds_nothing_is_one_line(home):
    for prompt in ("What is the difference between a process and a thread?", CODE):
        ctx = _ups(home, prompt)
        assert ctx.count("\n") == 0 and "nothing held" in ctx, ctx
        assert len(ctx) < 260, len(ctx)


# -- PreToolUse block message (UX-17) ------------------------------------------------------------------------

def _block(home: Path, **env) -> str:
    d = home / ".llm-router"
    (d / "pending_route_s1.json").write_text(json.dumps({
        "expected_tool": "llm_query", "task_type": "query", "complexity": "simple", "method": "heuristic",
        "issued_at": time.time(), "turn_id": 1, "session_id": "s1", "original_prompt": QA_LONG}), encoding="utf-8")
    out = _run(ENFORCE, {"session_id": "s1", "tool_name": "Edit", "tool_input": {"file_path": "x.py"},
                         "tool_use_id": "toolu_01UXCTX"}, home, **env)
    assert out.get("decision") == "block", out
    return out["reason"]


def test_block_message_is_one_model_step_and_one_user_line(home):
    reason = _block(home)
    assert "Routing directive BLOCKED" in reason                 # the string the audits count
    assert len(reason) < 700, (len(reason), reason)              # was 1,547 chars on average
    assert "Next step:" in reason and reason.count("User:") == 1
    assert "`llm-router set-enforce off`" in reason
    assert "export LLM_ROUTER_ENFORCE" not in reason and "LLM_ROUTER_ENFORCE=" not in reason
    assert "Debug options" not in reason and "WHY THIS MATTERS" not in reason
    assert "llm_router set-enforce" not in reason


def test_strict_block_message_does_not_promise_a_retry_release(home):
    reason = _block(home, LLM_ROUTER_ENFORCE="strict")
    assert "no free valve" in reason and "retry" not in reason.lower()
    assert "`llm-router set-enforce off`" in reason


# -- USAGE STALE (UX-15) -------------------------------------------------------------------------------------

def _post_tool_use(home: Path) -> dict:
    return _run(USAGE_REFRESH, {"tool_name": "mcp__llm_router__llm", "hook_event_name": "PostToolUse"}, home)


def test_a_missing_refresh_file_is_unknown_not_epoch_zero(home):
    assert not (home / ".llm-router" / "usage_last_refresh.txt").exists()
    out = _post_tool_use(home)
    assert "USAGE STALE" not in json.dumps(out) and "29943" not in json.dumps(out), out


def test_an_unreadable_refresh_file_is_unknown_too(home):
    (home / ".llm-router" / "usage_last_refresh.txt").write_text("not a number", encoding="utf-8")
    assert "USAGE STALE" not in json.dumps(_post_tool_use(home))


def test_a_real_old_refresh_still_says_stale_with_a_real_age(home):
    (home / ".llm-router" / "usage_last_refresh.txt").write_text(str(time.time() - 3600), encoding="utf-8")
    text = json.dumps(_post_tool_use(home))
    m = re.search(r"USAGE STALE: (\d+)m", text)
    assert m and 55 <= int(m.group(1)) <= 70, text


# -- Haiku id (UX-33) ----------------------------------------------------------------------------------------

def test_subagent_start_takes_the_haiku_id_from_the_alias_table(home):
    from llm_router import pricing

    out = _run(HOOKS / "subagent-start.py", {"hook_event_name": "SubagentStart", "agent_type": "general-purpose",
                                            "session_id": "s1"}, home, LLM_ROUTER_QA_ROUTING="on")
    ctx = _context(out)
    assert f"/model {pricing.claude_code_model('haiku')}" in ctx, ctx
    assert "claude-haiku-4-5-20251001" not in ctx


# -- name drift (UX-29) --------------------------------------------------------------------------------------

def test_version_prints_the_real_binary_name(capsys, monkeypatch):
    from llm_router import __version__, cli

    monkeypatch.setattr(sys, "argv", ["llm-router", "--version"])
    cli.main()
    assert capsys.readouterr().out.strip() == f"llm-router v{__version__}"


def test_stop_line_drops_the_blind_item_and_uses_the_hyphenated_name():
    hook = _load(HOOKS / "session-end.py", "se_ux_ctx")
    box = "ROUTING 24h 3 executed\n  north star (strict): blind (no verifier connected)\n"
    line = hook._condense(box)
    assert "blind" not in line and "north star" not in line
    assert line.startswith("⚡ llm-router ·"), line
    assert hook._ns_is_blind("north star (strict): blind (no verifier connected)")
    assert not hook._ns_is_blind("north star (strict) 12% (n=87)")


def test_no_hook_or_cli_message_names_an_internal_audit_id():
    pat = re.compile(r"CHZ-AUD|NS3|llm_router set-enforce")
    import ast

    hits = []
    for path in [*(HOOKS.glob("*.py")), ROOT / "src" / "llm_router" / "commands" / "set_enforce.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                      and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings:
                if pat.search(n.value) and not n.value.startswith("CHZ-FO-"):    # CHZ-FO-*: fail-open record keys, not text
                    hits.append((path.name, n.lineno, n.value[:60]))
    assert not hits, hits


def test_hook_twins_are_byte_identical():
    for name in ("session-start.py", "auto-route.py", "enforce-route.py", "usage-refresh.py", "subagent-start.py",
                 "session-end.py", "agent-route.py"):
        assert (ROOT / "hooks" / name).read_bytes() == (HOOKS / name).read_bytes(), name


# -- routed-answer footer (UX-20) ----------------------------------------------------------------------------

def _response():
    from llm_router.types import LLMResponse

    return LLMResponse(content="the answer", model="gemini/gemini-2.5-flash", input_tokens=10, output_tokens=5,
                       cost_usd=0.0001, latency_ms=120, provider="gemini")


def test_default_answer_has_the_header_line_and_no_footer(monkeypatch):
    from llm_router.tools.text import _format_response

    monkeypatch.delenv("LLM_ROUTER_EXPLAIN", raising=False)
    out = _format_response(_response(), "query")
    assert out.startswith("> ") and "the answer" in out
    assert "─────" not in out and "→" not in out, out


def test_footer_is_still_available_behind_the_explain_switch(monkeypatch):
    from llm_router.tools.text import _format_response

    monkeypatch.setenv("LLM_ROUTER_EXPLAIN", "footer")
    assert "─────" in _format_response(_response(), "query")
    monkeypatch.setenv("LLM_ROUTER_EXPLAIN", "verbose")
    assert "→ Model:" in _format_response(_response(), "query")


# -- leftovers (UX-13) ---------------------------------------------------------------------------------------

def _claude_dirs(tmp_path, monkeypatch):
    from llm_router import install_hooks

    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    # conftest points install_hooks._state_dir at a per-test dir; the backups are asserted under this one.
    monkeypatch.setattr(install_hooks, "_state_dir", lambda: tmp_path / ".llm-router")
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_DIR", str(tmp_path / ".claude"))
    (tmp_path / ".claude" / "rules").mkdir(parents=True)
    (tmp_path / ".claude" / "agents").mkdir(parents=True)
    return tmp_path / ".claude"


def test_leftover_removal_backs_up_and_removes_only_the_two_files(tmp_path, monkeypatch):
    from llm_router import install_hooks

    claude = _claude_dirs(tmp_path, monkeypatch)
    old_rules = claude / "rules" / "chuzom.md"
    old_agent = claude / "agents" / "chuzom-worker.md"
    old_rules.write_text("# Chuzom - rules\nrun `chuzom set-enforce off`\n", encoding="utf-8")
    old_agent.write_text("name: chuzom-worker\ntools: mcp__chuzom__llm_query\n", encoding="utf-8")
    keep = [claude / "rules" / "llm_router.md", claude / "rules" / "chuzom-notes.md",
            claude / "agents" / "my-agent.md", claude / "agents" / "chuzom-other.md"]
    for path in keep:
        path.write_text("unrelated chuzom mention\n", encoding="utf-8")

    actions = install_hooks.remove_old_name_leftovers()

    assert not old_rules.exists() and not old_agent.exists()
    assert all(p.exists() and p.read_text() == "unrelated chuzom mention\n" for p in keep)
    backups = sorted((tmp_path / ".llm-router" / "backups").glob("*.bak"))
    assert {b.name.split(".")[0] + "." + b.name.split(".")[1] for b in backups} == {"chuzom.md", "chuzom-worker.md"}
    assert any("run `chuzom set-enforce off`" in b.read_text() for b in backups)
    assert len(actions) == 2 and all("Removed old pre-rename file" in a for a in actions)
    assert install_hooks.remove_old_name_leftovers() == []         # idempotent: nothing left to do


def test_leftover_with_the_name_but_not_the_content_is_left_alone(tmp_path, monkeypatch):
    from llm_router import install_hooks

    claude = _claude_dirs(tmp_path, monkeypatch)
    mine = claude / "rules" / "chuzom.md"
    mine.write_text("my own notes\n", encoding="utf-8")
    actions = install_hooks.remove_old_name_leftovers()
    assert mine.read_text() == "my own notes\n"
    assert len(actions) == 1 and actions[0].startswith("Left ")
    assert not (tmp_path / ".llm-router" / "backups").exists()


def test_install_remove_leftovers_flag_runs_only_that_step(tmp_path, monkeypatch, capsys):
    from llm_router.commands import install as install_cmd

    claude = _claude_dirs(tmp_path, monkeypatch)
    (claude / "rules" / "chuzom.md").write_text("chuzom rules\n", encoding="utf-8")
    assert install_cmd.cmd_install(["--remove-leftovers"]) == 0
    assert "Removed old pre-rename file" in capsys.readouterr().out
    assert not (claude / "rules" / "chuzom.md").exists()
    assert not (claude / "settings.json").exists() and not (claude / "hooks").exists()   # nothing else installed
    assert install_cmd.cmd_install(["--remove-leftovers"]) == 0
    assert "No old pre-rename files found." in capsys.readouterr().out


def test_a_full_install_also_removes_them(tmp_path, monkeypatch):
    from llm_router import install_hooks

    claude = _claude_dirs(tmp_path, monkeypatch)
    (claude / "agents" / "chuzom-worker.md").write_text("chuzom worker\n", encoding="utf-8")
    actions = install_hooks._migrate_remove_legacy_llm_router()
    assert actions == [] or all("chuzom" not in a for a in actions)          # the legacy step is unchanged
    assert any("chuzom-worker.md" in a for a in install_hooks.remove_old_name_leftovers())


# -- doctor: rules drift (UX-13) -----------------------------------------------------------------------------

def _doctor_rules_lines(tmp_path, monkeypatch, capsys, installed_text: str | None) -> str:
    from llm_router import install_hooks
    from llm_router.commands import doctor

    claude = _claude_dirs(tmp_path, monkeypatch)
    if installed_text is None:
        installed_text = install_hooks._localized_rules_text(install_hooks._RULES_SRC / "llm_router.md")
    (claude / "rules" / "llm_router.md").write_text(installed_text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    try:
        doctor.cmd_doctor([])
    except SystemExit:
        pass
    out = capsys.readouterr().out
    return "\n".join(line for line in out.splitlines() if "llm_router.md" in line)


def test_doctor_warns_when_the_installed_rules_drifted(tmp_path, monkeypatch, capsys):
    lines = _doctor_rules_lines(tmp_path, monkeypatch, capsys, "# an old, shorter rules file\n")
    assert "differs from the packaged rules" in lines and "✓" not in lines, lines


def test_doctor_ticks_rules_that_match_the_packaged_copy(tmp_path, monkeypatch, capsys):
    lines = _doctor_rules_lines(tmp_path, monkeypatch, capsys, None)
    assert "✓" in lines and "differs" not in lines, lines
