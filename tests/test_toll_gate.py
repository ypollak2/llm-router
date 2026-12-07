"""LLM_ROUTER_LOCAL_TOLL_GATE: price a local run's saving against the next Claude call's cache re-write toll at
run start. Pure function, then the proxy wiring for off / shadow / enforce and fail-open. Mocked backend."""

from __future__ import annotations

import pytest

from llm_router import failopen
from llm_router.proxy import ledger, toll_gate
from tests import test_proxy_local_mode as T

Backend, _call, _first_call, _ollama, _post = T.Backend, T._call, T._first_call, T._ollama, T._post
env = T.env
_overrides_readable = T._overrides_readable
MODEL = "claude-sonnet-4-5"


def test_big_prefix_toll_exceeds_saving_skips():
    d, saving, toll, reason = toll_gate.decide(MODEL, 100_000, 2048)
    assert d == "skip" and reason == "toll_exceeds_saving" and toll > saving > 0


def test_tiny_prefix_with_output_saving_covers_toll_runs_local():
    d, saving, toll, reason = toll_gate.decide(MODEL, 100, 100_000)
    assert d == "local" and reason == "saving_covers_toll" and saving > toll


def test_agrees_with_the_ledger_helpers():
    _, saving, toll, _ = toll_gate.decide(MODEL, 50_000, 2048)
    assert saving == ledger._price_tokens(MODEL, cache_read_input_tokens=50_000, output_tokens=2048)
    t, kind = ledger._rewrite_toll({"usage": {"cache_read_input_tokens": 50_000}},
                                   {"requested_model": MODEL, "usage": {"cache_creation_input_tokens": 50_000}})
    assert kind == "miss" and toll == t


def test_miss_probability_scales_the_toll():
    full = toll_gate.decide(MODEL, 100_000, 2048)[2]
    assert toll_gate.decide(MODEL, 100_000, 2048, 0.5)[2] == pytest.approx(full / 2)
    assert toll_gate.decide(MODEL, 100_000, 2048, 0.0)[0] == "local"


@pytest.mark.parametrize("args", [
    (None, 1000, 10), ("", 1000, 10), (MODEL, None, 10), (MODEL, 1000, None), (MODEL, 0, 10),
    (MODEL, -5, 10), (MODEL, True, 10), (MODEL, "1000", 10), ("no-such-model-x", 1000, 10),
])
def test_unknown_inputs_run_local_with_reason_unknown(args):
    assert toll_gate.decide(*args) == ("local", None, None, "unknown")


def test_bad_miss_probability_is_unknown():
    assert toll_gate.decide(MODEL, 1000, 10, 1.5)[3] == "unknown"


@pytest.mark.parametrize("raw,want", [(None, "off"), ("", "off"), ("junk", "off"), ("1", "off"),
                                      ("shadow", "shadow"), (" ENFORCE ", "enforce")])
