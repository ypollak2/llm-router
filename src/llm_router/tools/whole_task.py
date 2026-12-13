"""``llm_whole_task``: a subscription delegate (Codex, Gemini) does a whole task in an isolated copy; the code runs the tests.

The entry point that makes "whole-task delegation ON" mean something (:mod:`llm_router.whole_task` owns the switch and
the detection). Listed only while delegation is effectively ON at server start.

The flow, fail closed at every step:

1. The switch must be ON and a delegate usable (connected, healthy, not quota-limited); else ``fallback``.
2. ``cwd`` must be a git repository and ``test_command`` must be given; else ``fallback`` (no quota spent).
3. A temporary ``git worktree`` of ``HEAD`` is made outside the user's tree (hooks off). The user's working tree is
   never written; uncommitted changes there are NOT in the copy (the answer says so).
4. The delegate runs in the copy with a hard timeout. A provider limit (5-hour / weekly, 429, "usage limit") ends the
   call at once as ``fallback`` and marks the delegate quota-limited for detection.
5. The diff against the base commit is taken BEFORE the tests run (test artefacts never enter it). No change is
   ``rejected``.
6. The code runs ``test_command`` in the copy (no shell, timeout). Only exit 0 makes ``candidate``. A failure, a
   timeout or a runner exception is ``rejected``. Nothing else can produce ``candidate``.
7. The copy is removed; one ledger row is written (``whole_task_outcomes.jsonl``, no prompt text).

The calling Claude is the reviewer: a ``candidate`` is a patch to review and apply, not a finished task.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from llm_router import whole_task as wt
from llm_router.codex_whole_task import TEST_TIMEOUT_S, TestRun, make_subprocess_test_runner

CANDIDATE = "candidate"
REJECTED = "rejected"
FALLBACK = "fallback"

DELEGATE_TIMEOUT_S = 900.0
#: The outer hard stop is the delegate's own timeout plus this: a runner that ignores its deadline is still cancelled.
HARD_STOP_SLACK_S = 30.0
GIT_TIMEOUT_S = 60.0
MAX_PATCH_CHARS = 60_000
_TAIL = 2000

_DO_IT_YOURSELF = "Do the task yourself; nothing from this call is usable."


def _git(cwd: str | Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> subprocess.CompletedProcess | None:
    """git with the repository's hooks and fsmonitor switched off (a checkout must not run the user's hooks)."""
    try:
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                              cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _preflight(cwd: str) -> tuple[str, str, bool, Path | None] | str:
    """(repo root, HEAD sha, uncommitted-or-untracked?, cwd relative to the root) or the reason it cannot be copied."""
    try:
        here = Path(cwd).resolve()
        if not here.is_dir():
            return f"cwd is not a directory ({cwd})"
        top = _git(here, "rev-parse", "--show-toplevel")
        if top is None or top.returncode != 0:
            return f"cwd is not a git repository ({cwd}); the isolated copy needs one"
        root = Path(top.stdout.strip()).resolve()
        base = _git(root, "rev-parse", "HEAD")
        if base is None or base.returncode != 0:
            return "the repository has no commit to copy"
        dirty = _git(root, "status", "--porcelain")
        sub = here.relative_to(root) if here != root else None
        return str(root), base.stdout.strip(), bool(dirty and dirty.stdout.strip()), sub
    except (OSError, ValueError) as exc:
        return f"cannot inspect cwd ({type(exc).__name__})"


def _prompt(task: str, test_command: str) -> str:
    return (f"{task}\n\n"
            "Work only inside the current directory, which is a scratch copy of the repository. "
            f"When you are done, this command must exit 0 when run from this directory: {test_command}\n"
            "Edit the files; do not commit, do not push.")


def _answer(status: str, provider: str, reason: str, started: float, **extra) -> str:
    instructions = extra.pop("instructions", None) or _DO_IT_YOURSELF
    body = {"status": status, "provider": provider, "reason": reason, **extra,
            "elapsed_s": round(time.monotonic() - started, 1), "instructions": instructions}
    test = body.get("test") or {}
    wt.record_outcome(provider=provider, status=status, reason=reason, test_exit=test.get("exit_code"),
                      files_changed=len(body.get("changed_files") or ()), patch_bytes=len(body.get("patch") or ""),
                      elapsed_s=body["elapsed_s"])
    return json.dumps(body, indent=2)


def _pick(det: wt.Detection, provider: str) -> tuple[wt.Adapter | None, str]:
    if provider:
        a = wt.adapter(provider)
        if a is None or not a.delegate:
            names = ", ".join(x.name for x in wt.ADAPTERS if x.delegate)
            return None, f"{provider!r} is not a whole-task delegate (delegates: {names})"
        st = det.provider(provider)
        if st is None or not st.usable:
            return None, f"{provider} is not usable: {st.reason if st else 'not detected'}"
        return a, ""
    for name in det.decision.delegates:
        a = wt.adapter(name)
        if a is not None and a.delegate:
            return a, ""
    why = "; ".join(f"{p.name}: {p.reason}" for p in det.providers if p.delegate)
    return None, f"no usable delegate ({why})"


async def run_isolated(task: str, test_command: str, cwd: str, *, provider: str = "",
                       delegate_timeout_s: float = DELEGATE_TIMEOUT_S, test_timeout_s: float = TEST_TIMEOUT_S,
                       detection: wt.Detection | None = None, test_runner=None) -> str:
    """The tool's body. ``detection`` / ``test_runner`` are injectable for tests; the delegate is the adapter's ``run``."""
    started = time.monotonic()
    det = detection or await asyncio.to_thread(wt.detect)  # file reads (the Codex meter tails rollouts): off the loop
    if not det.decision.on:
        return _answer(FALLBACK, "none", f"whole-task delegation is OFF: {det.decision.reason}", started)
    if not (task or "").strip():
        return _answer(FALLBACK, "none", "empty task", started)
    try:
        argv = shlex.split(test_command or "")
    except ValueError:
        argv = []
    if not argv:
        return _answer(FALLBACK, "none", "no runnable test_command: without one nothing can be verified, so no "
                       "delegate was started", started)
    pre = await asyncio.to_thread(_preflight, cwd)
    if isinstance(pre, str):
        return _answer(FALLBACK, "none", pre, started)
    root, base_sha, dirty_note, sub = pre
    adapter, why = _pick(det, provider)
    if adapter is None:
        return _answer(FALLBACK, provider or "none", why, started)
    scratch = Path(tempfile.mkdtemp(prefix="llm-router-whole-task-"))
    copy = scratch / "wt"
    common = {"base_sha": base_sha, "isolated": True,
              "uncommitted_or_untracked_not_included": dirty_note}
    try:
        add = await asyncio.to_thread(_git, root, "worktree", "add", "--detach", str(copy), base_sha)
        if add is None or add.returncode != 0:
            return _answer(FALLBACK, adapter.name, "could not create the isolated worktree: "
                           + ((add.stderr or "").strip()[:200] if add else "git did not run"), started, **common)
        gitdir = await asyncio.to_thread(_git, copy, "rev-parse", "--absolute-git-dir")
        if gitdir is None or gitdir.returncode != 0:
            return _answer(FALLBACK, adapter.name, "could not read the isolated worktree's git dir", started, **common)
        # Recorded BEFORE the delegate runs: every later git call names it, so a rewritten .git file in the copy
        # cannot point `git add -A` at the user's own index.
        pinned = (f"--git-dir={gitdir.stdout.strip()}", f"--work-tree={copy}")
        work = copy / sub if sub else copy
        try:
            run = await asyncio.wait_for(adapter.run(_prompt(task, test_command), str(work), delegate_timeout_s),
                                         timeout=delegate_timeout_s + HARD_STOP_SLACK_S)
        except asyncio.TimeoutError:
            return _answer(FALLBACK, adapter.name, f"delegate timed out after {delegate_timeout_s:.0f}s", started,
                           **common)
        except Exception as exc:  # noqa: BLE001 -- a crashing delegate is a fallback, never a candidate
            return _answer(FALLBACK, adapter.name, f"delegate raised {type(exc).__name__}", started, **common)
        if not run.ok:
            if run.reason_code != "meter_reserved" and wt.looks_quota_limited(run.limit_text):
                until = wt.mark_quota_limited(adapter.name, run.limit_text)
                return _answer(FALLBACK, adapter.name, f"{adapter.name} hit a provider limit; marked quota-limited "
                               f"until {time.strftime('%H:%M', time.localtime(until))}: "
                               f"{run.limit_text.strip()[:200]}", started, **common)
            text = run.output or run.reason_code
            return _answer(FALLBACK, adapter.name, f"delegate failed ({run.reason_code or 'error'}): "
                           f"{text.strip()[:300]}", started, **common)
        staged = await asyncio.to_thread(_git, copy, *pinned, "add", "-A")
        diff = await asyncio.to_thread(_git, copy, *pinned, "diff", "--cached", "--binary", base_sha)
        names = await asyncio.to_thread(_git, copy, *pinned, "diff", "--cached", "--name-only", base_sha)
        if staged is None or diff is None or names is None or diff.returncode != 0:
            return _answer(REJECTED, adapter.name, "could not read the delegate's diff", started, **common)
        patch = diff.stdout
        changed = [n for n in names.stdout.splitlines() if n.strip()]
        if not patch.strip():
            return _answer(REJECTED, adapter.name, "the delegate made no change", started, **common,
                           delegate_output=run.output[-_TAIL:])
        if len(patch) > MAX_PATCH_CHARS:
            return _answer(REJECTED, adapter.name, f"patch too large to hand back ({len(patch)} chars > "
                           f"{MAX_PATCH_CHARS})", started, **common, changed_files=changed)
        runner = test_runner or make_subprocess_test_runner(test_command, str(work), test_timeout_s)
        try:
            tr: TestRun = await runner()
        except Exception as exc:  # noqa: BLE001
            return _answer(REJECTED, adapter.name, f"the test runner raised {type(exc).__name__}", started, **common,
                           changed_files=changed)
        test = {"command": test_command, "exit_code": tr.exit_code, "timed_out": tr.timed_out,
                "output_tail": (tr.output or "")[-_TAIL:]}
        if tr.timed_out:
            return _answer(REJECTED, adapter.name, "tests timed out", started, **common, changed_files=changed,
                           test=test)
        if tr.exit_code is None or isinstance(tr.exit_code, bool) or tr.exit_code != 0:
            return _answer(REJECTED, adapter.name, f"tests failed (exit {tr.exit_code})", started, **common,
                           changed_files=changed, test=test)
        return _answer(
            CANDIDATE, adapter.name, "tests passed in the isolated copy (run by the router, exit 0)", started,
            **common, changed_files=changed, patch=patch, test=test, delegate_output=run.output[-_TAIL:],
            instructions=("You are the reviewer. Read the patch; if it is right, apply it in the repository with "
                          f"`git apply` (it is against {base_sha[:12]}) and run the tests there yourself. "
                          + ("Your working tree has uncommitted changes that were NOT in the copy; check the patch "
                             "applies. " if dirty_note else "")
                          + "If it is wrong, do the task yourself."))
    finally:
        # shielded: a cancelled call (MCP door deadline) still removes the copy before the cancel propagates
        await asyncio.shield(asyncio.to_thread(_cleanup, root, copy, scratch))


def _cleanup(root: str, copy: Path, scratch: Path) -> None:
    rm = _git(root, "worktree", "remove", "--force", str(copy))
    if rm is None or rm.returncode != 0:
        shutil.rmtree(copy, ignore_errors=True)
        _git(root, "worktree", "prune")
    shutil.rmtree(scratch, ignore_errors=True)


async def llm_whole_task(task: str, test_command: str, cwd: str, provider: str = "") -> str:
    """Delegate a WHOLE coding task to the user's connected subscription agent (Codex, or Gemini CLI) in an isolated
    copy of the repository, verified by a test command the router runs itself.

    Use it for a self-contained task whose success a test command can show. It saves Claude tokens (measured for Codex:
    Claude $ -58%, but pass rate -6.9 pts [-17.2, 0] on n=29, about 3.4x slower; not proven better), so YOU review.

    Args:
        task: The whole task, written for an agent that will read the repository itself.
        test_command: A command that exits 0 when the task is done (run without a shell, e.g.
            ``python -m pytest tests/test_x.py -q``; for env vars use ``env NAME=value cmd``). Required.
        cwd: The repository (or a directory inside it). It is copied with ``git worktree`` from HEAD; your working
            tree is never written, and uncommitted or untracked files are not in the copy. Gitignored things (a
            ``.venv``, ``node_modules``) are not there either, and an editable install may import your original tree
            instead of the copy: give a test command that tests the copy (e.g. ``env PYTHONPATH=src python -m
            pytest ...``).
        provider: Optional delegate name (``codex`` or ``gemini``); empty picks the first usable one.

    Returns:
        JSON with ``status``: ``candidate`` (tests passed in the copy: review ``patch`` and apply it yourself),
        ``rejected`` (the delegate's work failed the tests, timed out, or changed nothing) or ``fallback`` (nothing
        ran: switched off, no usable delegate, quota limit, no test command). On ``rejected`` or ``fallback`` do the
        task yourself. Also ``provider``, ``reason``, ``changed_files``, ``test`` (exit code and output tail) and
        ``base_sha``.
    """
    from llm_router.jobs import run_or_detach

    return await run_or_detach("llm_whole_task", run_isolated(task, test_command, cwd, provider=provider))


def register(mcp, should_register=None) -> None:
    """Listed only while whole-task delegation is effectively ON when the server starts (like ``llm_text_job``,
    independent of the slim tier). A change of seats or switch needs an MCP reconnect to change the listing."""
    try:
        on = wt.is_on()
    except Exception:  # noqa: BLE001 -- detection never raises, but the server must start regardless
        on = False
    if on:
        mcp.tool()(llm_whole_task)
