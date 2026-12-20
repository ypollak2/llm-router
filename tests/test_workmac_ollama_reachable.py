"""WORKMAC-1220: Ollama not at ``OLLAMA_URL``/11434 was invisible to the seat probe and the resource map.

The map then had no connected cheap provider, ``cheap_servable`` was False, no Q&A turn was held and the hint
said "no cheap backend" while naming a model the machine cannot reach. Every test drives the real function
(seat probe, map builder, hook ``main()``); none reads source text.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

from llm_router import resource_map as rm
from llm_router import seats

HOOKS = Path(__file__).resolve().parents[1] / "src" / "llm_router" / "hooks"
MODEL = "qwen4:35b-a3b-q4_K_M"
URL = "http://127.0.0.1:18999"


class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.parametrize("env,expected", [
    ({"OLLAMA_BASE_URL": URL}, URL),
    ({"OLLAMA_HOST": "127.0.0.1:18999"}, URL),
    ({"OLLAMA_URL": URL + "/"}, URL),
])
def test_seat_probe_asks_the_configured_ollama(env, expected):
    asked = []

    def opener(req, timeout=None):
        asked.append(req.full_url)
        return _Resp({"models": [{"name": MODEL}]})

    seat = seats._detect_ollama(env, 1.0, opener=opener, which=lambda n: None)
    assert asked == [f"{expected}/api/tags"]
    assert seat.present and seat.models == (MODEL,)


def test_map_row_for_the_one_model_is_connected_with_ollama_base_url():
    asked = []

    def http_get(url, *a, **k):
        asked.append(url)
        return {"models": [{"name": MODEL}]} if url == f"{URL}/api/tags" else None

    inp = rm.MapInputs(
        seats=seats.Seats(ollama=seats.Seat(kind="local")),
        env={"OLLAMA_BASE_URL": URL}, ollama_url="", http_get=http_get,
        http_post=lambda *a, **k: {"capabilities": ["completion"]},
        claude_reading=lambda: None, codex_counter=lambda: None, codex_sessions=None,
        gemini_quota=lambda: None, policy="balanced", now=None,
    )
    rows = rm._ollama_rows(inp, 0.0)
    assert [(r["resource"], r["status"]) for r in rows] == [(f"ollama/{MODEL}", "connected")], asked


def _load_hook():
    spec = importlib.util.spec_from_file_location("auto_route_workmac", HOOKS / "auto-route.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["auto_route_workmac"] = module
    spec.loader.exec_module(module)
    return module


def test_hint_never_names_a_model_the_machine_cannot_reach(monkeypatch, tmp_path):
    ar = _load_hook()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    (tmp_path / ".llm-router").mkdir(exist_ok=True)
    for k, v in {"LLM_ROUTER_DISABLE_LLM_CLASSIFIERS": "1", "LLM_ROUTER_DIRECT_EXECUTION": "0",
                 "LLM_ROUTER_ENFORCE": "smart", "LLM_ROUTER_QA_ROUTING": "on"}.items():
        monkeypatch.setenv(k, v)
    from llm_router import task_availability as ta
    monkeypatch.setattr(ta, "available_providers", lambda: frozenset({"anthropic"}))
    monkeypatch.setattr(ar, "_get_selected_model", lambda t, c: ("minimax/MiniMax-Text-01", "minimax"))
    monkeypatch.setattr(ar, "log_routing_decision", lambda **kw: None, raising=False)
    monkeypatch.setattr(ar, "_debug_log", lambda *_: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"prompt": "What does Python's functools.lru_cache decorator actually do under the hood?",
         "session_id": "sess-workmac-1"})))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    try:
        ar.main()
    except SystemExit as e:
        assert e.code in (0, None)
    ctx = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert "ROUTE" in ctx, ctx          # a hint was produced (otherwise this proves nothing)
    assert "minimax" not in ctx.lower(), ctx


def test_a_code_turn_is_not_held_when_nothing_cheap_is_reachable(monkeypatch, tmp_path):
    ar = _load_hook()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    (tmp_path / ".llm-router").mkdir(exist_ok=True)
    for k, v in {"LLM_ROUTER_DISABLE_LLM_CLASSIFIERS": "1", "LLM_ROUTER_DIRECT_EXECUTION": "0",
                 "LLM_ROUTER_ENFORCE": "smart"}.items():
        monkeypatch.setenv(k, v)
    from llm_router import task_availability as ta
    monkeypatch.setattr(ta, "available_providers", lambda: frozenset({"anthropic"}))   # a Claude seat only
    monkeypatch.setattr(ar, "log_routing_decision", lambda **kw: None, raising=False)
    monkeypatch.setattr(ar, "_debug_log", lambda *_: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"prompt": "Write a Python function that parses ISO 8601 dates and returns a datetime",
         "session_id": "sess-workmac-2"})))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    try:
        ar.main()
    except SystemExit as e:
        assert e.code in (0, None)
    ctx = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert "ROUTE" in ctx or "SUGGESTED" in ctx, ctx      # a code turn was classified and hinted
    assert list((tmp_path / ".llm-router").glob("pending_route_*.json")) == []
