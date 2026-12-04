"""LLM_ROUTER_LOCAL_MIN_MSGS: a local run is not STARTED on a request with fewer than N messages (reason
min_msgs, never a pin); mid-run steps are never refused. _ARM splits conversations deterministically into
gated/control. Proxy-level, mocked upstream and backend. Flag off: rows identical to before
(tests/test_proxy_off_golden.py)."""

from __future__ import annotations

import pytest

from llm_router.proxy import loop_guard
from tests import test_proxy_local_mode as T

Backend, _call, _first_call, _next_turn = T.Backend, T._call, T._first_call, T._next_turn
_ollama, _post, _served_blocks = T._ollama, T._post, T._served_blocks
env = T.env
_overrides_readable = T._overrides_readable


def _step(i):
    return _ollama(f"step {i}", [_call("Bash", {"command": f"echo step{i}"})])


def _app(env, monkeypatch, n, arm=None):
    for name, val in (("LLM_ROUTER_LOCAL_MIN_MSGS", n), ("LLM_ROUTER_LOCAL_MIN_MSGS_ARM", arm)):
        if val is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(val))
    backend = Backend(*[_step(i) for i in range(30)])
    return backend, env.app(backend, loop_max_consecutive=100)


def _n_msgs(body):
    return len(body["messages"])


async def test_flag_off_no_field_and_served(env, monkeypatch):
    backend, app = _app(env, monkeypatch, None)
    await _post(app, _first_call())
    rows = env.rows()
    assert rows[0]["decision"] == "served" and "min_msgs_arm" not in rows[0]


async def test_gated_first_step_below_n_is_refused_without_a_pin(env, monkeypatch):
    base = _first_call()
    backend, app = _app(env, monkeypatch, _n_msgs(base) + 1)
    await _post(app, base)
    rows = env.rows()
    assert (rows[0]["decision"], rows[0]["reason"]) == ("fallback", "min_msgs")
    assert rows[0]["min_msgs_arm"] == "gated" and rows[0]["pin_skipped"] == "min_msgs"
    assert "pin_change" not in rows[0]["local_mode"] and len(backend.calls) == 0
    # not pinned: the same conversation, now long enough, is served locally
    r = await _post(app, _next_turn(base, {"content": [{"type": "text", "text": "x"}]}))
    rows = env.rows()
    assert rows[1]["decision"] == "served" and rows[1]["min_msgs_arm"] == "gated"


async def test_at_or_above_n_is_served(env, monkeypatch):
    base = _first_call()
    backend, app = _app(env, monkeypatch, _n_msgs(base))
    await _post(app, base)
    rows = env.rows()
    assert rows[0]["decision"] == "served" and rows[0]["min_msgs_arm"] == "gated" and len(backend.calls) == 1


async def test_mid_run_step_below_n_is_not_refused(env, monkeypatch):
    base = _first_call()
    n = _n_msgs(base)
    backend, app = _app(env, monkeypatch, n)
    r1 = await _post(app, base)
    assert env.rows()[0]["decision"] == "served"
    # raise the floor above anything the run reaches: the next step is mid-run, so the gate is not evaluated
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MIN_MSGS", str(n + 50))
    await _post(app, _next_turn(base, {"content": _served_blocks(r1)}))
    rows = env.rows()
    assert rows[1]["decision"] == "served" and "min_msgs_arm" not in rows[1]


async def test_control_arm_is_served_and_marked(env, monkeypatch):
    base = _first_call()
    backend, app = _app(env, monkeypatch, _n_msgs(base) + 1, arm=0)
    await _post(app, base)
    rows = env.rows()
    assert rows[0]["decision"] == "served" and rows[0]["min_msgs_arm"] == "control"


def test_arm_split_is_deterministic_and_proportional():
    keys = [f"sess:{i:04d}" for i in range(2000)]
    first = [loop_guard.min_msgs_arm_of(k, 0.3) for k in keys]
    assert first == [loop_guard.min_msgs_arm_of(k, 0.3) for k in keys]
    share = first.count("gated") / len(keys)
    assert 0.25 < share < 0.35
    assert all(loop_guard.min_msgs_arm_of(k, 1.0) == "gated" for k in keys)
    assert all(loop_guard.min_msgs_arm_of(k, 0.0) == "control" for k in keys)
    # a larger share only adds conversations to the gated set
    assert all(a == "gated" for a, b in zip(first, [loop_guard.min_msgs_arm_of(k, 0.6) for k in keys]) if a == "gated")


