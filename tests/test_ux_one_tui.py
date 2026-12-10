"""UX-TUI-1 — one terminal dashboard that actually starts; no web dashboard.

Closes UX-23 (two TUIs, the documented one could not start, empty ``notify()``, unknown quota as 0% /
100%), UX-41 (web dashboard: inline HTML, orphan ``admin_ui.html``, budget-write POST route, port 7338 vs
7337) and the TUI half of UX-27 (unknown is "unknown").

Owner decisions: nothing leaves the Terminal / Claude chat; the web dashboard is deleted once the
terminal TUI works; savings only as ``up to $X (upper bound)``.

What is tested:

* the surviving app (``llm_router.dashboard.tui.MissionControlApp``) really runs headless under
  Textual's pilot on a temp HOME, draws its panels, has no ESC bytes on screen (the first version drew
  raw ANSI into the cells), and carries none of the banned money text from ``test_ux_one_money_line``;
* unknown quota prints ``unknown``, never 0% / 100%; a known quota still prints its percentage;
* with ``textual`` hidden, ``llm-router dashboard`` and ``llm-router tui`` print the SAME one hint,
  exit non-zero and show no traceback;
* the web surfaces are gone: ``dashboard --web`` / ``--port`` exit with a short message, no help or
  source text names port 7337 / 7338 for a dashboard, the server / HTML / second TUI files are absent,
  and ``llm_dashboard`` is not a registered MCP tool.
"""

from __future__ import annotations

import ast
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_ux_one_money_line import BANNED

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "llm_router"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


# ── helpers ─────────────────────────────────────────────────────────────────


def _env(home: Path) -> dict[str, str]:
    env = dict(os.environ)  # keeps the suite's PYTHONPATH guard (tests/_child_ollama_guard.py)
    env.update(HOME=str(home), LLM_ROUTER_HOME=str(home / ".llm-router"), PYTHONDONTWRITEBYTECODE="1",
               LLM_ROUTER_BASH_INTERCEPT="off", NO_COLOR="1")
    return env


def _cli(home: Path, *argv: str, hide_textual: bool = False) -> subprocess.CompletedProcess[str]:
    """Run ``llm-router <argv>`` in a child interpreter on a temp HOME (never the real one)."""
    hide = "sys.modules['textual'] = None; " if hide_textual else ""
    code = (f"import sys; {hide}sys.argv = ['llm-router'] + {list(argv)!r}; "
            "from llm_router.cli import main; main()")
    return subprocess.run([sys.executable, "-c", code], env=_env(home), capture_output=True, text=True,
                          timeout=60, cwd=str(home))


def _fixture_home(home: Path, *, usage_json: dict | None) -> Path:
    state = home / ".llm-router"
    state.mkdir(parents=True, exist_ok=True)
    if usage_json is not None:
        (state / "usage.json").write_text(json.dumps(usage_json), encoding="utf-8")
    conn = sqlite3.connect(str(state / "usage.db"))
    conn.execute(
        "CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT DEFAULT (datetime('now')), "
        "model TEXT, provider TEXT, task_type TEXT, profile TEXT, complexity TEXT, reason TEXT, "
        "input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0.0, "
        "saved_usd REAL DEFAULT 0.0, latency_ms REAL DEFAULT 0.0, success INTEGER DEFAULT 1)"
    )
    for model, provider, task, cx in (("ollama/qwen3:8b", "ollama", "query", "simple"),
                                      ("ollama/qwen3:8b", "ollama", "code", "moderate"),
                                      ("gemini/gemini-2.5-flash", "gemini", "research", "moderate")):
        conn.execute(
            "INSERT INTO usage (model, provider, task_type, profile, complexity, input_tokens, output_tokens, "
            "cost_usd, saved_usd, latency_ms) VALUES (?, ?, ?, 'balanced', ?, 1200, 300, 0.0021, 0.4, 420)",
            (model, provider, task, cx),
        )
    conn.commit()
    conn.close()
    return state


def _text(widget) -> str:
    """The plain text a panel holds (Static.content is the Rich Text it was given)."""
    return str(widget.content)


async def _screen_text(app, pilot) -> tuple[str, str]:
    """(all panel text, the rendered screen as text) after the app has drawn."""
    await pilot.pause()
    panels = "\n".join(
        _text(app.query_one(sel))
        for sel in ("#header-text", "#sub-content", "#metrics-content", "#routing-content",
                    "#savings-content", "#activity-content")
    )
    svg = re.sub(r"<[^>]+>", "", app.export_screenshot())
    return panels, html.unescape(svg).replace("\xa0", " ")


# ── the app starts and draws (UX-23) ─────────────────────────────────────────


