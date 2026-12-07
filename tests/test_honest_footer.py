"""Honest savings footer: helper calls are never money; local net (B) only when known and > 0."""
from __future__ import annotations

import pytest

from llm_router import ledger_view as lv
from llm_router.proxy import savings_v2


def _parts(a_usd=0.5, a_n=4, b_usd=0.0, b_n=10, runs=5, c_usd=0.0, up=True, v2_usd=None, v2_n=None):
    """``v2_usd`` defaults to ``b_usd`` so a test about the validated figure states one number."""
    return {"window": "today", "proxy_available": up, "proxy_na_reason": None if up else "rollup building",
            "A": {"usd": a_usd, "n": a_n}, "B": {"usd": b_usd, "n": b_n, "runs": runs},
            "V2": {"usd": b_usd if v2_usd is None else v2_usd, "n": b_n if v2_n is None else v2_n, "excluded": 0},
            "C": {"usd": c_usd, "n": 2}}


def _fig(parts):
    return lv.Figure(parts["A"]["usd"] + parts["B"]["usd"] + parts["C"]["usd"], 10, "today", "t", "s", "estimated")


@pytest.fixture(autouse=True)
def _no_legacy(monkeypatch):
    monkeypatch.delenv("LLM_ROUTER_FOOTER_LEGACY", raising=False)


@pytest.fixture
def validated(monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "PASS")


def test_b_negative_shows_no_money(validated):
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


def test_b_positive_shows_money_and_tier_labelled(validated):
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


def test_b_below_one_cent_prints_lt_cent(validated):
    p = _parts(b_usd=0.003)
    assert "<$0.01 net (est.)" in lv.render_saved(_fig(p), p)
    assert lv.render_saved(_fig(p), p, short=True) == "<$0.01 net est. today"


def test_b_between_half_and_one_cent_prints_the_figure(validated):
    p = _parts(b_usd=0.007)
    assert "~$0.01 net (est.)" in lv.render_saved(_fig(p), p)
    assert lv.render_saved(_fig(p), p, short=True) == "~$0.01 net est. today"


def test_steps_served_but_no_run_priced_is_na_not_zero(validated):
    p = _parts(b_usd=0.0, b_n=10, runs=0, v2_n=0)
    f = lv.honest_footer(p)
    assert f["local_net_usd"] is None and f["local_money"] is False
    t = lv.render_saved(_fig(p), p)
    assert "10 steps served, 0 runs priced" in t and "net n/a" in t


def test_unvalidated_shows_no_local_money_even_when_b_is_positive():
    assert savings_v2.VALIDATION != "PASS"
    p = _parts(b_usd=1.09, c_usd=0.4, v2_usd=7.77)
    f = lv.honest_footer(p)
    assert f["local_money"] is False and f["local_net_usd"] is None and f["local_validated"] is False
    assert f["local_steps"] == 10 and f["local_runs"] == 5          # the counts stay
    t = lv.render_saved(_fig(p), p)
    assert "10 steps served, 5 runs priced · net n/a (v2 unvalidated)" in t
    assert "1.09" not in t and "7.77" not in t and "net (est.)" not in t
    assert lv.render_saved(_fig(p), p, short=True) == "today net n/a"


def test_validated_shows_the_v2_net_not_the_one_call_credit(validated):
    p = _parts(b_usd=1.09, v2_usd=0.42)
    f = lv.honest_footer(p)
    assert f["local_validated"] is True and f["local_money"] is True and f["local_net_usd"] == 0.42
    t = lv.render_saved(_fig(p), p)
    assert "~$0.42 net (est.)" in t and "1.09" not in t
    assert lv.render_saved(_fig(p), p, short=True) == "~$0.42 net est. today"


def test_validated_v2_negative_or_unknown_is_na(validated):
    neg = lv.honest_footer(_parts(b_usd=1.09, v2_usd=-0.2))
    assert neg["local_money"] is False and neg["local_net_usd"] == -0.2
    unknown = lv.honest_footer(_parts(b_usd=1.09, v2_usd=None, v2_n=0))
    assert unknown["local_net_usd"] is None and unknown["local_money"] is False


def test_gate_reads_the_constant_at_call_time(monkeypatch):
    p = _parts(b_usd=1.09, v2_usd=0.42)
    monkeypatch.setattr(savings_v2, "VALIDATION", "UNVALIDATED")
    assert lv.honest_footer(p)["local_money"] is False
    monkeypatch.setattr(savings_v2, "VALIDATION", "PASS")
    assert lv.honest_footer(p)["local_money"] is True


def test_missing_v2_part_is_unknown_not_zero(validated):
    p = _parts(b_usd=1.09)
    del p["V2"]
    f = lv.honest_footer(p)
    assert f["local_net_usd"] is None and f["local_money"] is False
