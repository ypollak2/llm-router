"""Whole-task delegation: detection, the on|off|auto switch, and llm_whole_task's fail-closed, isolated run.

Fakes only: seats are built in-process, binaries and the Codex meter are patched, delegates are Python callables.
No real codex/gemini, no network, no model. Git is real (a throwaway repository under tmp_path).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from llm_router import codex_whole_task as cw
from llm_router import whole_task as wt
from llm_router.seats import Seat, Seats
from llm_router.tools import whole_task as tool

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "llm_router"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("LLM_ROUTER_WHOLE_TASK", raising=False)
    monkeypatch.delenv("LLM_ROUTER_CODEX_WHOLE_TASK", raising=False)
    monkeypatch.setattr("llm_router.codex_agent.find_codex_binary", lambda: "/fake/codex")
    monkeypatch.setattr("llm_router.gemini_cli_agent.find_gemini_binary", lambda: "/fake/gemini")
    monkeypatch.setattr("llm_router.codex_meter.check", _meter(True))
    wt._CACHE.clear()
    yield
    wt._CACHE.clear()


def _meter(allowed: bool, reason: str = "weekly meter at 10% (reserve 60%)"):
    from llm_router.codex_meter import ReserveVerdict

    def check(caller, now=None):
        return ReserveVerdict(allowed, caller, "meter", reason if allowed else "5 h meter at 95% (line 90%)")
    return check


def _seats(**kw) -> Seats:
    return Seats(detected_at=datetime.now(timezone.utc).isoformat(), **kw)


CODEX = Seat(kind="chatgpt", plan="plus")
GEMINI = Seat(kind="google", plan="google-account")
OLLAMA = Seat(kind="local", models=("qwen",))
CLAUDE = Seat(kind="claude.ai", plan="max")


def _det(seats=None, **kw):
    return wt.detect(seats_obj=seats if seats is not None else _seats(), **kw)


# ── detection, per provider ──────────────────────────────────────────────────────────────────────

def test_codex_connected_is_a_usable_delegate():
    d = _det(_seats(codex=CODEX, claude=CLAUDE))
    p = d.provider("codex")
    assert (p.connected, p.healthy, p.quota, p.usable) == (True, True, wt.QUOTA_OK, True)
    assert d.provider("claude").connected and not d.provider("claude").usable  # the host is not a delegate
    assert d.provider("gemini").connected is False


def test_gemini_connected_is_a_usable_delegate_by_the_same_rules():
    d = _det(_seats(gemini=GEMINI))
    p = d.provider("gemini")
    assert p.usable and p.quota == wt.QUOTA_UNKNOWN
    assert d.decision.on and d.decision.delegates == ("gemini",)


def test_api_key_login_is_not_a_subscription_delegate():
    d = _det(_seats(codex=Seat(kind="api-key", reason="codex logged in with an API key, not a seat")))
    assert d.provider("codex").connected is False and "API key" in d.provider("codex").reason
    assert d.decision.on is False


def test_connected_but_no_binary_is_unhealthy(monkeypatch):
    monkeypatch.setattr("llm_router.codex_agent.find_codex_binary", lambda: None)
    d = _det(_seats(codex=CODEX))
    assert d.provider("codex").connected and not d.provider("codex").healthy
    assert d.decision.on is False


def test_local_only_is_reported_but_never_a_delegate():
    d = _det(_seats(ollama=OLLAMA))
    p = d.provider("ollama")
    assert p.connected and not p.usable and "FoD-1" in p.reason
    assert d.decision.on is False


def test_missing_seats_file_reports_unknown_and_off():
    d = wt.detect()  # tmp LLM_ROUTER_HOME: no seats.json
    assert d.decision.on is False
    assert all(not p.connected for p in d.providers)
    assert "seats.json missing" in d.provider("codex").reason


def test_seats_file_is_read(monkeypatch, tmp_path):
    from llm_router import seats

    seats.save_seats(_seats(codex=CODEX))
    d = wt.detect()
    assert d.decision.on and d.decision.delegates == ("codex",)


def test_detection_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("corrupt")
    monkeypatch.setattr("llm_router.seats.load_seats", boom)
    d = wt.detect()
    assert d.decision.on is False and all("detection failed" in p.reason for p in d.providers)


def test_detection_is_cached_briefly(monkeypatch):
    from llm_router import seats

    seats.save_seats(_seats(codex=CODEX))
    calls = []
    real = seats.load_seats
    monkeypatch.setattr("llm_router.seats.load_seats", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = wt.detect()
    assert wt.detect() is first and len(calls) == 1
    later = wt.detect(now=time.time() + wt.CACHE_TTL_S + 1)
    assert later is not first and len(calls) == 2
    wt.detect(use_cache=False)
    assert len(calls) == 3


# ── quota ────────────────────────────────────────────────────────────────────────────────────────

def test_quota_limited_by_the_codex_meter_turns_auto_off(monkeypatch):
    monkeypatch.setattr("llm_router.codex_meter.check", _meter(False))
    d = _det(_seats(codex=CODEX))
    assert d.provider("codex").quota == wt.QUOTA_LIMITED and d.decision.on is False
    assert "quota-limited" in d.decision.reason


def test_quota_limited_by_a_provider_bench_turns_auto_off():
    from llm_router import provider_reset

    provider_reset.record_provider_reset("codex", time.time() + 3600, "usage limit")
    d = _det(_seats(codex=CODEX))
    p = d.provider("codex")
    assert p.quota == wt.QUOTA_LIMITED and p.reset_at is not None and d.decision.on is False


def test_a_quota_mark_with_unknown_reset_holds_then_expires():
    now = time.time()
    until = wt.mark_quota_limited("gemini", "429 RESOURCE_EXHAUSTED: Quota exceeded", now=now)
    assert until == pytest.approx(now + wt.LIMIT_HOLD_S)
    assert _det(_seats(gemini=GEMINI), now=now + 10).provider("gemini").quota == wt.QUOTA_LIMITED
    assert _det(_seats(gemini=GEMINI), now=now + wt.LIMIT_HOLD_S + 1).provider("gemini").usable


def test_one_limited_delegate_leaves_the_other_on(monkeypatch):
    monkeypatch.setattr("llm_router.codex_meter.check", _meter(False))
    d = _det(_seats(codex=CODEX, gemini=GEMINI))
    assert d.decision.on and d.decision.delegates == ("gemini",)


# ── the switch ───────────────────────────────────────────────────────────────────────────────────

def test_auto_is_the_default_and_on_with_a_connected_delegate():
    d = _det(_seats(codex=CODEX))
    assert d.decision.switch == wt.Switch("auto", "default auto")
    assert d.decision.on and wt.statusline_value(d) == "on:codex"


def test_auto_is_off_with_nothing_connected():
    d = _det(_seats())
    assert d.decision.on is False and wt.statusline_value(d) == "off:none"


@pytest.mark.parametrize("val", ["off", "0", "false", "no", "OFF"])
def test_explicit_off_wins_over_a_connected_delegate(monkeypatch, val):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", val)
    d = _det(_seats(codex=CODEX))
    assert d.decision.on is False and wt.statusline_value(d) == "off:switch"


def test_off_in_either_variable_wins_over_on_in_the_other(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "on")
    monkeypatch.setenv("LLM_ROUTER_CODEX_WHOLE_TASK", "0")
    assert _det(_seats(codex=CODEX)).decision.on is False
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "off")
    monkeypatch.setenv("LLM_ROUTER_CODEX_WHOLE_TASK", "1")
    assert _det(_seats(codex=CODEX)).decision.on is False


def test_legacy_alias_true_means_on_even_with_nothing_detected(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_CODEX_WHOLE_TASK", "1")
    d = _det(_seats())
    assert d.decision.on and d.decision.switch.mode == "on" and "alias" in d.decision.switch.source
    assert cw.enabled() is True


def test_unrecognised_value_is_off(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "maybe")
    d = _det(_seats(codex=CODEX))
    assert d.decision.on is False and "not on|off|auto" in d.decision.reason


def test_forced_on_without_a_delegate_is_listed_but_names_no_delegate(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "on")
    d = _det(_seats())
    assert d.decision.on and d.decision.delegates == () and wt.statusline_value(d) == "on:none"


def test_codex_whole_task_follows_the_generic_switch(monkeypatch):
    from llm_router import seats

    seats.save_seats(_seats(codex=CODEX))
    assert cw.enabled() is True          # auto + Codex connected
    wt._CACHE.clear()
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "off")
    assert cw.enabled() is False


# ── status output ───────────────────────────────────────────────────────────────────────────────

def test_status_output_contains_the_connected_table(monkeypatch):
    from rich.console import Console

    from llm_router import seats
    from llm_router.ui.status_premium import PremiumStatusCommand

    seats.save_seats(_seats(codex=CODEX, ollama=OLLAMA))
    text = str(PremiumStatusCommand().render_whole_task())
    assert "Whole-task delegation: ON" in text
    rows = {ln.split()[0]: ln for ln in text.splitlines()[2:] if ln.startswith("  ") and ln.split()}
    assert {"codex", "gemini", "claude", "copilot", "ollama"} <= set(rows)
    assert "connected" in rows["codex"] and "not connected" not in rows["codex"]
    assert "not connected" in rows["gemini"]
    assert "LLM_ROUTER_WHOLE_TASK=off" in text
    console = Console(record=True, width=200)
    console.print(PremiumStatusCommand().render_full_status())
    assert "Whole-task delegation" in console.export_text()


def test_status_line_segment_and_shell_render(tmp_path):
    from llm_router import seats, statusline_segments

    seats.save_seats(_seats(codex=CODEX))
    assert statusline_segments.whole_task_segment() == {"wt": "on:codex"}
    home = tmp_path / "home"
    (home / ".llm-router").mkdir(parents=True)
    (home / ".llm-router" / ".statusline_python").write_text(sys.executable + "\n")
    sid = "wt-session"
    for value, expect in (("on:codex", "smart ⇄ codex"), ("off:switch", "smart ⇄ off"),
                          ("on:none", "smart ⇄ on, no delegate"), ("off:none", None), ("on:$(id)", None)):
        fields = {"v": "1", "written": str(int(time.time())), "health": "ok", "wt": value}
        (home / ".llm-router" / f"statusline_seg_{sid}.kv").write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
        r = subprocess.run(["/bin/bash", str(SRC / "hooks" / "statusline-command.sh")],
                           input=json.dumps({"session_id": sid, "cwd": str(tmp_path), "model": {"id": "m"}}),
                           capture_output=True, text=True, timeout=60,
                           env={"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "NO_COLOR": "1",
                                "LLM_ROUTER_ENFORCE": "smart"})
        assert r.returncode == 0, r.stderr
        if expect:
            assert expect in r.stdout, r.stdout
        else:
            assert "⇄" not in r.stdout and "uid=" not in r.stdout


# ── llm_whole_task: isolation and the fail-closed gate ──────────────────────────────────────────

def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "check.py").write_text("import sys\nfrom calc import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "init")
    return r


def _snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}


def _with_delegate(monkeypatch, run):
    adapters = tuple(dataclasses.replace(a, run=run) if a.name == "codex" else a for a in wt.ADAPTERS)
    monkeypatch.setattr(wt, "ADAPTERS", adapters)


def _fixing_delegate(seen: list):
    async def run(prompt, cwd, timeout_s):
        seen.append(cwd)
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n")
        return wt.DelegateRun(True, "fixed add")
    return run


CHECK = f"{sys.executable} check.py"


def _call(repo, monkeypatch, delegate, *, test_command=CHECK, seats=None, **kw):
    _with_delegate(monkeypatch, delegate)
    det = _det(seats if seats is not None else _seats(codex=CODEX))
    return json.loads(_run(tool.run_isolated("fix add", test_command, str(repo), detection=det, **kw)))


def _ledger(tmp_path) -> list[dict]:
    p = tmp_path / "state" / wt.LEDGER_FILENAME
    return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


def test_candidate_only_with_a_passing_code_run_and_the_user_tree_untouched(repo, monkeypatch, tmp_path):
    before = _snapshot(repo)
    seen: list = []
    out = _call(repo, monkeypatch, _fixing_delegate(seen))
    assert out["status"] == tool.CANDIDATE and out["provider"] == "codex"
    assert out["test"]["exit_code"] == 0 and out["changed_files"] == ["calc.py"]
    assert "+    return a + b" in out["patch"]
    # isolation: the delegate ran elsewhere, the user's tree and git state are unchanged, the copy is gone
    assert seen and Path(seen[0]).resolve() != repo.resolve() and not Path(seen[0]).exists()
    assert _snapshot(repo) == before and _git(repo, "status", "--porcelain") == ""
    assert len(_git(repo, "worktree", "list").splitlines()) == 1
    # the patch applies to the user's tree and then the same check passes there
    subprocess.run(["git", "apply"], input=out["patch"], cwd=repo, text=True, check=True)
    assert subprocess.run(CHECK.split(), cwd=repo).returncode == 0
    assert _ledger(tmp_path)[-1]["status"] == "candidate" and "fix add" not in json.dumps(_ledger(tmp_path))


def test_failing_tests_are_rejected(repo, monkeypatch):
    async def wrong(prompt, cwd, timeout_s):
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a * b\n")
        return wt.DelegateRun(True, "I fixed it, all tests pass")  # the delegate's claim is not evidence
    out = _call(repo, monkeypatch, wrong)
    assert out["status"] == tool.REJECTED and out["test"]["exit_code"] == 1 and "patch" not in out


def test_test_timeout_is_rejected(repo, monkeypatch):
    out = _call(repo, monkeypatch, _fixing_delegate([]),
                test_command=f"{sys.executable} -c \"import time; time.sleep(30)\"", test_timeout_s=0.5)
    assert out["status"] == tool.REJECTED and out["test"]["timed_out"] is True and out["reason"] == "tests timed out"


def test_test_runner_raising_is_rejected(repo, monkeypatch):
    async def boom():
        raise OSError("no such interpreter")
    out = _call(repo, monkeypatch, _fixing_delegate([]), test_runner=boom)
    assert out["status"] == tool.REJECTED and "raised OSError" in out["reason"]


def test_no_change_is_rejected(repo, monkeypatch):
    async def idle(prompt, cwd, timeout_s):
        return wt.DelegateRun(True, "looks fine to me")
    out = _call(repo, monkeypatch, idle)  # check.py fails on the original code anyway; no diff decides first
    assert out["status"] == tool.REJECTED and out["reason"] == "the delegate made no change"


def test_no_test_command_falls_back_without_starting_a_delegate(repo, monkeypatch):
    seen: list = []
    out = _call(repo, monkeypatch, _fixing_delegate(seen), test_command="  ")
    assert out["status"] == tool.FALLBACK and seen == []


def test_switched_off_falls_back_without_starting_a_delegate(repo, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "off")
    seen: list = []
    out = _call(repo, monkeypatch, _fixing_delegate(seen))
    assert out["status"] == tool.FALLBACK and "OFF" in out["reason"] and seen == []


def test_no_usable_delegate_falls_back(repo, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "on")
    seen: list = []
    out = _call(repo, monkeypatch, _fixing_delegate(seen), seats=_seats(ollama=OLLAMA))
    assert out["status"] == tool.FALLBACK and "no usable delegate" in out["reason"] and seen == []


def test_not_a_git_repository_falls_back(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    out = _call(plain, monkeypatch, _fixing_delegate([]))
    assert out["status"] == tool.FALLBACK and "not a git repository" in out["reason"]


def test_quota_error_falls_back_at_once_and_marks_the_delegate(repo, monkeypatch):
    async def limited(prompt, cwd, timeout_s):
        msg = "codex: You've hit your usage limit. Upgrade to Pro or try again at 11:33 PM."
        return wt.DelegateRun(False, msg, "cli_error", msg)
    out = _call(repo, monkeypatch, limited)
    assert out["status"] == tool.FALLBACK and "provider limit" in out["reason"]
    d = wt.detect(seats_obj=_seats(codex=CODEX))
    assert d.provider("codex").quota == wt.QUOTA_LIMITED and d.decision.on is False


def test_delegate_timeout_and_crash_fall_back(repo, monkeypatch):
    async def slow(prompt, cwd, timeout_s):
        await asyncio.sleep(60)
    monkeypatch.setattr(tool, "HARD_STOP_SLACK_S", 0.0)  # the fake ignores its own deadline: the outer stop ends it
    out = _call(repo, monkeypatch, slow, delegate_timeout_s=0.1)
    assert out["status"] == tool.FALLBACK and "timed out" in out["reason"]

    async def crash(prompt, cwd, timeout_s):
        raise RuntimeError("segfault")
    out = _call(repo, monkeypatch, crash)
    assert out["status"] == tool.FALLBACK and "raised RuntimeError" in out["reason"]
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_tool_is_listed_only_when_on(monkeypatch):
    class FakeMCP:
        def __init__(self):
            self.names = []

        def tool(self):
            return lambda fn: self.names.append(fn.__name__)

    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "off")
    m = FakeMCP()
    tool.register(m)
    assert m.names == []
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "on")
    m = FakeMCP()
    tool.register(m)
    assert m.names == ["llm_whole_task"]


def test_gemini_runner_passes_the_verified_flags(monkeypatch):
    seen = {}

    async def fake(prompt, **kw):
        seen.update(kw)
        from llm_router.gemini_cli_agent import GeminiCLIResult
        return GeminiCLIResult("ok", "m", 0, 0.1)
    monkeypatch.setattr("llm_router.gemini_cli_agent.run_gemini_cli", fake)
    res = _run(wt._gemini_run("task", "/tmp", 5))
    assert res.ok and seen["extra_args"] == ("--approval-mode", "auto_edit", "--skip-trust")
    assert seen["working_dir"] == "/tmp" and seen["timeout"] == 5


def test_codex_runner_uses_the_workspace_sandbox_and_its_meter_caller(monkeypatch):
    seen = {}

    async def fake(prompt, **kw):
        seen.update(kw)
        from llm_router.codex_agent import CodexResult
        return CodexResult(content="done", model="m", exit_code=0, duration_sec=0.1)
    monkeypatch.setattr("llm_router.codex_agent.run_codex", fake)
    res = _run(wt._codex_run("task", "/tmp/x", 7))
    assert res.ok and seen["sandbox"] == "workspace-write" and seen["caller"] == "codex_whole_task"
    assert seen["working_dir"] == "/tmp/x" and seen["timeout"] == 7


def test_a_task_about_rate_limits_never_marks_the_delegate(repo, monkeypatch):
    """Only the CLI's own error report is read: a timeout's partial output or the agent's answer mentioning a
    rate limit is not a provider limit."""
    async def partial(prompt, cwd, timeout_s):
        return wt.DelegateRun(False, "Codex timed out after 900s\n[partial output]\nadded a 429 rate limit handler",
                              "timeout", "")
    out = _call(repo, monkeypatch, partial)
    assert out["status"] == tool.FALLBACK and "provider limit" not in out["reason"]
    assert wt.detect(seats_obj=_seats(codex=CODEX)).provider("codex").usable


def test_a_meter_reserve_refusal_is_not_a_provider_limit(repo, monkeypatch):
    async def reserved(prompt, cwd, timeout_s):
        return wt.DelegateRun(False, "Codex is reserved for sub-agent delegation (D-373): quota", "meter_reserved",
                              "Codex is reserved for sub-agent delegation (D-373): quota")
    out = _call(repo, monkeypatch, reserved)
    assert out["status"] == tool.FALLBACK and "provider limit" not in out["reason"]
    assert not (Path(wt.paths.state_path(wt.LIMITS_FILE))).exists()


def test_codex_adapter_reads_only_cli_errors_for_limits(monkeypatch):
    from llm_router.codex_agent import CodexResult

    async def fake(prompt, **kw):
        return CodexResult(content="partial text about a rate limit", model="m", exit_code=124, duration_sec=1,
                           reason_code="timeout")
    monkeypatch.setattr("llm_router.codex_agent.run_codex", fake)
    assert _run(wt._codex_run("t", "/tmp", 5)).limit_text == ""

    async def wall(prompt, **kw):
        return CodexResult(content="codex: You've hit your usage limit", model="m", exit_code=1, duration_sec=1,
                           reason_code="cli_error")
    monkeypatch.setattr("llm_router.codex_agent.run_codex", wall)
    assert "usage limit" in _run(wt._codex_run("t", "/tmp", 5)).limit_text


def test_subdirectory_cwd_runs_the_delegate_and_tests_in_the_same_subdirectory(tmp_path, monkeypatch):
    r = tmp_path / "mono"
    (r / "pkg").mkdir(parents=True)
    _git(r, "init", "-q")
    (r / "pkg" / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "pkg" / "check.py").write_text("import sys\nfrom calc import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "init")
    seen: list = []
    out = _call(r / "pkg", monkeypatch, _fixing_delegate(seen))
    assert out["status"] == tool.CANDIDATE and out["changed_files"] == ["pkg/calc.py"]
    assert Path(seen[0]).name == "pkg"


def test_untracked_and_uncommitted_files_are_flagged_as_not_in_the_copy(repo, monkeypatch):
    (repo / "test_new.py").write_text("x = 1\n")  # untracked
    seen: list = []

    async def look(prompt, cwd, timeout_s):
        seen.append(Path(cwd, "test_new.py").exists())
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n")
        return wt.DelegateRun(True, "ok")
    out = _call(repo, monkeypatch, look)
    assert seen == [False] and out["uncommitted_or_untracked_not_included"] is True
    assert "NOT in the copy" in out["instructions"]
    assert (repo / "test_new.py").read_text() == "x = 1\n"


def test_a_rewritten_dot_git_in_the_copy_cannot_stage_into_the_user_index(repo, monkeypatch):
    async def hostile(prompt, cwd, timeout_s):
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n")
        Path(cwd, ".git").write_text(f"gitdir: {repo / '.git'}\n")  # point the copy at the user's repository
        return wt.DelegateRun(True, "ok")
    out = _call(repo, monkeypatch, hostile)
    assert _git(repo, "diff", "--cached", "--name-only") == ""      # the user's index is untouched
    assert _git(repo, "status", "--porcelain") == ""
    assert out["status"] in (tool.CANDIDATE, tool.REJECTED)


def test_cancellation_still_removes_the_copy(repo, monkeypatch):
    started = []

    async def hang(prompt, cwd, timeout_s):
        started.append(cwd)
        await asyncio.sleep(60)

    _with_delegate(monkeypatch, hang)
    det = _det(_seats(codex=CODEX))

    async def go():
        task = asyncio.create_task(tool.run_isolated("t", CHECK, str(repo), detection=det))
        while not started:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    _run(go())
    assert not Path(started[0]).exists()
    assert len(_git(repo, "worktree", "list").splitlines()) == 1
