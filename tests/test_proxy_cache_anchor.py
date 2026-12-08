"""LLM_ROUTER_CACHE_ANCHOR: after local steps, the first Claude call of the conversation on the same model gets a
``cache_control`` breakpoint on the block where the last Claude-served request ended (proxy/cache_anchor.py).
Unit tests on the pure decision, then proxy-level runs with a mocked upstream and a fake backend (no Ollama, no
network). Flag off: rows and forwarded bytes identical to before (tests/test_proxy_off_golden.py)."""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from llm_router.proxy import cache_anchor as ca
from tests import test_proxy_local_mode as T

Backend, _call, _first_call, _next_turn = T.Backend, T._call, T._first_call, T._next_turn
_ollama, _post, _served_blocks = T._ollama, T._post, T._served_blocks
env = T.env
_overrides_readable = T._overrides_readable

CC = {"type": "ephemeral", "ttl": "1h"}


# ── helpers ──────────────────────────────────────────────────────────────────


def _msg(role, *texts):
    return {"role": role, "content": [{"type": "text", "text": t} for t in texts]}


def _body(n_msgs, model="claude-opus-5-5", sys_markers=2):
    """A Claude Code-shaped request: system blocks with 1h markers, n messages, the client's marker on the last block."""
    system = [{"type": "text", "text": f"sys {i}", **({"cache_control": dict(CC)} if i < sys_markers else {})}
              for i in range(max(sys_markers, 1))]
    msgs = [_msg("user" if i % 2 == 0 else "assistant", f"m{i}") for i in range(n_msgs)]
    return _client_marks({"model": model, "system": system, "tools": [{"name": "Bash"}], "messages": msgs})


def _client_marks(body):
    """What Claude Code does each turn: the message-level marker moves to the last block of the last message."""
    body = copy.deepcopy(body)
    for m in body["messages"]:
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                b.pop("cache_control", None)
    last = body["messages"][-1]
    if isinstance(last.get("content"), list) and last["content"]:
        last["content"][-1]["cache_control"] = dict(CC)
    return body


def _extend(body, k):
    body = copy.deepcopy(body)
    n = len(body["messages"])
    body["messages"] += [_msg("assistant" if (n + i) % 2 else "user", f"x{n + i}") for i in range(k)]
    return _client_marks(body)


def _committed(tracker, key, body):
    tracker.commit(key, body["model"], ca.decide(tracker.lookup(key, body["model"]), body).mark)


def _anchor_positions(body):
    return [(i, j) for where, i, j in ca._markers(body) if where == "messages"]


# ── flag ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,want", [(None, False), ("", False), ("0", False), ("off", False),
                                      ("1", True), ("on", True), ("TRUE", True)])
def test_flag_parse(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(ca.ENV, raising=False)
    else:
        monkeypatch.setenv(ca.ENV, raw)
    assert ca.enabled() is want


# ── the decision (pure) ──────────────────────────────────────────────────────


def test_no_local_step_since_the_mark_is_not_a_candidate():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    p = ca.decide(t.lookup("k", b["model"]), _extend(b, 30))
    assert p.body is None and p.fields is None


def test_first_call_ever_is_not_a_candidate():
    t = ca.Tracker()
    t.note_local("k")  # no mark yet: nothing to anchor to
    p = ca.decide(t.lookup("k", "claude-opus-5-5"), _body(4))
    assert p.body is None and p.fields is None


def test_after_local_steps_the_old_boundary_is_marked_and_the_client_body_is_untouched():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    before = copy.deepcopy(nxt)
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert nxt == before  # copy-on-write: the client's body is never mutated
    assert p.fields == {"applied": True, "reason": ca.APPLIED, "at_msg": 3, "breakpoints": 3, "blocks_after": 30}
    assert p.body["messages"][3]["content"][-1]["cache_control"] == CC  # ttl copied from the later client marker
    assert _anchor_positions(p.body) == [(3, 0), (33, 0)]
    assert len(ca._markers(p.body)) == 4
    # only the marker differs: same text everywhere, same system and tools
    assert ca.digests(p.body, None)[1] == ca.digests(nxt, None)[1]


def test_without_a_later_marker_the_anchor_is_a_plain_5m_marker():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 6)
    nxt["messages"][-1]["content"][-1].pop("cache_control")
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.body["messages"][3]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_a_changed_prefix_is_not_anchored():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["messages"][1]["content"][0]["text"] = "edited"  # e.g. a client-side compaction rewrote history
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.body is None and p.fields["reason"] == ca.R_PREFIX_CHANGED


