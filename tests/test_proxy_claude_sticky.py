"""SAVEFIX-A3 (LLM_ROUTER_CLAUDE_STICKY, default on): once Claude has answered a step of a sub-agent conversation,
no later step of it is served locally (reason ``claude_answered``). One test per path that used to hand such a
conversation back to local, run under the live flags (PINFIX=on, K=1, CAP_NO_PIN=1, LOCAL_EXEMPT=main,coordinator).
Proxy-level, mocked upstream and backend."""

from __future__ import annotations

import pytest

from llm_router.proxy import local_mode
from llm_router.toolkit.local_gate import LocalQueueBusy, LocalQueueTimeout
from tests import test_proxy_local_mode as T

_call, _ollama, _post, _served_blocks, _next_turn = T._call, T._ollama, T._post, T._served_blocks, T._next_turn
# the harness fixtures, reused as-is (assignment, not import, so pytest finds them here)
env = T.env
_overrides_readable = T._overrides_readable

CLAUDE_ANSWERED = "claude_answered"  # the ledger reason, spelled out so the unfixed run fails on behaviour
SUBAGENT_SYSTEM = {"type": "text", "text": "You are an agent for Claude Code, Anthropic's official CLI for Claude."}


@pytest.fixture(autouse=True)
def live_flags(monkeypatch):
    for name in ("LLM_ROUTER_CLAUDE_STICKY", "LLM_ROUTER_PIN_SCOPE", "LLM_ROUTER_LOCAL_MAX_BLOCKS",
                 "LLM_ROUTER_UNDERCAP_UNPIN", "LLM_ROUTER_UNPIN", "LLM_ROUTER_CLASSIFIER_AUTHORITY",
                 "LLM_ROUTER_LOCAL_MAIN_MAX_STEPS", "LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_ROUTER_PINFIX", "on")
    monkeypatch.setenv("LLM_ROUTER_PINFIX_K", "1")
    monkeypatch.setenv("LLM_ROUTER_LOOP_GUARD_CAP_NO_PIN", "1")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_EXEMPT", "main,coordinator")


def _subagent_first() -> dict:
    """A sub-agent's first call: no Agent launcher, the system-prompt marker Claude Code gives every spawned agent."""
    body = T._req()
    body["messages"] = body["messages"][:2]
    body["system"] = list(body["system"]) + [SUBAGENT_SYSTEM]
    return body


def _bash(i):
    return _ollama("", [_call("Bash", {"command": f"echo step{i}"})])


