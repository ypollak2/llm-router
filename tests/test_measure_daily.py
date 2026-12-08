"""``llm-router measure --daily``: share, exclusion, toll/net, --append once per day, --json, empty day."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from llm_router.commands import measure
from llm_router.proxy import savings_v2

D1 = datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
D2 = D1 + 86400


def _row(ts, sid, served_by, *, main=True, cost=0.0, conv="c1", **kw):
    return {"ts": ts, "session_id": sid, "served_by": served_by, "is_main_thread": main,
            "anthropic_cost_usd": cost, "conv": conv, **kw}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    from llm_router import paths
    assert paths.state_path("x").parent == tmp_path, "state dir override not honoured"
    rows = [
        _row(D1, "s1", "local", main=False, conv="a"),
        _row(D1 + 1, "s1", "claude", main=False, conv="a", cost=0.5, decision="fallback", reason="busy"),
        _row(D1 + 2, "s1", "claude", main=True, cost=1.0),
        _row(D1 + 3, "s1", "local", main=True),
        _row(D1 + 4, "s2", "local", main=False, conv="b"),            # excluded via override
        _row(D1 + 5, "s3", "local", main=False, conv="c"),            # excluded via --exclude-sessions
        _row(D1 + 6, "s4", "local", main=False, conv="d", session_kind="research"),
        _row(D2, "s1", "claude", cost=2.0),
    ]
    (tmp_path / "proxy_calls.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (tmp_path / "session_kind_overrides.json").write_text(json.dumps({"s2": {"kind": "harness"}}))
    return tmp_path


#: A row v2 can actually price: a sub-agent (``is_main_thread`` False: v2 prices sub-agent steps only) local
#: step with a prompt-size estimate, so the day's v2 net is a real figure. ``backend_usage.output_tokens`` gives it output cost too.
PRICED_LOCAL = {"ts": D1, "session_id": "s9", "served_by": "local", "is_main_thread": False,
                "decision": "served", "requested_model": "claude-sonnet-4-5", "est_prompt_tokens": 1000,
                "backend_usage": {"output_tokens": 100}}


def _priced_ledger(home):
    """One priceable local step handed back to Claude: v2 has a real positive net, and the ledger a real
    floor. The ``home`` fixture's own rows carry no size estimate, so v2 prices nothing on them."""
    rows = [{**PRICED_LOCAL, "conv": "z"},
            {"ts": D1 + 1, "session_id": "s9", "served_by": "claude", "is_main_thread": False, "conv": "z",
             "decision": "fallback", "reason": "busy", "anthropic_cost_usd": 0.5, "n_msgs": 3,
             "usage": {"input_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}]
    (home / "proxy_calls.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _run(capsys, *args):
    code = measure.cmd_measure(["--daily", *args])
    return code, capsys.readouterr().out


def test_share_and_exclusions(home, capsys):
    (home / "ex.txt").write_text("s3\n")
    code, out = _run(capsys, "2026-11-01", "--exclude-sessions", str(home / "ex.txt"), "--json")
    rec = json.loads(out)
    assert code == 0
    assert (rec["rows"], rec["local"], rec["local_pct"]) == (4, 2, 50.0)
    assert (rec["sub_calls"], rec["sub_local"], rec["sub_convs"], rec["sub_convs_any_local"]) == (2, 1, 1, 1)
    assert rec["sub_fallbacks"] == {"busy": 1}
    assert rec["claude_cost_usd"] == 1.5
    assert {"net_saving_usd", "toll_usd", "runs", "excluded_unknown_usage"} <= rec.keys()


def test_exclude_file_changes_the_set(home, capsys):
    _, out = _run(capsys, "2026-11-01", "--json")
    assert json.loads(out)["rows"] == 5  # s3 counted when not excluded


def test_text_line(home, capsys):
    """Owner decision 2026-12-08: the text line carries Claude cost only; the ledger net saving (the
    floor of the saving story) is gone from the text and stays in --json."""
    _, out = _run(capsys, "2026-11-01")
    assert out.startswith("2026-11-01 (UTC, full day): real traffic 5 proxy calls")
    day = out.splitlines()[0]                                  # the v2 line's own "toll" is not the ledger's
    assert day.endswith("Claude cost $1.50"), day
    assert "ledger net saving" not in out and "floor" not in out and "runs n=" not in out, out
    rec = json.loads(_run(capsys, "2026-11-01", "--json")[1])
    assert {"net_saving_usd", "runs", "toll_usd"} <= rec.keys()   # ... and --json keeps them


def test_v2_line_shows_the_upper_bound_only_when_fail(home, capsys):
    """D-SV2-1 + owner decision 2026-12-08: with the validation at FAIL the v2 net is an UPPER BOUND,
    printed ``up to $X.XXX (upper bound)`` — no evidence bracket, no ledger floor in the text. The floor
    stays in --json (``net_saving_usd``). "saved" appears nowhere in the line."""
    _priced_ledger(home)
    code, out = _run(capsys, "2026-11-01")
    lines = out.strip().splitlines()
    assert code == 0 and len(lines) == 2
    assert lines[0].startswith("2026-11-01 (UTC, full day): real traffic")
    v2 = lines[1]
    assert v2.startswith("2026-11-01 v2: Claude-equivalent tokens "), v2
    assert " over " in v2 and " local steps in " in v2 and " convs" in v2
    assert "gross $" in v2, v2
    rec = json.loads(_run(capsys, "2026-11-01", "--json")[1])
    assert v2.endswith(f"up to ${rec['v2']['net_usd']:.3f} (upper bound)"), (v2, rec["v2"]["net_usd"])
    assert "ledger floor" not in v2 and "floor" not in v2, v2
    assert {"net_saving_usd", "runs", "toll_usd"} <= rec.keys()          # the floor lives on, in --json
    assert "saved" not in v2, v2


def test_v2_line_counts_main_thread_local_steps_not_priced(home, capsys):
    """Scope fix: a main-thread local step is priced nothing; the v2 line says how many were left out, and
    --json carries the count. A day with none prints no suffix."""
    _priced_ledger(home)
    main = {**PRICED_LOCAL, "conv": "m", "is_main_thread": True, "ts": D1 + 5}
    unknown = {**PRICED_LOCAL, "conv": "u", "ts": D1 + 6}
    unknown.pop("is_main_thread")
    with (home / "proxy_calls.jsonl").open("a") as fh:
        fh.write(json.dumps(main) + "\n" + json.dumps(unknown) + "\n")
    _, out = _run(capsys, "2026-11-01")
    assert out.strip().splitlines()[1].endswith("; main-thread local steps not priced: 2"), out
    v2 = json.loads(_run(capsys, "2026-11-01", "--json")[1])["v2"]
    assert (v2["out_of_scope_steps"], v2["out_of_scope_main_thread"], v2["out_of_scope_unknown_thread"]) == (2, 1, 1)
    assert v2["steps"] == 1                       # only the sub-agent step is priced
    _priced_ledger(home)                          # rewritten: sub-agent rows only
    _, out = _run(capsys, "2026-11-01")
    assert "not priced" not in out


def test_v2_line_of_a_zero_or_negative_net_states_no_bound(home, capsys, monkeypatch):
    """No positive v2 net means no bound to state: the net stays, and the label says why."""
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    (home / "proxy_calls.jsonl").write_text(json.dumps(
        {"ts": D1, "session_id": "s9", "served_by": "local", "is_main_thread": True}) + "\n")
    code, out = _run(capsys, "2026-11-01")
    v2 = out.strip().splitlines()[1]
    assert code == 0 and "up to $" not in v2 and "(upper bound)" not in v2, v2
    assert "net $0.000 [" in v2 and "UNVALIDATED" in v2 and "validation FAIL" in v2, v2


def test_unvalidated_verdict_keeps_the_unvalidated_label(home, capsys, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "UNVALIDATED")
    code, out = _run(capsys, "2026-11-01")
    v2 = out.strip().splitlines()[1]
    assert code == 0 and "UNVALIDATED" in v2 and "upper bound" not in v2, v2


def test_v2_line_labelled_validated_when_pass(home, capsys, monkeypatch):
    from llm_router.proxy import savings_v2
    monkeypatch.setattr(savings_v2, "VALIDATION", "PASS")
    code, out = _run(capsys, "2026-11-01")
    lines = out.strip().splitlines()
    assert code == 0 and len(lines) == 2
    assert lines[1].endswith("[validated]"), lines[1]


V2_KEYS = {"convs", "steps", "tokens", "gross_usd", "takeover_usd", "toll_usd", "wasted_usd",
           "net_usd", "per_conv", "validation", "not_modelled", "constants", "unpriced_steps"}


def test_v2_key_in_json_output(home, capsys):
    _priced_ledger(home)
    code, out = _run(capsys, "2026-11-01", "--json")
    rec = json.loads(out)
    assert code == 0
    assert "v2" in rec
    v2 = rec["v2"]
    assert V2_KEYS | {"upper_bound"} <= v2.keys()
    assert "validation" in v2 and "per_conv" in v2
    assert v2["validation"] == savings_v2.VALIDATION
    # a FAIL verdict with a positive net is a printed upper bound, so --json says so without re-deriving it
    assert v2["upper_bound"] is True


def test_v2_upper_bound_flag_is_false_when_pass_or_no_net(home, capsys, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "PASS")
    _, out = _run(capsys, "2026-11-01", "--json")
    assert json.loads(out)["v2"]["upper_bound"] is False
    _priced_ledger(home)
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    _, out = _run(capsys, "2026-11-01", "--json")
    v2 = json.loads(out)["v2"]
    assert v2["net_usd"] > 0 and v2["upper_bound"] is True


def test_v2_totals_in_append_record_without_per_conv(home, capsys):
    _run(capsys, "2026-11-01", "--append")
    rec = json.loads((home / measure.RECORDS_FILENAME).read_text().splitlines()[0])
    assert "v2" in rec
    assert "per_conv" not in rec["v2"]
    assert {"net_usd", "gross_usd", "steps", "tokens"} <= rec["v2"].keys()


def test_json_keeps_every_existing_key(home, capsys):
    code, out = _run(capsys, "2026-11-01", "--json")
    rec = json.loads(out)
    assert code == 0
    old = {"day", "complete", "through", "rows", "local", "local_pct", "sub_calls", "sub_local",
           "sub_local_pct", "sub_convs", "sub_convs_any_local", "sub_fallbacks", "claude_cost_usd",
           "net_saving_usd", "runs", "toll_usd", "excluded_unknown_usage"}
    assert old <= rec.keys()


def test_append_once_per_day(home, capsys):
    _run(capsys, "2026-11-01", "--append")
    _, out = _run(capsys, "2026-11-01", "--append")
    assert "already recorded" in out
    _run(capsys, "2026-11-02", "--append")
    lines = (home / measure.RECORDS_FILENAME).read_text().splitlines()
    assert [json.loads(x)["day"] for x in lines] == ["2026-11-01", "2026-11-02"]
    assert (home / measure.RECORDS_FILENAME).stat().st_mode & 0o777 == 0o600


def test_empty_day_says_no_rows_and_appends_nothing(home, capsys):
    code, out = _run(capsys, "2026-10-01", "--append")
    assert code == 0 and "no rows" in out and "%" not in out
    assert not (home / measure.RECORDS_FILENAME).exists()
    code, out = _run(capsys, "2026-10-01", "--json")
    rec = json.loads(out)
    assert code == 0 and rec["rows"] == 0 and rec["local_pct"] is None


def test_open_day_is_not_appended(home, capsys):
    today = datetime.now(timezone.utc).date()
    (home / "proxy_calls.jsonl").write_text(json.dumps(_row(datetime.now(timezone.utc).timestamp() - 1, "s1", "local")) + "\n")
    code, out = _run(capsys, str(today), "--append")
    assert code == 2 and "not over yet" in out
    assert not (home / measure.RECORDS_FILENAME).exists()


def test_bad_args(home, capsys):
    assert measure.cmd_measure(["--daily", "nope"]) == 2
    assert measure.cmd_measure(["2026-11-01"]) == 2


def _u(read=0, write_1h=0):
    return {"cache_read_input_tokens": read, "cache_creation_input_tokens": write_1h,
            "cache_creation": {"ephemeral_1h_input_tokens": write_1h, "ephemeral_5m_input_tokens": 0}}


def _llm_row(ts, decision, **kw):
    return {"ts": ts, "session_id": "s9", "conv": "c9", "decision": decision, "is_main_thread": False,
            "requested_model": "claude-sonnet-5", **kw}


def test_toll_of_a_run_whose_next_call_is_after_the_day_end(tmp_path, monkeypatch, capsys):
    # D-627: the run starts at 23:59Z, its re-cache next call is at 00:01Z the next day. The run belongs to
    # the day it starts in and carries the toll of that next call; the counts stay restricted to the day.
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    day_end = datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp()
    rows = [
        _llm_row(day_end - 600, "forwarded", usage=_u(write_1h=10_000)),
        _llm_row(day_end - 60, "served", served_by="local", step_class="continuation",
                 backend_usage={"output_tokens": 10}),
        _llm_row(day_end + 60, "forwarded", usage=_u(read=4_000, write_1h=6_000)),
    ]
    (tmp_path / "proxy_calls.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    code, out = _run(capsys, "2026-11-01", "--json")
    rec = json.loads(out)
    assert code == 0 and rec["runs"] == 1
    assert rec["toll_usd"] > 0
    assert (rec["rows"], rec["local"]) == (2, 1)  # the 00:01Z call is not in the day


def test_non_utf8_exclude_file_is_a_one_line_error(home, capsys):
    (home / "ex.txt").write_bytes(b"\xff\xfe\x00bad\n")
    code = measure.cmd_measure(["--daily", "2026-11-01", "--exclude-sessions", str(home / "ex.txt")])
    err = capsys.readouterr().err
    assert code == 2 and "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_failed_append_write_is_a_one_line_error(home, capsys, monkeypatch):
    def boom(*a, **k):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(measure.state_files, "open_private", boom)
    code = measure.cmd_measure(["--daily", "2026-11-01", "--append"])
    err = capsys.readouterr().err
    assert code == 2 and "Traceback" not in err and len(err.strip().splitlines()) == 1


def _excl_rows(next_sid, **next_kw):
    # One conversation: a Claude prefix, a local run, then the next Claude call, which re-writes the whole
    # context (a toll for the ledger; for v2 a toll as well). ``next_sid`` / ``next_kw`` pick the next
    # call's session / kind so it can fall into an excluded session.
    base = datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
    return [
        _llm_row(base, "forwarded", usage=_u(read=40_000, write_1h=1_000)),
        _llm_row(base + 10, "served", served_by="local", est_prompt_tokens=10_000,
                 backend_usage={"output_tokens": 100}),
        {**_llm_row(base + 60, "forwarded", usage=_u(read=0, write_1h=41_000)), "session_id": next_sid, **next_kw},
    ]


def _compute(tmp_path, monkeypatch, rows, exclude=None):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    (tmp_path / "proxy_calls.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    day = datetime(2026, 11, 1, tzinfo=timezone.utc).date()
    return measure.compute(day, exclude_file=exclude)


def test_v2_sees_the_same_filtered_rows_as_the_ledger_call(tmp_path, monkeypatch):
    # Control: nothing excluded, the next call (same conversation) is in the data: both estimators charge it.
    rec = _compute(tmp_path, monkeypatch, _excl_rows("sx"))
    assert rec["toll_usd"] > 0 and rec["v2"]["toll_usd"] > 0 and rec["v2"]["steps"] == 1
    # The next call is in a session listed by --exclude-sessions: removed from ctx for BOTH, so neither
    # the ledger toll nor the v2 deduction sees it (the run has no next call).
    ex = tmp_path / "ex.txt"
    ex.write_text("sx\n")
    rec = _compute(tmp_path, monkeypatch, _excl_rows("sx"), exclude=str(ex))
    assert rec["toll_usd"] == 0.0 and rec["v2"]["toll_usd"] == 0.0 and rec["v2"]["takeover_usd"] == 0.0
    assert rec["rows"] == 2 and rec["v2"]["steps"] == 1 and rec["v2"]["convs"] == 1
    # The next call is a research-kind row: out of both.
    rec = _compute(tmp_path, monkeypatch, _excl_rows("sx", session_kind="research"))
    assert rec["toll_usd"] == 0.0 and rec["v2"]["toll_usd"] == 0.0 and rec["rows"] == 2
    # The next call is in a session_kind_overrides.json session (non-organic): out of both.
    (tmp_path / "session_kind_overrides.json").write_text(json.dumps({"sx": {"kind": "harness"}}))
    rec = _compute(tmp_path, monkeypatch, _excl_rows("sx"))
    assert rec["toll_usd"] == 0.0 and rec["v2"]["toll_usd"] == 0.0 and rec["rows"] == 2
    # The LOCAL step itself in an excluded session: priced by neither.
    ex.write_text("sx\n")
    rows = _excl_rows("sx")
    rows[1]["session_id"] = "sx"
    rec = _compute(tmp_path, monkeypatch, rows, exclude=str(ex))
    assert rec["runs"] == 0 and rec["v2"]["steps"] == 0


def test_v2_day_rows_are_the_filtered_rows(tmp_path, monkeypatch):
    # an excluded session's rows are in neither the day's counts nor the v2 ``only`` set
    ex = tmp_path / "ex.txt"
    ex.write_text("sx\n")
    rows = _excl_rows("s9") + [_llm_row(datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp() + 5, "served",
                                        served_by="local", est_prompt_tokens=10_000,
                                        backend_usage={"output_tokens": 100}) | {"session_id": "sx", "conv": "z"}]
    rec = _compute(tmp_path, monkeypatch, rows, exclude=str(ex))
    assert rec["rows"] == 3 and rec["v2"]["convs"] == 1 and rec["v2"]["steps"] == 1
