"""LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS: cache-aware admission against the ONE prefix the runner holds (the last
request dispatched to it), checked by the backend while it holds the queue slot. Fakes only: no runner, no network."""

from __future__ import annotations

import asyncio
import copy
import json
import types

import pytest

from llm_router.proxy import prefill_gate as pg
from tests import test_p13_backend_queue as Q
from tests import test_proxy_local_mode as T

_call, _first_call, _next_turn, _ollama, _post = T._call, T._first_call, T._next_turn, T._ollama, T._post
env = T.env
_overrides_readable = T._overrides_readable
URL = Q.URL


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", raising=False)
    monkeypatch.delenv("LLM_ROUTER_LOCAL_QUEUE", raising=False)
    monkeypatch.setattr(pg, "_RUNNERS", {})
    monkeypatch.setattr(pg, "IDLE_S", 180.0)


def _payload(system="sys", tools=None, msgs=()):
    out = [{"role": "system", "content": system}] + [{"role": "user", "content": m} for m in msgs]
    return {"model": "m", "tools": tools or [{"type": "function", "function": {"name": "t", "description": "d" * 400}}],
            "messages": out}


# ── fingerprint and resident math (unit) ───────────────────────────────────────────────────────────────────────


def test_fingerprint_is_exact_not_normalised():
    a = pg.fingerprint_payload(_payload(system="x-anthropic-billing-header: cch=a;\nhello", msgs=["q" * 400]))
    b = pg.fingerprint_payload(_payload(system="x-anthropic-billing-header: cch=b;\nhello", msgs=["q" * 400]))
    assert a[0][:2] == b[0][:2] and a[0][2] != b[0][2]          # head and tools equal, system message differs: not normalised


def test_resident_common_prefix_and_refusal_leaves_it_untouched():
    st = pg.runner(URL)
    a = _payload(msgs=["a" * 4000])
    tk = st.enter()
    st.dispatch(tk, a, 10)                                              # empty runner: admitted, resident = a
    st.exit(tk, now=0.0)
    assert st.resident == pg.fingerprint_payload(a)
    grown = _payload(msgs=["a" * 4000, "tail" * 20])
    tk = st.enter()
    f = st.dispatch(tk, grown, 500, now=1.0)                            # same conversation: only the tail is uncached
    assert f["prefill_est"] < 100 and f["prefill_total_est"] > 1000
    st.exit(tk, now=1.0)
    before = st.resident
    tk = st.enter()
    with pytest.raises(pg.PrefillRefused) as ei:
        st.dispatch(tk, _payload(msgs=["b" * 4000]), 500, now=2.0)
    st.exit(tk, now=2.0)
    assert ei.value.fields["prefill_est"] > 500 and st.resident == before and not tk.dispatched


def test_model_or_window_change_reads_as_fully_uncached():
    st = pg.runner(URL)
    base = dict(_payload(msgs=["a" * 4000]), options={"num_ctx": 8192})
    tk = st.enter()
    st.dispatch(tk, base, 10)
    st.exit(tk, now=0.0)
    for changed in (dict(base, model="other"), dict(base, options={"num_ctx": 4096})):
        tk = st.enter()
        with pytest.raises(pg.PrefillRefused) as ei:
            st.dispatch(tk, changed, 500, now=1.0)
        st.exit(tk, now=1.0)
        assert ei.value.fields["prefill_est"] == ei.value.fields["prefill_total_est"]


def test_limit_zero_still_records_the_prefix_and_marks_the_dispatch():
    st = pg.runner(URL)
    tk = st.enter()
    assert st.dispatch(tk, _payload(msgs=["a" * 4000]), 0) is None          # no ledger fields: admission is off
    assert st.resident[0] == pg.fingerprint_payload(_payload(msgs=["a" * 4000]))[0] and tk.dispatched
    st.exit(tk, now=5.0)
    assert st.last_done == 5.0


def test_another_model_with_admission_off_evicts_a_flagged_models_prefix(monkeypatch):
    """qwen4 step, then model X (gate off) dispatches on the same runner, then a large qwen4 step: refused."""
    async def run():
        flagged = lambda c: Q._backend(c)  # noqa: E731
        other = Q._backend(CapClient())
        other.model = "other:1b"                                          # no default threshold: admission off
        monkeypatch.setattr(pg, "SLOW_PREFILL", frozenset({"qwen3-coder:30b"}))   # the test backend's model is "flagged"
        await flagged(CapClient()).complete(_body("a " * 30000), 30.0)
        assert pg.max_prefill_tokens(other.model) == 0
        await other.complete(_body("x " * 30000), 30.0)                    # evicts a's prefix, gate off for this model
        with pytest.raises(pg.PrefillRefused):
            await flagged(CapClient()).complete(_body("a " * 30000, "next"), 30.0)

    asyncio.run(run())


