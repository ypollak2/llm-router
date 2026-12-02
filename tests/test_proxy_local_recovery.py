"""R3 (16.2.0): the combined-mode proxy re-runs its start-up preflight while local serving is off.

Incident 2026-11-30 15:08Z to 2026-12-02 13:02Z: the proxy starts before the login preload loads the model, the start-up
preflight said "model not resident", and local stayed off for the whole process lifetime (about 2,400 eligible calls
``preflight_refused``). One background task now re-checks every 30 s and clears the refusal on a pass.

No Ollama, no network: the preflight is an injected fake that reads a "resident" flag (the shape of /api/ps), the model a
fake backend, Anthropic a mocked upstream. Helpers are reused from tests/test_proxy_local_with_tiers.py.
"""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest

from llm_router.proxy import ledger
from llm_router.proxy import server as ps
from tests.test_proxy_cls_decide import FakeClassifier, decision_model_on, passing_proxy_lane, turn_body  # noqa: F401
from tests.test_proxy_local_mode import MODEL, Backend, Breaker, _ollama  # noqa: F401
from tests.test_proxy_local_with_tiers import _moderate, _policy_file, clean_overrides, opus  # noqa: F401  (autouse fixtures)
from tests.test_proxy_tiers import Upstream


class FakeServer:
    """The /api/ps of the local Ollama, as the preflight sees it: not resident, then resident."""

    def __init__(self) -> None:
        self.resident = False
        self.probes = 0
        self.gate: threading.Event | None = None   # when set, a probe blocks on it (a slow /api/ps)
        self.lock = threading.Lock()

    def preflight(self, cfg) -> list[str]:
        with self.lock:
            self.probes += 1
        if self.gate is not None:
            self.gate.wait(10)
        return [] if self.resident else ["model not resident with a known context: not resident"]