async def test_the_tui_starts_headless_and_draws_every_panel(tmp_path, monkeypatch):
    from llm_router import ledger_view
    from llm_router.dashboard.tui import MissionControlApp

    home = tmp_path
    _fixture_home(home, usage_json={"session_pct": 35, "weekly_pct": 12, "plan": "max"})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(home / ".llm-router"))
    monkeypatch.setattr(ledger_view, "upper_bound", lambda **_kw: "up to $4.20 (upper bound) · today")

    app = MissionControlApp()
    async with app.run_test(size=(170, 70)) as pilot:
        panels, screen = await _screen_text(app, pilot)
        await pilot.press("r")                       # the refresh key must not raise
        await pilot.pause()

    # every panel drew real content from the fixture
    for needle in ("SUBSCRIPTION STATUS", "METRICS & COST ANALYSIS", "ROUTING ENGINE", "SAVINGS WALLET",
                   "L14 ACTIVITY", "Mission Control", "3 calls tracked", "qwen3:8b", "35%", "12%", "MAX"):
        assert needle in panels, (needle, panels)
    for needle in ("SUBSCRIPTION STATUS", "ROUTING ENGINE", "SAVINGS WALLET", "L14 ACTIVITY"):
        assert needle in screen, needle
    # the colours are applied, not painted as bytes: the first version put raw ESC sequences in the cells
    assert "\x1b" not in screen and "38;2;" not in screen and not _ANSI.search(panels)
    # the version is the package's, not a literal from 2025
    from llm_router import __version__

    assert f"v{__version__}" in panels


async def test_the_tui_shows_the_one_money_line_and_no_banned_text(tmp_path, monkeypatch):
    from llm_router import ledger_view
    from llm_router.dashboard.tui import MissionControlApp

    _fixture_home(tmp_path, usage_json={"session_pct": 35, "weekly_pct": 12, "plan": "pro"})
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setattr(ledger_view, "upper_bound", lambda **_kw: "up to $4.20 (upper bound) · today")

    app = MissionControlApp()
    async with app.run_test(size=(170, 70)) as pilot:
        panels, screen = await _screen_text(app, pilot)

    assert panels.count("up to $4.20 (upper bound)") == 1
    for pat in BANNED:
        assert not pat.search(panels), (pat.pattern, pat.search(panels).group(0))
        assert not pat.search(screen), (pat.pattern, pat.search(screen).group(0))
    for banned in ("verified", "Savings/yr", "per year", "net saved", "lifetime saved"):
        assert banned not in panels.lower(), banned


async def test_an_empty_home_still_starts_and_says_no_bound_yet(tmp_path, monkeypatch):
    from llm_router import ledger_view
    from llm_router.dashboard.tui import MissionControlApp

    (tmp_path / ".llm-router").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setattr(ledger_view, "upper_bound", lambda **_kw: "")

    app = MissionControlApp()
    async with app.run_test(size=(170, 70)) as pilot:
        panels, _screen = await _screen_text(app, pilot)
    assert "no bound yet" in panels and "0 calls tracked" in panels


async def test_errors_surface_in_the_tui_as_a_toast(tmp_path, monkeypatch):
    """UX-23: the old app overrode ``notify()`` with an empty body, so every error was swallowed."""
    from llm_router.dashboard.tui import MissionControlApp

    (tmp_path / ".llm-router").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    app = MissionControlApp()
    async with app.run_test(size=(170, 70), notifications=True) as pilot:   # run_test defaults them OFF
        app.notify("routing failed: boom", severity="error")
        await pilot.pause(0.3)
        assert len(app.screen.query("Toast")) == 1


def test_no_app_in_the_tree_overrides_notify_with_an_empty_body():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for fn in node.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name == "notify":
                        body = [n for n in fn.body if not (isinstance(n, ast.Expr)
                                                           and isinstance(n.value, ast.Constant))]
                        if not body or all(isinstance(n, ast.Pass) for n in body):
                            offenders.append(f"{path.relative_to(REPO)}:{node.name}.notify")
    assert not offenders, offenders


# ── unknown quota is "unknown" (UX-27, TUI part) ─────────────────────────────


@pytest.mark.parametrize("usage_json", [None, {}, {"session_pct": "n/a", "weekly_pct": None}])
async def test_unknown_quota_prints_unknown_never_a_percentage(tmp_path, monkeypatch, usage_json):
    from llm_router.dashboard.tui import MissionControlApp

    _fixture_home(tmp_path, usage_json=usage_json)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    app = MissionControlApp()
    async with app.run_test(size=(170, 70)) as pilot:
        await pilot.pause()
        sub = _text(app.query_one("#sub-content"))

    rows = {line.split()[0]: line for line in sub.splitlines() if line.strip().startswith(("Session", "Weekly"))}
    assert set(rows) == {"Session", "Weekly"}
    for label, line in rows.items():
        assert "unknown" in line, (label, line)
        assert "%" not in line and "█" not in line, (label, line)
    assert "Estimated Model Load" not in sub          # no invented model bars on an unknown quota
    assert "ACTIVE" not in sub and "PRO" not in sub   # no invented plan or status either


def test_a_known_quota_still_prints_its_percentage():
    from llm_router.dashboard.tui import quota_row

    row = _ANSI.sub("", quota_row(0.0, width=10, label="Weekly"))
    assert "0%" in row and "unknown" not in row        # a REAL zero is not "unknown"
    assert "unknown" in _ANSI.sub("", quota_row(None, label="Weekly"))


# ── startup hint when textual is missing (UX-23) ─────────────────────────────


