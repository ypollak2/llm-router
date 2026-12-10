"""UX-MONEY-1 — savings are shown ONE way: ``up to $X (upper bound)``.

Owner rule (2026-12-08): the only savings figure on any text surface is the savings v2 upper bound,
``up to $X.XX (upper bound)`` (``ledger_view.upper_bound`` / ``render_honest``). Never a floor, an exact or
signed figure, "est. saved", "verified saved", "lifetime", a per-year projection or a percentage saved. Real
billed spend ("spent $X") is not a saving and stays; ``--json`` outputs keep their raw fields.

Closes UX-02..07, UX-09 (status-bar money segment, PostToolUse VALUE hint), UX-16 and the statusline
fallback branches. Two kinds of test:

* a grep-gate: an AST walk over the string constants (f-string parts included, docstrings left out) of
  every ``.py`` under ``src/`` and the repo-root ``hooks/``, plus the shipped rules file and the statusline
  script, so a banned money string cannot come back by another door;
* behaviour tests that run the real surfaces and assert the text carries the bound and none of the banned
  forms.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import re
import sqlite3
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
HOOKS = REPO / "hooks"

#: Banned in a user-facing string. ``saved $`` / ``Saved ~$`` are the "a dollar figure called a saving"
#: shapes; ``/yr`` is the per-year projection. The last four (UX-MONEY-1 / `llm-router summary`) are the
#: exact figures and labels the one-money-line rule replaces: an avoided dollar, the realized/unverified
#: dollar split, the always-premium counterfactual line with its percentage, and a percentage-saved figure.
BANNED = (
    re.compile(r"saved\s*\$"),
    re.compile(r"est\.\s*saved"),
    re.compile(r"(?i)verified (net )?saved"),
    re.compile(r"/yr\b"),
    re.compile(r"Saved:?\s*~\$"),
    re.compile(r"Saved:\s*est\."),
    re.compile(r"\(\d*\.?\d*x cheaper\)|\bx cheaper\b"),
    re.compile(r"(?i)\bnet saved\b"),
    re.compile(r"(?i)this call saved"),
    re.compile(r"\}\s*saved\b"),          # an f-string ``{x} saved`` (matched on the unparsed JoinedStr)
    re.compile(r"saved \(\d+%|%\s*saved"),
    re.compile(r"NET LOSS"),
    re.compile(r"dollars avoided"),
    re.compile(r"(?i)\$\s*[\d{][^\"']{0,30}\bunverified\b|\bunverified\b[^\"']{0,30}\$"),  # "+ $0.12 unverified"
    re.compile(r"always-premium"),
    re.compile(r"(?i)(\$|usd)[^\"']{0,30}\(\s*\{?[\d.]+%"),                     # a dollar next to a % figure
    # UX-POLISH-1: the `test-delta` markdown and the Gemini session-end panel said these (the ban list
    # only caught "saved $"): a realised-savings dollar figure, a counterfactual "would have cost", and a
    # "Daily Savings: $X (N% free)" line. Appended last so BANNED[9] (the f-string pattern) keeps its index.
    re.compile(r"(?i)\breali[sz]ed savings\b"),
    re.compile(r"(?i)\bwould have cost\b"),
    re.compile(r"(?i)\bdaily savings\b"),
)

#: A string that holds a banned shape for a reason that is NOT a money line, keyed ``(file, matched text)``
#: with the reason as value. Every entry must still match (a stale entry fails) and none may be added without
#: a reason here; every other hit is a real money line.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("src/llm_router/commands/setup.py", "} saved"): "'✓ {env_var} saved': a credential written to .env, not a saving",
    ("src/llm_router/hooks/response-router.py", "} saved"): "debug-log line 'saved={tokens}' in response-router.log (tokens, never shown to the user)",
}


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                ids.add(id(body[0].value))
    return ids


def _strings(path: Path) -> list[str]:
    """Every non-docstring string constant of a module (f-string pieces included)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    skip = _docstring_ids(tree)
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip]


def _py_files():
    for root in (SRC, HOOKS):
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" not in path.parts and not any(p.endswith(".egg-info") for p in path.parts):
                yield path


def _hits() -> list[tuple[str, int, str, str]]:
    out: list[tuple[str, int, str, str]] = []
    for path in _py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        skip = _docstring_ids(tree)
        rel = path.relative_to(REPO).as_posix()
        seen: set[tuple[int, str]] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                text = node.value
            elif isinstance(node, ast.JoinedStr):
                text = ast.unparse(node)          # keeps the ``}`` between a field and its literal tail
            else:
                continue
            for pat in BANNED:
                m = pat.search(text)
                if m and (node.lineno, m.group(0)) not in seen:
                    seen.add((node.lineno, m.group(0)))
                    out.append((rel, node.lineno, m.group(0), text.strip()[:100]))
    return out


