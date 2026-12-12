"""LLM_ROUTER_HOOK_DIET (D1 context diet, 2026-12-12): opt-in, default OFF.

ON  -> SessionStart context = title line + Usage line; SubagentStart injects nothing;
       the CONTEXT PROMPT paragraph of the route hint is dropped (the ROUTE line stays).
OFF -> byte-identical to the previous behaviour (the default).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._child_ollama_guard import guard_pythonpath

ROOT = Path(__file__).parent.parent
HOOKS = ROOT / "src" / "llm_router" / "hooks"

BANNER = (
    "⚡ llm-router active — subscription mode\n"
    "simple → llm(task=\"query\") (Ollama → Codex)\n"
    "moderate → llm(task=\"analyze\") (Ollama → Codex)\n"
    "Enforce smart: on Q&A turns tools are held until you call the routing tool."
)
HINTS = (
    "\n\U0001f534 Usage: session=95% weekly=71% sonnet=0% — ALL external (full pressure)"
    "\n\U0001f4ba Seats: claude=claude.ai(max) · codex=chatgpt(plus,stale)"
    "\n⚡ avg latency: gpt-6-astra 15.6s · qwen4:q2kxl 19.7s"
)


def _load_session_start(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("session_start_diet_t", HOOKS / "session-start.py")
    mod = importlib.util.module_from_spec(spec)
    saved = dict(os.environ)
    try:
        spec.loader.exec_module(mod)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return mod


def test_session_context_default_is_unchanged(monkeypatch, tmp_path):
    mod = _load_session_start(monkeypatch, tmp_path)
    monkeypatch.delenv("LLM_ROUTER_HOOK_DIET", raising=False)
    assert mod._diet_session_context(BANNER, HINTS) == BANNER + HINTS


@pytest.mark.parametrize("val", ["0", "off", "", "no"])
def test_session_context_off_values_are_unchanged(monkeypatch, tmp_path, val):
    mod = _load_session_start(monkeypatch, tmp_path)
    monkeypatch.setenv("LLM_ROUTER_HOOK_DIET", val)
    assert mod._diet_session_context(BANNER, HINTS) == BANNER + HINTS


@pytest.mark.parametrize("val", ["1", "on", "TRUE", "yes"])
def test_session_context_diet_keeps_title_and_usage_only(monkeypatch, tmp_path, val):
    mod = _load_session_start(monkeypatch, tmp_path)
    monkeypatch.setenv("LLM_ROUTER_HOOK_DIET", val)
    out = mod._diet_session_context(BANNER, HINTS)
    lines = out.splitlines()
    assert lines[0].startswith("⚡ llm-router active")
    assert len(lines) == 2 and "Usage: session=95%" in lines[1]
    assert "Seats" not in out and "latency" not in out and "simple" not in out
    assert len(out) < 0.5 * len(BANNER + HINTS)


def test_session_context_diet_without_usage_line(monkeypatch, tmp_path):
    mod = _load_session_start(monkeypatch, tmp_path)
    monkeypatch.setenv("LLM_ROUTER_HOOK_DIET", "1")
    assert mod._diet_session_context(BANNER, "") == BANNER.splitlines()[0]
    assert mod._diet_session_context("", "") == ""


def _run_hook(script: str, payload: dict, tmp_path: Path, **env_extra) -> tuple[int, str]:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "LLM_ROUTER_HOME": str(tmp_path / ".llm-router"),
           "PYTHONPATH": guard_pythonpath(str(ROOT / "src")), **env_extra}
    (tmp_path / ".llm-router").mkdir(exist_ok=True)
    (tmp_path / ".llm-router" / "usage.json").write_text(json.dumps({"session_pct": 10.0, "sonnet_pct": 10.0, "weekly_pct": 10.0}))
    r = subprocess.run([sys.executable, str(HOOKS / script)], input=json.dumps(payload), capture_output=True, text=True, env=env)
    return r.returncode, r.stdout


def test_subagent_start_default_injects_context(tmp_path):
    code, out = _run_hook("subagent-start.py", {"hook_event_name": "SubagentStart", "agent_id": "a", "agent_type": "general"}, tmp_path)
    assert code == 0
    assert "Routing context for this agent" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_subagent_start_diet_injects_nothing(tmp_path):
    code, out = _run_hook("subagent-start.py", {"hook_event_name": "SubagentStart", "agent_id": "a", "agent_type": "general"},
                          tmp_path, LLM_ROUTER_HOOK_DIET="1")
    assert code == 0 and out.strip() == ""


_CTX_PROMPT = "explain how the retry logic in my repo src/foo/client.py works and why it fails"


def _route_ctx(tmp_path, **env) -> str:
    code, out = _run_hook("auto-route.py", {"hook_event_name": "UserPromptSubmit", "session_id": "t1", "prompt": _CTX_PROMPT, "cwd": "/tmp"},
                          tmp_path, LLM_ROUTER_QA_ROUTING="on",
                          # Hermetic: pin the enforce mode and give the F6 availability check a provider key, else a CI
                          # runner with no keys/map resolves the turn to the quiet "[no-provider]" observation.
                          LLM_ROUTER_ENFORCE="smart", OPENAI_API_KEY="test-not-real", **env)
    assert code == 0
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_route_hint_default_has_context_prompt_paragraph(tmp_path):
    ctx = _route_ctx(tmp_path)
    assert "CONTEXT PROMPT" in ctx and "⚡ ROUTE:" in ctx


def test_route_hint_diet_drops_context_prompt_keeps_route_line(tmp_path):
    full = _route_ctx(tmp_path)
    ctx = _route_ctx(tmp_path, LLM_ROUTER_HOOK_DIET="1")
    assert "CONTEXT PROMPT" not in ctx and "⚡ ROUTE:" in ctx and "route WITH context" in ctx
    assert len(ctx) < 0.5 * len(full)
