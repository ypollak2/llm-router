"""LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS: cache-aware admission. A local step whose estimated uncached prompt tokens
exceed the threshold goes to Claude (reason cache_miss_prefill, no pin). Estimator, gate, flag defaults, and the
two-alternating-conversations scenario that motivated it. Proxy-level tests use fakes only."""

from __future__ import annotations

import copy

import pytest

from llm_router.proxy import prefill_gate as pg
from tests import test_proxy_local_mode as T

Backend, _call, _first_call, _next_turn = T.Backend, T._call, T._first_call, T._next_turn
_ollama, _post, _served_blocks = T._ollama, T._post, T._served_blocks
env = T.env
_overrides_readable = T._overrides_readable

FLAGS = ("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", "LLM_ROUTER_LOCAL_PREFILL_LRU")


@pytest.fixture(autouse=True)
def _clean_flags(monkeypatch):
    for n in FLAGS:
        monkeypatch.delenv(n, raising=False)


def _body(system="sys", tools=None, msgs=()):
    return {"system": system, "tools": tools or [{"name": "t", "description": "d" * 400}],
            "messages": [{"role": "user", "content": m} for m in msgs]}


# ── estimator ────────────────────────────────────────────────────────────────────────────────────────────────


def test_common_prefix_math():
    c = pg.PrefillCache(size=2)
    a = pg.fingerprint(_body(msgs=["x" * 4000, "y" * 400]))
    c.note_served(a)
    same_conv_next = pg.fingerprint(_body(msgs=["x" * 4000, "y" * 400, "z" * 400]))
    est, fresh = c.uncached_tokens(same_conv_next)
    assert fresh and est == same_conv_next[1][-1] - a[1][-1] and 0 < est < a[1][-1] // 4
    other_conv = pg.fingerprint(_body(msgs=["q" * 4000]))
    est, _ = c.uncached_tokens(other_conv)
    # shares system + tools only
    assert est == other_conv[1][-1] - a[1][1]
    different_tools = pg.fingerprint(_body(tools=[{"name": "u"}], msgs=["x" * 4000]))
    est, _ = c.uncached_tokens(different_tools)
    assert est == different_tools[1][-1] - a[1][0]  # only the system unit matches before tools differ


def test_billing_line_and_cache_control_do_not_break_the_prefix():
    c = pg.PrefillCache(size=2)
    s1 = "x-anthropic-billing-header: cch=aaa;\nYou are an agent."
    s2 = "x-anthropic-billing-header: cch=bbb;\nYou are an agent."
    a = pg.fingerprint(_body(system=s1, msgs=[[{"type": "text", "text": "hi" * 500}]]))
    c.note_served(a)
    b = pg.fingerprint(_body(system=s2, msgs=[[{"type": "text", "text": "hi" * 500, "cache_control": {"type": "ephemeral"}}],
                                              "next"]))
    est, _ = c.uncached_tokens(b)
    assert est == b[1][-1] - a[1][-1]


def test_lru_evicts_oldest_and_same_conversation_replaces_itself():
    c = pg.PrefillCache(size=2)
    f = [pg.fingerprint(_body(msgs=[f"{i}" * 3000])) for i in range(3)]
    for x in f:
        c.note_served(x)
    assert len(c._entries) == 2
    # the oldest (conversation 0) is gone: only system+tools are shared with it now
    assert c.uncached_tokens(f[0])[0] == f[0][1][-1] - f[0][1][1]
    assert c.uncached_tokens(f[2])[0] == 0
    grown = pg.fingerprint(_body(msgs=["2" * 3000, "more"]))
    c.note_served(grown)
    assert len(c._entries) == 2 and c.uncached_tokens(f[1])[0] == 0  # conversation 1 survived; 2 was replaced


def test_stale_or_empty_cache_is_unknown_not_cold():
    c = pg.PrefillCache(size=2)
    fp = pg.fingerprint(_body(msgs=["x" * 8000]))
    assert c.uncached_tokens(fp) == (fp[1][-1], False)
    c.note_served(pg.fingerprint(_body(msgs=["y" * 8000])), now=0.0)
    assert c.uncached_tokens(fp, now=pg.FRESH_S + 1)[1] is False


