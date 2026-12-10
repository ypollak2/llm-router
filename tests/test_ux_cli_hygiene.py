"""UX-CLI-1: terminal hygiene (UX-21, 22, 24, 26, 27, 28, 31, 32).

Every test names the user-visible behaviour it keeps closed. Subprocess tests run in a throwaway HOME
and never touch the real state directory.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_router import terminal_style as ts
from tests._child_ollama_guard import guard_pythonpath

ROOT = Path(__file__).resolve().parents[1]
ANSI = "\x1b["


@pytest.fixture(autouse=True)
def _no_leaked_failopen_count():
    """The Health tests read ``failopen.snapshot()``, whose "not recorded" counter is module-global: a test that
    ran earlier in the same worker and hit the unwritable-store path leaks its count here and the verdict reads
    "degraded" (UX-HEALTH-TEST-1; seen on CI test (3.13) for 9dd6b3c8 and #1053). Clear it around every test."""
    from llm_router import failopen

    failopen.reset_unpersisted()
    failopen.reset_cache()
    yield
    failopen.reset_unpersisted()
    failopen.reset_cache()


def _cli(args: list[str], home: Path, **env_extra) -> subprocess.CompletedProcess:
    """Run ``llm-router <args>`` in a clean child with HOME and state under ``home``; stdout is a pipe."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LLM_ROUTER_HOME": str(home / ".llm-router"),
           "PYTHONPATH": guard_pythonpath(str(ROOT / "src")), "PYTHONDONTWRITEBYTECODE": "1", "LITELLM_MODE": "PROD",
           "LLM_ROUTER_MAP_REDISCOVERY": "off"}
    env.update(env_extra)
    return subprocess.run([sys.executable, "-m", "llm_router.cli", *args], env=env, cwd=str(home),
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=240)


# ── UX-24: one style() helper that honours the stream ────────────────────────────────────────

def test_style_is_plain_for_a_pipe_and_coloured_when_forced(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("LLM_ROUTER_FORCE_COLOR", raising=False)
    assert ts.style("x", "bold", "green", stream=io.StringIO()) == "x"            # a pipe: no escapes
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert ts.style("x", "bold", "green", stream=io.StringIO()) == "\x1b[1m\x1b[32mx\x1b[0m"
    monkeypatch.setenv("NO_COLOR", "1")                                            # NO_COLOR beats FORCE_COLOR
    assert ts.style("x", "bold", stream=io.StringIO()) == "x"
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("FORCE_COLOR", "0")                                         # 0 is not "force"
    assert ts.style("x", "bold", stream=io.StringIO()) == "x"


def test_style_is_coloured_on_a_tty(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("LLM_ROUTER_FORCE_COLOR", raising=False)

    class Tty(io.StringIO):
        def isatty(self):
            return True

    assert ts.style("x", "dim", stream=Tty()) == "\x1b[2mx\x1b[0m"
    monkeypatch.setenv("NO_COLOR", "anything")                                     # any non-empty value
    assert ts.style("x", "dim", stream=Tty()) == "x"


@pytest.mark.parametrize("args", [["last"], ["okf", "status"], ["semantic", "status"], ["doctor"]])
def test_piped_output_carries_no_escape_sequences(tmp_path, args):
    """UX-24: `last`, `okf status`, `semantic status`, `doctor` printed [1m garbage into pipes."""
    r = _cli(args, tmp_path)
    assert r.stdout.strip(), f"{args} printed nothing, so the check below proved nothing: {r.stderr[-400:]}"
    assert ANSI not in r.stdout, f"{args}: {r.stdout[r.stdout.index(ANSI) - 40:][:120]!r}"


@pytest.mark.parametrize("args", [["okf", "status"], ["semantic", "status"]])
def test_forced_colour_still_works(tmp_path, args):
    """FORCE_COLOR=1 is the opt-in: the same command then carries escapes (the check is not vacuous)."""
    r = _cli(args, tmp_path, FORCE_COLOR="1")
    assert ANSI in r.stdout, r.stdout[:300]


def test_mcp_savings_dashboard_has_no_ansi(monkeypatch):
    """UX-24: MCP output is never a TTY, so `llm_savings_dashboard` must not send escape codes."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("LLM_ROUTER_FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    from llm_router.tools import dashboard as d

    async def daily(*_a, **_k):
        return [{"day": f"2026-12-0{i}", "tokens": 1000 * i, "calls": i} for i in range(1, 5)]

    async def breakdown(*_a, **_k):
        return [{"provider": "ollama", "calls": 4, "tokens": 5000}, {"provider": "openai", "calls": 2, "tokens": 900}]

    async def overhead(*_a, **_k):
        return 0.01

    monkeypatch.setattr(d, "_query_daily_savings", daily)
    monkeypatch.setattr(d, "_query_provider_breakdown", breakdown)
    monkeypatch.setattr(d, "_query_classifier_overhead", overhead)
    out = asyncio.run(d.llm_savings_dashboard(None, window="14d"))
    assert "Savings Dashboard" in out and "ollama" in out
    assert ANSI not in out
    monkeypatch.setattr(d, "_query_daily_savings", lambda *a, **k: _empty())
    monkeypatch.setattr(d, "_query_provider_breakdown", lambda *a, **k: _empty())
    empty = asyncio.run(d.llm_savings_dashboard(None, window="14d"))
    assert "No routing data found" in empty and ANSI not in empty


async def _empty():
    return []


# ── UX-21: doctor ────────────────────────────────────────────────────────────────────────────

def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_doctor_default_changes_no_modes_and_names_the_fix(tmp_path):
    state = tmp_path / ".llm-router"
    state.mkdir(mode=0o700)
    loose = state / "legacy.jsonl"
    loose.write_text("{}\n")
    loose.chmod(0o644)
    r = _cli(["doctor"], tmp_path)
    assert "llm-router doctor --fix" in r.stdout, r.stdout[-600:]
    assert "tightened" not in r.stdout
    assert _mode(loose) == 0o644, "a default doctor run chmod-ed a user file"


def test_doctor_fix_tightens_loose_modes(tmp_path):
    state = tmp_path / ".llm-router"
    state.mkdir(mode=0o700)
    loose = state / "legacy.jsonl"
    loose.write_text("{}\n")
    loose.chmod(0o644)
    r = _cli(["doctor", "--fix"], tmp_path)
    assert "tightened" in r.stdout, r.stdout[-600:]
    assert _mode(loose) == 0o600


def test_state_files_dry_run_counts_without_chmod(tmp_path):
    from llm_router import state_files

    d = tmp_path / "s"
    d.mkdir(mode=0o755)
    f = d / "a"
    f.write_text("x")
    f.chmod(0o666)
    counts = state_files.harden_tree(d, dry_run=True)
    assert counts["files_fixed"] == 1 and counts["dirs_fixed"] == 1
    assert _mode(f) == 0o666 and _mode(d) == 0o755
    state_files.harden_tree(d)
    assert _mode(f) == 0o600 and _mode(d) == 0o700


def test_the_api_key_check_uses_the_one_catalog(monkeypatch):
    """UX-21: OPENROUTER_API_KEY / XAI_API_KEY set, and doctor said 'No external provider API keys found'."""
    from llm_router.install_hooks import check_api_keys
    from llm_router.resolver.inventory import API_KEY_ENV

    for var in API_KEY_ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    assert any("No external provider API keys found" in ln for ln in check_api_keys())
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    lines = check_api_keys()
    assert not any("No external provider API keys found" in ln for ln in lines), lines
    keys_line = next(ln for ln in lines if "API keys set" in ln)
    assert "openrouter" in keys_line and "xai" in keys_line
    assert "sk-or-test" not in "".join(lines)


def test_a_counter_with_no_remedy_is_information_not_a_failure(monkeypatch):
    """UX-21: two counters with no fix made doctor exit 1 and print red crosses."""
    from llm_router import counter_registry as cr
    from llm_router.commands import doctor

    counter = cr.Counter(id="probe_gap", makes_visible="a thing nobody can fix by running a command",
                         source="x:y", reader=lambda: cr.CounterReading(7.0, alarming=True))
    monkeypatch.setattr(cr, "readings", lambda: [(counter, counter.reader())])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _code, issues = doctor._run_doctor()
    out = buf.getvalue()
    assert "probe_gap: 7" in out and "informational" in out
    assert not any("probe_gap" in i for i in issues), issues
    line = next(ln for ln in out.splitlines() if "probe_gap: 7" in ln)
    assert "✗" not in line


def test_a_counter_fault_with_a_stated_issue_still_fails_doctor(monkeypatch):
    from llm_router import counter_registry as cr
    from llm_router.commands import doctor

    counter = cr.Counter(id="probe_fault", makes_visible="x", source="x:y",
                         reader=lambda: cr.CounterReading(1.0, alarming=True, issues=("state dir is unwritable",)))
    monkeypatch.setattr(cr, "readings", lambda: [(counter, counter.reader())])
    with contextlib.redirect_stdout(io.StringIO()):
        code, issues = doctor._run_doctor()
    assert "state dir is unwritable" in issues and code == 1


# ── UX-22: status Health is computed ────────────────────────────────────────────────────────

def test_status_header_is_computed_not_optimal(monkeypatch, tmp_path):
    """`Health: Optimal` was a fixed string over a screen full of fail-open events and an open breaker."""
    from llm_router import failopen
    from llm_router.ui.status_premium import PremiumStatusCommand

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    monkeypatch.setenv("LLM_ROUTER_PROVIDER_RESET_PATH", str(tmp_path / "resets.json"))
    monkeypatch.setenv("LLM_ROUTER_QUALITY_BREAKER_PATH", str(tmp_path / "quality_breaker.json"))
    failopen.store_path().parent.mkdir(parents=True, exist_ok=True)
    failopen.store_path().write_text("")
    (tmp_path / "quality_breaker.json").write_text(json.dumps({"version": 1, "classes": {}}))
    (tmp_path / "resets.json").write_text(json.dumps({"providers": {}}))
    (tmp_path / "health.json").write_text(json.dumps({"providers": {}}))
    cmd = PremiumStatusCommand()
    failopen.reset_cache()
    clean = cmd.render_header()
    assert "Optimal" not in clean
    assert "Health: OK" in clean, clean

    failopen.record("CHZ-FO-UXCLI-PROBE", RuntimeError("x"))
    failopen.reset_cache()
    degraded = cmd.render_header()
    assert "Health: degraded:" in degraded and "1 fail-open events" in degraded
    assert "Optimal" not in degraded


def test_status_health_is_unknown_on_a_fresh_home(tmp_path, monkeypatch):
    """Review item 1: a fresh HOME has no readable sources; the label must not say OK."""
    from llm_router import failopen
    from llm_router.ui.status_premium import PremiumStatusCommand

    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    monkeypatch.setenv("HOME", str(fresh))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(fresh / ".llm-router"))
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(fresh / "health.json"))
    monkeypatch.setenv("LLM_ROUTER_PROVIDER_RESET_PATH", str(fresh / "resets.json"))
    monkeypatch.setenv("LLM_ROUTER_QUALITY_BREAKER_PATH", str(fresh / "quality_breaker.json"))
    failopen.reset_cache()
    header = PremiumStatusCommand().render_header()
    assert "Health: OK" not in header, header
    assert "unknown" in header, header