def test_a_changed_system_prompt_is_not_anchored():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["system"][0]["text"] = "other"
    assert ca.decide(t.lookup("k", b["model"]), nxt).fields["reason"] == ca.R_PREFIX_CHANGED


def test_a_shorter_history_is_a_changed_prefix():
    t, b = ca.Tracker(), _body(8)
    _committed(t, "k", b)
    t.note_local("k")
    p = ca.decide(t.lookup("k", b["model"]), _body(5))
    assert p.body is None and p.fields["reason"] == ca.R_PREFIX_CHANGED


def test_a_request_with_nothing_after_the_boundary_is_not_extended():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    assert ca.decide(t.lookup("k", b["model"]), b).fields["reason"] == ca.R_NOT_EXTENDED


def test_markers_do_not_change_the_prefix_hash():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["messages"][1]["content"][0]["cache_control"] = dict(CC)  # a client marker on an earlier message
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.fields["applied"] is True


def test_already_marked_boundary_is_left_alone():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["messages"][3]["content"][-1]["cache_control"] = dict(CC)
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.body is None and p.fields["reason"] == ca.R_ALREADY_MARKED


@pytest.mark.parametrize("last", [
    {"type": "thinking", "thinking": "t", "signature": "s"},
    {"type": "redacted_thinking", "data": "x"},
    {"type": "text", "text": ""},
    "a plain string content",
])
def test_unmarkable_boundary_blocks_are_skipped(last):
    t, b = ca.Tracker(), _body(4)
    b["messages"][3]["content"] = last if isinstance(last, str) else [last]
    b = _client_marks(b)
    _committed(t, "k", b)
    t.note_local("k")
    p = ca.decide(t.lookup("k", b["model"]), _extend(b, 30))
    assert p.body is None and p.fields["reason"] == ca.R_UNMARKABLE


def test_four_breakpoints_move_the_oldest_earlier_message_marker():
    t, b = ca.Tracker(), _body(6)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["messages"][1]["content"][0]["cache_control"] = dict(CC)  # 2 system + msg 1 + last = 4
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.fields["reason"] == ca.APPLIED_MOVED and p.fields["breakpoints"] == 4
    assert _anchor_positions(p.body) == [(5, 0), (35, 0)]
    assert len(ca._markers(p.body)) == 4
    assert "cache_control" in nxt["messages"][1]["content"][0]  # the client's body is untouched


def test_four_breakpoints_never_touch_system_or_tools_or_later_markers():
    t, b = ca.Tracker(), _body(6, sys_markers=3)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)  # 3 system + last = 4, no earlier message marker to move
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.body is None and p.fields["reason"] == ca.R_LIMIT


def test_another_model_has_no_entry_to_read():
    t, b = ca.Tracker(), _body(4, model="claude-opus-5-5")
    _committed(t, "k", b)
    t.note_local("k")
    haiku = dict(_extend(b, 30), model="claude-haiku-5-5")  # e.g. a tier rewrite to Haiku after the run
    p = ca.decide(t.lookup("k", haiku["model"]), haiku)
    assert p.body is None and p.fields == {"applied": False, "reason": ca.R_MODEL_CHANGED}
    # the Opus mark is kept: an Opus call later in the same run still reads its entry
    t.commit("k", "claude-haiku-5-5", p.mark)
    assert ca.decide(t.lookup("k", b["model"]), _extend(b, 30)).fields["applied"] is True


def test_marks_are_per_conversation_and_bounded():
    t = ca.Tracker(max_states=2)
    for k in ("a", "b", "c"):
        _committed(t, k, _body(4))
    assert t.lookup("a", "claude-opus-5-5") == (None, False)
    t.note_local("b")
    assert t.lookup("b", "claude-opus-5-5")[0][1] is True and t.lookup("c", "claude-opus-5-5")[0][1] is False


def test_a_new_claude_call_moves_the_boundary_and_clears_the_local_mark():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    t.commit("k", b["model"], p.mark)
    assert ca.decide(t.lookup("k", b["model"]), _extend(nxt, 5)).fields is None  # no local step since
    t.note_local("k")
    p2 = ca.decide(t.lookup("k", b["model"]), _extend(nxt, 5))
    assert p2.fields["at_msg"] == 33 and p2.fields["applied"] is True


# ── proxy level ──────────────────────────────────────────────────────────────


def _step(i):
    return _ollama(f"step {i}", [_call("Bash", {"command": f"echo step{i}"})])


