"""C3: run-start cool-down after budget_exceeded / local_queue_timeout (LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S, shadow
first). Mocked upstream/backend, injectable clock. Flag off: rows identical (tests/test_proxy_off_golden.py)."""

from __future__ import annotations

import asyncio

import pytest

from llm_router.proxy import lane_cooldown as lc
from llm_router.toolkit.local_gate import LocalQueueTimeout
from tests import test_proxy_local_mode as T

Backend, _call, _first_call, _next_turn = T.Backend, T._call, T._first_call, T._next_turn
_ollama, _post, _served_blocks = T._ollama, T._post, T._served_blocks
env = T.env
_overrides_readable = T._overrides_readable


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    for n in ("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "LLM_ROUTER_LOCAL_FAILFAST_MODE"):
        monkeypatch.delenv(n, raising=False)
    c = Clock()
    monkeypatch.setattr(lc.LANE, "clock", c)
    lc.LANE.reset()
    yield c
    lc.LANE.reset()


def _step(i):
    return _ollama(f"step {i}", [_call("Bash", {"command": f"echo step{i}"})])


def _fail_then_serve(env, exc=None):
    """First conversation fails with ``exc`` (opens/doesn't open the window); returns app + a swap to a serving backend."""
    holder = {"b": Backend(exc=exc or asyncio.TimeoutError())}

    class Proxy:
        calls = property(lambda s: holder["b"].calls)

        async def complete(self, body, timeout_s):
            return await holder["b"].complete(body, timeout_s)

    app = env.app(Proxy(), loop_max_consecutive=100)
    return app, holder


def _other_run(i):
    body = _first_call()
    body["messages"] = [{"role": "user", "content": f"another conversation {i}"}] + body["messages"][1:]
    return body


def test_unit_window_and_opening_reasons(monkeypatch, clock):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    for r in ("local_busy", "cache_miss_prefill", "memory_budget", "backend_error", None):
        lc.LANE.note(r)
    assert lc.LANE.left_s() == 0.0
    lc.LANE.note("budget_exceeded")
    clock.t += 20
    assert lc.LANE.left_s() == pytest.approx(40.0)
    clock.t += 41
    assert lc.LANE.left_s() == 0.0
    lc.LANE.note("local_queue_timeout")
    assert lc.LANE.left_s() == pytest.approx(60.0)
    clock.t -= 5  # clock anomaly -> fail open
    assert lc.LANE.left_s() == 0.0


@pytest.mark.parametrize("val", [None, "", "0", "-5", "abc", "nan", "inf"])
def test_unit_off_values(monkeypatch, val):
    if val is not None:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", val)
    assert lc.cooldown_s() == 0.0
    lc.LANE.note("budget_exceeded")
    assert lc.LANE.left_s() == 0.0


async def test_flag_off_no_fields_and_no_state(env, monkeypatch):
    app, holder = _fail_then_serve(env)
    await _post(app, _first_call())
    assert env.rows()[0]["reason"] == "budget_exceeded" and lc.LANE._last is None
    holder["b"] = Backend(*[_step(i) for i in range(5)])
    await _post(app, _other_run(1))
    rows = env.rows()
    assert rows[1]["decision"] == "served"
    assert not any(k.startswith("cooldown") for r in rows for k in r)


async def test_shadow_marks_would_refuse_but_serves(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    app, holder = _fail_then_serve(env)
    await _post(app, _first_call())
    r0 = env.rows()[0]
    assert r0["reason"] == "budget_exceeded" and "cooldown_would_refuse" not in r0
    holder["b"] = Backend(*[_step(i) for i in range(5)])
    await _post(app, _other_run(1))
    r1 = env.rows()[1]
    assert r1["decision"] == "served" and r1["cooldown_would_refuse"] is True and 0 < r1["cooldown_left_s"] <= 60


async def test_enforce_refuses_start_in_window_then_serves_after(env, monkeypatch, clock):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_MODE", "enforce")
    app, holder = _fail_then_serve(env)
    await _post(app, _first_call())
    holder["b"] = backend = Backend(*[_step(i) for i in range(5)])
    clock.t += 10
    await _post(app, _other_run(1))
    r1 = env.rows()[1]
    assert (r1["decision"], r1["reason"]) == ("fallback", "local_cooldown")
    assert r1["pin_skipped"] == "local_cooldown" and r1["cooldown_left_s"] == pytest.approx(50.0)
    assert len(backend.calls) == 0
    # a refusal does not extend the window: 61 s after the failure the lane is open
    clock.t += 51
    await _post(app, _other_run(2))
    assert env.rows()[2]["decision"] == "served" and "cooldown_left_s" not in env.rows()[2]


async def test_enforce_mid_run_step_is_not_refused(env, monkeypatch, clock):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_MODE", "enforce")
    backend = Backend(*[_step(i) for i in range(5)])
    app = env.app(backend, loop_max_consecutive=100)
    base = _first_call()
    r1 = await _post(app, base)
    assert env.rows()[0]["decision"] == "served"
    lc.LANE.note("budget_exceeded")  # a failure elsewhere opens the window mid-run
    await _post(app, _next_turn(base, {"content": _served_blocks(r1)}))
    assert env.rows()[1]["decision"] == "served" and "cooldown_left_s" not in env.rows()[1]


async def test_local_queue_timeout_opens_window(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_MODE", "enforce")
    app, holder = _fail_then_serve(env, exc=LocalQueueTimeout("busy"))
    await _post(app, _first_call())
    assert env.rows()[0]["reason"] == "local_queue_timeout"
    await _post(app, _other_run(1))
    assert env.rows()[1]["reason"] == "local_cooldown"


async def test_non_opening_failure_does_not_open_window(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S", "60")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_FAILFAST_MODE", "enforce")
    app, holder = _fail_then_serve(env, exc=RuntimeError("boom"))
    await _post(app, _first_call())
    assert env.rows()[0]["reason"] == "backend_error"
    holder["b"] = Backend(*[_step(i) for i in range(5)])
    await _post(app, _other_run(1))
    assert env.rows()[1]["decision"] == "served"
