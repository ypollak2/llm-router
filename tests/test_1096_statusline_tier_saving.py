"""#1096 (owner 2026-12-22, Telegram 2א): the status line's separate, labelled tier-saving ESTIMATE segment.

``llm-router proxy stats --days 1 --json`` reports ``tiers.est_saving_usd`` / ``tiers.calls`` for the
proxy's Claude-tier rewrite. The status line shows them as ``💲 ~$X est. tier saving·24h n=N calls``:
its own segment, never added to the 💰 upper bound, refreshed by the detached segment refresher (10 min
cache) so the render path (bash) never imports llm_router.
"""

# ruff: noqa: F811  (the imported `home` fixture is requested by argument name)
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_p09c_statusline_budget import HOT_PATH_ALLOWED, SEGMENTS, STATUSLINE, _run, _stdin  # noqa: E402
from test_p09c_statusline_budget import SID, home  # noqa: E402,F401,F811  (home is a fixture)

from test_ux_mcp_doc_polish import BUSY, _cols, _shell  # noqa: E402

from llm_router import statusline_segments as seg  # noqa: E402

MONEY = {"money": "up to $9.99 (upper bound)", "money_n": "12", "money_win": "today", "money_unit": "steps"}


def _write(home: Path, age_s: float = 0.0, tier_age_s: float = 5.0, **fields) -> None:
    kv = {"v": "1", "written": str(int(time.time() - age_s)), "health": "ok", **fields}
    if "tier_saving" in kv and "tier_at" not in kv:
        kv["tier_at"] = str(int(time.time() - tier_age_s))
    (home / ".llm-router" / f"statusline_seg_{SID}.kv").write_text("".join(f"{k}={v}\n" for k, v in kv.items()))


def _out(home, tmp_path, **stdin_extra) -> str:
    out, _ = _run(home, tmp_path, _stdin(tmp_path, **stdin_extra))
    return out


TIER = {"tier_saving": "2.13", "tier_n": "246"}


# (a) shown when > 0, labelled as an estimate, with its n --------------------------------------------------

def test_segment_is_shown_with_estimate_label_window_and_n(home, tmp_path):
    _write(home, usage="ok", session_pct="5", weekly_pct="2", **TIER)     # room: no 💰 beside it
    out = _out(home, tmp_path, cwd="/tmp/p")
    assert "💲 ~$2.13 est. tier saving·24h n=246 calls" in out, out


# (b) hidden on 0 / negative / missing / unparsable / stale ------------------------------------------------

@pytest.mark.parametrize("fields", [
    {"tier_saving": "0.00", "tier_n": "5"},
    {"tier_saving": "-1.20", "tier_n": "5"},
    {"tier_saving": "abc", "tier_n": "5"},
    {"tier_saving": "$(touch /tmp/x)", "tier_n": "5"},
    {"tier_saving": "2.13", "tier_n": "x"},
    {"tier_saving": "2.13", "tier_n": "0"},
    {"tier_saving": "2.13"},
    {"tier_n": "5"},
    {},
])
def test_segment_is_hidden_when_zero_negative_missing_or_unparsable(home, tmp_path, fields):
    _write(home, **MONEY, **fields)
    out = _out(home, tmp_path)
    assert "💲" not in out and "tier saving" not in out, out
    assert "💰" in out                                     # something to check: the line itself rendered


def test_segment_is_hidden_when_the_figure_is_older_than_two_ttls(home, tmp_path):
    assert seg.TIER_HIDE_S == 2 * seg.TIER_TTL_S == 1200
    _write(home, **MONEY, **TIER, tier_at=str(int(time.time()) - 1300))
    assert "💲" not in _out(home, tmp_path)
    _write(home, **MONEY, **TIER, tier_at=str(int(time.time()) - 1100))
    assert "💲" in _out(home, tmp_path)                    # inside two TTLs: one missed refresh is tolerated


def test_segment_is_hidden_when_tier_at_is_missing_or_in_the_future(home, tmp_path):
    _write(home, **MONEY, **TIER, tier_at="")
    assert "💲" not in _out(home, tmp_path)
    _write(home, **MONEY, **TIER, tier_at=str(int(time.time()) + 3600))
    assert "💲" not in _out(home, tmp_path)


# (c) the 10 minute cache: fresh is served, stale refreshes (in the background) -------------------------------

@pytest.fixture
def own_home(tmp_path, monkeypatch):
    """The state dir IS the router's home (the guard `snap_segment` uses), so `proxy stats` and the segment agree."""
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    return tmp_path


def _ledger_stub(monkeypatch, saving, calls, seen: list):
    from llm_router.proxy import ledger

    def fake_read_rows(path=None, days=None, **kw):
        seen.append(days)
        return []

    monkeypatch.setattr(ledger, "read_rows", fake_read_rows)
    monkeypatch.setattr(ledger, "stats", lambda rows: {"tiers": {"est_saving_usd": saving, "calls": calls}})


