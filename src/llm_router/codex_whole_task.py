"""Opt-in "whole task to Codex" mode (``LLM_ROUTER_CODEX_WHOLE_TASK=1``, default OFF).

Codex does the whole task; Claude then reviews. Measured in the CONDENSE study of 2026-12-12 (REPORT.md section 1b):
Claude $ -58%, pass rate -6.9 pts [95% CI -17.2, 0], n=30 tasks x 1 repeat, 3.4x wall time, Codex 5-hour quota binds.
The same study found Claude's review was nominal (no test run in 27 of 30 runs), so the review here FAILS CLOSED:
an approval counts only with a recorded, passing run of the visible tests. A rejected review goes back to Codex
(at most ``MAX_FIX_ROUNDS`` = 2 rounds); after that the task is reported as not approved.

Reuses :func:`llm_router.codex_agent.run_codex`; the Codex runner and the reviewer are injected so tests need no live
Codex or Claude. With the flag unset, :func:`maybe_run_whole_task` returns ``None`` and nothing is started.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

ENV_FLAG = "LLM_ROUTER_CODEX_WHOLE_TASK"
MAX_FIX_ROUNDS = 2
_TRUE = ("1", "on", "true", "yes")


def enabled() -> bool:
    """True only when the opt-in flag is set. Unset / empty / anything else is OFF."""
    return os.environ.get("LLM_ROUTER_CODEX_WHOLE_TASK", "").strip().lower() in _TRUE


@dataclass(frozen=True)
class TestRun:
    """A recorded run of the visible tests by the reviewer."""
    __test__ = False  # not a pytest class

    command: str
    exit_code: int
    output: str = ""


@dataclass(frozen=True)
class Verdict:
    """The reviewer's answer: approve, or ``fix`` instructions for Codex; ``test_run`` is the evidence."""
    approve: bool
    test_run: TestRun | None = None
    fix: str = ""


@dataclass
class WholeTaskResult:
    accepted: bool
    reason: str
    rounds: int  # FIX rounds sent back to Codex
    codex_output: str = ""
    history: list[str] = field(default_factory=list)


def judge(verdict: Verdict) -> tuple[bool, str]:
    """Fail-closed gate. Accepted only if approved AND a test run is recorded AND it passed."""
    run = verdict.test_run
    if run is None or not (run.command or "").strip():
        return False, "no_test_run"
    if run.exit_code != 0:
        return False, "tests_failed"
    if not verdict.approve:
        return False, "not_approved"
    return True, "approved_with_passing_tests"


CodexRunner = Callable[[str], Awaitable[str]]
Reviewer = Callable[[str, str], Awaitable[Verdict]]  # (task, codex_output) -> Verdict


async def run_whole_task(task: str, *, codex: CodexRunner, reviewer: Reviewer,
                         max_fix_rounds: int = MAX_FIX_ROUNDS) -> WholeTaskResult:
    """Codex does ``task``; ``reviewer`` judges; up to ``max_fix_rounds`` FIX rounds go back to Codex."""
    max_fix_rounds = min(max_fix_rounds, MAX_FIX_ROUNDS)
    output = await codex(task)
    history = ["codex:initial"]
    rounds = 0
    while True:
        verdict = await reviewer(task, output)
        ok, reason = judge(verdict)
        history.append(f"review:{reason}")
        if ok:
            return WholeTaskResult(True, reason, rounds, output, history)
        if rounds >= max_fix_rounds:
            return WholeTaskResult(False, reason, rounds, output, history)
        rounds += 1
        instructions = verdict.fix.strip() or (
            "Tests were not run or did not pass; run the visible tests and fix what fails." if reason != "not_approved"
            else "The reviewer did not approve; re-check the task and fix it.")
        output = await codex(f"{task}\n\nFIX round {rounds}:\n{instructions}")
        history.append(f"codex:fix{rounds}")


async def _default_codex(prompt: str, cwd: str | None = None) -> str:
    from llm_router import local_privacy
    from llm_router.codex_agent import run_codex

    try:
        prompt = local_privacy.guard_cloud_cli(prompt, what="codex_whole_task")
    except local_privacy.SecretLocalOnlyRefused as refusal:
        return str(refusal)  # returned, not raised: the reviewer sees it and nothing is approved without passing tests
    res = await run_codex(prompt, working_dir=cwd, sandbox="workspace-write", caller="codex_whole_task")
    return res.content


async def maybe_run_whole_task(task: str, *, reviewer: Reviewer, codex: CodexRunner | None = None,
                               cwd: str | None = None) -> WholeTaskResult | None:
    """The mode's entry point. ``None`` (and no Codex call) unless ``LLM_ROUTER_CODEX_WHOLE_TASK`` is on."""
    if not enabled():
        return None
    runner = codex or (lambda p: _default_codex(p, cwd))
    return await run_whole_task(task, codex=runner, reviewer=reviewer)
