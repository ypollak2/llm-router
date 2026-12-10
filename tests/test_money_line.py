"""Money must be measured, modelled, or absent — never ambiguous.

A user read `💰 $0.67` on the statusline as what their session had cost. It was
estimated savings. Investigating that turned up three compounding defects:

  * the figure was unlabelled and sat beside two quota percentages;
  * there was no cost field at all — every surface could say what was SAVED and
    none could say what anything COST, so the reader was hunting a number that
    did not exist;
  * `session_spend.json`, the only genuinely measured money figure on disk, was
    written by the routing path and read by no surface.

These tests hold the repaired contract.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from llm_router.dashboard_data import (
    COVERAGE_CALLOUT_PCT,
    SPEND_FLOOR_USD,
    WindowTotals,
    session_spend_usd,
)

REPO = Path(__file__).resolve().parent.parent


# ── cost is actually computed ─────────────────────────────────────────────────


def test_window_totals_carries_a_cost_field():
    """There was no cost field for a long time; that was the root defect."""
    assert hasattr(WindowTotals, "__dataclass_fields__")
    assert "cost_usd" in WindowTotals.__dataclass_fields__


def test_uncosted_sources_are_named_not_counted_as_free():
    """`0.00` must not stand in for `not measured`.

    The per-platform tables carry `cost_saved_usd`, a savings column. A source
    contributing calls but no cost says so, the same way the quota placeholder
    distinguishes unknown from zero.
    """
    from llm_router.dashboard_data import query_window

    db = Path(pytest.importorskip("tempfile").mkdtemp()) / "usage.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE claude_usage (timestamp TEXT, tokens_used INT, cost_saved_usd REAL, "
        "is_simulated INTEGER)"
    )
    # Store UTC, as the real writers do. The window filter is
    # `date(timestamp,'localtime') = date('now','localtime')`, so a row written
    # in localtime gets converted a SECOND time and lands on the wrong day
    # whenever the doubled offset crosses midnight — which is how this passed
    # all afternoon and failed near a boundary.
    conn.execute("INSERT INTO claude_usage VALUES (datetime('now'), 100, 1.5, 0)")
    conn.commit()
    conn.close()

    totals = query_window("today", db_path=db)
    # PR6: `claude_usage` has no "used" column, so its saving can never be
    # verified — it lands in `unverified_saved_usd`, not the headline.
    assert totals.saved_usd == 0.0
    assert totals.unverified_saved_usd == pytest.approx(1.5)
    assert totals.cost_usd == 0.0
    assert "claude_usage" in totals.uncosted_sources, (
        "a table contributing calls but no cost must be named, so a $0.00 total "
        "is never read as 'this was free'"
    )


def test_session_spend_distinguishes_unknown_from_zero(tmp_path):
    assert session_spend_usd(state_dir=tmp_path) is None
    (tmp_path / "session_spend.json").write_text(json.dumps({"total_usd": 0.0}))
    assert session_spend_usd(state_dir=tmp_path) == 0.0


# ── one aggregation, one renderer ─────────────────────────────────────────────


def test_statusline_delegates_both_total_and_format():
    """INV-COST-004 said surfaces delegate the aggregation. It was a comment,
    and the statusline violated its spirit for a year by resolving no
    interpreter and printing nothing at all. Make it a test.

    Delegating the FORMAT matters as much as the total: every surface invented
    its own money format, and the two that mattered disagreed.
    """
    # P0.9-c: the figure is computed by the detached refresher (statusline_segments); P3.4-B2: it
    # calls ledger_view.window_summary("today") -- the function dashboard_data.summary() itself
    # delegates to -- and formats through ledger_view.show(); the script only prints the cache.
    root = REPO / "src" / "llm_router"
    seg = (root / "statusline_segments.py").read_text()
    src = (root / "hooks" / "statusline-command.sh").read_text() + seg

    assert "ledger_view" in seg and "window_summary(" in seg and ".show(" in seg, (
        "the statusline formats money itself instead of delegating to "
        "ledger_view.window_summary()/show(), which is how the surfaces drifted apart"
    )
    assert not re.search(r"SUM\(\s*cost", src, re.I), (
        "the statusline is running its own cost SQL again — the v9.3 drift class"
    )


def test_coverage_callout_threshold_is_reachable():
    """A threshold nothing can trip is decoration."""
    assert 0 < COVERAGE_CALLOUT_PCT < 100
    assert SPEND_FLOOR_USD > 0