def test_admit_empty_cache_admits_even_over_threshold(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", "10")
    ok, fields, fp = pg.admit(pg.PrefillCache(), _body(msgs=["x" * 8000]), "m")
    assert ok and fields["prefill_est"] > 10 and fp is not None


# ── flag defaults ───────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,model,want", [
    (None, "other:1b", 0), (None, "ollama/other:1b", 0), ("", "other:1b", 0), ("0", "other:1b", 0),
    ("junk", "other:1b", 0), ("-4", "other:1b", 0), ("5000", "other:1b", 5000),
    (None, "qwen4:latest", 15000), (None, "ollama/qwen4:latest", 15000), (None, "qwen4", 15000),
    (None, "qwen4:7b", 0), ("0", "qwen4:latest", 0), ("5000", "qwen4:latest", 5000), (None, None, 0)])
def test_threshold_defaults(monkeypatch, raw, model, want):
    if raw is not None:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", raw)
    assert pg.max_prefill_tokens(model) == want


def test_off_adds_no_fields_and_always_admits():
    ok, fields, fp = pg.admit(pg.PrefillCache(), _body(msgs=["x" * 8000]), "other:1b")
    assert ok and fields is None and fp is None


# ── proxy level ──────────────────────────────────────────────────────────────────────────────────────────────


def _step(i):
    return _ollama(f"step {i}", [_call("Bash", {"command": f"echo step{i}"})])


def _app(env, monkeypatch, limit):
    if limit is not None:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", str(limit))
    backend = Backend(*[_step(i) for i in range(30)])
    return backend, env.app(backend, loop_max_consecutive=100)


def _other_conversation(base):
    """Same system+tools (the shared ~24k prefix of real runs), a different, long conversation."""
    b = copy.deepcopy(base)
    b["messages"][0]["content"] = [{"type": "text", "text": "different task " * 400}]
    return b


async def test_flag_off_serves_and_adds_no_fields(env, monkeypatch):
    backend, app = _app(env, monkeypatch, None)
    await _post(app, _first_call())
    row = env.rows()[0]
    assert row["decision"] == "served" and "prefill_est" not in row


async def test_alternating_conversations_second_is_refused_first_continues(env, monkeypatch):
    a1 = _first_call()
    b1 = _other_conversation(a1)
    backend, app = _app(env, monkeypatch, 500)
    r_a1 = await _post(app, a1)                      # empty cache: admitted, now cached
    assert env.rows()[0]["decision"] == "served"
    await _post(app, b1)                             # B's long first step: its tail is uncached -> Claude
    refused = env.rows()[1]
    assert (refused["decision"], refused["reason"]) == ("fallback", "cache_miss_prefill")
    assert refused["prefill_est"] > 500 and refused["prefill_max"] == 500 and refused["pin_skipped"] == "cache_miss_prefill"
    assert "pin_change" not in refused["local_mode"] and refused["local_mode"].get("pin") != "local"
    assert len(backend.calls) == 1 and len(env.up.requests) >= 1
    await _post(app, _next_turn(a1, {"content": _served_blocks(r_a1)}))   # A continues: cheap, admitted
    cont = env.rows()[2]
    assert cont["decision"] == "served" and cont["prefill_est"] <= 500 and len(backend.calls) == 2
    await _post(app, b1)                             # B again: still refused (not pinned, not served)
    assert env.rows()[3]["reason"] == "cache_miss_prefill"


async def test_refusal_does_not_pin_a_later_cheap_step_is_served(env, monkeypatch):
    a1 = _first_call()
    backend, app = _app(env, monkeypatch, 500)
    await _post(app, a1)
    b1 = _other_conversation(a1)
    await _post(app, b1)
    assert env.rows()[1]["reason"] == "cache_miss_prefill"
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", "100000")   # a cheap-enough step of B
    await _post(app, b1)
    assert env.rows()[2]["decision"] == "served"


async def test_explicit_zero_is_off(env, monkeypatch):
    backend, app = _app(env, monkeypatch, 0)
    a1 = _first_call()
    await _post(app, a1)
    await _post(app, _other_conversation(a1))
    rows = env.rows()
    assert [r["decision"] for r in rows] == ["served", "served"] and "prefill_est" not in rows[1]