def test_gate_finds_something_to_scan():
    """An empty scan passes everything: prove the walk reaches real files and real string constants."""
    files = list(_py_files())
    assert len(files) > 300, f"the scan found only {len(files)} files"
    assert (REPO / "hooks" / "session-end.py") in files
    assert (SRC / "llm_router" / "ledger_view.py") in files
    # and the patterns do match what they are meant to (a mutated pattern would pass everything)
    for s in ("est. saved $0.01", "x verified saved", "$12/yr", "Saved ~$0.012", "saved $1", "Saved: est. n/a",
              "Net saved est.", "**This call saved:**", "$1 verified net saved", "{x} saved vs", "42% saved",
              "saved (90%)", "NET LOSS est.", "$5.00 dollars avoided", "+ $0.12 unverified",
              "unverified: $0.50", "Savings vs always-premium: $3.00 (45%)",
              "* Realised savings: **$1**", "realized savings $2", "Routed work would have cost $4",
              "Daily Savings: $0.50 (30% free)"):
        assert any(p.search(s) for p in BANNED), s
    # the f-string shape is only visible on the JoinedStr, so prove the walk sees it
    tree = ast.parse('def f(x):\n    return f"{x} saved vs host"\n')
    assert any(isinstance(n, ast.JoinedStr) and BANNED[9].search(ast.unparse(n)) for n in ast.walk(tree))


def test_no_banned_money_string_in_src_or_hooks():
    bad = [h for h in _hits() if (h[0], h[2]) not in ALLOWLIST]
    assert not bad, "banned money strings (UX-MONEY-1):\n" + "\n".join(f"  {f}:{ln}: {m!r} in {t!r}" for f, ln, m, t in bad)


def test_allowlist_has_no_stale_entries():
    seen = {(f, m) for f, _ln, m, _t in _hits()}
    stale = [k for k in ALLOWLIST if k not in seen]
    assert not stale, f"allowlist entries that no longer match anything: {stale}"


#: A tool description promising a figure the output no longer prints (UX-GAIN-DOC-1: ``llm_gain`` still said
#: "vs. Opus baseline and efficiency multiplier" after UX-MONEY-1 removed both from the output).
_TOOL_DOC_BANNED = BANNED + (
    re.compile(r"(?i)efficiency multiplier"),
    re.compile(r"(?i)opus baseline"),
    re.compile(r"(?i)total savings"),
)


#: Function names whose docstring is an MCP tool description: ``llm`` (the front door), ``llm_*``, and the two
#: registered families not named ``llm_*``.
_TOOL_NAME = re.compile(r"^(llm|llm_\w+|web_search|agoragentic_\w+)$")


def test_mcp_tool_descriptions_carry_no_savings_claim():
    """The grep-gate above skips docstrings (they explain the removed forms). An MCP tool's docstring is
    different: it IS the tool description the model reads, so it is held to the same rule."""
    scanned, bad = 0, []
    for path in sorted((SRC / "llm_router").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):  # nested too: the front-door ``llm`` is defined inside a register function
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _TOOL_NAME.match(node.name):
                scanned += 1
                doc = ast.get_docstring(node) or ""
                bad += [f"{path.relative_to(REPO)}:{node.lineno} {node.name}: {m.group(0)!r}"
                        for pat in _TOOL_DOC_BANNED if (m := pat.search(doc))]
    assert scanned >= 40, f"found only {scanned} llm_* tool functions; the scan is not looking where the tools are"
    assert not bad, "tool descriptions with a savings claim (UX-GAIN-DOC-1):\n" + "\n".join(bad)


def test_rules_file_has_no_dollar_saving_example():
    """The rules file is loaded into every session; its style example told Claude to say ``Saved ~$0.012``."""
    text = (SRC / "llm_router" / "rules" / "llm_router.md").read_text(encoding="utf-8")
    assert not re.search(r"Saved:?\s*~?\$", text)
    assert "up to $X (upper bound)" in text