def test_health_reads_every_source_before_it_says_ok(tmp_path, monkeypatch):
    """Review item 1: `OK` needs every source READ and clean; a source that says nothing is `unknown`."""
    from llm_router import failopen
    from llm_router.ui import status_premium as sp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    monkeypatch.setenv("LLM_ROUTER_PROVIDER_RESET_PATH", str(tmp_path / "resets.json"))
    monkeypatch.setenv("LLM_ROUTER_QUALITY_BREAKER_PATH", str(tmp_path / "quality_breaker.json"))
    failopen.reset_cache()
    command = sp.PremiumStatusCommand()
    fresh = command.health_state()
    assert fresh[0] == "unknown" and "unknown" in command.render_header()
    # every source is asked about, and a source with nothing to say is unknown, not clean
    assert set(fresh[2]) == {"fail-open counters", "quality breaker", "provider resets",
                             "provider breaker"}, fresh

    # every source now READ: an existing (clean) store for each one
    failopen.store_path().parent.mkdir(parents=True, exist_ok=True)
    failopen.store_path().write_text("")
    (tmp_path / "quality_breaker.json").write_text(json.dumps({"version": 1, "classes": {}}))
    (tmp_path / "resets.json").write_text(json.dumps({"providers": {}}))
    (tmp_path / "health.json").write_text(
        json.dumps({"providers": {"ollama": {"circuit_state": "closed"}}}))
    failopen.reset_cache()
    all_read = sp.PremiumStatusCommand().health_state()
    assert all_read == ("ok", [], []), all_read
    assert "Health: OK" in sp.PremiumStatusCommand().render_header()