def test_aliases_of_one_runner_share_state():
    assert pg.runner("http://localhost:11434") is pg.runner("http://127.0.0.1:11434")
    assert pg.runner("http://localhost:11434") is not pg.runner("http://localhost:11435")


def test_background_dispatch_records_but_never_refuses():
    st = pg.runner(URL)
    tk = st.enter()
    st.dispatch(tk, _payload(msgs=["a" * 4000]), 10, now=0.0)
    st.exit(tk, now=0.0)
    tk = st.enter()
    assert st.dispatch(tk, _payload(msgs=["b" * 4000]), 10, refuse=False, now=1.0)["prefill_est"] > 10
    assert st.resident == pg.fingerprint_payload(_payload(msgs=["b" * 4000]))


def test_startup_two_requests_in_flight_only_one_goes_cold():
    st = pg.runner(URL)
    first, second = st.enter(), st.enter()                              # both queued before the runner has a prefix
    with pytest.raises(pg.PrefillRefused):
        st.dispatch(first, _payload(msgs=["a" * 4000]), 500, now=0.0)   # a request is queued behind it: not idle
    st.exit(first, now=0.0)
    assert st.last_done is None                                         # the refusal moved no idle clock
    assert st.dispatch(second, _payload(msgs=["b" * 4000]), 500, now=0.0)["prefill_est"] > 500   # now alone: admitted
    st.exit(second, now=0.0)


def test_refusals_do_not_move_the_idle_clock_so_a_cold_request_is_eventually_admitted(monkeypatch):
    """Through the real backend, refusal and exit lifecycle, on a fake clock."""
    _limit(monkeypatch, 500)
    clock = [1000.0]
    monkeypatch.setattr(pg, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))

    async def go(text, at):
        clock[0] = at
        c = CapClient()
        try:
            await _be(c).complete(_body(text * 3000), 30.0)
        except pg.PrefillRefused:
            return "refused", c
        return "sent", c

    async def run():
        assert (await go("a ", 1000.0))[0] == "sent"                    # startup: admitted, runner works until t=1000
        for dt in (60.0, 120.0, pg.IDLE_S - 1):                         # cold requests, spaced under IDLE_S apart
            assert (await go("b ", 1000.0 + dt))[0] == "refused"
        assert pg.runner(URL).last_done == 1000.0                       # refusals never moved it
        verdict, c = await go("b ", 1000.0 + pg.IDLE_S)                 # IDLE_S since the runner last worked
        assert verdict == "sent" and len(c.payloads) == 1

    asyncio.run(run())


@pytest.mark.parametrize("raw,model,want", [
    (None, "other:1b", 0), (None, "ollama/other:1b", 0), ("", "other:1b", 0), ("0", "other:1b", 0),
    ("junk", "other:1b", 0), ("-4", "other:1b", 0), ("5000", "other:1b", 5000),
    (None, "qwen4:latest", 15000), (None, "ollama/qwen4:latest", 15000), (None, "qwen4", 15000),
    (None, "qwen4:7b", 0), ("0", "qwen4:latest", 0), ("5000", "qwen4:latest", 5000), (None, None, 0)])
def test_threshold_defaults(monkeypatch, raw, model, want):
    if raw is not None:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", raw)
    assert pg.max_prefill_tokens(model) == want


# ── through the real OllamaBackend.complete ────────────────────────────────────────────────────────────────────


def _body(*texts, system=None):
    b = {"model": "m", "max_tokens": 50, "messages": [{"role": "user", "content": t} for t in texts]}
    if system:
        b["system"] = system
    return b


class CapClient(Q.FakeClient):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.payloads = []

    def stream(self, method, url, json=None, timeout=None):  # noqa: A002
        self.payloads.append(json)
        return super().stream(method, url, json=json, timeout=timeout)


def _be(client):
    return Q._backend(client)


def _limit(monkeypatch, n):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", str(n))


