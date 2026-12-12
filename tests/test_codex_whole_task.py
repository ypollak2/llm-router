"""LLM_ROUTER_CODEX_WHOLE_TASK: opt-in, default OFF; the review fails closed. Fakes only: no Codex, Claude or network."""
from __future__ import annotations

import asyncio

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

    async def rev(task, out):
        return next(it)
    return rev


PASS = cw.TestRun("pytest -q", 0, "1 passed")
FAIL = cw.TestRun("pytest -q", 1, "1 failed")


def test_default_off_takes_no_codex_path(monkeypatch):
    monkeypatch.delenv(cw.ENV_FLAG, raising=False)
    codex = FakeCodex()
    assert cw.enabled() is False
    assert _run(cw.maybe_run_whole_task("t", reviewer=_reviewer(), codex=codex)) is None
    assert codex.prompts == []


@pytest.mark.parametrize("val", ["", "0", "off", "no", "false"])
def test_falsy_values_stay_off(monkeypatch, val):
    monkeypatch.setenv(cw.ENV_FLAG, val)
    assert cw.enabled() is False


def test_flag_on_runs_whole_task(monkeypatch):
    monkeypatch.setenv(cw.ENV_FLAG, "1")
    codex = FakeCodex()
    res = _run(cw.maybe_run_whole_task("t", reviewer=_reviewer(cw.Verdict(True, PASS)), codex=codex))
    assert res.accepted and res.rounds == 0 and codex.prompts == ["t"]


def test_fail_closed_approve_without_test_run_is_rejected():
    assert cw.judge(cw.Verdict(True, None)) == (False, "no_test_run")
    assert cw.judge(cw.Verdict(True, cw.TestRun("  ", 0))) == (False, "no_test_run")
    res = _run(cw.run_whole_task("t", codex=FakeCodex(), reviewer=_reviewer(*[cw.Verdict(True, None)] * 3)))
    assert not res.accepted and res.reason == "no_test_run"


def test_fail_closed_failing_test_run_is_rejected_even_if_approved():
    assert cw.judge(cw.Verdict(True, FAIL)) == (False, "tests_failed")


def test_passing_run_plus_approve_is_accepted():
    assert cw.judge(cw.Verdict(True, PASS)) == (True, "approved_with_passing_tests")


def test_passing_run_without_approve_is_rejected():
    assert cw.judge(cw.Verdict(False, PASS)) == (False, "not_approved")


def test_fix_rounds_capped_at_two():
    codex = FakeCodex()
    res = _run(cw.run_whole_task("t", codex=codex, max_fix_rounds=9,
                                 reviewer=_reviewer(*[cw.Verdict(False, FAIL, "fix x")] * 10)))
    assert not res.accepted and res.rounds == 2 and len(codex.prompts) == 3
    assert "fix x" in codex.prompts[1]


def test_fix_then_accept():
    codex = FakeCodex()
    res = _run(cw.run_whole_task("t", codex=codex,
                                 reviewer=_reviewer(cw.Verdict(True, None), cw.Verdict(True, PASS))))
    assert res.accepted and res.rounds == 1 and len(codex.prompts) == 2