def test_a_fresh_cache_is_served_without_reading_the_ledger(tmp_path, monkeypatch):
    seen: list = []
    _ledger_stub(monkeypatch, 9.99, 9, seen)
    now = 1_800_000_000.0
    (tmp_path / "proxy_calls.jsonl").write_text("")
    (tmp_path / seg.TIER_CACHE_NAME).write_text(json.dumps({"at": now - 599, "saving": 2.13, "calls": 246}))
    got = seg.tier_saving_segment(str(tmp_path), now)
    assert got == {"tier_saving": "2.13", "tier_n": "246", "tier_at": str(int(now - 599))}
    assert seen == []                                      # nothing was computed


def test_a_stale_cache_is_recomputed_over_24h_and_rewritten(own_home, tmp_path, monkeypatch):
    seen: list = []
    _ledger_stub(monkeypatch, 4.5, 77, seen)
    now = 1_800_000_000.0
    (tmp_path / "proxy_calls.jsonl").write_text("")
    (tmp_path / seg.TIER_CACHE_NAME).write_text(json.dumps({"at": now - 601, "saving": 2.13, "calls": 246}))
    got = seg.tier_saving_segment(str(tmp_path), now)
    assert seen == [1]                                     # `proxy stats --days 1`
    assert got["tier_saving"] == "4.50" and got["tier_n"] == "77"
    assert json.loads((tmp_path / seg.TIER_CACHE_NAME).read_text())["at"] == now


@pytest.mark.parametrize("stats", [(0.0, 5), (-0.7, 5), (None, 5), ("x", 5), (1.0, None), (0.004, 5)])
def test_no_keys_unless_the_saving_is_positive(own_home, tmp_path, monkeypatch, stats):
    _ledger_stub(monkeypatch, *stats, [])
    (tmp_path / "proxy_calls.jsonl").write_text("")
    assert seg.tier_saving_segment(str(tmp_path), 1_800_000_000.0) == {}


def test_no_ledger_is_no_segment_and_no_exception(own_home, tmp_path):
    assert seg.tier_saving_segment(str(tmp_path), 1_800_000_000.0) == {}


def test_compute_includes_the_tier_part(own_home, tmp_path, monkeypatch):
    _ledger_stub(monkeypatch, 2.13, 246, [])
    (tmp_path / "proxy_calls.jsonl").write_text("")
    got = seg.compute(str(tmp_path), "", "", {}, 1_800_000_000.0)
    assert (got["tier_saving"], got["tier_n"]) == ("2.13", "246")
    assert "money" not in got or "2.13" not in got["money"]


def test_a_stale_kv_renders_at_once_and_a_detached_refresh_replaces_it(home, tmp_path):
    _write(home, age_s=100, **MONEY, **TIER)               # 100 s old: past the 30 s TTL
    kv = home / ".llm-router" / f"statusline_seg_{SID}.kv"
    before = kv.read_text()
    out, _ = _run(home, tmp_path, _stdin(tmp_path))
    assert kv.read_text() == before                        # the render returned before the refresher rewrote it
    assert "💲 ~$2.13" in out                               # the stale figure still renders
    end = time.monotonic() + 30
    while time.monotonic() < end and kv.read_text() == before:
        time.sleep(0.1)
    assert kv.read_text() != before                        # the detached refresh ran (no ledger: no tier keys now)
    assert "tier_saving" not in kv.read_text()


# (d) width / drop order: the same class as 💰 -----------------------------------------------------------------

FULL = {**MONEY, **TIER, "mix_local": "3", "mix_paid": "1", "mix_sub": "9", "mix_unc": "0", "mix_n": "13",
        "mix_win": "session", "last": "claude-haiku-4-5 via proxy-tiers with a long name", "last_stale": "0",
        "usage": "ok", "session_pct": "37", "weekly_pct": "41", "reset": "2h15m", "ctx_human": "123k", "ctx_pct": "42",
        "helper_n": "4", "wt": "on:codex,gemini"}


def test_over_120_columns_the_tier_segment_is_dropped_with_money_not_before_it(home, tmp_path):
    _write(home, **FULL)
    out = _out(home, tmp_path, cwd=str(tmp_path / ("a-very-long-project-directory-name-" * 3)))
    assert "+" in out and "more: llm-router status" in out, out    # something was dropped: the width limit bit
    assert "💰" in out and "💲 ~$2.13" in out, out               # both survive, as one class
    assert "⚖" not in out and "🔧" not in out and "🔀" not in out, out   # the droppable ones went first


def _row(tmp_path, **kv) -> str:
    return _shell(tmp_path, **kv).strip().splitlines()[0]


def test_busy_fixture_with_tier_keys_fits_120_columns_and_keeps_the_short_tier_segment(tmp_path):
    row = _row(tmp_path, tier_saving="2.13", tier_n="246", tier_at=str(int(time.time())), **BUSY)
    assert _cols(row) <= 120, (_cols(row), row)
    assert "💲 ~$2.13 est." in row and "tier saving" not in row, row     # shortened, never dropped
    assert "💰" in row and "up to $43.47 (upper bound)" in row, row