class App:
    def __init__(self, tmp_path, server: FakeServer, *, interval=0.05, combined=True):
        self.up = Upstream()
        self.backend = Backend(_ollama("done"))
        self.ledger = tmp_path / "proxy_calls.jsonl"
        kw = dict(steps=frozenset(), upstream="http://127.0.0.1:9", ledger_path=self.ledger,
                  kill_switch=tmp_path / "kill", tiers=ps.TIERS_CONVERSATION, tier_policy=_policy_file(tmp_path),
                  model=MODEL, trim="none", serve="local-agent", hedge_s=None, warm_up=False,
                  local_with_tiers=combined, local_disabled="model not resident")
        self.cfg = ps.ProxyConfig(**kw)
        self.app = ps.build_app(
            self.cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(self.up)),
            backend_factory=lambda m: self.backend, breaker_fn=Breaker(),
            local_preflight=server.preflight, local_recover_interval_s=interval)

    async def post(self, body):
        headers = {"authorization": "Bearer sk-ant-oat01-" + "Zq9" * 20, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://127.0.0.1:8787") as c:
            return await c.post("/v1/messages?beta=true", content=json.dumps(body), headers=headers)

    def rows(self):
        return ledger.read_rows(self.ledger)


@pytest.fixture()
def eligible(monkeypatch):
    decision_model_on(monkeypatch)
    passing_proxy_lane(monkeypatch)
    FakeClassifier(monkeypatch, tier="haiku")


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.timing   # asserts probe counts after fixed sleeps (sleep ordering)
def test_a_model_that_appears_later_is_served_local_and_one_line_is_logged(tmp_path, eligible, capsys):
    server = FakeServer()
    a = App(tmp_path, server)

    async def go():
        async with a.app.router.lifespan_context(a.app):
            first = await a.post(opus(turn_body(["rename the helper"])))
            await asyncio.sleep(0.2)              # several ticks: still not resident, still off
            assert a.cfg.local_disabled and server.probes >= 2
            server.resident = True
            for _ in range(100):
                await asyncio.sleep(0.05)
                if not a.cfg.local_disabled:
                    break
            later = await a.post(opus(turn_body(["rename the helper again"])))
            return first, later

    first, later = _run(go())
    assert first.status_code == 200 and later.status_code == 200
    rows = a.rows()
    assert rows[0]["reason"] == "preflight_refused" and rows[0]["decision"] == ledger.DECISION_FORWARDED
    assert rows[1]["decision"] == ledger.DECISION_SERVED and rows[1]["serve_mode"] == "local-agent"
    assert len(a.backend.calls) == 1 and len(a.up.requests) == 1       # the first call went to Claude, the later one local
    err = capsys.readouterr().err
    assert err.count("llm-router proxy: local-agent ENABLED after ") == 1 and "(preflight passed)" in err
    assert a.cfg.local_disabled is None


def test_the_loop_stops_probing_after_a_pass(tmp_path, eligible):
    server = FakeServer()
    server.resident = True
    a = App(tmp_path, server)

    async def go():
        async with a.app.router.lifespan_context(a.app):
            await asyncio.sleep(0.3)

    _run(go())
    assert server.probes == 1


def test_concurrent_requests_make_one_probe_not_one_each(tmp_path, eligible):
    server = FakeServer()
    a = App(tmp_path, server, interval=60.0)       # the interval never elapses during the test

    async def go():
        async with a.app.router.lifespan_context(a.app):
            rs = await asyncio.gather(*[a.post(opus(turn_body([f"task {i}"]))) for i in range(8)])
            return [r.status_code for r in rs]

    assert _run(go()) == [200] * 8
    assert server.probes == 0                       # requests never probe; the task's first tick is 60 s away
    assert all(r["reason"] == "preflight_refused" for r in a.rows()) and len(a.rows()) == 8


@pytest.mark.timing
def test_requests_during_the_interval_window_cause_exactly_one_probe(tmp_path, eligible):
    """Probes follow the clock, not the requests: at most one per elapsed interval, however many calls arrive.

    CI 2026-12-02 (main 327149d6, Linux 3.13, xdist): the 6 posts took over 0.15 s, so the fixed 0.45 s wait reached
    the second tick and the old ``probes == 1`` saw 2. The bound below is measured from the run's own clock.
    """
    import time

    server = FakeServer()
    interval = 0.3
    a = App(tmp_path, server, interval=interval)
    took = {}

    async def go():
        async with a.app.router.lifespan_context(a.app):
            t0 = time.monotonic()
            await asyncio.gather(*[a.post(opus(turn_body([f"task {i}"]))) for i in range(6)])
            for _ in range(100):                    # wait for the first tick
                if server.probes:
                    break
                await asyncio.sleep(0.05)
            took["s"] = time.monotonic() - t0
        took["probes"] = server.probes

    _run(go())
    # every tick sleeps a full interval first, so ticks <= elapsed / interval (+1 for the start-up gap before t0)
    assert 1 <= took["probes"] <= int(took["s"] / interval) + 1   # (no probe per request: see the 60 s test above)


@pytest.mark.timing   # asserts probe counts after fixed sleeps (sleep ordering)
def test_a_slow_probe_does_not_block_a_request(tmp_path, eligible):
    server = FakeServer()
    server.gate = threading.Event()                 # the probe hangs until released (a stalled /api/ps)
    a = App(tmp_path, server, interval=0.05)

    async def go():
        async with a.app.router.lifespan_context(a.app):
            await asyncio.sleep(0.2)                # the probe is now blocked in its worker thread
            assert server.probes == 1
            r = await asyncio.wait_for(a.post(opus(turn_body(["rename the helper"]))), timeout=5)
            server.gate.set()
            return r

    r = _run(go())
    assert r.status_code == 200 and a.rows()[0]["reason"] == "preflight_refused"
    assert server.probes == 1                       # single flight: the blocked probe was never doubled


def test_a_raising_probe_is_a_no_and_the_next_tick_retries(tmp_path, eligible):
    server = FakeServer()
    calls = []

    def flaky(cfg):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("connection refused")
        return []

    a = App(tmp_path, server, interval=0.05)
    a.app = ps.build_app(a.cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(a.up)),
                         backend_factory=lambda m: a.backend, breaker_fn=Breaker(),
                         local_preflight=flaky, local_recover_interval_s=0.05)

    async def go():
        async with a.app.router.lifespan_context(a.app):
            for _ in range(100):
                await asyncio.sleep(0.05)
                if not a.cfg.local_disabled:
                    break

    _run(go())
    assert len(calls) == 2 and a.cfg.local_disabled is None


