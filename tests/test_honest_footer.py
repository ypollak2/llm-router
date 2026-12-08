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


@pytest.fixture
def failed(monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")


def test_fail_shows_the_upper_bound_beside_the_ledger_floor(failed):
    """D-SV2-1: a FAIL verdict is not "no figure". The v2 net is shown as an upper bound NEXT TO the
    ledger floor; ``local_net_usd`` / ``local_money`` stay None so no surface can read the bound as a
    validated local net, and the word "saved" is never a bare claim (the tier label "not savings" is)."""
    p = _parts(b_usd=1.09, c_usd=0.4, v2_usd=7.77)
    f = lv.honest_footer(p)
    assert f["local_upper_usd"] == 7.77
    assert f["local_money"] is False and f["local_net_usd"] is None and f["local_validated"] is False
    assert f["local_steps"] == 10 and f["local_runs"] == 5          # the counts stay
    t = lv.render_saved(_fig(p), p)
    assert "10 steps served, 5 runs priced" in t
    assert "ledger floor ~$1.09" in t and "up to ~$7.77 (upper bound, v2)" in t   # the bound beside B
    assert "saved" not in t.replace("not savings", "") and "net (est.)" not in t
    assert lv.render_saved(_fig(p), p, short=True) == "<= ~$7.77 local (upper bd), floor ~$1.09 · today"


def test_fail_short_30d_slot_shows_the_ledger_floor_beside_the_bound(failed):
    """The 30d short slot carries the floor too (owner decision D-SV2-1: bound "next to the ledger floor"),
    keeping its sign; an unknown floor is n/a, never 0."""
    for floor, want in ((636.0, "~$636.00"), (-0.3, "-$0.30"), (-0.004, "-<$0.01"), (0.0, "~$0.00")):
        p = _parts(b_usd=floor, v2_usd=636.23)
        p["window"] = "30d"
        assert lv.render_saved(_fig(p), p, short=True) == f"<= ~$636.23 local (upper bd), floor {want} · 30d"
    p = _parts(b_usd=1.0, v2_usd=636.23)
    p["window"], p["B"]["usd"] = "30d", None
    assert lv.render_honest(lv.honest_footer(p), short=True) == "<= ~$636.23 local (upper bd), floor n/a · 30d"


def test_fail_with_a_positive_ledger_floor_shows_both_figures(failed):
    p = _parts(b_usd=1.09, c_usd=0.0, v2_usd=7.77, v2_n=10)   # v2_n=None keeps the helper default (b_n)
    t = lv.render_saved(_fig(p), p)
    assert "ledger floor ~$1.09" in t and "up to ~$7.77 (upper bound, v2)" in t
    assert "saved" not in t.replace("not savings", "")


def test_fail_with_a_negative_ledger_floor_still_shows_the_bound(failed):
    p = _parts(b_usd=-0.3, c_usd=0.4, v2_usd=7.77)
    t = lv.render_saved(_fig(p), p)
    assert "up to ~$7.77 (upper bound, v2)" in t and "ledger floor" in t
    assert "saved" not in t.replace("not savings", "")


def test_fail_with_a_non_positive_v2_net_shows_no_upper_bound_figure(failed):
    """``v2_usd`` None means UNKNOWN (v2 priced no step: ``v2_n=0``), which must not be read as the 0 of a
    rollup sum. A real 0.0 or a negative net has no bound to state either."""
    for v2_usd, v2_n in ((-0.2, None), (0.0, None), (None, 0), (-0.2, 10)):
        p = _parts(b_usd=1.09, c_usd=0.4, v2_usd=v2_usd, v2_n=v2_n if v2_n is not None else 10)
        t = lv.render_saved(_fig(p), p)
        assert "upper bound" not in t, (v2_usd, t)
        assert "$7.77" not in t and "saved" not in t.replace("not savings", ""), (v2_usd, t)


#: No footer test states a width of its own. The only visible-width bar in the repo for a status surface is
#: tests/test_statusline_tick.py's "output <= 200 visible chars in every state"; the FAIL footer is held to it.
FOOTER_MAX_CHARS = 200


def test_fail_footer_stays_within_the_status_surface_width(failed):
    """The FAIL footer adds the floor and the bound to the counts. Worst case: the longest window label,
    5-digit counts, a negative floor, a 5-figure bound, helper calls and a tier figure, all at once. Measured
    190 characters at the time of writing; a label that grows past 200 fails here."""
    p = _parts(a_usd=0.5, a_n=1234, b_usd=-0.3, b_n=98765, runs=4321, c_usd=0.4, v2_usd=12345.678)
    p["window"] = "lifetime"
    t = lv.render_saved(_fig(p), p)
    want = ("Local lifetime: 98,765 steps served, 4,321 runs priced · ledger floor -$0.30 · "
            "up to ~$12,345.68 (upper bound, v2) · helper calls 1,234 (not savings) · "
            "tier ~$0.40 est. (counterfactual, n=2)")
    assert t == want, t                            # something to check: every label is present
    assert len(t) <= FOOTER_MAX_CHARS, (len(t), t)
    assert lv.render_saved(_fig(p), p, short=True) == "<= ~$12,345.68 local (upper bd), floor -$0.30 · lifetime"


def test_status_line_bound_prints_like_the_footer_two_decimals_with_a_tilde(failed):
    """Review: the status line printed ``<= $41.5`` style figures while the footer printed ``up to ~$41.53``."""
    assert lv._upper_text(41.53) == "<= ~$41.53" and lv._upper_text(1234.5) == "<= ~$1,234.50"
    p = _parts(b_usd=1.09, v2_usd=41.53)
    assert "up to ~$41.53" in lv.render_saved(_fig(p), p)
    assert lv.render_saved(_fig(p), p, short=True) == "<= ~$41.53 local (upper bd), floor ~$1.09 · today"
    huge = lv._upper_text(1e19)                       # past the budget: scientific, never cut digits
    assert len(huge) <= lv.SHORT_UPPER_BUDGET and "e+19" in huge, huge
    assert len(lv._upper_text(123_456_789_012.34)) <= lv.SHORT_UPPER_BUDGET


def test_fail_floor_under_half_a_cent_keeps_its_sign(failed):
    """A ledger loss of a fraction of a cent is not ``~$0.00`` (break-even): it prints ``-<$0.01``."""
    for floor, want in ((-0.004, "-<$0.01"), (-0.002, "-<$0.01")):
        p = _parts(b_usd=floor, v2_usd=7.77)
        t = lv.render_saved(_fig(p), p)
        assert f"ledger floor {want}" in t and "~$0.00" not in t, (floor, t)
    # the rounding rule's other sides are unchanged
    p = _parts(b_usd=0.0, v2_usd=7.77)
    assert "ledger floor ~$0.00" in lv.render_saved(_fig(p), p)


def test_unvalidated_shows_no_local_money_even_when_b_is_positive(monkeypatch):
    monkeypatch.setattr(savings_v2, "VALIDATION", "UNVALIDATED")
    p = _parts(b_usd=1.09, c_usd=0.4, v2_usd=7.77)
    f = lv.honest_footer(p)
    assert f["local_money"] is False and f["local_net_usd"] is None and f["local_validated"] is False
    assert f["local_upper_usd"] is None and f["local_steps"] == 10 and f["local_runs"] == 5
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


def test_fail_gate_reads_the_constant_at_call_time(monkeypatch):
    p = _parts(b_usd=1.09, v2_usd=0.42)
    monkeypatch.setattr(savings_v2, "VALIDATION", "UNVALIDATED")
    assert lv.honest_footer(p)["local_upper_usd"] is None
    monkeypatch.setattr(savings_v2, "VALIDATION", "FAIL")
    assert lv.honest_footer(p)["local_upper_usd"] == 0.42
    monkeypatch.setattr(savings_v2, "VALIDATION", "PASS")
    assert lv.honest_footer(p)["local_upper_usd"] is None


def test_missing_v2_part_is_unknown_not_zero(validated):
    p = _parts(b_usd=1.09)
    del p["V2"]
    f = lv.honest_footer(p)
    assert f["local_net_usd"] is None and f["local_money"] is False
