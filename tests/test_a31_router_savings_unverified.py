"""A saving nobody observed being used is not a headline saving.

Measured 2026-09-24 over all 8,969 savings_stats rows:

    host / writer                                   rows   saved     gated?
    claude_code, hook, after the realized gate     1,081   $0.00     yes
    claude_code, hook, before the gate                67   $1.13     no
    claude_code, agentic telemetry (hardcoded)       517   $103.40   no — flat $0.20
    router / gateway / sdk (log_receipt_savings)   7,304   $6.29     no

Only the UserPromptSubmit hook's `realized` gate observes whether a routed answer
REPLACED Claude's turn. Everything else is kept and shown as "unverified", and
never enters a headline. The ONE place that decides this is
`savings.VERIFIED_SAVED_SQL`; every query site goes through it.
"""
from __future__ import annotations

import asyncio
import pathlib
import sqlite3
from datetime import datetime, timezone

from llm_router import dashboard_data
from llm_router.savings import (
    REALIZED_GATE_SINCE, UNVERIFIED_CALLS_SQL, UNVERIFIED_SAVED_SQL,
    VERIFIED_SAVED_SQL,
)

_DDL = """CREATE TABLE savings_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL, session_id TEXT, task_type TEXT,
    estimated_claude_cost_saved REAL NOT NULL, external_cost REAL DEFAULT 0,
    model_used TEXT, host TEXT, input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0, mode TEXT, is_simulated INTEGER)"""

_NOW = datetime.now(timezone.utc).isoformat()
_PRE_GATE = "2026-09-01T12:00:00+00:00"

#: (label, timestamp, host, model, saved, mode) — distinct powers of two so
#: every sum identifies exactly which rows it included. PR5 follow-up
#: (external review, 2026-09-24): `mode` joined host/model/timestamp in the
#: verified predicate — a mode="echo"/NULL row is a discarded draft or an
#: unmeasured one, never verified regardless of host. Only "hook, gated" was
#: ever meant to represent a REALIZED hook row, so it is the only one that
#: carries mode="block"; every other writer here (router/gateway/sdk/
#: agentic-as-hook/pre-gate) never stamps mode at all in production, so NULL
#: is the honest value for them, not a test simplification.
_ROWS = [
    ("hook, gated",        _NOW,      "claude_code", "ollama/qwen3.5:latest",     0.5,  "block"),
    ("router",             _NOW,      "router",      "ollama/qwen3-coder:30b",    1.0,  None),
    ("gateway",            _NOW,      "gateway",     "ollama/qwen3.5:latest",     2.0,  None),
    ("sdk",                _NOW,      "sdk",         "ollama/qwen3.5:latest",     4.0,  None),
    ("NULL host",          _NOW,      None,          "ollama/qwen3.5:latest",     8.0,  None),
    ("agentic as hook",    _NOW,      "claude_code", "llm_router-agentic-router", 16.0, None),
    ("hook, pre-gate",     _PRE_GATE, "claude_code", "ollama/qwen3.5:latest",     32.0, "block"),
]


def _db(tmp_path, rows=_ROWS) -> pathlib.Path:
    path = tmp_path / "usage.db"
    conn = sqlite3.connect(path)
    conn.execute(_DDL)
    for row in rows:
        _, ts, host, model, saved = row[:5]
        mode = row[5] if len(row) > 5 else None
        conn.execute(
            "INSERT INTO savings_stats (timestamp, session_id, task_type, "
            "estimated_claude_cost_saved, model_used, host, mode, is_simulated) "
            "VALUES (?, 's1', 'query', ?, ?, ?, ?, 0)",
            (ts, saved, model, host, mode))
    conn.commit()
    conn.close()
    return path


def _sums(path) -> tuple[float, float, int]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            f"SELECT SUM({VERIFIED_SAVED_SQL}), SUM({UNVERIFIED_SAVED_SQL}), "
            f"SUM({UNVERIFIED_CALLS_SQL}) FROM savings_stats").fetchone()
    finally:
        conn.close()


# ── The predicate ─────────────────────────────────────────────────────────

def test_premise_the_pre_gate_row_is_before_the_gate():
    assert _PRE_GATE < REALIZED_GATE_SINCE < _NOW


def test_only_the_gated_hook_row_is_verified(tmp_path):
    verified, unverified, n = _sums(_db(tmp_path))
    assert verified == 0.5
    # Phase 0.2b: the agentic flat credit (16) is in NEITHER figure.
    assert unverified == 1 + 2 + 4 + 8 + 32
    assert n == 5


