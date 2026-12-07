"""Honest savings footer: helper calls are never money; local net (B) only when known and > 0."""
from __future__ import annotations

import pytest

from llm_router import ledger_view as lv


def _parts(a_usd=0.5, a_n=4, b_usd=0.0, b_n=10, runs=5, c_usd=0.0, up=True):
    return {"window": "today", "proxy_available": up, "proxy_na_reason": None if up else "rollup building",
            "A": {"usd": a_usd, "n": a_n}, "B": {"usd": b_usd, "n": b_n, "runs": runs},
            "C": {"usd": c_usd, "n": 2}}


def _fig(parts):
    return lv.Figure(parts["A"]["usd"] + parts["B"]["usd"] + parts["C"]["usd"], 10, "today", "t", "s", "estimated")


@pytest.fixture(autouse=True)
def _no_legacy(monkeypatch):
    monkeypatch.delenv("LLM_ROUTER_FOOTER_LEGACY", raising=False)


def test_b_negative_shows_no_money():
    p = _parts(b_usd=-0.3)
    f = lv.honest_footer(p)
    assert f["local_money"] is False and f["local_net_usd"] == -0.3
    t = lv.render_saved(_fig(p), p)
    assert "net n/a" in t and "$" not in t.replace("(not savings)", "")


def test_b_unknown_is_none_not_zero():
    p = _parts(up=False)
    f = lv.honest_footer(p)
    assert f["local_net_usd"] is None and f["local_steps"] is None and f["local_money"] is False
    assert "n/a (rollup building)" in lv.render_saved(_fig(p), p)


def test_helper_calls_positive_b_zero_shows_no_money():
    p = _parts(a_usd=2.0, a_n=7, b_usd=0.0)
    t = lv.render_saved(_fig(p), p)
    assert "helper calls 7 (not savings)" in t and "$2" not in t and "saved" not in t
    assert lv.render_saved(_fig(p), p, short=True) == "today net n/a"


def test_b_positive_shows_money_and_tier_labelled():
    p = _parts(b_usd=1.09, c_usd=0.4)
    t = lv.render_saved(_fig(p), p)
    assert "~$1.09 net (est.)" in t and "tier ~$0.40 est. (counterfactual" in t
    assert lv.render_saved(_fig(p), p, short=True) == "~$1.09 net est. today"


def test_legacy_flag_restores_combined(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_FOOTER_LEGACY", "1")
    p = _parts(a_usd=2.0, b_usd=1.0, c_usd=0.0)
    assert lv.render_saved(_fig(p), p).startswith("saved ~$3.00 est.")


def test_malformed_parts_never_raise():
    assert lv.honest_footer({}) is None
    assert lv.honest_footer(None) is None


def test_b_below_one_cent_prints_lt_cent():
    p = _parts(b_usd=0.003)
    assert "<$0.01 net (est.)" in lv.render_saved(_fig(p), p)
    assert lv.render_saved(_fig(p), p, short=True) == "<$0.01 net est. today"


def test_b_between_half_and_one_cent_prints_the_figure():
    p = _parts(b_usd=0.007)
    assert "~$0.01 net (est.)" in lv.render_saved(_fig(p), p)
    assert lv.render_saved(_fig(p), p, short=True) == "~$0.01 net est. today"


def test_steps_served_but_no_run_priced_is_na_not_zero():
    p = _parts(b_usd=0.0, b_n=10, runs=0)
    f = lv.honest_footer(p)
    assert f["local_net_usd"] is None and f["local_money"] is False
    t = lv.render_saved(_fig(p), p)
    assert "10 steps served, 0 runs priced" in t and "net n/a" in t
