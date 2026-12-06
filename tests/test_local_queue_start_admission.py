"""LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S (D-C / C2): a local run START waits at most W seconds for the single
local-queue slot, then goes to Claude with reason local_busy. Mid-run steps keep the full budget wait. Flag off:
today's behaviour (tests/test_proxy_off_golden.py). Fakes only: no real Ollama is contacted."""
from __future__ import annotations

import asyncio
import time

import pytest

from llm_router.proxy.backends import local_queue_start_max_wait_s
from llm_router.toolkit import local_gate as g
from llm_router.toolkit.local_gate import LocalQueueBusy, LocalQueueTimeout
from tests import test_proxy_local_mode as T
from tests.test_p13_backend_queue import BODY, URL, FakeClient, _backend, _held  # noqa: F401
from tests.test_p13_backend_queue import env as gate_env  # noqa: F401  (fixture)

FLAG = "LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S"
Backend, _call, _first_call, _next_turn = T.Backend, T._call, T._first_call, T._next_turn
_ollama, _post, _served_blocks = T._ollama, T._post, T._served_blocks
env = T.env
_overrides_readable = T._overrides_readable


# ---- flag reader -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [(None, 0.0), ("", 0.0), ("abc", 0.0), ("-5", 0.0), ("0", 0.0),
                                      ("nan", 0.0), ("inf", 0.0), ("30", 30.0), (" 2.5 ", 2.5)])
def test_flag_reader(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, raw)
    assert local_queue_start_max_wait_s() == want


# ---- backend: the capped wait --------------------------------------------------------------------------------