def test_standalone_local_agent_mode_has_no_recovery_task(tmp_path, eligible):
    """The old tiers-off mode refuses to start on a failed preflight, so it never has a disabled state to recover."""
    server = FakeServer()
    a_cfg = ps.ProxyConfig(steps=frozenset(), upstream="http://127.0.0.1:9", ledger_path=tmp_path / "l.jsonl",
                           kill_switch=tmp_path / "kill2", model=MODEL, trim="none", serve="local-agent",
                           hedge_s=None, warm_up=False, local_disabled="not resident")
    app = ps.build_app(a_cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(Upstream())),
                       backend_factory=lambda m: Backend(_ollama("done")), breaker_fn=Breaker(),
                       local_preflight=server.preflight, local_recover_interval_s=0.02)

    async def go():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.15)

    _run(go())
    assert server.probes == 0   # no --local-with-tiers: no recovery task (this mode refuses to start instead)


def test_a_failed_start_up_preflight_still_reaches_build_app_unchanged():
    """The start-up path (cmd_proxy) is untouched: the refusal is stored on the config exactly as before."""
    import dataclasses

    cfg = ps.ProxyConfig(model=MODEL, trim="none", serve="local-agent", local_with_tiers=True)
    assert dataclasses.replace(cfg, local_disabled="x").local_disabled == "x"


@pytest.mark.timing   # asserts probe counts after fixed sleeps (sleep ordering)
def test_must5_the_kill_switch_keeps_the_refusal_and_the_polling(tmp_path, eligible, capsys):
    server = FakeServer()
    server.resident = True                           # the preflight passes ...
    a = App(tmp_path, server, interval=0.05)
    (tmp_path / "kill").write_text("x")              # ... but the kill switch file exists

    async def go():
        async with a.app.router.lifespan_context(a.app):
            await asyncio.sleep(0.3)
            still = a.cfg.local_disabled
            (tmp_path / "kill").unlink()
            for _ in range(100):
                await asyncio.sleep(0.05)
                if not a.cfg.local_disabled:
                    break
            return still

    still = _run(go())
    assert still and server.probes >= 3              # kept polling while the switch existed
    assert a.cfg.local_disabled is None
    assert capsys.readouterr().err.count("ENABLED") == 1


def test_should_shutdown_cancels_and_awaits_the_recovery_task(tmp_path, eligible):
    server = FakeServer()
    server.gate = threading.Event()
    a = App(tmp_path, server, interval=0.02)

    async def go():
        async with a.app.router.lifespan_context(a.app):
            await asyncio.sleep(0.1)
            server.gate.set()
        return [t for t in asyncio.all_tasks() if "local_recovery_loop" in repr(t) and not t.done()]

    assert _run(go()) == []


@pytest.mark.timing
def test_should_shutdown_with_a_probe_still_running_is_prompt(tmp_path, eligible):
    import time

    server = FakeServer()
    server.gate = threading.Event()                  # the probe is blocked in its worker thread at shutdown
    a = App(tmp_path, server, interval=0.02)
    took = {}

    async def go():
        async with a.app.router.lifespan_context(a.app):
            await asyncio.sleep(0.15)
            assert server.probes == 1
            t = time.monotonic()
        took["exit"] = time.monotonic() - t           # leaving the lifespan must not wait for the probe
        server.gate.set()                             # let the worker thread end so the loop can close

    _run(go())
    assert took["exit"] < 1.0