def test_health_says_unknown_when_a_source_raises(monkeypatch):
    """Review item 1: an unreadable source contributes no reason, so the verdict is unknown."""
    from llm_router import quality_breaker
    from llm_router.ui.status_premium import PremiumStatusCommand

    def boom(**_k):
        raise OSError("unreadable")

    monkeypatch.setattr(quality_breaker, "open_classes", boom)
    verdict, _reasons, unknown = PremiumStatusCommand().health_state()
    assert verdict == "unknown" and "quality breaker" in unknown
    assert "Health: unknown (no" in PremiumStatusCommand().render_header()


def test_status_health_names_an_open_quality_breaker(monkeypatch):
    from llm_router import quality_breaker
    from llm_router.ui.status_premium import PremiumStatusCommand

    monkeypatch.setattr(quality_breaker, "open_classes",
                        lambda **k: [{"key": "mcp_llm:code", "state": "half_open", "failure_rate": 0.4, "n": 9}])
    reasons = PremiumStatusCommand().health_reasons()
    assert any("quality-breaker" in r for r in reasons), reasons


# ── UX-27: unknown is never 0% ──────────────────────────────────────────────────────────────

def test_inventory_codex_counter_from_an_earlier_day_is_unknown(tmp_path, monkeypatch):
    from llm_router.resolver import inventory as inv_mod

    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    (tmp_path / "codex_quota.json").write_text(json.dumps({"date": "2020-01-01", "count": 0}))
    assert inv_mod._codex_pressure() is None
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).date().isoformat()
    (tmp_path / "codex_quota.json").write_text(json.dumps({"date": today, "count": 250}))
    assert inv_mod._codex_pressure() == pytest.approx(0.25)