def test_missing_textual_prints_one_hint_from_every_entry_point(tmp_path):
    from llm_router.commands.dashboard import textual_missing_hint

    runs = {cmd: _cli(tmp_path, cmd, hide_textual=True) for cmd in ("dashboard", "tui")}
    for cmd, proc in runs.items():
        assert proc.returncode != 0, (cmd, proc.stdout, proc.stderr)
        assert "Traceback" not in proc.stderr + proc.stdout, (cmd, proc.stderr)
        assert proc.stderr.strip() == textual_missing_hint().strip(), (cmd, proc.stderr)
        assert proc.stdout == "", (cmd, proc.stdout)
    assert runs["dashboard"].stderr == runs["tui"].stderr          # the same text from both commands
    hint = runs["tui"].stderr
    assert "uv tool install" in hint and "pip install" in hint and "pipx" not in hint


def test_the_hint_source_is_in_one_place():
    """No second copy of the install hint can drift (cli.py ~:1296 and commands/dashboard.py differed)."""
    owners = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and "textual" in node.value and ("install" in node.value or "inject" in node.value)):
                owners.append(path.relative_to(SRC).as_posix())
    assert set(owners) == {"commands/dashboard.py"}, owners


# ── the web dashboard is gone (UX-41) ────────────────────────────────────────


@pytest.mark.parametrize("argv", [("dashboard", "--web"), ("dashboard", "--web", "--port", "8000"),
                                  ("dashboard", "--port", "7338")])
def test_web_flags_exit_with_a_short_message(tmp_path, argv):
    proc = _cli(tmp_path, *argv)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    lines = proc.stderr.strip().splitlines()
    assert 1 <= len(lines) <= 3 and "removed" in lines[0] and "llm-router dashboard" in proc.stderr
    assert "Traceback" not in proc.stderr and proc.stdout == ""
    assert "http" not in proc.stderr and "7337" not in proc.stderr


def test_help_names_no_web_dashboard_and_no_port(tmp_path):
    out = _cli(tmp_path, "--help").stdout
    assert "dashboard" in out
    for banned in ("--web", "7337", "7338", "localhost:", "legacy web", "tui extra"):
        assert banned not in out, banned


def test_the_web_files_and_the_second_tui_are_deleted():
    for rel in ("dashboard/server.py", "static/admin_ui.html", "static/__init__.py", "tui/app.py", "tui/cli.py",
                "tui/panels.py", "tui/messages.py", "tui/dashboard.css", "tui/__init__.py"):
        assert not (SRC / rel).exists(), rel
    assert (SRC / "dashboard" / "tui.py").is_file()


def test_no_source_text_serves_or_names_a_dashboard_web_endpoint():
    """Nothing in src/ or hooks/ routes /api/budget, builds a tokenized dashboard URL or starts the old server."""
    pattern = re.compile(r"/api/budget|/api/stats|dashboard\.token|dashboard\.server|admin_ui|\?token=")
    hits = []
    for root in (SRC, REPO / "hooks"):
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and pattern.search(node.value):
                    hits.append((path.relative_to(REPO).as_posix(), node.lineno, node.value[:60]))
            if re.search(r"^\s*(from|import)\s+llm_router\.(dashboard\.server|tui)\b",
                         path.read_text(encoding="utf-8"), re.M):
                hits.append((path.relative_to(REPO).as_posix(), 0, "imports a deleted module"))
    assert not hits, hits


def test_llm_dashboard_is_not_a_registered_mcp_tool(tmp_path):
    code = ("import asyncio, json, llm_router.server as s; "
            "print(json.dumps(sorted(t.name for t in asyncio.run(s.mcp.list_tools()))))")
    env = _env(tmp_path)
    env["LLM_ROUTER_SLIM"] = "off"
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120,
                          cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stderr[-800:]
    names = json.loads(proc.stdout.strip().splitlines()[-1])
    assert len(names) > 40, "the registry looks empty: the check below would pass on air"
    assert "llm_dashboard" not in names and "llm_savings" in names


def test_docs_name_the_terminal_dashboard_not_a_browser_one():
    stale = ("dashboard --web", "localhost:7337", "localhost:7338", "admin_ui", "### `llm_dashboard`",
             "llm_dashboard        —")
    hits = []
    for rel in ("README.md", "guide", "skills", "SECURITY.md", "src/llm_router/rules"):
        base = REPO / rel
        files = [base] if base.is_file() else sorted(base.rglob("*.md"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            hits += [(path.relative_to(REPO).as_posix(), s) for s in stale if s in text]
    assert not hits, hits
    assert "llm-router dashboard" in (REPO / "guide" / "GETTING_STARTED.md").read_text(encoding="utf-8")


def test_textual_is_declared_in_the_lock_as_a_core_dependency():
    lock = (REPO / "uv.lock").read_text(encoding="utf-8")
    block = lock[lock.index('name = "llm-routing"'):]
    deps = block[block.index("dependencies = ["):block.index("[package.optional-dependencies]")]
    assert '{ name = "textual" }' in deps, "uv.lock does not list textual as a core dependency of llm-routing"
