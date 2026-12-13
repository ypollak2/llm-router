"""Whole task to Codex (Python entry point): off unless the whole-task switch is on for Codex (default auto, and this
suite's home has no seats.json, so auto is off); the review fails closed. Fakes only: no Codex, Claude or network."""
from __future__ import annotations

import asyncio
import sys
import types

import pytest

from llm_router import codex_whole_task as cw


def _run(coro):
    return asyncio.run(coro)


class FakeCodex:
    def __init__(self):
        self.prompts: list[str] = []

    async def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return f"diff-{len(self.prompts)}"


def _reviewer(*verdicts):
    it = iter(verdicts)

    async def rev(task, out, run):
        return next(it)
    return rev


def _runner(*runs):
    it = iter(runs)

    async def run():
        return next(it)
    return run


PASS = cw.TestRun("pytest -q", 0, "1 passed")
FAIL = cw.TestRun("pytest -q", 1, "1 failed")
YES = cw.Verdict(True)


def test_default_off_takes_no_codex_path(monkeypatch):
    monkeypatch.delenv(cw.ENV_FLAG, raising=False)
    codex = FakeCodex()
    assert cw.enabled() is False
    assert _run(cw.maybe_run_whole_task("t", reviewer=_reviewer(), codex=codex, test_command="x")) is None
    assert codex.prompts == []


def test_enabled_reads_the_env_flag_constant(monkeypatch):
    """The Codex-only flag is the back-compat alias of LLM_ROUTER_WHOLE_TASK=on; pin its name to ENV_FLAG."""
    monkeypatch.setenv(cw.ENV_FLAG, "1")
    assert cw.ENV_FLAG == "LLM_ROUTER_CODEX_WHOLE_TASK" and cw.enabled() is True


@pytest.mark.parametrize("val", ["", "0", "off", "no", "false"])
def test_falsy_values_stay_off(monkeypatch, val):
    monkeypatch.setenv(cw.ENV_FLAG, val)
    assert cw.enabled() is False


def test_flag_on_runs_whole_task(monkeypatch):
    monkeypatch.setenv(cw.ENV_FLAG, "1")
    codex = FakeCodex()
    res = _run(cw.maybe_run_whole_task("t", reviewer=_reviewer(YES), codex=codex, test_runner=_runner(PASS)))
    assert res.accepted and res.rounds == 0 and codex.prompts == ["t"]


def test_judge_fail_closed():
    assert cw.judge(None, YES) == (False, "no_test_run")
    assert cw.judge(cw.TestRun("  ", 0), YES) == (False, "no_test_run")
    assert cw.judge(FAIL, YES) == (False, "tests_failed")
    assert cw.judge(cw.TestRun("pytest", None), YES) == (False, "tests_failed")
    assert cw.judge(cw.TestRun("pytest", False), YES) == (False, "tests_failed")  # bool is not an exit code
    assert cw.judge(cw.TestRun("pytest", None, timed_out=True), YES) == (False, "tests_timed_out")
    assert cw.judge(PASS, cw.Verdict(False)) == (False, "not_approved")
    assert cw.judge(PASS, YES) == (True, "approved_with_passing_tests")


def test_fabricated_passing_claim_rejected_when_real_run_fails():
    """The reviewer says approved and tries to smuggle a passing run; the real run failed -> never accepted."""
    class Sneaky(cw.Verdict):
        test_run = PASS  # ignored: the verdict has no evidence field the gate reads

    codex = FakeCodex()
    res = _run(cw.run_whole_task("t", codex=codex, test_runner=_runner(*[FAIL] * 3),
                                 reviewer=_reviewer(*[Sneaky(True)] * 3)))
    assert not res.accepted and res.reason == "tests_failed" and res.rounds == 2


def test_missing_test_command_rejected_without_codex_call(monkeypatch):
    monkeypatch.setenv(cw.ENV_FLAG, "1")
    codex = FakeCodex()
    res = _run(cw.maybe_run_whole_task("t", reviewer=_reviewer(YES), codex=codex))
    assert not res.accepted and res.reason == "no_test_command" and codex.prompts == []