def test_inventory_table_prints_unknown_for_codex_without_a_reading():
    from llm_router.resolver import inventory as inv_mod
    from tests.resolver.fakes import make_probes

    inv = inv_mod.collect_inventory(
        make_probes(codex=("/bin/codex", "Logged in using ChatGPT"), codex_pressure=None), profiles={})
    row = next(ln for ln in inv_mod.render_table(inv).splitlines() if ln.startswith("codex/"))
    assert "unknown" in row and "0%" not in row and "100%" not in row, row


def test_map_prints_unknown_for_a_default_pressure(tmp_path):
    from tests.test_resource_map import make_inputs
    from llm_router import resource_map as rm

    out = rm.render_table(rm.build(make_inputs(tmp_path, counter=None)))
    codex = next(ln for ln in out.splitlines() if ln.startswith("codex"))
    assert "unknown" in codex and "(default)" not in codex and "0%" not in codex, codex
    claude = next(ln for ln in out.splitlines() if ln.startswith("claude"))
    assert "42% (measured)" in claude


# ── UX-26: why --last on proxy rows ─────────────────────────────────────────────────────────

def test_why_says_not_recorded_once_per_door_and_shows_what_is_recorded():
    from llm_router import why

    recs = [why._finish(why._proxy_record({"served_model": "ollama/qwen4", "trace_id": f"trace{i}"}))
            for i in range(5)]
    out = why.render_many(recs)
    assert "n/a (not recorded" not in out
    assert out.count("not recorded for proxy calls:") == 1
    assert "class" in out.split("not recorded for proxy calls:")[1]
    for i in range(5):
        assert f"trace: trace{i}" in out and "proxy | ollama/qwen4" in out


