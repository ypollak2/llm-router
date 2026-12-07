"""``llm-router measure --daily``: share, exclusion, toll/net, --append once per day, --json, empty day."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from llm_router.commands import measure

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
    _, out = _run(capsys, "2026-11-01")
    assert out.startswith("2026-11-01 (UTC, full day): real traffic 5 proxy calls")
    assert "ledger net saving" in out and "toll" in out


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