class Upstream:
    """200 for every call; with ``reject_anchor`` a 400 for a body with two or more message-level markers."""

    def __init__(self, reject_anchor=False):
        self.requests, self.reject_anchor = [], reject_anchor

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if self.reject_anchor and len(_anchor_positions(body)) >= 2:
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error",
                                                                       "message": "too many cache_control"}})
        return httpx.Response(200, stream=httpx.ByteStream(b'{"type":"message"}'),
                              headers={"content-type": "application/json"})


def _app(env, monkeypatch, flag, upstream=None):
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MAX_BLOCKS", "14")  # test driver: hands every 5th step to Claude
    if flag:
        monkeypatch.setenv(ca.ENV, "1")
    else:
        monkeypatch.delenv(ca.ENV, raising=False)
    env.up = upstream if upstream is not None else Upstream()
    backend = Backend(*[_step(i) for i in range(40)])
    return env.app(backend, loop_max_consecutive=100)


async def _drive(app, n):
    """A growing conversation: each local reply, or Claude's (a stub tool call), is appended with its tool_result,
    and the client marker moves to the newest block, as Claude Code does."""
    body, sent = _first_call(), []
    for i in range(n):
        body = _client_marks(body) if isinstance(body["messages"][-1].get("content"), list) else body
        sent.append(body)
        r = await _post(app, body)
        assert r.status_code == 200
        blocks = _served_blocks(r)
        msg = {"content": blocks} if blocks else {"content": [
            {"type": "text", "text": f"claude {i}"},
            {"type": "tool_use", "id": f"toolu_claude{i}", "name": "Bash", "input": {"command": "ls"}}]}
        body = _next_turn(body, msg)
    return sent


async def test_flag_off_forwards_the_client_bytes_and_writes_no_field(env, monkeypatch):
    app = _app(env, monkeypatch, flag=False)
    sent = await _drive(app, 10)
    rows = env.rows()
    claude = [r for r in rows if r["decision"] != "served"]
    assert len(claude) == 2 and len(env.up.requests) == 2
    assert all(ca.ROW_KEY not in r and "_anchor_key" not in r for r in rows)
    fwd = [sent[i] for i, r in enumerate(rows) if r["decision"] != "served"]
    assert [json.loads(json.dumps(b)) for b in fwd] == env.up.requests  # unchanged


async def test_flag_on_anchors_the_first_claude_call_after_local_steps(env, monkeypatch):
    app = _app(env, monkeypatch, flag=True)
    sent = await _drive(app, 10)
    rows = env.rows()
    claude_idx = [i for i, r in enumerate(rows) if r["decision"] != "served"]
    assert len(claude_idx) == 2
    first, second = claude_idx
    # the first Claude call has no earlier Claude call to anchor to: no field, client bytes
    assert ca.ROW_KEY not in rows[first]
    n = len(sent[first]["messages"])
    fields = rows[second][ca.ROW_KEY]
    assert fields["applied"] is True and fields["reason"] == ca.APPLIED and fields["at_msg"] == n - 1
    assert fields["blocks_after"] > 14
    up = env.up.requests[1]
    assert up["messages"][n - 1]["content"][-1]["cache_control"] == CC
    assert _anchor_positions(up)[-1] == (len(up["messages"]) - 1, len(up["messages"][-1]["content"]) - 1)
    # nothing but the marker changed
    assert ca._plain(up) == ca._plain(sent[second])
    assert all("_anchor_key" not in r for r in rows)
    # served rows never carry the field
    assert all(ca.ROW_KEY not in r for r in rows if r["decision"] == "served")


async def test_a_refused_anchor_is_resent_unchanged_once(env, monkeypatch):
    up = Upstream(reject_anchor=True)
    app = _app(env, monkeypatch, flag=True, upstream=up)
    sent = await _drive(app, 10)
    rows = env.rows()
    second = [i for i, r in enumerate(rows) if r["decision"] != "served"][1]
    assert rows[second][ca.ROW_KEY]["applied"] is False
    assert rows[second][ca.ROW_KEY]["reason"] == ca.R_UPSTREAM_400 and rows[second]["upstream_status"] == 200
    assert len(up.requests) == 3  # first Claude call, anchored (400), client body again (200)
    assert up.requests[2] == json.loads(json.dumps(sent[second]))


async def test_a_failing_decision_fails_open(env, monkeypatch):
    app = _app(env, monkeypatch, flag=True)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ca, "decide", boom)
    sent = await _drive(app, 10)
    rows = env.rows()
    claude = [r for r in rows if r["decision"] != "served"]
    assert all(r[ca.ROW_KEY] == {"applied": False, "reason": ca.R_ERROR} for r in claude)
    assert env.up.requests == [json.loads(json.dumps(sent[i])) for i, r in enumerate(rows) if r["decision"] != "served"]