@pytest.mark.parametrize("raw,want", [(None, 0), ("", 0), ("0", 0), ("junk", 0), ("-3", 0), ("1.5", 0), ("20", 20)])
def test_parse(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv("LLM_ROUTER_LOCAL_MIN_MSGS", raising=False)
    else:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MIN_MSGS", raw)
    assert loop_guard.local_min_msgs() == want


@pytest.mark.parametrize("raw,want", [(None, 1.0), ("", 1.0), ("junk", 1.0), ("-0.1", 1.0), ("2", 1.0),
                                      ("nan", 1.0), ("0", 0.0), ("0.25", 0.25)])
def test_parse_arm(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv("LLM_ROUTER_LOCAL_MIN_MSGS_ARM", raising=False)
    else:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MIN_MSGS_ARM", raw)
    assert loop_guard.local_min_msgs_arm() == want


# ── LLM_ROUTER_LOCAL_SKIP_MODELS: coord/l1/RESULT-L1-W1-W2-DECOMP-20261204.md ──────────────────────────────


def _skip_app(env, monkeypatch, skip, min_msgs=None):
    for name, val in (("LLM_ROUTER_LOCAL_SKIP_MODELS", skip), ("LLM_ROUTER_LOCAL_MIN_MSGS", min_msgs)):
        if val is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(val))
    monkeypatch.delenv("LLM_ROUTER_LOCAL_MIN_MSGS_ARM", raising=False)
    backend = Backend(*[_step(i) for i in range(30)])
    return backend, env.app(backend, loop_max_consecutive=100)


def _with_model(body, model):
    body = dict(body)
    body["model"] = model
    return body


async def test_skip_models_off_by_default(env, monkeypatch):
    backend, app = _skip_app(env, monkeypatch, None)
    await _post(app, _with_model(_first_call(), "claude-opus-5-5"))
    assert env.rows()[0]["decision"] == "served"


async def test_skip_opus_first_step_refused_without_a_pin_and_sonnet_unaffected(env, monkeypatch):
    base = _with_model(_first_call(), "claude-opus-5-5")
    backend, app = _skip_app(env, monkeypatch, " OPUS , ")
    await _post(app, base)
    rows = env.rows()
    assert (rows[0]["decision"], rows[0]["reason"]) == ("fallback", "model_skip")
    assert rows[0]["pin_skipped"] == "model_skip" and "pin_change" not in rows[0]["local_mode"]
    assert len(backend.calls) == 0 and "min_msgs_arm" not in rows[0]
    # not pinned: the same conversation on a Sonnet request is served locally
    await _post(app, _with_model(base, "claude-sonnet-5-5"))
    assert env.rows()[1]["decision"] == "served"


async def test_skip_models_mid_run_unaffected(env, monkeypatch):
    base = _with_model(_first_call(), "claude-sonnet-5-5")
    backend, app = _skip_app(env, monkeypatch, "sonnet")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_SKIP_MODELS", "none-matches")
    r1 = await _post(app, base)
    assert env.rows()[0]["decision"] == "served"
    monkeypatch.setenv("LLM_ROUTER_LOCAL_SKIP_MODELS", "sonnet")  # now matches, but the run is under way
    await _post(app, _next_turn(base, {"content": _served_blocks(r1)}))
    assert env.rows()[1]["decision"] == "served"


async def test_both_flags_either_refusal_applies_and_arm_is_recorded(env, monkeypatch):
    base = _first_call()
    backend, app = _skip_app(env, monkeypatch, "opus", min_msgs=_n_msgs(base))  # min_msgs satisfied
    await _post(app, _with_model(base, "claude-opus-5-5"))
    row = env.rows()[0]
    assert row["reason"] == "model_skip" and row["min_msgs_arm"] == "gated"
    backend, app = _skip_app(env, monkeypatch, "opus", min_msgs=_n_msgs(base) + 1)  # both would refuse
    await _post(app, _with_model(base, "claude-sonnet-5-5"))
    assert env.rows()[1]["reason"] == "min_msgs"


@pytest.mark.parametrize("raw,want", [(None, ()), ("", ()), ("  ", ()), (",,", ()), ("opus", ("opus",)),
                                      (" Opus, HAIKU ,", ("opus", "haiku"))])
def test_parse_skip_models(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv("LLM_ROUTER_LOCAL_SKIP_MODELS", raising=False)
    else:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_SKIP_MODELS", raw)
    assert loop_guard.local_skip_models() == want


def test_model_skipped_handles_non_strings():
    assert not loop_guard.model_skipped(None, ("opus",)) and not loop_guard.model_skipped(5, ("opus",))
    assert loop_guard.model_skipped("Claude-OPUS-5", ("opus",)) and not loop_guard.model_skipped("x", ())