def test_resident_fingerprint_equals_the_exact_payload_sent_billing_header_included(monkeypatch):
    _limit(monkeypatch, 100000)
    c = CapClient()
    body = _body("hello " * 300, system="x-anthropic-billing-header: cch=zzz;\nYou are an agent.")
    asyncio.run(_be(c).complete(body, 30.0))
    (sent,) = c.payloads
    assert "x-anthropic-billing-header: cch=zzz" in json.dumps(sent)
    assert pg.runner(URL).resident == pg.fingerprint_payload(sent)


def test_flag_off_adds_no_ledger_fields_but_tracks_the_prefix(monkeypatch):
    c = CapClient()
    _m, _e, usage = asyncio.run(_be(c).complete(_body("hello " * 300), 30.0))
    assert "prefill" not in usage and pg.runner(URL).resident is not None


def test_failed_dispatch_still_updates_the_resident_fingerprint(monkeypatch):
    _limit(monkeypatch, 100000)
    c = CapClient(fail=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        asyncio.run(_be(c).complete(_body("hello " * 300), 30.0))
    (sent,) = c.payloads
    assert pg.runner(URL).resident == pg.fingerprint_payload(sent)
    assert pg.runner(URL).inflight == 0


def _queue_on(monkeypatch, tmp_path):
    for k, v in (("HOME", tmp_path / "h"), ("LLM_ROUTER_LOCAL_GATE_DIR", tmp_path / "gate"),
                 ("LLM_ROUTER_LOCAL_SLOTS", "1"), ("LLM_ROUTER_LOCAL_QUEUE", "1")):
        monkeypatch.setenv(k, str(v))
    from llm_router.toolkit import local_gate as g

    g._FS_CACHE.clear()
    monkeypatch.setattr(g, "_fstype_for", lambda p: "apfs")
    return g


def test_queued_second_request_is_checked_after_it_acquires_the_slot_against_the_first(monkeypatch, tmp_path):
    g = _queue_on(monkeypatch, tmp_path)
    _limit(monkeypatch, 500)

    async def run():
        hold = asyncio.Event()
        ca, cb = CapClient(hold=hold), CapClient()
        ta = asyncio.create_task(_be(ca).complete(_body("a " * 3000), 30.0))
        await ca.started.wait()                                          # A holds the only slot, mid-stream
        tb = asyncio.create_task(_be(cb).complete(_body("b " * 3000), 30.0))
        await asyncio.sleep(0.3)
        assert not tb.done() and cb.payloads == []                       # B is queued on the slot, not yet checked
        assert pg.runner(URL).inflight == 2
        a_fp = pg.runner(URL).resident
        hold.set()                                                       # A finishes, releases the slot
        await ta
        with pytest.raises(pg.PrefillRefused) as ei:                     # B acquires it and is judged against A
            await tb
        assert cb.payloads == [] and ei.value.fields["prefill_est"] > 500
        assert pg.runner(URL).resident == a_fp and pg.runner(URL).inflight == 0
        assert not any(a._valid for a in list(g._LIVE.values()))        # the refusal released the slot

    asyncio.run(run())


def test_startup_two_concurrent_requests_through_the_queue_send_exactly_one(monkeypatch, tmp_path):
    _queue_on(monkeypatch, tmp_path)
    _limit(monkeypatch, 500)

    async def run():
        ca, cb = CapClient(), CapClient()
        res = await asyncio.gather(_be(ca).complete(_body("a " * 3000), 30.0),
                                   _be(cb).complete(_body("b " * 3000), 30.0), return_exceptions=True)
        assert len(ca.payloads) + len(cb.payloads) == 1
        assert sum(isinstance(r, pg.PrefillRefused) for r in res) == 1

    asyncio.run(run())


def test_probe_after_a_conversation_makes_its_next_large_step_refused(monkeypatch):
    _limit(monkeypatch, 500)

    async def run():
        a = _body("a " * 3000)
        await _be(CapClient()).complete(a, 30.0)                         # A resident
        before = pg.runner(URL).resident
        ok, _why = await _be(CapClient()).probe(5.0)                     # the health probe sends "ok" to the runner
        assert ok and pg.runner(URL).resident != before
        with pytest.raises(pg.PrefillRefused):                           # A's next step is cold now
            await _be(CapClient()).complete(_body("a " * 3000, "next"), 30.0)

    asyncio.run(run())


def test_warm_up_replaces_the_resident_prefix_too(monkeypatch):
    _limit(monkeypatch, 500)

    async def run():
        await _be(CapClient()).complete(_body("a " * 3000), 30.0)
        await _be(CapClient()).warm_up(5.0)
        with pytest.raises(pg.PrefillRefused):
            await _be(CapClient()).complete(_body("a " * 3000, "next"), 30.0)

    asyncio.run(run())


class PostClient(CapClient):
    """``client.post`` answers like Ollama's non-streamed /api/chat (what the edit protocol's generator uses)."""

    class _R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"role": "assistant", "content": "{}"}, "done": True, "eval_count": 1}

    async def post(self, url, json=None, timeout=None):  # noqa: A002
        self.payloads.append(json)
        return self._R()