def test_verified_unverified_and_excluded_partition_the_ledger(tmp_path):
    """Every row lands in exactly one bucket: verified, unverified, or — since
    Phase 0.2b — excluded (the legacy flat agentic credit, read-time only)."""
    from llm_router.savings import is_excluded_saving
    verified, unverified, _ = _sums(_db(tmp_path))
    excluded = sum(r[4] for r in _ROWS if is_excluded_saving(r[3]))
    assert excluded == 16
    assert verified + unverified + excluded == sum(r[4] for r in _ROWS)


def test_an_unknown_host_is_unverified_not_dropped_and_not_verified(tmp_path):
    """S9: unknown must not render as the favourable answer — and must not
    vanish either, or the partition above silently stops adding up."""
    only_null = [r for r in _ROWS if r[2] is None]
    verified, unverified, n = _sums(_db(tmp_path, only_null))
    assert (verified, unverified, n) == (0, 8.0, 1)


# ── The surfaces ──────────────────────────────────────────────────────────

def test_query_window_keeps_unverified_out_of_the_headline(tmp_path):
    t = dashboard_data.query_window("lifetime", db_path=_db(tmp_path))
    assert t.saved_usd == 0.5
    assert t.unverified_saved_usd == 47.0
    assert t.unverified_calls == 5
    # The existing invariant still holds over the verified figure.
    assert t.saved_usd == sum(s["saved_usd"] for s in t.by_source.values())


def test_query_daily_keeps_unverified_out_of_the_chart(tmp_path):
    recent = [r for r in _ROWS if r[1] == _NOW]
    rows = dashboard_data.query_daily(14, db_path=_db(tmp_path, recent))
    assert sum(r.saved_usd for r in rows) == 0.5
    assert sum(r.unverified_saved_usd for r in rows) == 1 + 2 + 4 + 8


def test_the_savings_report_labels_unverified_beside_the_verified_total(
        tmp_path, monkeypatch):
    """2026-09-27: the report used to print TWO disagreeing totals — a
    `canonical_savings()` headline (a different table subset) and this
    hand-rolled "savings_stats ledger" line beneath it. Both are gone; the
    ONE headline now comes from `dashboard_data.summary()` (the same
    function `llm-router status`/`gain`/the statusline call).

    A later fix (same date) merges the verified+unverified split into ONE
    always-shown estimate (`Summary.display()`) rather than printing them
    side by side — see `Summary.estimated_usd`'s docstring for why
    "verified"/"unverified" no longer reach this surface, and
    `test_r8_one_savings_truth.py` for the cross-surface consistency pin.
    """
    from llm_router.commands import savings_report
    monkeypatch.setattr(savings_report, "_get_db_path", lambda: _db(tmp_path))
    out = savings_report.render_savings_report("all")
    # 0.50 (verified) + 47.00 (unverified: 1+2+4+8 = router/gateway/sdk/NULL
    # host, plus the 32 pre-gate row) = 47.50, n = 1 + 5 = 6. The agentic
    # flat credit (16) is excluded entirely since Phase 0.2b.
    # UX-MONEY-1: neither the est./verified segments nor the merged sum reach the report; its only
    # savings text is the upper bound (or "no bound yet" when v2 priced nothing in the window).
    assert "no bound yet" in out or "upper bound" in out, out
    for banned in ("$47.00", "$47.50", "$0.50", "est. saved", "verified saved"):
        assert banned not in out, (banned, out)
    assert "unverified" not in out.lower() and "measured" not in out.lower()


def test_the_savings_report_still_shows_the_verified_figure_when_nothing_is_unverified(
        tmp_path, monkeypatch):
    """The headline ALWAYS shows a figure — even when nothing is unverified —
    rather than hiding it (a window with real routing traffic but zero
    confirmed saving used to render identically to a window with none at
    all). 2026-09-27: it is the ONE merged estimate, not a separate verified
    clause."""
    from llm_router.commands import savings_report
    gated = [r for r in _ROWS if r[0] == "hook, gated"]
    monkeypatch.setattr(savings_report, "_get_db_path",
                        lambda: _db(tmp_path, gated))
    out = savings_report.render_savings_report("all")
    assert "no bound yet" in out or "upper bound" in out, out    # a headline is always shown
    assert "$0.50" not in out and "verified saved" not in out
    assert "est. saved" not in out and "unverified" not in out.lower()