def test_why_keeps_recorded_fields_on_a_partly_recorded_row():
    from llm_router import why

    rec = why._finish(why._proxy_record({
        "served_model": "m", "tier_reason": "quota", "tier_task_type": "code", "tier_complexity": "simple",
        "cls_confidence": 0.8, "cls_layer": "heuristic", "tier_quota_state": "ok", "trace_id": "t1"}))
    out = why.render_many([rec])
    assert "tier_reason: quota" in out and "1 class:        code/simple" in out
    assert "2 confidence:   0.80" in out and "4 quota state:  ok" in out
    assert "not recorded for proxy calls: alternatives" in out


# ── UX-28: grouped --help ───────────────────────────────────────────────────────────────────

def _dispatchable() -> set[str]:
    src = (ROOT / "src" / "llm_router" / "cli.py").read_text(encoding="utf-8")
    names = set(re.findall(r'args\[0\] == "([a-z0-9-]+)"', src))
    for group in re.findall(r"args\[0\] in \(([^)]*)\)", src):
        names |= {t.strip().strip('"').strip("'") for t in group.split(",") if t.strip()}
    return {n for n in names if n and not n.startswith("-")}


def test_help_is_grouped_short_and_lists_every_command(tmp_path):
    r = _cli(["--help"], tmp_path)
    assert r.returncode == 0, r.stderr[-300:]
    lines = r.stdout.splitlines()
    assert max(len(ln) for ln in lines) <= 80, max(lines, key=len)
    assert len(r.stdout) < 7000, f"--help is {len(r.stdout)} characters again"
    commands = _dispatchable()
    assert len(commands) >= 60, "the dispatcher scan found almost nothing to check"
    listed = {m.group(1) for ln in lines if (m := re.match(r"^  ([a-z][a-z0-9-]*)\s{2,}\S", ln))}
    assert not commands - listed, f"commands missing from --help: {sorted(commands - listed)}"
    assert not listed - commands, f"--help lists commands that do not dispatch: {sorted(listed - commands)}"
    for title in ("Get started", "See what happened", "Check health", "Servers and integrations"):
        assert title in lines


def test_a_command_help_wraps_at_80_columns(tmp_path):
    r = _cli(["uninstall", "--help"], tmp_path)
    assert r.returncode == 0 and "llm-router uninstall --purge" in r.stdout.replace("\n      ", " ")
    assert max(len(ln) for ln in r.stdout.splitlines()) <= 80


# ── UX-31: 80 columns ───────────────────────────────────────────────────────────────────────

def _widths(text: str) -> int:
    return max(len(ln) for ln in text.splitlines())


def test_fit_text_wraps_to_the_width_keeps_indent_and_leaves_a_pipe_alone(monkeypatch):
    long = "  honest footer   " + "word " * 60
    out = ts.fit_text(long, 80)
    assert _widths(out) <= 80 and out.count("\n") >= 3
    assert all(ln.startswith("  ") for ln in out.splitlines())
    assert ts.fit_text(long, None) == long or not ts.terminal_width()
    monkeypatch.delenv("COLUMNS", raising=False)
    assert ts.terminal_width() is None                   # pytest stdout is not a TTY
    assert ts.fit_text(long) == long
    monkeypatch.setenv("COLUMNS", "80")
    assert _widths(ts.fit_text(long)) <= 80


def test_fit_table_stacks_when_too_wide_and_aligns_when_it_fits():
    headers = ("name", "kind", "reason")
    rows = [("ollama/qwen3.8-uncensored:latest", "local", "listed by /api/tags and then a very long reason " * 2)]
    wide = ts.fit_table(headers, rows, 300)
    assert len(wide.splitlines()) == 2 and wide.startswith("name")
    narrow = ts.fit_table(headers, rows, 80)
    assert _widths(narrow) <= 80 and "ollama/qwen3.8-uncensored:latest" in narrow
    assert "kind: local" in narrow and "reason: listed" in narrow


