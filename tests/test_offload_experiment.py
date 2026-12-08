"""Per-task offload experiment switch (proxy/offload_experiment.py): arm assignment, fail-open file, ledger fields,
conversation stickiness and the OFF routing (forwarded, reason ``exp_off``, no pin). No Ollama, no network."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time

import pytest

from llm_router import session_kind
from llm_router.proxy import ledger, local_mode, offload_experiment as oe
from llm_router.proxy import server as ps
from tests.test_proxy_local_exempt_policy import _body
from tests.test_proxy_local_mode import _with_image
from tests.test_proxy_local_with_tiers import (  # noqa: F401  (autouse fixtures and helpers)
    SID, Rig, clean_overrides, opus, turn_body, write_overrides,
)

SEED = "realwork-test-s1"
FIELDS = oe.FIELDS


def _file(**over):
    now = time.time()
    d = {"id": "exp-t", "seed": SEED, "off_permille": 300, "start_ts": now - 3600, "end_ts": now + 86400}
    d.update(over)
    return d


def write_exp(content=None, **over):
    p = oe.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        content = _file(**over)
    p.write_text(content if isinstance(content, str) else json.dumps(content))
    return p


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    oe.reset_for_tests()
    monkeypatch.setattr(session_kind, "tag_kind_of", lambda sid: session_kind.KIND_ORGANIC if sid else None)
    monkeypatch.setenv(local_mode.EXEMPT_POLICY_ENV, "main")  # the shipped offload policy: sub-agents may go local
    yield
    oe.path().unlink(missing_ok=True)
    oe.reset_for_tests()


def _row(sid=SID, tid="t1", main=False, kind="organic"):
    return {"session_id": sid, "task_id": tid, "session_kind": kind, "is_main_thread": main}


def _stamped(row, body=None):
    oe.stamp(row, body if body is not None else _body("subagent"))
    return row


def _has_none(row):
    return not any(k in row for k in FIELDS)


def _task_with_arm(arm, seed=SEED):
    for i in range(10_000):
        t = f"task-{i}"
        if oe.arm_of(oe.bucket_of(seed, SID, t), 300) == arm:
            return t
    raise AssertionError("no task id found")


# (1) determinism ------------------------------------------------------------------------------------------------
def test_assignment_is_deterministic_in_process_and_across_processes():
    expect = int(hashlib.sha256(f"{SEED}|{SID}|t9".encode()).hexdigest()[:8], 16) % 10000
    assert oe.bucket_of(SEED, SID, "t9") == oe.bucket_of(SEED, SID, "t9") == expect
    code = ("from llm_router.proxy import offload_experiment as o;"
            f"print(o.bucket_of({SEED!r},{SID!r},'t9'))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert int(out) == expect


# (2) calibration ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seed", ["cal-seed-a", "cal-seed-b", "realwork-20261208-s1"])
def test_off_share_is_within_one_and_a_half_points_of_thirty_percent(seed):
    n = 20_000
    off = sum(oe.arm_of(oe.bucket_of(seed, "sess", f"task-{i}"), 300) == "off" for i in range(n))
    assert abs(off / n - 0.30) <= 0.015


# (3) one arm per task, main and sub ----------------------------------------------------------------------------
def test_main_and_sub_rows_of_one_task_share_an_arm_and_tasks_differ():
    write_exp()
    arms = set()
    for i in range(200):
        tid = f"task-{i}"
        main = _stamped(_row(tid=tid, main=True), _body("organic"))
        sub = _stamped(_row(tid=tid, main=False), _body("subagent") | {"messages": [{"role": "user", "content": f"c{i}"}]})
        assert main["exp_arm"] == sub["exp_arm"] and main["exp_bucket"] == sub["exp_bucket"]
        arms.add(main["exp_arm"])
    assert arms == {"on", "off"}


# (4) conversation stickiness ------------------------------------------------------------------------------------
def test_conversation_keeps_its_first_arm_after_task_change_and_mtime_change_then_rehashes_after_clear():
    write_exp()
    t_off, t_on = _task_with_arm("off"), _task_with_arm("on")
    body = turn_body(["conv one"], sid=SID) | {"system": _body("subagent")["system"]}
    first = _stamped(_row(tid=t_off), body)
    assert (first["exp_arm"], first["exp_arm_src"]) == ("off", "first")
    later = _stamped(_row(tid=t_on), turn_body(["conv one"], loops=2) | {"system": body["system"]})
    assert (later["exp_arm"], later["exp_bucket"], later["exp_arm_src"]) == ("off", first["exp_bucket"], "first")
    write_exp(end_ts=time.time() + 90000)  # mtime and size change; same id, seed, share
    again = _stamped(_row(tid=t_on), turn_body(["conv one"], loops=3) | {"system": body["system"]})
    assert again["exp_arm"] == "off" and again["exp_arm_src"] == "first" and again["exp_sha"] != first["exp_sha"]
    oe._CONVS.clear()  # a restart
    rehash = _stamped(_row(tid=t_on), turn_body(["conv one"], loops=4) | {"system": body["system"]})
    assert (rehash["exp_arm"], rehash["exp_arm_src"]) == ("on", "rehash")


# (5) fail-open file ---------------------------------------------------------------------------------------------
def _bad_files():
    now = time.time()
    good = _file()
    yield "missing", None
    yield "malformed", "{not json"
    yield "list", "[1, 2]"
    yield "empty", ""
    yield "expired", json.dumps(_file(start_ts=now - 7200, end_ts=now - 3600))
    yield "future", json.dumps(_file(start_ts=now + 3600, end_ts=now + 7200))
    yield "permille_601", json.dumps(_file(off_permille=601))
    yield "permille_neg", json.dumps(_file(off_permille=-1))
    yield "permille_float", json.dumps(_file(off_permille=300.5))
    yield "permille_bool", json.dumps(_file(off_permille=True))
    yield "span_61d", json.dumps(_file(start_ts=now - 60, end_ts=now - 60 + 61 * 86400))
    yield "end_before_start", json.dumps(_file(start_ts=now + 10, end_ts=now - 10))
    yield "missing_key", json.dumps({k: v for k, v in good.items() if k != "seed"})
    yield "empty_seed", json.dumps(_file(seed=""))
    yield "ts_string", json.dumps(_file(start_ts="0"))


@pytest.mark.parametrize("name,content", list(_bad_files()), ids=[n for n, _ in _bad_files()])
def test_a_bad_or_absent_file_means_no_experiment_and_production_decisions(tmp_path, name, content):
    if content is not None:
        write_exp(content)
    assert oe.active() is None
    assert _has_none(_stamped(_row()))
    rig = Rig(tmp_path)
    rig.post(opus(_body("subagent")))
    (row,) = rig.rows()
    assert _has_none(row) and row["decision"] == ledger.DECISION_SERVED and len(rig.backend.calls) == 1


def test_span_of_exactly_sixty_days_and_permille_600_are_accepted():
    now = time.time()
    write_exp(off_permille=600, start_ts=now - 60, end_ts=now - 60 + 60 * 86400)
    assert oe.active() is not None


# (6) eligibility ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("override", ["research", "organic"])
def test_a_session_in_the_overrides_file_is_never_in_the_experiment(override):
    write_exp()
    assert not _has_none(_stamped(_row()))  # control: an unlisted session is stamped
    write_overrides({SID: {"kind": override, "reason": "x"}})
    assert _has_none(_stamped(_row()))


@pytest.mark.parametrize("kind", ["research", "harness", "headless", None])
def test_a_non_organic_session_kind_gets_no_arm(kind):
    write_exp()
    assert _has_none(_stamped(_row(kind=kind)))


def test_an_unreadable_overrides_file_means_no_arm():
    write_exp()
    write_overrides("{not json")
    assert _has_none(_stamped(_row()))


def test_the_main_thread_is_never_served_local_whatever_the_arm(tmp_path):
    write_exp(off_permille=0)  # every task ON
    rig = Rig(tmp_path)
    rig.post(opus(_body("organic")))
    (row,) = rig.rows()
    assert row["exp_arm"] == "on" and row["exp_arm_src"] == "first"
    assert row["local_mode"]["reason"] == local_mode.REASON_EXEMPT_SESSION  # exempt policy "main": main stays on Claude
    assert row["decision"] == ledger.DECISION_FORWARDED and rig.backend.calls == []


# (7) OFF routing ------------------------------------------------------------------------------------------------
def _force_task(monkeypatch, tid):
    monkeypatch.setattr(ps, "identity_fields", lambda sid: {"task_id": tid, "trace_id": "tr"})


def test_an_off_sub_request_is_forwarded_as_exp_off_and_nothing_is_pinned(tmp_path, monkeypatch):
    write_exp()
    _force_task(monkeypatch, _task_with_arm("off"))
    rig = Rig(tmp_path)
    body = opus(_body("subagent"))
    assert rig.post(body).status_code == 200
    second = opus(_body("subagent") | {"messages": turn_body(["look into the failing test"], loops=2)["messages"]})
    assert rig.post(second).status_code == 200
    first_row, second_row = rig.rows()
    for r in (first_row, second_row):
        assert r["decision"] == ledger.DECISION_FORWARDED and r["reason"] == "exp_off"
        assert r["local_mode"]["reason"] == "exp_off" and r["exp_arm"] == "off"
        assert "pin_change" not in r["local_mode"]
    assert first_row["exp_arm_src"] == second_row["exp_arm_src"] == "first"
    assert rig.backend.calls == [] and len(rig.up.requests) == 2


def test_an_off_conversation_first_seen_mid_way_is_not_pinned_started_elsewhere(tmp_path, monkeypatch):
    write_exp()
    _force_task(monkeypatch, _task_with_arm("off"))
    rig = Rig(tmp_path)
    mid = opus(_body("subagent") | {"messages": turn_body(["look into the failing test"], loops=2)["messages"]})
    rig.post(mid)
    rig.post(mid)
    first, second = rig.rows()
    assert first["exp_arm_src"] == "rehash" and second["exp_arm_src"] == "first"
    for r in (first, second):
        assert r["reason"] == "exp_off" and r["local_mode"]["pin"] is None and "pin_change" not in r["local_mode"]


def test_an_on_sub_request_follows_the_shipped_flow(tmp_path, monkeypatch):
    write_exp()
    _force_task(monkeypatch, _task_with_arm("on"))
    rig = Rig(tmp_path)
    rig.post(opus(_body("subagent")))
    (row,) = rig.rows()
    assert row["exp_arm"] == "on" and row["decision"] == ledger.DECISION_SERVED and len(rig.backend.calls) == 1


def test_off_applies_to_sub_agent_requests_only_decide_local():
    s = local_mode.LocalSession(exp_off=True)
    d = local_mode.decide_local(_body("organic"), s)
    assert (d.local, d.reason) == (False, "exp_off")
    assert local_mode.decide_local(_body("organic"), local_mode.LocalSession()).local is True


# (8) kill switch wins -------------------------------------------------------------------------------------------
def test_kill_switch_beats_the_experiment(tmp_path, monkeypatch):
    write_exp()
    _force_task(monkeypatch, _task_with_arm("off"))
    rig = Rig(tmp_path)
    rig.kill.write_text("")
    rig.post(opus(_body("subagent")))
    (row,) = rig.rows()
    assert row["reason"] == local_mode.REASON_KILL_SWITCH and row["exp_arm"] == "off"
    assert local_mode.decide_local(
        _body("subagent"), local_mode.LocalSession(kill_switch=True, exp_off=True)).reason == "kill_switch"


# (9) file change without restart --------------------------------------------------------------------------------
def test_a_file_change_is_picked_up_without_restart():
    write_exp(off_permille=0)
    assert _stamped(_row())["exp_arm"] == "on"
    write_exp(off_permille=600, id="exp-t2")
    r = _stamped(_row(tid="other"))
    assert r["exp_id"] == "exp-t2"
    p = write_exp(content="{broken")
    assert _has_none(_stamped(_row(tid="third")))
    p.unlink()
    assert _has_none(_stamped(_row(tid="fourth")))


# (10) ledger fields ---------------------------------------------------------------------------------------------
def test_rows_carry_the_five_fields_only_when_eligible(tmp_path, monkeypatch):
    p = write_exp()
    raw_sha = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
    _force_task(monkeypatch, "task-x")
    rig = Rig(tmp_path)
    rig.post(opus(_body("subagent")))
    rig.post(opus(_body("organic")))  # main row, same task
    sub, main = rig.rows()
    for r in (sub, main):
        assert set(FIELDS) <= set(r) and r["exp_id"] == "exp-t" and r["exp_sha"] == raw_sha
        assert 0 <= r["exp_bucket"] < 10000 and r["exp_arm"] in ("on", "off") and r["exp_arm_src"] == "first"
    assert sub["exp_arm"] == main["exp_arm"]
    p.unlink()
    write_overrides({SID: {"kind": "research", "reason": "x"}})
    rig2 = Rig(tmp_path / "second")
    write_exp()
    rig2.post(opus(_body("subagent")))
    assert all(_has_none(r) for r in rig2.rows())


# (11) replay equivalence with the file absent -------------------------------------------------------------------
def _signature(row):
    lm = row.get("local_mode") or {}
    return [row.get("decision"), row.get("reason"), lm.get("reason"), lm.get("pin"), lm.get("pin_change"),
            sorted(k for k in row if k.startswith("exp_"))]


def _sub(prompt, loops=0):
    return opus(_body("subagent") | {"messages": turn_body([prompt], loops=loops)["messages"]})


def scenario(tmp_path):
    rig = Rig(tmp_path)
    reqs = [opus(_body("organic")), _sub("sub task A"), _sub("sub task A", 2), _with_image(_sub("sub task B")),
            _sub("sub task C"), opus(turn_body(["plain main"], sid="other-sess"))]
    for b in reqs:
        rig.post(b)
    return [_signature(r) for r in rig.rows()]


#: Produced by running ``scenario`` on origin/main (5e432f3a) with no experiment file (see PR description).
BASELINE = [
    ["forwarded", "exempt_session", "exempt_session", None, "new->claude", []],
    ["served", None, "local", "local", None, []],
    ["served", None, "local", "local", None, []],
    ["forwarded", "media_present", "media_present", None, "new->claude", []],
    ["served", None, "local", "local", None, []],
    ["forwarded", "exempt_session", "exempt_session", None, "new->claude", []],
]


def test_with_the_file_absent_decisions_equal_the_baseline(tmp_path):
    got = scenario(tmp_path)
    assert BASELINE is not None and got == BASELINE


# (12) task_id missing -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tid", [None, ""])
def test_a_missing_task_id_means_no_arm(tid, tmp_path, monkeypatch):
    write_exp()
    assert _has_none(_stamped(_row(tid=tid)))
    _force_task(monkeypatch, tid)
    rig = Rig(tmp_path)
    rig.post(opus(_body("subagent")))
    (row,) = rig.rows()
    assert _has_none(row) and row["decision"] == ledger.DECISION_SERVED


def test_the_conversation_map_is_bounded(monkeypatch):
    write_exp()
    monkeypatch.setattr(oe, "MAX_CONVS", 5)
    for i in range(20):
        _stamped(_row(tid=f"t{i}"), turn_body([f"c{i}"]) | {"system": _body("subagent")["system"]})
    assert len(oe._CONVS) == 5
