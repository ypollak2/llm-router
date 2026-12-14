"""TEMPORARY diagnostic for SHADOW-TIMING-1. Removed by the next commit on this branch.

The two measured intervals of tests/test_proxy_local_shadow.py, cut into segments (app built, request
enters the app, shadow job submitted, upstream called, local call entered, backend reached), with the
event-loop lag, the CPU time and the garbage collections inside the interval. Runs right after that
file in the serial lane, so the process is in the same state. Asserts nothing about speed.
"""

from __future__ import annotations

import asyncio
import gc
import json
import time

import httpx
import pytest

from llm_router.proxy import local_shadow
from tests import _i4_diag
from tests import test_proxy_local_shadow as T

env = T.env


class Marks:
    def __init__(self):
        self.t: dict[str, float] = {}
        self.gc: list = []
        self._g0 = 0.0
        self.max_lag = 0.0
        self._stop = False

    def mark(self, k):
        self.t.setdefault(k, time.monotonic())

    def gc_cb(self, phase, info):
        if phase == "start":
            self._g0 = time.monotonic()
        else:
            self.gc.append([info.get("generation"), round((time.monotonic() - self._g0) * 1000, 2)])

    async def ticker(self):
        while not self._stop:
            a = time.monotonic()
            await asyncio.sleep(0.001)
            self.max_lag = max(self.max_lag, time.monotonic() - a - 0.001)


def _emit(name, m: Marks, t0, extra):
    import threading

    rel = {k: round((v - t0) * 1000, 2) for k, v in sorted(m.t.items(), key=lambda kv: kv[1])}
    _i4_diag.NOTES.append(dict(k="probe", test=name, ms=rel, gc=m.gc, max_loop_lag_ms=round(m.max_lag * 1000, 2),
                               threads=sorted(t.name for t in threading.enumerate()),
                               children=_i4_diag._children(), **extra))


def _instrument(m: Marks, monkeypatch):
    real_submit = local_shadow.ShadowRunner.submit

    def spy_submit(self, body, **kw):
        m.mark("submit")
        return real_submit(self, body, **kw)

    monkeypatch.setattr(local_shadow.ShadowRunner, "submit", spy_submit)

    class Up(T.Upstream):
        async def __call__(self, request):
            m.mark("upstream_in")
            r = await super().__call__(request)
            m.mark("upstream_out")
            return r

    return Up


def _wrap_local_call(app, m):
    runner = app.state.shadow
    orig = runner._local_call

    async def lc(body):
        m.mark("local_call")
        return await orig(body)

    runner._local_call = lc


async def _post_marked(app, body, m):
    async def wrapped(scope, receive, send):
        m.mark("asgi_in")
        await app(scope, receive, send)

    headers = {"authorization": "Bearer sk-ant-oat01-" + "Zq9" * 20, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url="http://127.0.0.1:8787") as c:
        m.mark("client_ready")
        return await c.post("/v1/messages?beta=true", content=json.dumps(body), headers=headers)


@pytest.mark.timing
async def test_decompose_hung(env, monkeypatch):
    m = Marks()
    Up = _instrument(m, monkeypatch)
    gate = asyncio.Event()
    backend, up = T.Backend(gate=gate), Up()
    orig_complete = backend.complete

    async def complete(body, timeout_s):
        m.mark("backend")
        return await orig_complete(body, timeout_s)

    backend.complete = complete
    app = env.app(backend, up, shadow_budget_s=30.0)
    _wrap_local_call(app, m)
    gc.callbacks.append(m.gc_cb)
    tick = asyncio.ensure_future(m.ticker())
    c0, p0 = time.thread_time(), time.process_time()
    t0 = time.monotonic()
    resp = await asyncio.wait_for(_post_marked(app, T._first_call(), m), timeout=20.0)
    m.mark("resp")
    elapsed = time.monotonic() - t0
    c1, p1 = time.thread_time(), time.process_time()
    gc.callbacks.remove(m.gc_cb)
    m._stop = True
    await tick
    await asyncio.wait_for(app.state.shadow.drain(), timeout=20.0)
    assert resp.status_code == 200
    _emit("hung", m, t0, dict(measured_ms=round(elapsed * 1000, 2), loop_cpu_ms=round((c1 - c0) * 1000, 2),
                              proc_cpu_ms=round((p1 - p0) * 1000, 2)))


@pytest.mark.timing
async def test_decompose_parallel(env, monkeypatch):
    m = Marks()
    Up = _instrument(m, monkeypatch)

    class Probe(T.Backend):
        async def complete(self, body, timeout_s):
            m.mark("backend")
            return await super().complete(body, timeout_s)

    up = Up(delay=0.4)
    gc.callbacks.append(m.gc_cb)
    tick = asyncio.ensure_future(m.ticker())
    c0, p0 = time.thread_time(), time.process_time()
    t0 = time.monotonic()
    backend = Probe()
    app = env.app(backend, up)
    m.mark("app_built")
    _wrap_local_call(app, m)
    up.hold_for = app.state.shadow
    resp = await _post_marked(app, T._first_call(), m)
    m.mark("resp")
    c1, p1 = time.thread_time(), time.process_time()
    gc.callbacks.remove(m.gc_cb)
    m._stop = True
    await tick
    await app.state.shadow.drain()
    assert resp.status_code == 200
    measured = m.t["backend"] - t0
    _emit("parallel", m, t0, dict(measured_ms=round(measured * 1000, 2), loop_cpu_ms=round((c1 - c0) * 1000, 2),
                                  proc_cpu_ms=round((p1 - p0) * 1000, 2)))
