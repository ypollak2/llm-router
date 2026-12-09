"""UX-NOPOPUP-1 — nothing leaves the Terminal: no OS notification, no sound, no browser.

Owner rule (2026-12-09): routing visibility stays in band (the tool result, ``ctx.info``, the status line).
Closes UX-01 (``router._native_notify`` on every routed call), UX-08 (the cross-host indicator's OS branch),
UX-09 (the spend alert's "Glass" sound and its re-fire on every call) and UX-10 (``llm_dashboard`` spawning
a web server and the browser tips).

Two kinds of test:

* a grep-gate over ``src/`` and the repo-root ``hooks/``, so a popup cannot come back by another door;
* behaviour tests that run the real code with ``subprocess`` patched and assert nothing was spawned.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
HOOKS = REPO / "hooks"

POPUP_STRINGS = ("osascript", "notify-send", "display notification")

# The only places a popup string may appear. Each entry is a file that holds the string for a reason that is
# NOT a notification; every entry must still contain it (a stale entry fails), and none may be added without a
# reason here.
ALLOWLIST: dict[str, str] = {
    # Quits the Ollama menu-bar app so the watchdog can restart a hung server. Reached only from
    # `_maybe_restart`, which returns first unless LLM_ROUTER_OLLAMA_WATCHDOG_RESTART is set (default off).
    "src/llm_router/ollama_watchdog.py": "watchdog restart, behind an off-by-default flag",
    # A sandbox-exec profile that DENIES process-exec of osascript to the sandboxed command.
    "src/llm_router/check_sandbox.py": "deny rule in a sandbox profile",
    # The write-policy table of commands whose `-e` flag is treated as code execution.
    "src/llm_router/write_policy.py": "command table that classifies osascript -e as a script runner",
}

_TEXT_SUFFIXES = {".py", ".sh", ".js", ".json", ".md", ".yaml", ".yml", ".toml", ".txt", ".ts", ".cfg"}


def _scan_files():
    for root in (SRC, HOOKS):
        for path in sorted(root.rglob("*")):
            if (
                path.is_file()
                and path.suffix in _TEXT_SUFFIXES
                and "__pycache__" not in path.parts
                and not any(part.endswith(".egg-info") for part in path.parts)
            ):
                yield path


def _hits() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in _scan_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        found = [s for s in POPUP_STRINGS if s in text]
        if found:
            out[str(path.relative_to(REPO))] = found
    return out


def test_the_grep_gate_scans_something():
    files = list(_scan_files())
    assert any(p.name == "router.py" for p in files), "the scan did not reach src/llm_router/router.py"
    assert any(p.is_relative_to(HOOKS) for p in files), "the scan did not reach the repo-root hooks/ directory"
    assert len(files) > 100  # an empty set passes every check


def test_no_os_popup_strings_in_src_or_hooks():
    stray = {f: s for f, s in _hits().items() if f not in ALLOWLIST}
    assert not stray, (
        f"OS popup code in non-test source: {stray}. Nothing may leave the Terminal (UX-NOPOPUP-1); "
        "show it in band (tool result / ctx.info / status line) instead."
    )


def test_every_allowlist_entry_is_still_needed():
    hits = _hits()
    stale = [f for f in ALLOWLIST if f not in hits]
    assert not stale, f"allowlist entries that no longer hold a popup string (remove them): {stale}"


def test_the_watchdog_osascript_is_off_by_default(monkeypatch):
    from llm_router import ollama_watchdog as w

    monkeypatch.delenv("LLM_ROUTER_OLLAMA_WATCHDOG_RESTART", raising=False)
    assert w.restart_enabled() is False
    called = []
    monkeypatch.setattr(w, "restart", lambda *a, **k: called.append(a) or True)
    assert w._maybe_restart(lambda _s: None, 0.0) is False
    assert called == []


# ── UX-01: the dispatch loop spawns no notification process ─────────────────────────────────────


@pytest.fixture
def spawned(monkeypatch):
    """Record every subprocess spawn (run / Popen / os.system) without executing it."""
    seen: list[str] = []

    def _rec(argv, *a, **k):
        seen.append(" ".join(map(str, argv)) if isinstance(argv, (list, tuple)) else str(argv))
        raise OSError("blocked by test_ux_no_os_popups")

    monkeypatch.setattr(subprocess, "run", _rec)
    monkeypatch.setattr(subprocess, "Popen", _rec)
    monkeypatch.setattr(subprocess, "check_output", _rec)
    monkeypatch.setattr(os, "system", lambda cmd: seen.append(str(cmd)) or 1)
    return seen


def _popup_calls(spawned: list[str]) -> list[str]:
    return [c for c in spawned if any(s in c for s in POPUP_STRINGS)]


def test_native_notify_is_gone():
    from llm_router import router

    assert not hasattr(router, "_native_notify")


@pytest.mark.asyncio
async def test_a_routed_call_makes_no_notification_subprocess(spawned):
    import tests.test_tq007_daily_cap_downgrade as t

    resp = await t._run(["ollama/qwen2.5:7b"], spend=0.0, enforce="smart")
    assert resp.content == "ok from ollama/qwen2.5:7b"
    assert _popup_calls(spawned) == []


@pytest.mark.asyncio
async def test_the_in_band_routing_message_is_still_sent(spawned):
    """The text that used to be duplicated as a popup stays in band (ctx.info)."""
    from llm_router import router

    ctx = MagicMock()

    async def _info(message):
        infos.append(message)

    infos: list[str] = []
    ctx.info = _info
    ctx.warning = _info
    await router._notify(ctx, "info", "Routing to: ollama/qwen2.5:7b")
    assert infos == ["Routing to: ollama/qwen2.5:7b"]
    assert _popup_calls(spawned) == []


@pytest.mark.asyncio
async def test_the_slow_call_heartbeat_makes_no_notification_subprocess(spawned, monkeypatch):
    """The ≥30 s hang warning was a popup; now it is a ctx.warning only."""
    import asyncio

    from llm_router import router

    warnings: list[str] = []
    ctx = MagicMock()

    async def _warn(message):
        warnings.append(message)

    async def _noop(*a, **k):
        return None

    ctx.info, ctx.warning, ctx.report_progress = _noop, _warn, _noop
    task = asyncio.ensure_future(router._heartbeat_notify(ctx, "m", "p", interval_s=0.01, warn_after_s=0.02))
    await asyncio.sleep(0.2)
    task.cancel()
    assert warnings, "the in-band slow-call warning is gone"
    assert _popup_calls(spawned) == []


# ── UX-09: the spend alert is in band, once per crossing, silent ────────────────────────────────


@pytest.mark.asyncio
async def test_budget_warning_is_once_per_crossing_and_persists(tmp_path, monkeypatch, spawned):
    import tests.test_tq007_daily_cap_downgrade as t
    from llm_router import router

    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    monkeypatch.setattr(t._Cfg, "llm_router_daily_spend_limit", 5.0)
    # repeated identical calls would otherwise trip the quality circuit-breaker (a harness effect, not under test)
    monkeypatch.setattr("llm_router.quality_feedback.should_skip_model", lambda *a, **k: False)

    first = await t._run(["ollama/qwen2.5:7b"], spend=4.6, enforce="smart")
    assert "92% of the $5.00 limit" in first.budget_warning
    assert first.budget_warning in first.header()  # in band: the tool-result header carries it

    # 90%+ on every later call: no repeat.
    for _ in range(3):
        again = await t._run(["ollama/qwen2.5:7b"], spend=4.7, enforce="smart")
        assert again.budget_warning == ""
        assert "limit" not in again.header()

    # The record is on disk, so a fresh process does not repeat it either.
    state = json.loads((tmp_path / "budget_alert.json").read_text())
    assert state["level"] == "warn"
    assert router._budget_alert_once("warn", 5.0, 4.8) is None

    # Crossing the limit itself is a new crossing, announced once.
    crossed = await t._run(["ollama/qwen2.5:7b"], spend=5.2, enforce="smart")
    assert "crossed the $5.00 limit" in crossed.budget_warning
    assert (await t._run(["ollama/qwen2.5:7b"], spend=5.3, enforce="smart")).budget_warning == ""

    # Spend back under the warn line (e.g. the limit was raised) clears the record, so the
    # next crossing the same day is announced again.
    assert (await t._run(["ollama/qwen2.5:7b"], spend=1.0, enforce="smart")).budget_warning == ""
    assert json.loads((tmp_path / "budget_alert.json").read_text())["level"] == ""
    recrossed = await t._run(["ollama/qwen2.5:7b"], spend=4.6, enforce="smart")
    assert "92% of the $5.00 limit" in recrossed.budget_warning

    assert _popup_calls(spawned) == []


@pytest.mark.asyncio
async def test_budget_alert_is_off_by_default(tmp_path, monkeypatch):
    import tests.test_tq007_daily_cap_downgrade as t

    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    assert t._Cfg.llm_router_daily_spend_limit == 0.0
    resp = await t._run(["ollama/qwen2.5:7b"], spend=999.0, enforce="smart")
    assert resp.budget_warning == ""
    assert not (tmp_path / "budget_alert.json").exists()


def _string_constants(source: str) -> list[str]:
    import ast

    return [n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_fire_budget_alert_has_no_sound_and_no_notifier(spawned):
    import ast
    import inspect
    import textwrap

    from llm_router import cost

    fn = ast.parse(textwrap.dedent(inspect.getsource(cost.fire_budget_alert))).body[0]
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert not names & {"subprocess", "run", "Popen", "system"}
    assert cost.fire_budget_alert("x") == "x"
    assert spawned == []


# ── UX-08: the cross-host indicator keeps the line and title, nothing else ─────────────────────


def test_emit_indicator_never_calls_a_notifier(tmp_path, monkeypatch, spawned):
    import inspect

    from llm_router.observability import surface_status as ss

    monkeypatch.setenv("LLM_ROUTER_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_INDICATOR", "on")
    for k in ss._PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    assert "notify" not in inspect.signature(ss.emit_indicator).parameters
    assert not hasattr(ss, "_send_os_notification") and not hasattr(ss, "notification")

    # A stale route and no provider key: the old code raised a critical "down" notification here.
    old = 1_000_000.0 - ss.ACTIVE_WINDOW_S - 1
    from datetime import datetime, timezone

    (tmp_path / ss._SAVINGS_LOG).write_text(json.dumps({
        "timestamp": datetime.fromtimestamp(old, tz=timezone.utc).isoformat(), "session_id": "s", "task_type": "code",
        "complexity": "moderate", "estimated_saved": 1.0, "model": "ollama/x", "host": "codex",
        "input_tokens": 0, "output_tokens": 0, "mode": None}) + "\n")
    buf = io.StringIO()
    status = ss.emit_indicator("codex", now=1_000_000.0, stream=buf)
    out = buf.getvalue()
    assert status.health == ss.HEALTH_DOWN
    assert "\033]2;" in out and "llm-router" in out  # the title and the line are still drawn
    assert "$" not in out                              # and carry no money
    assert spawned == []


# ── UX-10: llm_dashboard returns text and starts nothing ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_llm_dashboard_spawns_nothing_and_names_no_browser(tmp_path, monkeypatch, spawned):
    from llm_router.tools import admin

    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    out = await admin.llm_dashboard()
    assert spawned == []
    assert "Routed calls today" in out and "Spend today" in out
    low = out.lower()
    for banned in ("http://", "localhost", "7337", "browser", "web dashboard"):
        assert banned not in low, banned
    assert "Dashboard started" not in out
    assert "llm-router savings" in out


def test_status_tips_point_at_the_terminal():
    from llm_router.tools import admin

    texts = _string_constants(Path(admin.__file__).read_text(encoding="utf-8"))
    texts += _string_constants((REPO / "src/llm_router/ui/status_premium.py").read_text(encoding="utf-8"))
    assert texts
    for banned in ("localhost:7337", "visual web dashboard", "open the visual", "Live web dashboard"):
        assert not [t for t in texts if banned in t], banned


def test_named_guides_no_longer_send_users_to_a_browser():
    checks = {
        "README.md": ("OS\n  notification", "OS notification"),
        "guide/QUICKSTART_2MIN.md": ("Open analytics in browser",),
        "guide/HOST_SUPPORT_MATRIX.md": ("localhost:7337", "in your browser", "**Web Dashboard**"),
        "guide/TOOLS.md": ("Open web dashboard", "http://localhost:PORT"),
        "guide/GETTING_STARTED.md": ("Open analytics dashboard", "Open live dashboard"),
    }
    for rel, banned in checks.items():
        text = (REPO / rel).read_text(encoding="utf-8")
        for b in banned:
            assert b not in text, (rel, b)