def test_statusline_script_prints_no_verified_saved_segment():
    code = [ln for ln in (SRC / "llm_router" / "hooks" / "statusline-command.sh").read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")]
    assert not any("verified saved" in ln or "💵" in ln for ln in code)


def test_no_footer_legacy_door_left():
    from llm_router import env_registry, ledger_view

    assert not hasattr(ledger_view, "footer_legacy")
    assert "LLM_ROUTER_FOOTER_LEGACY" not in env_registry.ENV_REGISTRY


def test_hook_pairs_stay_byte_identical():
    for name in ("session-end.py", "session-start.py", "usage-refresh.py", "auto-route.py", "status-bar.py"):
        assert (HOOKS / name).read_bytes() == (SRC / "llm_router" / "hooks" / name).read_bytes(), name


# ── behaviour: the real surfaces ─────────────────────────────────────────────────────────────────────────

BOUND = "up to $1.23 (upper bound)"
OLD_FORMS = ("est. saved", "verified saved", "lifetime", "unverified", "/yr", "/mo", "cheaper")


def _no_old_forms(text: str) -> None:
    low = text.lower()
    for form in OLD_FORMS:
        assert form not in low, f"{form!r} in {text!r}"
    assert not re.search(r"saved\s*\$|Saved:?\s*~?\$|[+-]\$\d", text), text


def _seed_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE savings_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, session_id TEXT NOT NULL,
        task_type TEXT NOT NULL, estimated_claude_cost_saved REAL NOT NULL, external_cost REAL NOT NULL DEFAULT 0,
        model_used TEXT NOT NULL, host TEXT NOT NULL DEFAULT 'claude_code', is_simulated INTEGER, mode TEXT)""")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    con.executemany(
        "INSERT INTO savings_stats (timestamp, session_id, task_type, estimated_claude_cost_saved, model_used, "
        "mode, is_simulated) VALUES (?, 's1', 'code', ?, ?, ?, 0)",
        [(ts, 0.05, "ollama/a", "block"), (ts, 0.30, "ollama/a", None)])
    con.commit()
    con.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_ROUTER_CLAUDE_SUBSCRIPTION", raising=False)
    _seed_db(tmp_path / "usage.db")
    return tmp_path


@pytest.fixture
def bound(monkeypatch):
    """A bound exists: every surface reads ``ledger_view.upper_bound`` (one number, one formatter)."""
    from llm_router import ledger_view

    def fake(*, window="today", long=False, **_kw):
        return f"Local {window}: 12 steps served, 9 runs priced · {BOUND} · helper calls 4 (not savings)" if long \
            else f"{BOUND} · {window}"

    monkeypatch.setattr(ledger_view, "upper_bound", fake)


@pytest.fixture
def no_bound(monkeypatch):
    from llm_router import ledger_view

    monkeypatch.setattr(ledger_view, "upper_bound", lambda **_kw: "")


@pytest.fixture(scope="module")
def stop_hook():
    spec = importlib.util.spec_from_file_location("_se_money", SRC / "llm_router" / "hooks" / "session-end.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_se_money"] = mod
    spec.loader.exec_module(mod)
    return mod


_BOX = "ROUTING  24h  44 executed\n     5h ━━──  16%\n     weekly ━━━━──  39%\n"


def test_stop_line_is_counts_quota_and_the_bound(stop_hook, home, bound):
    line = stop_hook._condense(_BOX)
    assert "44 executed (24h)" in line and "quota used 5h 16%/wk 39%" in line
    assert f"{BOUND} · today" in line
    _no_old_forms(line)
    assert "\n" not in line


def test_stop_line_without_a_bound_carries_no_money(stop_hook, home, no_bound):
    line = stop_hook._condense(_BOX)
    assert "44 executed (24h)" in line and "quota used" in line
    assert "$" not in line.split("`llm-router summary`")[0]
    _no_old_forms(line)


def test_stop_full_box_has_one_bound_and_no_projection(stop_hook, home, bound):
    out = "\n".join(stop_hook._format_cumulative_section(
        [("today", 4, 100, 200, 0.5), ("this week", 9, 300, 600, 1.5), ("all time", 99, 3000, 6000, 9.0)]))
    assert BOUND in out
    _no_old_forms(re.sub(r"\x1b\[[0-9;]*m", "", out))
    assert "$0.50" not in out and "$9.00" not in out


def test_status_and_savings_agree(home, bound):
    """UX-16: ``status`` / ``savings-report`` / ``gain`` (Summary.display) and ``savings`` print the same
    bound text for the same window."""
    from llm_router import dashboard_data
    from llm_router.commands import savings_report

    shown = dashboard_data.summary("today", db_path=home / "usage.db").display()
    assert BOUND in shown
    _no_old_forms(shown)
    assert dashboard_data.summary("today", db_path=home / "usage.db").compact() == f"{BOUND} · today"
    assert BOUND in savings_report._canonical_headline("day", home / "usage.db")
    assert shown.startswith("Local today:")


def test_status_without_a_bound_says_so(home, no_bound):
    from llm_router import dashboard_data

    shown = dashboard_data.summary("today", db_path=home / "usage.db").display()
    assert shown == "no bound yet (today)"


def test_savings_default_is_the_honest_footer_and_detail_adds_counts_not_dollars(home, monkeypatch):
    from llm_router import ledger_view
    from llm_router.commands import savings_report

    monkeypatch.setattr(ledger_view, "render_saved", lambda fig, parts, short=False: f"Local x: 1 steps served · {BOUND}")
    plain = savings_report.render_history(now=datetime.now(timezone.utc).timestamp())
    detail = savings_report.render_history(now=datetime.now(timezone.utc).timestamp(), detail=True)
    assert plain.count(BOUND) == 4 and detail.count(BOUND) == 4
    assert "A hook/MCP/delegation" not in plain and "A hook/MCP/delegation" in detail
    for text in (plain, detail):
        _no_old_forms(text)
        assert not re.search(r"(?<![\w$])[+-]?\$\d", text.replace(BOUND, "")), text


def test_savings_cli_flag_reaches_render_history(home, monkeypatch):
    from llm_router.commands import savings_report

    seen = {}
    monkeypatch.setattr(savings_report, "render_history", lambda now=None, detail=False: seen.setdefault("d", detail) or "x")
    buf = io.StringIO()
    with redirect_stdout(buf):
        savings_report.history_main(["--detail"])
    assert seen["d"] is True


def test_mcp_savings_and_status_views(home, bound, monkeypatch):
    import asyncio

    from llm_router.tools import admin

    async def fake_by_period():
        return {k: {"calls": 3, "actual_usd": 0.5, "saved_usd": 9.99, "baseline_avoided_usd": 9.99,
                    "real_dollars_avoided_usd": 9.99, "efficiency": 5.0}
                for k in ("today", "week", "month", "all_time")}

    async def noop():
        return 0

    import llm_router.cost as cost

    monkeypatch.setattr(cost, "get_savings_by_period", fake_by_period)
    monkeypatch.setattr(admin, "import_savings_log", noop)
    monkeypatch.setattr(admin, "import_routing_quality_ledger", noop)
    text = asyncio.run(admin.llm_savings())
    assert BOUND in text
    _no_old_forms(text)
    assert "9.99" not in text and "Avoided" not in text and "Eff" not in text and "5.0x" not in text


def test_llm_act_summary_carries_the_bound_not_a_saving(bound):
    from llm_router.agentic.savings import Savings

    text = Savings(actual_usd=0.01, baseline_usd=0.05, saved_usd=0.04, efficiency=5.0).render()
    assert text.startswith("spent $0.0100") and BOUND in text
    _no_old_forms(text)
    assert "0.04" not in text and "5.0" not in text


def test_llm_act_summary_without_a_bound(no_bound):
    from llm_router.agentic.savings import Savings

    text = Savings(actual_usd=0.01, baseline_usd=0.05, saved_usd=0.04, efficiency=5.0).render()
    assert text == "spent $0.0100 · no bound yet"


def test_tier_table_has_calls_tokens_and_spend_only():
    from llm_router.tiers import render_tier_table, summarize_tiers

    text = render_tier_table(summarize_tiers({"ollama/x": {"calls": 3, "tokens": 900, "cost_usd": 0.0},
                                              "openai/gpt-4o": {"calls": 1, "tokens": 400, "cost_usd": 0.02}}))
    assert "Calls" in text and "Actual" in text
    for banned in ("Baseline", "Saved", "savings ratio", "baseline"):
        assert banned not in text


def test_text_footer_has_model_and_cost_but_no_ratio():
    from types import SimpleNamespace

    from llm_router.tools import text as tools_text

    assert not hasattr(tools_text, "_savings_info")
    resp = SimpleNamespace(model="gemini/gemini-2.5-flash", cost_usd=0.00123, complexity="simple", cache_hit=False,
                           confidence=0.9, classification_method="heuristic", chain_attempts=[],
                           toolcall_blocks_removed=0)
    for mode in ("footer", "verbose", "header"):
        import os
        os.environ["LLM_ROUTER_EXPLAIN"] = mode
        try:
            out = tools_text._routing_explanation(resp, "query")
        finally:
            os.environ.pop("LLM_ROUTER_EXPLAIN", None)
        assert "gemini-2.5-flash" in out and "$0.00123" in out
        assert "cheaper" not in out and "saved" not in out.lower()


def test_quickstart_prints_no_projection_table():
    strings = _strings(SRC / "llm_router" / "quickstart.py")
    assert not any("80%" in t or "/mo" in t or "Savings  │" in t for t in strings)


def test_weekly_digest_has_no_yearly_projection():
    strings = _strings(SRC / "llm_router" / "hooks" / "session-start.py")
    assert not any("/yr" in t or "at this rate" in t for t in strings)
    assert any("Weekly digest" in t for t in strings)


def test_usage_refresh_hook_never_emits_the_value_hint(tmp_path, monkeypatch):
    import json
    import subprocess

    env = {"HOME": str(tmp_path), "LLM_ROUTER_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    stale = tmp_path / "usage_last_refresh.txt"
    stale.write_text(str(datetime.now().timestamp()))           # fresh: no STALE hint either
    outs = []
    for _ in range(6):                                           # the VALUE hint fired every 5th call
        proc = subprocess.run(
            [sys.executable, str(HOOKS / "usage-refresh.py")], input=json.dumps(
                {"tool_name": "mcp__llm-router__llm_query", "hook_event_name": "PostToolUse"}),
            capture_output=True, text=True, env=env, timeout=60)
        outs.append(proc.stdout)
        if proc.stdout.strip():
            json.loads(proc.stdout)                              # stdout is exactly one JSON object or nothing
    joined = "".join(outs)
    assert "VALUE" not in joined and "saving roughly" not in joined and "saved" not in joined.lower()


def test_route_directive_box_has_no_saves_row():
    assert not any("saves :" in t for t in _strings(HOOKS / "auto-route.py"))
    assert any("ROUTE DIRECTIVE" in t for t in _strings(HOOKS / "auto-route.py"))


def test_status_bar_has_no_money_segment():
    strings = _strings(HOOKS / "status-bar.py")
    assert not any("D:" in t or "💰" in t or "est n=" in t for t in strings)
    names = {n.name for n in ast.walk(ast.parse((HOOKS / "status-bar.py").read_text(encoding="utf-8")))
             if isinstance(n, ast.FunctionDef)}
    assert not names & {"_money_part", "_savings_str", "_usd_seg", "_baseline_label"}


def test_money_segment_prints_only_the_bound(tmp_path, monkeypatch):
    from llm_router import ledger_view, statusline_segments

    (tmp_path / "usage.db").write_bytes(b"")
    monkeypatch.setattr(ledger_view, "savings_line", lambda **kw: {"today_parts": {}})
    monkeypatch.setattr(ledger_view, "honest_footer", lambda parts: {
        "local_upper_usd": 1.23, "local_steps": 7, "ledger_floor_usd": -61.78, "helper_calls": 3,
        "window": "today", "local_net_usd": 106.49, "local_money": True})
    seg = statusline_segments.money_segment(str(tmp_path), now=1.0)
    assert seg["money"] == BOUND and seg["money_win"] == "today" and seg["money_n"] == "7"
    assert "money_m" not in seg
    # a floor with no bound prints nothing
    monkeypatch.setattr(ledger_view, "honest_footer", lambda parts: {
        "local_upper_usd": None, "local_steps": 7, "ledger_floor_usd": 3.0, "helper_calls": 0,
        "window": "today", "local_net_usd": 3.0, "local_money": True})
    assert "money" not in statusline_segments.money_segment(str(tmp_path), now=1.0)


def test_render_honest_never_prints_a_floor_a_net_or_a_tier_estimate():
    from llm_router import ledger_view as lv

    foot = {"window": "today", "local_net_usd": 106.49, "local_upper_usd": None, "local_money": True,
            "local_steps": 53, "local_runs": 38, "local_validated": True, "bound_predates_w1": False,
            "ledger_floor_usd": -61.78, "helper_calls": 4, "tier_est_usd": 106.49, "tier_n": 9,
            "na_reason": None}
    for short in (False, True):
        text = lv.render_honest(foot, short=short)
        assert "$" not in text, text
    with_bound = lv.render_honest({**foot, "local_upper_usd": 7.77}, short=False)
    assert "up to $7.77 (upper bound)" in with_bound and "106" not in with_bound and "tier" not in with_bound
    assert lv.money_fragment(2.0, 5.0) == ""
