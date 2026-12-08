"""The v2 upper bound starts at W1 go-live (``savings_v2.V2_BOUND_SINCE``), one constant, not 30 days."""
import json
import re
from datetime import datetime
from pathlib import Path

from llm_router import ledger_view as lv
from llm_router import savings_rollup as sr
from llm_router.proxy import savings_v2

NOW = datetime(2026, 12, 9, 12, 0, 0).timestamp()
SRC = Path(__file__).resolve().parent.parent / "src" / "llm_router"


def _roll(tmp_path, days):
    """A rollup file with one stored sum per day {day: (v2_net, b_net)} and a matching 1-row ledger."""
    ledger = tmp_path / "proxy_calls.jsonl"
    first = datetime(2026, 11, 20, 9).timestamp()
    ledger.write_text(json.dumps({"ts": first}) + "\n")
    st = ledger.stat()
    head = sr.head_hash(ledger, 64 * 1024)
    out = {}
    for d, (v2, b) in days.items():
        out[d] = {"offs": None, "sum": dict(sr._ZERO, v2_net=v2, v2_steps=3, b_net=b, b_runs=1, b_steps=3, rows=3)}
    roll = {"v": sr.SCHEMA, "offset": st.st_size, "ino": st.st_ino, "size": st.st_size, "first_ts": first,
            "head_len": min(64 * 1024, st.st_size), "head": head, "first_day": "2026-11-20", "days": out}
    (tmp_path / "r.json").write_text(json.dumps(roll))
    return ledger, tmp_path / "r.json"


def test_constant_value():
    assert savings_v2.V2_BOUND_SINCE == "2026-12-07"


def test_bound_and_floor_exclude_days_before_the_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    ledger, roll = _roll(tmp_path, {"2026-12-06": (500.0, 90.0), "2026-12-07": (7.0, 1.0), "2026-12-08": (3.0, 0.5)})
    line = lv.savings_line(now=NOW, db_path=tmp_path / "none.db", proxy_path=ledger, rollup_path=roll)
    p = line["d30_parts"]
    assert round(p["V2"]["usd"], 6) == 10.0 and round(p["B"]["usd"], 6) == 1.5   # 12-06 left out of both
    assert line["text"].endswith("up to $10.00 (upper bound) · since 12-07"), line["text"]
    assert "floor" not in line["text"] and "1.50" not in line["text"]


def test_label_shows_the_since_date_not_30d(tmp_path, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    ledger, roll = _roll(tmp_path, {"2026-12-07": (7.0, 1.0)})
    text = lv.savings_line(now=NOW, db_path=tmp_path / "none.db", proxy_path=ledger, rollup_path=roll)["text"]
    assert "since 12-07" in text and "30d" not in text
    assert lv.v2_bound_bounds(now=NOW).label == "since 12-07"


def test_a_window_reaching_before_the_constant_prints_no_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    ledger, roll = _roll(tmp_path, {"2026-12-06": (500.0, 90.0), "2026-12-07": (7.0, 1.0)})
    _fig, p = lv.combined_saved(lv.calendar_bounds(7, now=NOW), db_path=tmp_path / "none.db",
                                proxy_path=ledger, rollup_path=roll)
    assert lv.honest_footer(p)["local_upper_usd"] is None
    _fig, p = lv.combined_saved(lv.v2_bound_bounds(now=NOW), db_path=tmp_path / "none.db",
                                proxy_path=ledger, rollup_path=roll)
    assert lv.honest_footer(p)["local_upper_usd"] == 7.0


def test_the_constant_is_the_single_source(monkeypatch, tmp_path):
    monkeypatch.setattr(savings_v2, "V2_BOUND_SINCE", "2026-12-08")
    assert lv.v2_bound_bounds(now=NOW).label == "since 12-08"
    assert lv.v2_bound_bounds(now=NOW).since_ts == sr.day_start("2026-12-08")
    hits = [str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
            if p.name != "savings_v2.py" and re.search(r"[\"']2026-12-07[\"']", p.read_text(encoding="utf-8"))]
    assert hits == []   # no other module writes the date as a literal: they read the constant


def test_a_pre_constant_window_prints_no_bound_and_no_floor_text(tmp_path, monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    ledger, roll = _roll(tmp_path, {"2026-12-06": (500.0, 90.0), "2026-12-07": (7.0, 1.0)})
    fig, p = lv.combined_saved(lv.calendar_bounds(7, now=NOW), db_path=tmp_path / "none.db",
                               proxy_path=ledger, rollup_path=roll)
    long_ = lv.render_saved(fig, p)
    assert "bound n/a (window predates W1)" in long_ and "up to" not in long_ and "floor" not in long_
    assert lv.render_saved(fig, p, short=True) == "bound n/a (predates W1) · 7d"
    assert lv.honest_footer(p)["ledger_floor_usd"] == 91.0                     # still in the dict
