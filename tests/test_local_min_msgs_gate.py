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
    await _post(app, _next_turn(base, {"content": [{"type": "text", "text": "x"}]}))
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


# ── consecutive refusals: no pin (local or Claude), no failure counters, a later eligible step is served ──────


@pytest.mark.parametrize("scope", ["pinfix", "turn", "legacy"])
@pytest.mark.parametrize("gate", ["model_skip", "min_msgs"])
async def test_many_consecutive_refusals_never_pin_or_count_and_a_later_step_is_served(env, monkeypatch, scope, gate):
    for name in ("LLM_ROUTER_PINFIX", "LLM_ROUTER_PIN_SCOPE", "LLM_ROUTER_PINFIX_K", "LLM_ROUTER_PINFIX_MAX_FALLBACKS",
                 "LLM_ROUTER_PIN_TURN_MAX_FALLBACKS"):
        monkeypatch.delenv(name, raising=False)
    if scope == "pinfix":
        monkeypatch.setenv("LLM_ROUTER_PINFIX", "on")
        monkeypatch.setenv("LLM_ROUTER_PINFIX_K", "1")  # one counted failure would pin
        monkeypatch.setenv("LLM_ROUTER_PINFIX_MAX_FALLBACKS", "1")
    elif scope == "turn":
        monkeypatch.setenv("LLM_ROUTER_PIN_SCOPE", "turn")
        monkeypatch.setenv("LLM_ROUTER_PIN_TURN_MAX_FALLBACKS", "1")  # one counted fallback would pin for good
    base = _first_call()
    if gate == "model_skip":
        backend, app = _skip_app(env, monkeypatch, "opus")
        refused, eligible = _with_model(base, "claude-opus-5-5"), _with_model(base, "claude-sonnet-5-5")
    else:
        backend, app = _app(env, monkeypatch, _n_msgs(base) + 1)
        refused, eligible = base, _next_turn(base, {"content": [{"type": "text", "text": "x"}]})
    n = 12
    for _ in range(n):
        await _post(app, refused)
    rows = env.rows()
    assert len(rows) == n and len(backend.calls) == 0
    for r in rows:
        assert (r["decision"], r["reason"], r["pin_skipped"]) == ("fallback", gate, gate)
        assert r["local_mode"].get("pin") != "local"  # it went to Claude: the ledger must not say local
        assert "pin_change" not in r["local_mode"] and "pin_scope" not in r["local_mode"]
        assert "pinfix_cause" not in r["local_mode"]
    await _post(app, eligible)
    last = env.rows()[-1]
    assert last["decision"] == "served" and len(backend.calls) == 1  # never pinned to Claude


async def test_refused_first_step_row_does_not_record_pin_local(env, monkeypatch):
    base = _first_call()
    backend, app = _app(env, monkeypatch, _n_msgs(base) + 1)
    await _post(app, base)
    row = env.rows()[0]
    assert row["reason"] == "min_msgs" and row["local_mode"].get("pin") is None


def _grow(body, i):
    """The same conversation one step later: a (refused, so Claude-answered) assistant text and a new user turn."""
    body = dict(body, messages=list(body["messages"]) + [
        {"role": "assistant", "content": [{"type": "text", "text": f"a{i}"}]},
        {"role": "user", "content": [{"type": "text", "text": f"u{i}"}]}])
    return body


@pytest.mark.parametrize("scope", ["pinfix", "turn", "legacy"])
@pytest.mark.parametrize("gate", ["model_skip", "min_msgs"])
async def test_refused_growing_conversation_never_pins_or_reads_started_elsewhere(env, monkeypatch, scope, gate):
    for name in ("LLM_ROUTER_PINFIX", "LLM_ROUTER_PIN_SCOPE"):
        monkeypatch.delenv(name, raising=False)
    if scope == "pinfix":
        monkeypatch.setenv("LLM_ROUTER_PINFIX", "on")
    elif scope == "turn":
        monkeypatch.setenv("LLM_ROUTER_PIN_SCOPE", "turn")
    base = _first_call()
    n = 8
    steps = [base]
    for i in range(1, n):
        steps.append(_grow(steps[-1], i))
    if gate == "model_skip":
        backend, app = _skip_app(env, monkeypatch, "opus")
        sent, eligible = [_with_model(b, "claude-opus-5-5") for b in steps], _with_model(steps[-1], "claude-sonnet-5-5")
    else:
        backend, app = _app(env, monkeypatch, _n_msgs(steps[-1]) + 1)  # above the final length: every step refused
        sent, eligible = steps, None
    for b in sent:
        await _post(app, b)
    rows = env.rows()
    assert len(rows) == n and len(backend.calls) == 0
    for r in rows:
        assert (r["decision"], r["reason"]) == ("fallback", gate)
        assert r["local_mode"].get("pin") != "local" and r["local_mode"].get("pin") != "claude"
        assert "pin_change" not in r["local_mode"] and r["pin_skipped"] == gate
    if eligible is None:
        monkeypatch.setenv("LLM_ROUTER_LOCAL_MIN_MSGS", str(_n_msgs(steps[-1])))
        eligible = steps[-1]
    await _post(app, eligible)
    assert env.rows()[-1]["decision"] == "served" and len(backend.calls) == 1