def test_no_surface_labels_the_split_as_money():
    """UX-MONEY-1 replaced ``unverified_note``'s ``+ $X unverified, n=N`` (and ``label_money``'s
    ``$X real dollars avoided``) with the one bound line. The classification SQL survives; the labels
    are gone from the module, and no surface prints the split as money."""
    import llm_router.savings as savings
    from llm_router import ledger_view

    assert not hasattr(savings, "unverified_note") and not hasattr(savings, "label_money")
    assert "unverified_note" not in savings.__all__ and "label_money" not in savings.__all__
    # the one money line still names its window and says "upper bound", nothing else about money
    assert ledger_view.render_honest({
        "window": "today", "local_net_usd": 106.49, "local_upper_usd": 6.25, "local_money": True,
        "local_steps": 7006, "local_runs": 1, "local_validated": True, "bound_predates_w1": False,
        "ledger_floor_usd": -61.78, "helper_calls": 0, "tier_est_usd": 0.0, "tier_n": 0,
        "na_reason": None}, short=True) == "up to $6.25 (upper bound) · today"


# ── The writer that mislabelled itself ────────────────────────────────────

def test_agentic_telemetry_no_longer_claims_the_hook_host(tmp_path, monkeypatch):
    from llm_router.agentic import telemetry
    db = tmp_path / "agentic.db"
    monkeypatch.setenv("LLM_ROUTER_DB_PATH", str(db))
    # Phase 0.2b: only a completed delegation with measured tokens is written.
    asyncio.run(telemetry.record_delegation_savings(
        {"outcome": "complete", "savings": {"saved_usd": 0.2, "actual_usd": 0.0},
         "usage": {"input_tokens": 1000, "output_tokens": 200}}))
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT host FROM savings_stats").fetchall()
    finally:
        conn.close()
    assert rows == [("agentic",)], rows


def test_a_table_predating_host_counts_as_unverified_not_as_an_error(tmp_path):
    """Old schemas cannot say who wrote a row, but CAN say it was production
    (is_simulated=0): everything is unverified, and the query still answers
    instead of failing (Codex Stop printed $0 for it)."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE savings_stats (timestamp TEXT, "
                 "estimated_claude_cost_saved REAL, is_simulated INTEGER)")
    conn.execute("INSERT INTO savings_stats VALUES (?, 1.25, 0)", (_NOW,))
    conn.commit()
    conn.close()
    t = dashboard_data.query_window("lifetime", db_path=path)
    assert (t.saved_usd, t.unverified_saved_usd, t.unverified_calls) == (0.0, 1.25, 1)
    rows = dashboard_data.query_daily(14, db_path=path)
    assert sum(r.unverified_saved_usd for r in rows) == 1.25


def test_a_table_predating_provenance_too_contributes_nothing(tmp_path):
    """Measured 2026-09-27: savings_stats was read with NO provenance filter
    at all — the one gap `usage`/`claude_usage`/`codex_usage`/`gemini_usage`
    didn't have. A savings_stats table with no `is_simulated` column at all
    (predating even that) is now held to the SAME rule ACC-01 established for
    every other table: unknown provenance is dropped from the money figure
    entirely, not folded into "unverified" — a test-fixture row must not read
    as a real, if unconfirmed, user saving."""
    path = tmp_path / "no_provenance.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE savings_stats (timestamp TEXT, "
                 "estimated_claude_cost_saved REAL)")
    conn.execute("INSERT INTO savings_stats VALUES (?, 1.25)", (_NOW,))
    conn.commit()
    conn.close()
    t = dashboard_data.query_window("lifetime", db_path=path)
    assert (t.saved_usd, t.unverified_saved_usd, t.unverified_calls) == (0.0, 0.0, 0)


def test_the_python_twin_agrees_with_the_sql_row_for_row(tmp_path):
    """surface_status sums in Python; the rule must not fork. Includes a
    mixed-case agentic model, because SQLite LIKE is case-insensitive.
    mode="block" on both extra rows: each tests a DIFFERENT exclusion (agentic
    model / NULL model), so mode must not be the confounding reason they
    fail verification."""
    from llm_router.savings import is_verified_saving
    rows = _ROWS + [("agentic, mixed case", _NOW, "claude_code",
                     "LLM_Router-Agentic-Router", 64.0, "block"),
                    ("NULL model", _NOW, "claude_code", None, 128.0, "block")]
    path = _db(tmp_path, rows)
    conn = sqlite3.connect(path)
    try:
        sql = conn.execute(
            f"SELECT host, model_used, timestamp, mode, "
            f"CASE WHEN {VERIFIED_SAVED_SQL} > 0 THEN 1 ELSE 0 END "
            f"FROM savings_stats ORDER BY id").fetchall()
    finally:
        conn.close()
    assert len(sql) == len(rows)
    assert sum(r[4] for r in sql) == 1, "premise: exactly one verified row seeded"
    for host, model, ts, mode, verified in sql:
        assert is_verified_saving(host, model, ts, mode) == bool(verified), (
            host, model, ts, mode
        )