def test_edit_protocol_call_between_two_steps_evicts_the_prefix(monkeypatch):
    from llm_router.local_agent.proxy_step import generator_for
    from llm_router.toolkit.adapters import ollama as oa

    monkeypatch.setattr(oa, "ensure_fits", lambda *a, **k: None)
    _limit(monkeypatch, 500)

    async def run():
        await _be(CapClient()).complete(_body("a " * 3000), 30.0)
        gen = generator_for(_be(PostClient()))
        text, _usage = await gen("system", "rewrite this edit", 50, 5.0)    # the edit protocol's own prompt
        assert text == "{}" and pg.runner(URL).inflight == 0
        with pytest.raises(pg.PrefillRefused):
            await _be(CapClient()).complete(_body("a " * 3000, "next"), 30.0)

    asyncio.run(run())


# ── cancellation and timeouts through the real path ────────────────────────────────────────────────────────────


def test_wait_for_expiring_while_queued_leaks_nothing(monkeypatch, tmp_path):
    g = _queue_on(monkeypatch, tmp_path)
    _limit(monkeypatch, 100000)

    async def run():
        hold = asyncio.Event()
        ca, cb = CapClient(hold=hold), CapClient()
        ta = asyncio.create_task(_be(ca).complete(_body("a " * 300), 30.0))
        await ca.started.wait()
        with pytest.raises(asyncio.TimeoutError):                       # B expires while waiting for A's slot
            await asyncio.wait_for(_be(cb).complete(_body("b " * 300), 30.0), timeout=0.3)
        assert cb.payloads == [] and pg.runner(URL).inflight == 1       # only A is in flight now
        hold.set()
        await ta
        st = pg.runner(URL)
        assert st.inflight == 0 and st.last_done is not None
        assert not any(a._valid for a in list(g._LIVE.values()))
        c = CapClient()
        await _be(c).complete(_body("a " * 300, "again"), 30.0)         # the slot is usable
        assert len(c.payloads) == 1

    asyncio.run(run())


def test_wait_for_expiring_mid_stream_after_dispatch_leaks_nothing_and_moves_the_idle_clock(monkeypatch, tmp_path):
    g = _queue_on(monkeypatch, tmp_path)
    _limit(monkeypatch, 100000)

    async def run():
        c = CapClient(hold=asyncio.Event())                              # never released: the stream stalls
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_be(c).complete(_body("a " * 300), 30.0), timeout=0.3)
        st = pg.runner(URL)
        assert len(c.payloads) == 1                                      # it was dispatched
        assert st.inflight == 0 and st.last_done is not None             # and still moved the idle clock
        assert st.resident is not None
        assert not any(a._valid for a in list(g._LIVE.values()))        # the slot was released
        c2 = CapClient()
        await _be(c2).complete(_body("a " * 300, "again"), 30.0)
        assert len(c2.payloads) == 1

    asyncio.run(run())


# ── through the proxy (try_serve) ──────────────────────────────────────────────────────────────────────────────


class VaryingClient(CapClient):
    """A different tool call on every request (a repeated reply would trip the loop guard)."""

    def stream(self, method, url, json=None, timeout=None):  # noqa: A002
        import json as _json

        self.lines = [_json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "Bash", "arguments": {"command": f"echo {len(self.payloads)}"}}}]},
            "done": True, "eval_count": 1, "prompt_eval_count": 10})]
        return super().stream(method, url, json=json, timeout=timeout)


def _conv(base, text):
    b = copy.deepcopy(base)
    b["messages"][0]["content"] = [{"type": "text", "text": text}]
    return b


def _grow(body, i):
    return _next_turn(body, {"content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Bash",
                                          "input": {"command": f"echo {i}"}}]})


def _real_app(env, monkeypatch):
    backend = Q._backend(VaryingClient())
    backend.model = "fake:1"
    return backend, env.app(backend, loop_max_consecutive=100)


