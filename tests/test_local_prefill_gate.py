"""LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS: cache-aware admission against the ONE prefix the runner holds (the last
request dispatched to it), checked by the backend while it holds the queue slot. Fakes only: no runner, no network."""

from __future__ import annotations

import asyncio
import copy
import json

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
    assert a[0][0] == b[0][0] and a[0][1] != b[0][1]          # tools unit equal, system message differs: not normalised


def test_resident_common_prefix_and_refusal_leaves_it_untouched():
    st = pg.runner(URL)
    a = _payload(msgs=["a" * 4000])
    st.enter()
    st.dispatch(a, 10)                                                  # empty runner: admitted, resident = a
    st.exit(now=0.0)
    assert st.resident == pg.fingerprint_payload(a)
    grown = _payload(msgs=["a" * 4000, "tail" * 20])
    st.enter()
    f = st.dispatch(grown, 500, now=1.0)                               # same conversation: only the tail is uncached
    assert f["prefill_est"] < 100 and f["prefill_total_est"] > 1000
    st.exit(now=1.0)
    other = _payload(msgs=["b" * 4000])
    before = st.resident
    st.enter()
    with pytest.raises(pg.PrefillRefused) as ei:
        st.dispatch(other, 500, now=2.0)
    st.exit(now=2.0)
    assert ei.value.fields["prefill_est"] > 500 and st.resident == before


def test_limit_zero_computes_and_records_nothing():
    st = pg.runner(URL)
    st.enter()
    assert st.dispatch(_payload(msgs=["a" * 4000]), 0) is None and st.resident is None


def test_background_dispatch_records_but_never_refuses():
    st = pg.runner(URL)
    st.enter()
    st.dispatch(_payload(msgs=["a" * 4000]), 10, now=0.0)
    st.exit(now=0.0)
    st.enter()
    assert st.dispatch(_payload(msgs=["b" * 4000]), 10, refuse=False, now=1.0)["prefill_est"] > 10
    assert st.resident == pg.fingerprint_payload(_payload(msgs=["b" * 4000]))


def test_idle_admit_only_when_nothing_else_in_flight_and_idle_time_elapsed():
    st = pg.runner(URL)
    st.enter()
    st.dispatch(_payload(msgs=["a" * 4000]), 10, now=0.0)
    st.exit(now=100.0)
    cold = _payload(msgs=["b" * 4000])
    late = 100.0 + pg.IDLE_S + 1
    st.enter()                                                          # 50 s after the last finish: not idle
    with pytest.raises(pg.PrefillRefused):
        st.dispatch(cold, 500, now=150.0)
    st.inflight = 2                                                     # another request in flight: not idle even if late
    with pytest.raises(pg.PrefillRefused):
        st.dispatch(cold, 500, now=late)
    st.inflight = 1                                                     # alone and idle long enough: admitted
    assert st.dispatch(cold, 500, now=late)["prefill_est"] > 500
    assert st.resident == pg.fingerprint_payload(cold)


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


def test_flag_off_no_fields_no_state(monkeypatch):
    c = CapClient()
    _m, _e, usage = asyncio.run(_be(c).complete(_body("hello " * 300), 30.0))
    assert "prefill" not in usage and pg.runner(URL).resident is None


def test_failed_dispatch_still_updates_the_resident_fingerprint(monkeypatch):
    _limit(monkeypatch, 100000)
    c = CapClient(fail=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        asyncio.run(_be(c).complete(_body("hello " * 300), 30.0))
    (sent,) = c.payloads
    assert pg.runner(URL).resident == pg.fingerprint_payload(sent)
    assert pg.runner(URL).inflight == 0


def test_two_concurrent_large_requests_second_is_checked_against_the_first_after_the_slot(monkeypatch):
    _limit(monkeypatch, 500)

    async def run():
        hold = asyncio.Event()
        ca, cb = CapClient(hold=hold), CapClient()
        ta = asyncio.create_task(_be(ca).complete(_body("a " * 3000), 30.0))
        await ca.started.wait()                                          # A is dispatched and in flight
        with pytest.raises(pg.PrefillRefused) as ei:
            await _be(cb).complete(_body("b " * 3000), 30.0)             # B arrives while A holds the runner
        assert cb.payloads == [] and ei.value.fields["prefill_est"] > 500
        hold.set()
        await ta
        assert pg.runner(URL).inflight == 0

    asyncio.run(run())


def test_refusal_with_the_queue_on_releases_the_slot(monkeypatch, tmp_path):
    for k, v in (("HOME", tmp_path / "h"), ("LLM_ROUTER_LOCAL_GATE_DIR", tmp_path / "gate"),
                 ("LLM_ROUTER_LOCAL_SLOTS", "1"), ("LLM_ROUTER_LOCAL_QUEUE", "1")):
        monkeypatch.setenv(k, str(v))
    from llm_router.toolkit import local_gate as g

    g._FS_CACHE.clear()
    monkeypatch.setattr(g, "_fstype_for", lambda p: "apfs")
    _limit(monkeypatch, 500)

    async def run():
        c0 = CapClient()
        await _be(c0).complete(_body("a " * 3000), 30.0)                 # resident = a, last_done = now
        with pytest.raises(pg.PrefillRefused):
            await _be(CapClient()).complete(_body("b " * 3000), 30.0)
        assert not any(a._valid for a in list(g._LIVE.values()))        # the slot was released before raising
        c2 = CapClient()
        await _be(c2).complete(_body("a " * 3000, "more"), 30.0)        # the slot is usable again; same conversation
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
    marks = []
    real = cls_decide.mark_failed
    monkeypatch.setattr(cls_decide, "mark_failed", lambda store, row: (marks.append(1), real(store, row))[1])
    flags(monkeypatch, authority=True)
    monkeypatch.setenv("LLM_ROUTER_PIN_SCOPE", "turn")
    FakeClassifier(monkeypatch, tier="local")

    def sub(b):
        b["tools"] = [t for t in b["tools"] if t["name"] != "Agent"]
        return b

    for name, backend, expect in (("refused", Refusing(), 0), ("failed", failing(), 1)):   # "failed" proves detection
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
        if name == "refused":
            assert flip["reason"] == "cache_miss_prefill" and flip["prefill_est"] == 9