class SeqBackend:
    """Reply ``i`` of ``script`` answers call ``i``: an exception instance is raised, anything else is served."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def complete(self, body, timeout_s):
        self.calls.append(body)
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(item, BaseException):
            raise item
        m, err = T.from_ollama(item, body)
        return m, err, {"prompt_tokens": 10, "output_tokens": 2}


async def _drive(app, n, base=None, before=None):
    """n requests of one conversation; ``before(i)`` runs before request ``i``. A Claude step (the stub upstream
    returns no blocks) keeps the last local message as history, so the conversation key never changes."""
    base = base or _subagent_first()
    prev = None
    for i in range(n):
        if before is not None:
            before(i)
        r = await _post(app, base if prev is None else _next_turn(base, prev))
        assert r.status_code == 200
        blocks = _served_blocks(r)
        prev = {"content": blocks} if blocks else prev


def _assert_sticky(rows, handoff_reason):
    """The first non-served row is the hand-off; every later row stays on Claude with reason claude_answered."""
    first = next(i for i, r in enumerate(rows) if r["decision"] != "served")
    assert rows[first]["reason"] == handoff_reason
    assert all(r["decision"] == "served" for r in rows[:first])
    later = rows[first + 1:]
    assert later, "the conversation must continue after the hand-off"
    # behaviour first: after Claude answered, no step of the conversation is served locally again
    assert [r["decision"] for r in later] == ["forwarded"] * len(later)
    assert [r["reason"] for r in later] == [CLAUDE_ANSWERED] * len(later)
    assert all(r["egress"] is True for r in later)
    return first


async def test_cap_trip_under_pinfix_keeps_the_conversation_on_claude(env):
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=2)
    await _drive(app, 5)
    rows = env.rows()
    first = _assert_sticky(rows, "loop_guard")
    assert first == 2 and "pin_change" not in rows[2]["local_mode"]  # PINFIX: a cap trip is not a failure
    assert len(backend.calls) == 2


async def test_block_cap_hand_off_keeps_the_conversation_on_claude(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_BLOCKS", "5")
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=100)
    await _drive(app, 5)
    rows = env.rows()
    first = _assert_sticky(rows, "cache_block_cap")
    assert rows[first]["pin_skipped"] == "cache_block_cap"


async def test_local_busy_hand_off_keeps_the_conversation_on_claude(env):
    backend = SeqBackend(_bash(0), LocalQueueBusy("slot held"), _bash(2), _bash(3))
    app = env.app(backend)
    await _drive(app, 4)
    rows = env.rows()
    first = _assert_sticky(rows, "local_busy")
    assert first == 1 and rows[1]["pin_skipped"] == "local_busy"
    assert len(backend.calls) == 2


async def test_queue_timeout_hand_off_keeps_the_conversation_on_claude(env):
    backend = SeqBackend(_bash(0), LocalQueueTimeout("deadline passed"), _bash(2), _bash(3))
    app = env.app(backend)
    await _drive(app, 4)
    rows = env.rows()
    first = _assert_sticky(rows, "local_queue_timeout")
    assert first == 1
    assert len(backend.calls) == 2


async def test_prompt_over_cap_pin_is_not_released_under_the_cap(env, monkeypatch):
    real_cap = local_mode.PROMPT_CAP_TOKENS

    def cap_for(i):  # request 1 is over a lowered cap; the cap is back for the rest
        monkeypatch.setattr(local_mode, "PROMPT_CAP_TOKENS", 10 if i == 1 else real_cap)

    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend)
    await _drive(app, 4, before=cap_for)
    rows = env.rows()
    _assert_sticky(rows, "prompt_over_cap")
    assert rows[1]["local_mode"]["pin_change"] == "local->claude"
    assert all("unpin" not in r["local_mode"] for r in rows)
    assert len(backend.calls) == 1


async def test_r1_reject_hand_off_keeps_the_conversation_on_claude(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_PROXY_R1_GATE", "1")
    backend = SeqBackend(_bash(0), _ollama("prose only"), _bash(2), _bash(3))
    app = env.app(backend)
    await _drive(app, 4)
    rows = env.rows()
    first = _assert_sticky(rows, rows[1]["reason"])
    assert first == 1 and rows[1]["pin_skipped"] == "r1_reject"
    assert len(backend.calls) == 2


async def test_cold_start_is_served_locally_until_claude_answers(env):
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=100)
    await _drive(app, 4)
    rows = env.rows()
    assert [r["decision"] for r in rows] == ["served"] * 4
    assert rows[0]["is_first_call"] is True and rows[0]["is_main_thread"] is False
    assert len(backend.calls) == 4


async def test_flag_off_restores_the_return_to_local_after_a_cap_trip(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_STICKY", "off")
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=2)
    await _drive(app, 5)
    rows = env.rows()
    assert [r["decision"] for r in rows] == ["served", "served", "fallback", "served", "served"]
    assert not any(r.get("reason") == CLAUDE_ANSWERED for r in rows)
    assert len(backend.calls) == 4


async def test_exempt_main_thread_rows_are_unchanged(env):
    backend = SeqBackend(_bash(0))
    app = env.app(backend)
    await _drive(app, 3, base=T._first_call())  # holds the Agent launcher: the main thread
    rows = env.rows()
    assert [(r["reason"], r["local_mode"]["detail"]) for r in rows] == [
        ("exempt_session", local_mode.EXEMPT_MAIN)] * 3
    assert backend.calls == []


async def test_a_main_thread_that_is_not_exempt_still_returns_to_local(env, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_EXEMPT", "coordinator")
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=2)
    await _drive(app, 5, base=T._first_call())
    rows = env.rows()
    assert [r["decision"] for r in rows] == ["served", "served", "fallback", "served", "served"]
    assert rows[0]["is_main_thread"] is True


def test_decide_local_refuses_only_what_would_have_been_local():
    body = _subagent_first()
    answered = local_mode.LocalSession(key="k", claude_answered=True)
    assert local_mode.decide_local(body, answered).reason == local_mode.REASON_CLAUDE_ANSWERED
    # an earlier rule keeps its own label
    assert local_mode.decide_local(body, local_mode.LocalSession(
        key="k", claude_answered=True, kill_switch=True)).reason == local_mode.REASON_KILL_SWITCH
    assert local_mode.decide_local(body, local_mode.LocalSession(
        key="k", claude_answered=True, pinned=local_mode.PIN_CLAUDE)).reason == local_mode.REASON_PINNED_CLAUDE
    # the classifier waiver of a soft pin does not re-open local
    assert local_mode.decide_local(body, local_mode.LocalSession(
        key="k", claude_answered=True, pinned=local_mode.PIN_CLAUDE, cls_local=True)).reason == \
        local_mode.REASON_CLAUDE_ANSWERED
    assert local_mode.decide_local(body, local_mode.LocalSession(key="k")).local


@pytest.mark.parametrize("raw,on", [(None, True), ("", True), ("on", True), ("1", True),
                                    ("off", False), ("0", False), ("false", False), ("NO", False)])
def test_flag_parsing(monkeypatch, raw, on):
    if raw is None:
        monkeypatch.delenv("LLM_ROUTER_CLAUDE_STICKY", raising=False)
    else:
        monkeypatch.setenv("LLM_ROUTER_CLAUDE_STICKY", raw)
    assert local_mode.claude_sticky_on() is on


def test_the_mark_is_bounded_and_never_released():
    state = local_mode.LocalModeState(max_pins=2)
    for k in ("a", "b", "c"):
        state.mark_claude_answered(k)
    assert not state.claude_answered("a") and state.claude_answered("b") and state.claude_answered("c")
    state.set_pin("c", local_mode.PIN_CLAUDE, local_mode.REASON_PROMPT_CAP)
    assert state.unpin_over_cap("c", once=False)  # the pin can still be lifted ...
    assert state.claude_answered("c")  # ... the mark stays


async def test_a_thread_of_unknown_kind_is_marked_like_a_sub_agent(env, monkeypatch):
    # is_main_thread null (e.g. the ledger fields failed open): treated as a sub-agent, so a Claude answer marks it
    from llm_router.proxy import server as ps

    real = ps.turn_fields
    monkeypatch.setattr(ps, "turn_fields", lambda body, parent_main=None: dict(
        real(body, parent_main), is_main_thread=None))
    backend = SeqBackend(*[_bash(i) for i in range(10)])
    app = env.app(backend, loop_max_consecutive=2)
    await _drive(app, 5)
    rows = env.rows()
    assert all(r["is_main_thread"] is None for r in rows)
    first = _assert_sticky(rows, "loop_guard")
    assert first == 2 and len(backend.calls) == 2


def test_a_claude_answered_conversation_asks_the_classifier_for_no_verdict(tmp_path, monkeypatch):
    # a soft pin under AUTHORITY=positive (and the shadow) would ask for a verdict; a marked conversation cannot go
    # local, so the classifier call is never spent on it
    from tests.test_proxy_cls_authority import flags
    from tests.test_proxy_cls_decide import Env, FakeClassifier, turn_body

    flags(monkeypatch, shadow=True, authority=True)
    fake = FakeClassifier(monkeypatch, tier="local")

    def sub(b):
        b["tools"] = [t for t in b["tools"] if t["name"] != "Agent"]
        b["system"] = list(b["system"]) + [SUBAGENT_SYSTEM]  # sub-agent evidence: not exempt as a main thread
        return b

    e = Env(tmp_path)
    e.kill.write_text("x")
    e.post(sub(turn_body(["rename the helper"])))  # refused by the kill switch: forwarded to Claude, plain pin
    e.kill.unlink()
    e.post(sub(turn_body(["rename the helper", "and the other"])))
    first, row = e.rows()
    assert first["is_main_thread"] is False and first["decision"] == "forwarded"
    assert row["local_mode"]["reason"] == "pinned_claude" and row["decision"] == "forwarded"
    assert fake.calls == [] and "cls_elig_verdict" not in row
    assert e.backend.calls == []