# ── review round 1 (Phase 2) ─────────────────────────────────────────────────


def _with_trailing_reminder(body, text):
    """Real Claude Code bodies end with a ``role: system`` reminder that carries the client marker
    (tests/fixtures/proxy/continuation_request.json, messages[7])."""
    body = copy.deepcopy(body)
    body["messages"].append({"role": "system", "content": [{"type": "text", "text": text}]})
    return _client_marks(body)


def test_a_persisted_trailing_system_reminder_is_the_boundary():
    t = ca.Tracker()
    b = _with_trailing_reminder(_body(4), "reminder 1")
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _with_trailing_reminder(_extend(b, 30), "reminder 2")
    p = ca.decide(t.lookup("k", b["model"]), nxt)
    assert p.fields["applied"] is True and p.fields["at_msg"] == 4
    assert p.body["messages"][4]["role"] == "system" and p.body["messages"][4]["content"][-1]["cache_control"] == CC


def test_a_rewritten_trailing_system_reminder_is_a_changed_prefix():
    """If the client rewrites or drops the trailing reminder, the entry the last call wrote cannot be read by any
    marker: the anchor is skipped and says so (the live share of this reason is the first KPI to read)."""
    t = ca.Tracker()
    b = _with_trailing_reminder(_body(4), "reminder 1")
    _committed(t, "k", b)
    t.note_local("k")
    nxt = copy.deepcopy(b)
    nxt["messages"][-1]["content"][0]["text"] = "reminder 1, rewritten"
    nxt = _extend(nxt, 30)
    assert ca.decide(t.lookup("k", b["model"]), nxt).fields["reason"] == ca.R_PREFIX_CHANGED


def test_a_claude_call_on_another_model_counts_as_steps_after_this_models_mark():
    t, b = ca.Tracker(), _body(4)
    _committed(t, "k", b)  # e.g. Opus
    haiku = dict(_extend(b, 10), model="claude-haiku-5-5")  # lane A: Haiku served steps in the same conversation
    t.commit("k", haiku["model"], ca.decide(t.lookup("k", haiku["model"]), haiku).mark)
    p = ca.decide(t.lookup("k", b["model"]), _extend(haiku | {"model": b["model"]}, 20))
    assert p.fields["applied"] is True and p.fields["at_msg"] == 3


def test_a_marker_nested_in_a_tool_result_counts_toward_the_limit_and_is_never_moved():
    t, b = ca.Tracker(), _body(6, sys_markers=2)
    _committed(t, "k", b)
    t.note_local("k")
    nxt = _extend(b, 30)
    nxt["messages"][2]["content"] = [{"type": "tool_result", "tool_use_id": "x",
                                      "content": [{"type": "text", "text": "r", "cache_control": dict(CC)}]}]
    # the prefix changed (message 2 rewritten) -- so build the mark on that shape instead
    t2 = ca.Tracker()
    base = copy.deepcopy(b)
    base["messages"][2]["content"] = nxt["messages"][2]["content"]
    _committed(t2, "k", base)
    t2.note_local("k")
    p = ca.decide(t2.lookup("k", b["model"]), nxt)  # 2 system + nested + last = 4, nothing movable
    assert p.fields["breakpoints"] == 4 and p.fields["reason"] == ca.R_LIMIT and p.body is None


async def test_a_message_threads_body_is_never_a_candidate(env, monkeypatch):
    app = _app(env, monkeypatch, flag=True)
    await _drive(app, 5)
    body = dict(_first_call(), tools=[], thread={"type": "continue", "previous_message_id": "msg_x"})
    await _post(app, body)
    assert ca.ROW_KEY not in env.rows()[-1]


class ThinkingUpstream(Upstream):
    """Refuses any body that still asks for thinking with a mixed-history 400 (translate.is_thinking_rejection)."""

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if "thinking" in body:
            return httpx.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "thinking blocks in history are not valid"}})
        return httpx.Response(200, stream=httpx.ByteStream(b'{"type":"message"}'),
                              headers={"content-type": "application/json"})


async def test_after_a_thinking_retry_the_mark_is_dropped(env, monkeypatch):
    app = _app(env, monkeypatch, flag=True, upstream=ThinkingUpstream())
    await _drive(app, 10)
    rows = env.rows()
    claude = [r for r in rows if r["decision"] != "served"]
    assert len(claude) == 2 and all(r["thinking_retry"] for r in claude)
    # the first call's entry was written for the body WITHOUT thinking: no mark was kept, so no anchor attempt
    assert ca.ROW_KEY not in claude[1]
