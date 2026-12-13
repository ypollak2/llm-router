"""Whole task to Codex, as a Python entry point with an injected reviewer.

Switched by :mod:`llm_router.whole_task` since 2026-12-13: ``LLM_ROUTER_WHOLE_TASK=on|off|auto`` (default auto: ON
when Codex is connected, healthy and within quota). ``LLM_ROUTER_CODEX_WHOLE_TASK`` still works as an alias (a true
value is ``on``, any other non-empty value is ``off``); an explicit off in either variable wins. The MCP entry point is
``llm_whole_task`` (``tools/whole_task.py``), where the calling Claude is the reviewer.

Codex does the whole task; Claude then reviews. Measured in the CONDENSE study of 2026-12-12 (REPORT.md section 1b):
Claude $ -58% (Codex quota not counted), pass rate -6.9 pts [95% CI -17.2, 0] on 29 paired tasks (verdict NO EFFECT at
the strict cloud bar), 3.4x wall time, Codex 5-hour quota binds. The review added no detectable quality over Codex
alone (+3.4 pts [-6.9, 13.9]). That study's Claude ran no test in 27 of 30 runs, so the review here FAILS CLOSED and
the CODE runs the visible tests: ``test_runner`` executes ``test_command`` in the task cwd, the reviewer receives the
real :class:`TestRun`, and approval counts only if that code-executed run exited 0. A missing test command, a
timeout, a runner exception or a reviewer exception is never an approval. A rejected review goes back to Codex
(at most ``MAX_FIX_ROUNDS`` = 2 rounds); after that the task is reported as not approved. Fail-closed test execution
is new and not measured.

Reuses :func:`llm_router.codex_agent.run_codex`; the Codex runner, test runner and reviewer are injected so tests need
no live Codex or Claude. While the switch is off for Codex, :func:`maybe_run_whole_task` returns ``None`` and nothing
is started.
"""

from __future__ import annotations

import asyncio
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

ENV_FLAG = "LLM_ROUTER_CODEX_WHOLE_TASK"
MAX_FIX_ROUNDS = 2
TEST_TIMEOUT_S = 600.0
_TAIL_CHARS = 2000


def enabled() -> bool:
    """True when whole-task delegation is on for Codex: forced on, or auto with Codex connected, healthy and within
    quota (:func:`llm_router.whole_task.provider_enabled`). ``ENV_FLAG`` is the back-compat alias."""
    from llm_router import whole_task

    return whole_task.provider_enabled("codex")


@dataclass(frozen=True)
class TestRun:
    """A run of the visible tests executed by this module's ``test_runner`` (never by the reviewer)."""
    __test__ = False  # not a pytest class

    command: str
    exit_code: int | None
    output: str = ""  # tail only
    timed_out: bool = False


@dataclass(frozen=True)
class Verdict:
    """The reviewer's answer: approve, or ``fix`` instructions for Codex. It carries no test evidence."""
    approve: bool
    fix: str = ""


@dataclass
class WholeTaskResult:
    accepted: bool
    reason: str
    rounds: int  # FIX rounds sent back to Codex
    codex_output: str = ""
    history: list[str] = field(default_factory=list)


def judge(run: TestRun | None, verdict: Verdict | None) -> tuple[bool, str]:
    """Fail-closed gate. Accepted only if the code-executed run exited 0 AND the reviewer approved."""
    if run is None or not (run.command or "").strip():
        return False, "no_test_run"
    if run.timed_out:
        return False, "tests_timed_out"
    if run.exit_code is None or isinstance(run.exit_code, bool) or run.exit_code != 0:
        return False, "tests_failed"
    if verdict is None or verdict.approve is not True:
        return False, "not_approved"
    return True, "approved_with_passing_tests"


CodexRunner = Callable[[str], Awaitable[str]]
TestRunner = Callable[[], Awaitable[TestRun]]
Reviewer = Callable[[str, str, TestRun], Awaitable[Verdict]]  # (task, codex_output, real test run) -> Verdict


def make_subprocess_test_runner(test_command: str, cwd: str | None = None,
                                timeout_s: float = TEST_TIMEOUT_S) -> TestRunner:
    """Default test runner: run ``test_command`` (no shell) in ``cwd``; capture exit code + output tail."""
    async def run() -> TestRun:
        try:
            argv = shlex.split(test_command)
        except ValueError:
            argv = []
        if not argv:
            return TestRun(test_command, None, "unparseable test command")
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return TestRun(test_command, None, f"timed out after {timeout_s}s", timed_out=True)
        return TestRun(test_command, proc.returncode, out.decode("utf-8", "replace")[-_TAIL_CHARS:])
    return run


async def run_whole_task(task: str, *, codex: CodexRunner, reviewer: Reviewer, test_runner: TestRunner | None,
                         max_fix_rounds: int = MAX_FIX_ROUNDS) -> WholeTaskResult:
    """Codex does ``task``; the code runs the tests; ``reviewer`` judges; up to ``max_fix_rounds`` FIX rounds."""
    if test_runner is None:  # no visible test command: nothing could ever be approved, so do not spend Codex quota
        return WholeTaskResult(False, "no_test_command", 0, "", ["review:no_test_command"])
    max_fix_rounds = min(max_fix_rounds, MAX_FIX_ROUNDS)
    output = await codex(task)
    history = ["codex:initial"]
    rounds = 0
    while True:
        try:
            run = await test_runner()
        except Exception:
            history.append("review:test_runner_error")
            return WholeTaskResult(False, "test_runner_error", rounds, output, history)
        try:
            verdict = await reviewer(task, output, run)
        except Exception:
            history.append("review:reviewer_error")
            return WholeTaskResult(False, "reviewer_error", rounds, output, history)
        ok, reason = judge(run, verdict)
        history.append(f"review:{reason}")
        if ok:
            return WholeTaskResult(True, reason, rounds, output, history)
        if rounds >= max_fix_rounds:
            return WholeTaskResult(False, reason, rounds, output, history)
        rounds += 1
        fix = (verdict.fix or "").strip() if isinstance(verdict, Verdict) else ""
        instructions = fix or (
            f"The visible tests did not pass ({reason}); fix what fails.\n{run.output}" if reason != "not_approved"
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
                               cwd: str | None = None, test_command: str | None = None,
                               test_runner: TestRunner | None = None,
                               test_timeout_s: float = TEST_TIMEOUT_S) -> WholeTaskResult | None:
    """The mode's entry point. ``None`` (and no Codex call) unless :func:`enabled`.

    Supply ``test_command`` (run in ``cwd``) or an injected ``test_runner``; with neither, nothing is approved.
    """
    if not enabled():
        return None
    runner = codex or (lambda p: _default_codex(p, cwd))
    if test_runner is None and (test_command or "").strip():
        test_runner = make_subprocess_test_runner(test_command, cwd, test_timeout_s)
    return await run_whole_task(task, codex=runner, reviewer=reviewer, test_runner=test_runner)