@pytest.mark.timing
@pytest.mark.usefixtures("gate_env")
def test_busy_slot_with_cap_raises_busy_within_cap_and_leaks_nothing(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_QUEUE", "on")
    holder = g.admit(URL, time.monotonic() + 1.0)
    c = FakeClient()
    t0 = time.monotonic()
    with pytest.raises(LocalQueueBusy) as ei:
        asyncio.run(_backend(c).complete(BODY, 30.0, max_wait_s=0.3))
    took = time.monotonic() - t0
    assert 0.25 <= took < 2.0, took          # ~W, not the 30 s budget
    assert 0.25 <= ei.value.waited_s < 2.0   # the exception carries the queue wait for the ledger
    assert isinstance(ei.value, LocalQueueTimeout) and ei.value.kind == "local_busy"
    assert c.timeouts == []                   # nothing was sent to the runner
    holder.release()
    g.admit(URL, time.monotonic() + 0.5).release()   # the slot is free: nothing leaked
    assert not _held()


@pytest.mark.usefixtures("gate_env")
def test_cap_larger_than_budget_is_the_old_timeout(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_QUEUE", "on")
    holder = g.admit(URL, time.monotonic() + 1.0)
    with pytest.raises(LocalQueueTimeout) as ei:
        asyncio.run(_backend(FakeClient()).complete(BODY, 0.6, max_wait_s=60.0))
    assert not isinstance(ei.value, LocalQueueBusy)
    holder.release()


@pytest.mark.usefixtures("gate_env")
def test_free_slot_with_cap_serves_and_adds_no_fields(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_QUEUE", "on")
    c = FakeClient()
    msg, err, usage = asyncio.run(_backend(c).complete(BODY, 30.0, max_wait_s=5.0))
    assert err is None and msg is not None and len(c.timeouts) == 1
    assert not _held()


@pytest.mark.usefixtures("gate_env")
def test_cap_is_inert_when_the_queue_flag_is_off(monkeypatch):
    monkeypatch.delenv("LLM_ROUTER_LOCAL_QUEUE", raising=False)
    holder = g.admit(URL, time.monotonic() + 1.0)   # a held slot that the off path never consults
    c = FakeClient()
    msg, err, _u = asyncio.run(_backend(c).complete(BODY, 30.0, max_wait_s=0.1))
    assert err is None and msg is not None and c.timeouts == [30.0]
    holder.release()


@pytest.mark.timing
@pytest.mark.usefixtures("gate_env")
def test_no_cap_busy_slot_still_waits_for_the_budget(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_QUEUE", "on")
    holder = g.admit(URL, time.monotonic() + 1.5)
    t0 = time.monotonic()
    with pytest.raises(LocalQueueTimeout):
        asyncio.run(_backend(FakeClient()).complete(BODY, 0.8))
    assert time.monotonic() - t0 >= 0.5       # waited out the budget, as today
    holder.release()


# ---- proxy: run start vs mid-run -----------------------------------------------------------------------------

class GateBackend(Backend):
    """Backend fake with a held slot: ``busy`` makes a CAPPED call raise LocalQueueBusy (the real _admit does that
    after W seconds); an uncapped call waits out the slot and serves."""

    def __init__(self, *replies):
        super().__init__(*replies)
        self.busy, self.caps = False, []

    async def complete(self, body, timeout_s, priority="interactive", **kw):
        self.caps.append(kw.get("max_wait_s"))
        if self.busy and kw.get("max_wait_s"):
            self.calls.append(None)
            raise LocalQueueBusy("local_busy: no slot", "http://x")
        return await super().complete(body, timeout_s)


def _step(i):
    return _ollama(f"step {i}", [_call("Bash", {"command": f"echo step{i}"})])


def _app(env, monkeypatch, w):
    if w is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, str(w))
    backend = GateBackend(*[_step(i) for i in range(30)])
    return backend, env.app(backend, loop_max_consecutive=100)


async def test_flag_on_busy_run_start_goes_to_claude_local_busy_no_pin_no_breaker(env, monkeypatch):
    backend, app = _app(env, monkeypatch, 30)
    backend.busy = True
    base = _first_call()
    for _ in range(5):                         # more than the breaker's 3 consecutive failures
        await _post(app, base)
    rows = env.rows()
    assert len(rows) == 5
    for r in rows:
        assert (r["decision"], r["reason"], r["detail"]) == ("fallback", "local_busy", "queue_busy")
        assert r["queue_max_wait_s"] == 30.0 and isinstance(r["queue_waited_ms"], int)
        assert r["pin_skipped"] == "local_busy" and "pin_change" not in r["local_mode"]
        assert "backend_health" not in r
    assert backend.caps == [30.0] * 5
    assert not env.kill.exists()
    backend.busy = False                       # not pinned, breaker closed: the same conversation serves locally
    await _post(app, base)
    last = env.rows()[-1]
    assert last["decision"] == "served" and "queue_max_wait_s" not in last


async def test_flag_on_free_slot_serves_locally_and_passes_the_cap(env, monkeypatch):
    backend, app = _app(env, monkeypatch, 30)
    await _post(app, _first_call())
    rows = env.rows()
    assert rows[0]["decision"] == "served" and backend.caps == [30.0]
    assert "queue_max_wait_s" not in rows[0] and "queue_waited_ms" not in rows[0]


async def test_flag_on_busy_mid_run_keeps_the_old_full_wait(env, monkeypatch):
    backend, app = _app(env, monkeypatch, 30)
    base = _first_call()
    r1 = await _post(app, base)
    assert env.rows()[0]["decision"] == "served"
    backend.busy = True                        # slot held now, but this step is mid-run
    await _post(app, _next_turn(base, {"content": _served_blocks(r1)}))
    rows = env.rows()
    assert rows[1]["decision"] == "served" and rows[1]["reason"] != "local_busy"
    assert backend.caps == [30.0, None]        # no cap on the mid-run call


async def test_flag_off_busy_slot_is_unchanged(env, monkeypatch):
    for w in (None, "0", "garbage"):
        backend, app = _app(env, monkeypatch, w)
        backend.busy = True
        await _post(app, _first_call())
        assert backend.caps == [None]          # complete() called exactly as before: no new kwarg
        assert env.rows()[-1]["decision"] == "served"
        assert "queue_max_wait_s" not in env.rows()[-1]


async def test_forced_local_step_ignores_the_cap(env, monkeypatch):
    backend, app = _app(env, monkeypatch, 30)
    backend.busy = True
    body = _first_call()
    body["messages"][0]["content"] = [{"type": "text", "text": "local: list the files"}]
    await _post(app, body)
    assert backend.caps == [None]              # no cap passed: the user's `local:` step waits its budget
    row = env.rows()[-1]
    assert row["local_mode"].get("forced") is True and row["reason"] != "local_busy"


@pytest.mark.timing
@pytest.mark.usefixtures("gate_env")
async def test_real_ollama_backend_admit_path_through_the_proxy(env, monkeypatch):
    """Only HTTP is faked: server.py must forward max_wait_s, OllamaBackend._admit must apply it, and the busy slot
    must come back as a local_busy ledger row whose queue_waited_ms is the queue wait."""
    from llm_router import session_kind   # gate_env moved HOME after the autouse fixture wrote the overrides file
    path = session_kind.overrides_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_QUEUE", "on")
    monkeypatch.setenv(FLAG, "0.3")
    holder = g.admit(URL, time.monotonic() + 5.0)
    client = FakeClient()
    app = env.app(_backend(client), loop_max_consecutive=100)
    t0 = time.monotonic()
    await _post(app, _first_call())
    took = time.monotonic() - t0
    holder.release()
    (row,) = env.rows()
    assert (row["decision"], row["reason"], row["detail"]) == ("fallback", "local_busy", "queue_busy")
    assert row["queue_max_wait_s"] == 0.3 and 250 <= row["queue_waited_ms"] < 2000
    assert took < 3.0 and client.timeouts == []   # Claude answered; the runner was never called