def test_the_full_form_is_used_when_there_is_room(home, tmp_path):
    _write(home, usage="ok", session_pct="5", weekly_pct="2", **TIER)
    out = _out(home, tmp_path, cwd="/tmp/p")
    row = out.strip().splitlines()[0]
    assert _cols(row) <= 120 and "more: llm-router status" not in row, row
    assert "💲 ~$2.13 est. tier saving·24h n=246 calls" in row, row


# (e) the render path never imports llm_router -----------------------------------------------------------------

def test_the_cache_hit_render_with_the_segment_starts_no_python(home, tmp_path):
    _write(home, **MONEY, **TIER)
    out, spawned = _run(home, tmp_path, _stdin(tmp_path))
    assert "💲" in out, out
    assert not set(spawned) - HOT_PATH_ALLOWED, f"the render started {spawned}"


def test_the_render_script_has_no_python_in_the_tier_block():
    body = STATUSLINE.read_text()
    block = body[body.index("#1096 (owner") if "#1096 (owner" in body else body.index("# #1096 (owner"):]
    block = block[:block.index("# Owner decision 2026-12-07")]
    assert "python" not in block and "llm_router" not in block.replace("statusline_segments.py", "")


def test_the_refresher_module_does_not_import_llm_router_unless_it_must_read_the_ledger(tmp_path):
    """Loading the script file (as the shell does, with -I) and serving a fresh tier cache imports no llm_router."""
    (tmp_path / "statusline_tier_saving.json").write_text(json.dumps({"at": 1_800_000_000.0 - 5, "saving": 2.13, "calls": 3}))
    code = (
        "import runpy, sys\n"
        f"ns = runpy.run_path({str(SEGMENTS)!r}, run_name='seg')\n"
        f"print(ns['tier_saving_segment']({str(tmp_path)!r}, 1800000000.0))\n"
        "print(sorted(m for m in sys.modules if m == 'llm_router' or m.startswith('llm_router.')))\n"
    )
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    first, second = r.stdout.strip().splitlines()
    assert "'tier_saving': '2.13'" in first, first
    assert second == "[]", second


# (f) the 💰 figure is untouched, and nothing is summed -----------------------------------------------------------

def test_the_money_figure_is_the_same_with_and_without_the_tier_segment(home, tmp_path):
    _write(home, **MONEY)
    without = _out(home, tmp_path)
    _write(home, **MONEY, **TIER)
    with_tier = _out(home, tmp_path)
    money = "💰 up to $9.99 (upper bound)·today n=12 steps"
    assert money in without and money in with_tier
    assert "up to $12.12" not in with_tier and "$12.12" not in with_tier       # 9.99 + 2.13: never summed
    assert with_tier.count("$9.99") == 1 and with_tier.count("💰") == 1      # one 💰 figure, unchanged
    assert with_tier.index("💰") < with_tier.index("💲")                      # the estimate sits beside it, apart


def test_the_segment_is_never_printed_as_savings_or_added_to_money_in_the_producer():
    src = Path(seg.__file__).read_text()
    assert 'out["money"]' in src and "tier_saving" not in src.split("def money_segment")[1].split("def tier_saving_segment")[0]


# (g) a failed pass is not cached; the home guard; the tmp cleanup ------------------------------------------------

def test_a_failed_ledger_pass_is_not_cached_and_the_next_refresh_retries(own_home, monkeypatch):
    from llm_router.proxy import ledger

    (own_home / "proxy_calls.jsonl").write_text("")

    def boom(*a, **kw):
        raise RuntimeError("ledger busy")

    monkeypatch.setattr(ledger, "read_rows", boom)
    assert seg.tier_saving_segment(str(own_home), 1_800_000_000.0) == {}
    assert not (own_home / seg.TIER_CACHE_NAME).exists()          # nothing cached: no 10-minute blackout
    seen: list = []
    _ledger_stub(monkeypatch, 2.13, 246, seen)
    assert seg.tier_saving_segment(str(own_home), 1_800_000_100.0)["tier_saving"] == "2.13"
    assert seen == [1]


def test_an_absent_ledger_is_cached_as_unknown(own_home):
    assert seg.tier_saving_segment(str(own_home), 1_800_000_000.0) == {}
    assert json.loads((own_home / seg.TIER_CACHE_NAME).read_text())["saving"] is None


def test_a_state_dir_that_is_not_the_routers_home_has_no_segment(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    seen: list = []
    _ledger_stub(monkeypatch, 2.13, 246, seen)
    (other / "proxy_calls.jsonl").write_text("")
    assert seg.tier_saving_segment(str(other), 1_800_000_000.0) == {}
    assert seen == [] and not (other / seg.TIER_CACHE_NAME).exists()


def test_prune_removes_old_tier_cache_tmp_files(tmp_path):
    import os

    old = tmp_path / "statusline_tier_saving.json.123.tmp"
    old.write_text("{}")
    os.utime(old, (1, 1))
    seg._prune(str(tmp_path))
    assert not old.exists()