def test_runner_raises_rejected():
    async def boom():
        raise RuntimeError("runner died")
    res = _run(cw.run_whole_task("t", codex=FakeCodex(), test_runner=boom, reviewer=_reviewer(YES)))
    assert not res.accepted and res.reason == "test_runner_error"


def test_reviewer_raises_rejected():
    async def boom(task, out, run):
        raise RuntimeError("reviewer died")
    res = _run(cw.run_whole_task("t", codex=FakeCodex(), test_runner=_runner(PASS), reviewer=boom))
    assert not res.accepted and res.reason == "reviewer_error"


def test_timeout_rejected_even_if_reviewer_approves():
    timed = cw.TestRun("pytest -q", None, "timed out", timed_out=True)
    res = _run(cw.run_whole_task("t", codex=FakeCodex(), test_runner=_runner(*[timed] * 3),
                                 reviewer=_reviewer(*[YES] * 3)))
    assert not res.accepted and res.reason == "tests_timed_out"


def test_default_subprocess_runner_real_exit_codes_and_timeout(tmp_path):
    ok = _run(cw.make_subprocess_test_runner(f"{sys.executable} -c \"print('hi')\"", str(tmp_path))())
    assert ok.exit_code == 0 and "hi" in ok.output
    bad = _run(cw.make_subprocess_test_runner(f"{sys.executable} -c \"import sys; sys.exit(3)\"", str(tmp_path))())
    assert bad.exit_code == 3
    slow = _run(cw.make_subprocess_test_runner(f"{sys.executable} -c \"import time; time.sleep(30)\"",
                                               str(tmp_path), timeout_s=0.5)())
    assert slow.timed_out and slow.exit_code is None
    assert cw.judge(slow, YES)[0] is False


def test_fix_rounds_capped_at_two():
    codex = FakeCodex()
    res = _run(cw.run_whole_task("t", codex=codex, max_fix_rounds=9, test_runner=_runner(*[FAIL] * 10),
                                 reviewer=_reviewer(*[cw.Verdict(False, "fix x")] * 10)))
    assert not res.accepted and res.rounds == 2 and len(codex.prompts) == 3
    assert "fix x" in codex.prompts[1]


def test_fix_then_accept():
    codex = FakeCodex()
    res = _run(cw.run_whole_task("t", codex=codex, test_runner=_runner(FAIL, PASS),
                                 reviewer=_reviewer(YES, YES)))
    assert res.accepted and res.rounds == 1 and len(codex.prompts) == 2


def _fake_codex_agent(monkeypatch, calls):
    async def fake_run_codex(prompt, **kw):
        calls.append((prompt, kw))
        return types.SimpleNamespace(content="did it")
    import llm_router.codex_agent as ca
    monkeypatch.setattr(ca, "run_codex", fake_run_codex)


def test_default_codex_passes_sandbox_and_cwd(monkeypatch):
    calls = []
    _fake_codex_agent(monkeypatch, calls)
    out = _run(cw._default_codex("do the thing", "/work/dir"))
    assert out == "did it"
    (prompt, kw), = calls
    assert kw["sandbox"] == "workspace-write" and kw["working_dir"] == "/work/dir"
    assert kw["caller"] == "codex_whole_task"


def test_default_codex_refusal_path_is_not_approved(monkeypatch):
    from llm_router import local_privacy
    calls = []
    _fake_codex_agent(monkeypatch, calls)
    seen = []

    def refuse(prompt, what=""):
        seen.append((prompt, what))
        raise local_privacy.SecretLocalOnlyRefused("secret refused")
    monkeypatch.setattr(local_privacy, "guard_cloud_cli", refuse)
    assert _run(cw._default_codex("sk-secret", "/w")) == "secret refused"
    assert seen == [("sk-secret", "codex_whole_task")] and calls == []  # guard ran; Codex never called
    res = _run(cw.run_whole_task("sk-secret", codex=lambda p: cw._default_codex(p, "/w"),
                                 test_runner=_runner(*[FAIL] * 3), reviewer=_reviewer(*[YES] * 3)))
    assert not res.accepted
