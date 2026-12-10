"""P2 #6, rewritten for UX-MONEY-1: the session line states real spend, never a net saving or a loss.

It used to print ``Net saved est. $X`` / ``NET LOSS est. -$X``. The owner rule (2026-12-08) allows one
savings figure on text surfaces, the upper bound; the line now says what was billed and over how many calls.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "src" / "llm_router" / "hooks" / "session-end.py"


def _load():
    cached = sys.modules.get("session_end_net_test")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location("session_end_net_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    sys.modules["session_end_net_test"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def se():
    return _load()


def _strip(s: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", s or "")


def test_free_only_session_reports_spend_and_no_saving(se):
    free = [{"input_tokens": 2000, "output_tokens": 1000, "cost_usd": 0.0}]
    line = _strip(se._net_session_line(free, []))
    assert "Session spend" in line and "no paid calls" in line and "n=1 session calls" in line
    assert "saved" not in line.lower() and "baseline" not in line


def test_overspend_prints_the_real_paid_cost_not_a_loss_figure(se):
    # A $0.10 paid draft on tiny work: the spend is shown; no NET LOSS, no signed dollar figure.
    free = [{"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.0}]
    paid = [{"input_tokens": 1500, "output_tokens": 0, "cost_usd": 0.10}]
    line = _strip(se._net_session_line(free, paid))
    assert "$0.1000 paid" in line
    assert "NET LOSS" not in line and "-$" not in line and "wasteful" not in line


def test_paid_spend_is_summed_across_tiers(se):
    free = [{"input_tokens": 10000, "output_tokens": 5000, "cost_usd": 0.0}]
    paid = [{"input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.02}]
    line = _strip(se._net_session_line(free, paid))
    assert "$0.0200 paid" in line and "n=2 session calls" in line
    assert "saved" not in line.lower()


def test_net_line_none_when_no_rows(se):
    assert se._net_session_line([], []) is None