def test_a_stacked_row_keeps_a_cell_that_is_only_a_dash():
    """Review item 3: the stacked branch dropped `-` cells, so the row showed fewer fields than
    the header promised (a `map` row whose plan is `-` had no `plan:` line at all)."""
    headers = ("resource", "kind", "status", "plan", "pressure", "prio", "reason")
    row = ("codex", "seat", "unknown", "-", "-", "30", "no plan reading")
    # width 20: narrower than the record, so the table stacks instead of aligning
    out = ts.fit_table(headers, [row], 20)
    for field in ("codex", "kind: seat", "status: unknown", "plan: -", "pressure: -",
                  "prio: 30", "reason: no plan", "reading"):
        assert field in out, f"{field!r} missing from:\n{out}"
    assert _widths(out) <= 20


def test_a_stacked_cell_with_a_newline_keeps_one_field_per_line():
    """Review item 3: a newline inside a stacked cell must not swallow the pairs after it, and a
    re-wrap of the fitted table must not join fields back together."""
    out = ts.fit_table(("name", "note"), [("a", "first\nsecond")], 17)
    assert out.splitlines() == ["a", "    note: first", "    note: second"], out
    # `llm-router map` used to run fit_text over the table render_table had already fitted; that
    # re-wrap is what desynced the columns. A stacked line is at most `width` columns, so the
    # second pass must be a no-op.
    assert ts.fit_text(out, 17) == out, "re-fitting a fitted table moved a field"


def test_map_does_not_re_wrap_its_fitted_table(tmp_path, monkeypatch, capsys):
    """Review item 3: `cmd_map` used to run `fit_text` over the table `render_table` had already fitted."""
    from llm_router import resource_map as rm
    from llm_router.commands.map import cmd_map
    from tests.test_resource_map import make_inputs

    monkeypatch.setenv("COLUMNS", "80")
    data = rm.build(make_inputs(tmp_path))
    monkeypatch.setattr(rm, "refresh_if_stale", lambda *a, **k: data)
    assert cmd_map([]) == 0
    out = capsys.readouterr().out
    assert _widths(out) <= 80, max(out.splitlines(), key=len)
    assert data["resources"], "an empty map would pass trivially"
    lines = out.splitlines()
    for row in data["resources"]:
        assert row["resource"] in lines, f"{row['resource']} lost its own line:\n{out}"
        block = lines[lines.index(row["resource"]) + 1:][:6]
        assert f"    kind: {row['kind']}" in block, (row["resource"], block)
        assert f"    prio: {row['effective_priority'] or '-'}" in block, (row["resource"], block)


def test_inventory_and_map_fit_80_columns(tmp_path, monkeypatch):
    from llm_router import resource_map as rm
    from llm_router.resolver import inventory as inv_mod
    from tests.resolver.fakes import make_probes
    from tests.test_resource_map import make_inputs

    monkeypatch.setenv("COLUMNS", "80")
    inv = inv_mod.collect_inventory(make_probes(
        ollama={"qwen3.8-uncensored:latest": {"caps": ["completion", "tools", "vision"], "ctx": 262144},
                "devstral-small-2:24b": {"caps": ["completion", "tools"], "ctx": 393216}},
        codex=("/bin/codex", "Logged in using ChatGPT"), env={"OPENROUTER_API_KEY": "x", "XAI_API_KEY": "y"}),
        profiles={})
    table = ts.fit_text(inv_mod.render_table(inv))
    assert "qwen3.8-uncensored:latest" in table and "api key variables" in table.lower()
    assert _widths(table) <= 80, max(table.splitlines(), key=len)
    mp = ts.fit_text(rm.render_table(rm.build(make_inputs(tmp_path, env={"OPENROUTER_API_KEY": "x"}))))
    assert "qwen3.5:latest" in mp and _widths(mp) <= 80, max(mp.splitlines(), key=len)


def test_discover_fits_80_columns(monkeypatch, capsys):
    from llm_router import discovery_rescan, model_discovery, seats
    from llm_router.commands import discover

    models = [f"model-number-{i}:{'q' * 8}" for i in range(20)]
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(model_discovery, "_read_cache", lambda: (models, 0))
    monkeypatch.setattr(discovery_rescan, "key_names_present", lambda: [f"PROVIDER_{i}_API_KEY" for i in range(12)])
    monkeypatch.setattr(discovery_rescan, "_read_state", lambda: {"checked_at": 1796808777.59956})
    monkeypatch.setattr(seats, "load_seats", lambda: None)
    assert discover.cmd_discover([]) == 0
    out = capsys.readouterr().out
    assert "model-number-19" in out and "PROVIDER_11_API_KEY" in out, "nothing may be dropped"
    assert _widths(out) <= 80