async def test_alternating_growing_conversations_each_switch_is_refused(env, monkeypatch):
    base = _first_call()
    a1, b1 = _conv(base, "task alpha " * 400), _conv(base, "task bravo " * 400)
    backend, app = _real_app(env, monkeypatch)
    _limit(monkeypatch, 500)
    monkeypatch.setattr(pg, "IDLE_S", 0.0)                               # runner idle: both conversations start, served
    await _post(app, a1)
    await _post(app, b1)
    assert [r["decision"] for r in env.rows()] == ["served", "served"]
    monkeypatch.setattr(pg, "IDLE_S", 1e9)                               # from here a cold prompt is never "idle"
    a2 = _grow(a1, 2)                                                    # A grows: the runner holds B's prefix now
    await _post(app, a2)
    r = env.rows()[2]
    assert (r["decision"], r["reason"]) == ("fallback", "cache_miss_prefill")
    assert r["prefill_est"] > 500 and r["pin_skipped"] == "cache_miss_prefill"
    assert "pin_change" not in r["local_mode"]                           # a refusal moves no pin
    b2 = _grow(b1, 3)                                                    # B continues on what the runner holds: admitted
    await _post(app, b2)
    assert env.rows()[3]["decision"] == "served" and env.rows()[3]["prefill_est"] <= 500
    await _post(app, a2)                                                 # A again: B just became resident -> refused
    assert env.rows()[4]["reason"] == "cache_miss_prefill"
    assert len(env.up.requests) >= 2                                     # refused steps went upstream


async def test_flag_off_rows_have_no_prefill_fields(env, monkeypatch):
    backend, app = _real_app(env, monkeypatch)
    await _post(app, _first_call())
    row = env.rows()[0]
    assert row["decision"] == "served" and not [k for k in row if k.startswith("prefill")]


def test_a_refusal_does_not_mark_the_classifier_turn_failed(tmp_path, monkeypatch):
    from llm_router.proxy import cls_decide
    from tests.test_proxy_cls_authority import flags
    from tests.test_proxy_cls_decide import Env, FakeClassifier, turn_body
    from tests.test_proxy_pin_per_turn import failing

    class Refusing:
        calls: list = []

        async def complete(self, body, timeout_s, priority="interactive"):
            raise pg.PrefillRefused({"prefill_est": 9, "prefill_max": 1, "prefill_total_est": 9})

    monkeypatch.setenv("LLM_ROUTER_PROXY_R1_GATE", "1")  # as the R1 test this mirrors: sub-agent steps are eligible
    monkeypatch.setenv("LLM_ROUTER_LOCAL_EXEMPT", "none")
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_STICKY", "off")  # as the R1 test: the kill-switch turn is a Claude answer, which with the default keeps the conversation on Claude (test_proxy_claude_sticky.py)
    marks = []
    real = cls_decide.mark_failed
    monkeypatch.setattr(cls_decide, "mark_failed", lambda store, row: (marks.append(1), real(store, row))[1])
    flags(monkeypatch, authority=True)
    monkeypatch.setenv("LLM_ROUTER_PIN_SCOPE", "turn")
    FakeClassifier(monkeypatch, tier="local")

    def sub(b):
        b["tools"] = [t for t in b["tools"] if t["name"] != "Agent"]
        return b

    def real_refusing():
        """A real OllamaBackend (fake HTTP client) whose runner holds another prompt: the gate itself refuses."""
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS", "1")
        st = pg.runner(URL)
        tk = st.enter()
        st.dispatch(tk, _payload(msgs=["other conversation " * 300]), 1)
        st.exit(tk)
        return Q._backend(VaryingClient())

    for name, backend, expect in (("refused", Refusing(), 0), ("real", real_refusing(), 0),
                                  ("failed", failing(), 1)):   # "failed" proves detection
        marks.clear()
        (tmp_path / name).mkdir()
        e = Env(tmp_path / name)
        e.app = e.build(backend)
        e.kill.write_text("x")
        e.post(sub(turn_body(["rename the helper"])))
        e.kill.unlink()
        e.post(sub(turn_body(["rename the helper", "and the other"])))
        flip = e.rows()[-1]
        assert flip["cls_applied"] is True and flip["decision"] == "fallback", flip.get("local_mode")
        assert len(marks) == expect, (name, marks)
        if name != "failed":
            assert flip["reason"] == "cache_miss_prefill" and flip["prefill_est"] > 0