def test_mode_parse(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(toll_gate.ENV, raising=False)
    else:
        monkeypatch.setenv(toll_gate.ENV, raw)
    assert toll_gate.mode() == want


# ── proxy wiring ─────────────────────────────────────────────────────────────────────────────────────────────


def _app(env, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv(toll_gate.ENV, raising=False)
    else:
        monkeypatch.setenv(toll_gate.ENV, mode)
    backend = Backend(*[_ollama(f"step {i}", [_call("Bash", {"command": f"echo {i}"})]) for i in range(5)])
    return backend, env.app(backend, loop_max_consecutive=100)


def _decide_with(monkeypatch, result):
    calls = []

    def fake(model, prefix, out, miss=1.0):
        calls.append((model, prefix, out))
        return result

    monkeypatch.setattr(toll_gate, "decide", fake)
    return calls


async def test_off_never_calls_the_gate_and_adds_no_key(env, monkeypatch):
    calls = _decide_with(monkeypatch, ("skip", 0.01, 1.0, "toll_exceeds_saving"))
    backend, app = _app(env, monkeypatch, None)
    await _post(app, _first_call())
    row = env.rows()[0]
    assert calls == [] and "toll_gate" not in row and row["decision"] == "served"


async def test_shadow_records_would_skip_and_still_serves(env, monkeypatch):
    calls = _decide_with(monkeypatch, ("skip", 0.01, 1.0, "toll_exceeds_saving"))
    backend, app = _app(env, monkeypatch, "shadow")
    await _post(app, _first_call())
    row = env.rows()[0]
    assert len(calls) == 1 and row["decision"] == "served" and len(backend.calls) == 1
    assert row["toll_gate"] == {"mode": "shadow", "decision": "skip", "saving": 0.01, "toll": 1.0,
                                "reason": "toll_exceeds_saving"}


async def test_enforce_skip_forwards_with_reason_and_no_pin(env, monkeypatch):
    results = iter([("skip", 0.01, 1.0, "toll_exceeds_saving"), ("local", 1.0, 0.01, "saving_covers_toll")])
    monkeypatch.setattr(toll_gate, "decide", lambda *a, **k: next(results))
    backend, app = _app(env, monkeypatch, "enforce")
    await _post(app, _first_call())
    row = env.rows()[0]
    assert (row["decision"], row["reason"]) == ("fallback", "toll_gate")
    assert row["pin_skipped"] == "toll_gate" and len(backend.calls) == 0
    assert row["toll_gate"]["decision"] == "skip" and "pin_change" not in row["local_mode"]
    await _post(app, _first_call())  # nothing was pinned: the next call is served locally
    assert env.rows()[1]["decision"] == "served" and len(backend.calls) == 1


async def test_enforce_local_decision_serves(env, monkeypatch):
    _decide_with(monkeypatch, ("local", 1.0, 0.01, "saving_covers_toll"))
    backend, app = _app(env, monkeypatch, "enforce")
    await _post(app, _first_call())
    row = env.rows()[0]
    assert row["decision"] == "served" and row["toll_gate"]["decision"] == "local"


async def test_shadow_with_real_function_uses_request_facts(env, monkeypatch):
    calls = []
    real = toll_gate.decide
    monkeypatch.setattr(toll_gate, "decide", lambda *a, **k: calls.append(a) or real(*a, **k))
    backend, app = _app(env, monkeypatch, "shadow")
    await _post(app, _first_call())
    assert len(calls) == 1 and calls[0][0] == _first_call()["model"]
    tg = env.rows()[0]["toll_gate"]
    assert tg["reason"] == "cold" and tg["decision"] == "local" and tg["saving"] is not None
    assert tg["toll"] == 0.0


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
async def test_fail_open_serves_and_records_evidence(env, monkeypatch, mode):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(toll_gate, "decide", boom)
    seen = []
    monkeypatch.setattr(failopen, "record", lambda code, exc=None, **k: seen.append((code, type(exc).__name__)))
    backend, app = _app(env, monkeypatch, mode)
    await _post(app, _first_call())
    row = env.rows()[0]
    assert row["decision"] == "served" and "toll_gate" not in row
    assert ("LR-FO-PROXY-TOLL-GATE", "RuntimeError") in seen


def _big(body, chars=70_000):
    body["messages"][0]["content"] = [{"type": "text", "text": "x " * (chars // 2)}]
    return body


async def test_enforce_serves_a_large_first_call_and_skips_a_large_non_first_call(env, monkeypatch):
    monkeypatch.setenv(toll_gate.ENV, "enforce")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAIN_MAX_STEPS", "1")
    app = env.app(Backend(_ollama("done")), loop_max_consecutive=100)
    await _post(app, _big(_first_call()))
    first = env.rows()[0]
    assert first["decision"] == "served" and first["toll_gate"]["reason"] == "cold"
    assert first["toll_gate"]["toll"] == 0.0 and first["toll_gate"]["saving"] > 0
    await _post(app, _big(_req_non_first()))  # main-step cap hands this one to Claude and ends the run
    assert env.rows()[1]["reason"] == "main_step_cap"
    await _post(app, _big(_req_non_first()))
    later = env.rows()[2]
    assert (later["decision"], later["reason"]) == ("fallback", "toll_gate")
    assert later["toll_gate"]["decision"] == "skip" and later["toll_gate"]["toll"] > later["toll_gate"]["saving"]


async def test_forced_local_step_bypasses_the_gate(env, monkeypatch):
    calls = _decide_with(monkeypatch, ("skip", 0.01, 1.0, "toll_exceeds_saving"))
    backend, app = _app(env, monkeypatch, "enforce")
    body = _req_non_first()
    body["messages"][0]["content"] = [{"type": "text", "text": "local: do it"}]
    await _post(app, body)
    row = env.rows()[0]
    assert calls == [] and "toll_gate" not in row
    assert row["decision"] == "served" and row["local_mode"].get("forced") is True


def _req_non_first():
    return T._main_thread(T._req())