def test_savings_fits_80_columns(monkeypatch, capsys):
    from llm_router.commands import savings_report as sr

    wide = ("  honest footer            Local 7d: 3,060 steps served, 293 runs priced · bound n/a (window "
            "predates W1) · helper calls 430 (not savings) · tier ~$1.35 est. (counterfactual)")
    monkeypatch.setattr(sr, "render_history", lambda detail=False: f"== 7d ==\n{wide}")
    monkeypatch.setenv("COLUMNS", "80")
    assert sr.history_main([]) == 0
    out = capsys.readouterr().out
    assert _widths(out) <= 80 and "(counterfactual)" in out and "430 (not savings)" in out


# ── UX-32: measured waste removed ───────────────────────────────────────────────────────────

def _ledger_rows(n: int, now: float) -> list[dict]:
    rows = []
    for i in range(n):
        rows.append({"ts": now - i, "session_id": f"s{i % 3}", "decision": "served" if i % 2 else "forwarded",
                     "trace_id": f"t{i}", "auth": "oauth", "padding": "x" * 200})
    return rows


def test_status_parses_the_proxy_ledger_once_not_once_per_window(tmp_path, monkeypatch):
    from llm_router import ledger_view as lv

    now = time.time()
    ledger = tmp_path / "proxy_calls.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in _ledger_rows(200, now)))
    opened = []
    real_open = Path.open

    def counting_open(self, *a, **k):
        if self == ledger:
            opened.append(1)
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", counting_open)
    windows = [lv.Bounds("a", "a", now - 60, now + 1), lv.Bounds("b", "b", None, now + 1),
               lv.Bounds("c", "c", now - 3600, now + 1, scope="session_id", session_id="s1")]
    plain = [lv.executed_rows(b, db_path=tmp_path / "none.db", proxy_path=ledger) for b in windows]
    assert len(opened) == len(windows), "outside scan_cache every call reads the ledger (nothing is retained)"
    opened.clear()
    with lv.scan_cache():
        cached = [lv.executed_rows(b, db_path=tmp_path / "none.db", proxy_path=ledger) for b in windows]
    assert len(opened) == 1, f"the ledger was opened {len(opened)} times inside scan_cache"
    assert cached == plain, "the cache changed the answer"
    assert len(plain[1]) == 200 and 0 < len(plain[2]) < 200 and len(plain[0]) == 61
    assert lv._SCAN_CACHE is None, "scan_cache leaked past its block"


def test_scan_cache_is_invalidated_when_the_ledger_changes(tmp_path):
    from llm_router import ledger_view as lv

    now = time.time()
    ledger = tmp_path / "proxy_calls.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in _ledger_rows(10, now)))
    b = lv.Bounds("all", "all", None, now + 5)
    with lv.scan_cache():
        assert len(lv.executed_rows(b, db_path=tmp_path / "none.db", proxy_path=ledger)) == 10
        with ledger.open("a") as fh:
            fh.write(json.dumps(_ledger_rows(1, now)[0] | {"trace_id": "new"}) + "\n")
        assert len(lv.executed_rows(b, db_path=tmp_path / "none.db", proxy_path=ledger)) == 11


def test_doctor_does_not_import_the_model_stack_when_no_lane_is_enabled(tmp_path, monkeypatch):
    """UX-32: `doctor` paid ~6 s importing litellm to check route-time settings of lanes that do not exist."""
    from llm_router import eligibility_routing as er

    called = []
    monkeypatch.setattr(er, "_route_time_think", lambda: called.append(1) or False)
    assert er.settings_notices(digests={}, eligibility=tmp_path / "e.json", routing=tmp_path / "r.json",
                               now=1.0) == []
    assert called == [], "route-time think (a litellm import) was resolved with no enabled lane to check"
