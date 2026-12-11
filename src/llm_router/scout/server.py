"""Standalone stdio MCP server ``scout`` for the PREREG-v4 R5 delegation experiment.

Launch: ``<venv>/bin/python -m llm_router.scout.server``. Off by default: it refuses to start unless
``LLM_ROUTER_SCOUT=on``. It never imports ``llm_router.server`` (that module installs hooks and warms local models).

Env (read once at start):
  LLM_ROUTER_SCOUT=on        the flag
  SCOUT_ARM                  qwen-end | qwen-stream | codex-end | oracle
  SCOUT_WORKDIR              absolute task work copy; every path resolves inside it
  SCOUT_TASK_ID              task id (log label only; the server reads no task metadata file)
  SCOUT_TEST_CMD             the visible test command, run with cwd=SCOUT_WORKDIR, timeout 120 s
  SCOUT_LOG                  JSONL log path: one row per call and per stream increment (opened write-only)
  SCOUT_RUN_ID               run id: seed of the injected failures (v4.1 item 2)
  SCOUT_INJECT_P             P in [0, 1] (default 1 = never inject): each scout call returns
                             ``SCOUT FAILED (injected)`` with probability 1-P, decided by sha256(run_id:call_index)
  SCOUT_DELAY_S              seconds slept before returning each scout result (ORACLE-DELAY arm; default 0)
  SCOUT_CX_QUEUE             codex-end: the host-side broker's file queue (``broker``); codex never runs in-process

Tools: ``scout(kind, question, paths?)``; ``scout_wait(job_id)`` only for the qwen-stream arm. A result is the answer
plus a GROUNDING block (``validate``), at most 2,000 tokens, or exactly ``SCOUT FAILED (<reason>). Do this sub-task
yourself.``. The same (arm, workdir content hash, kind, question, paths) returns the identical bytes (in-process memo).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from llm_router.scout import delegates, oracle, tools
from llm_router.scout.validate import KINDS, Verdict, check_entries, est_tokens, failed, parse, render_paths, \
    validate_listing, validate_paths, validate_tests

ARMS = ("qwen-end", "qwen-stream", "codex-end", "oracle")
END_DEADLINE_S = 270
STREAM_RETURN_S = 240
STREAM_DEADLINE_S = delegates.MAX_STEPS * delegates.CALL_TIMEOUT_S
PROGRESS_MAX_ROWS = 40
TOOL_DESCRIPTION = ("Delegate a bounded read-only sub-task on the working directory. kind: locate, search, "
                    "list_usages, run_tests, read_summarize or list_files; paths optional (files, dirs or "
                    "path:start-end). Returns a short answer with grounding (path:line quotes, file line "
                    "counts, or exit code and failing tests).")
WAIT_DESCRIPTION = "Get the next increment of a running scout job."


class ConfigError(Exception):
    pass


@dataclass
class Config:
    arm: str
    workdir: Path
    task_id: str = ""
    test_cmd: str = ""
    log_path: str = ""
    run_id: str = ""
    inject_p: float = 1.0
    delay_s: float = 0.0
    cx_queue: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        if os.environ.get("LLM_ROUTER_SCOUT", "").strip().lower() != "on":
            raise ConfigError("scout is off: set LLM_ROUTER_SCOUT=on to serve")
        arm = os.environ.get("SCOUT_ARM", "").strip()
        if arm not in ARMS:
            raise ConfigError(f"SCOUT_ARM must be one of {', '.join(ARMS)} (got {arm!r})")
        wd = os.environ.get("SCOUT_WORKDIR", "").strip()
        if not wd or not os.path.isabs(wd) or not os.path.isdir(wd):
            raise ConfigError(f"SCOUT_WORKDIR must be an absolute existing directory (got {wd!r})")
        try:
            inject_p = float(os.environ.get("SCOUT_INJECT_P", "1") or "1")
            delay_s = float(os.environ.get("SCOUT_DELAY_S", "0") or "0")
        except ValueError as exc:
            raise ConfigError(f"SCOUT_INJECT_P / SCOUT_DELAY_S must be numbers ({exc})") from None
        if not 0.0 <= inject_p <= 1.0 or delay_s < 0:
            raise ConfigError(f"SCOUT_INJECT_P must be in [0, 1] and SCOUT_DELAY_S >= 0 (got {inject_p}, {delay_s})")
        run_id = os.environ.get("SCOUT_RUN_ID", "").strip()
        if inject_p < 1.0 and not run_id:
            raise ConfigError("SCOUT_INJECT_P < 1 needs SCOUT_RUN_ID (the injection seed)")
        cx_queue = os.environ.get("SCOUT_CX_QUEUE", "").strip()
        if arm == "codex-end" and (not cx_queue or not os.path.isdir(cx_queue)):
            raise ConfigError(f"codex-end needs SCOUT_CX_QUEUE = the broker queue directory (got {cx_queue!r})")
        return cls(arm=arm, workdir=Path(wd).resolve(), task_id=os.environ.get("SCOUT_TASK_ID", "").strip(),
                   test_cmd=os.environ.get("SCOUT_TEST_CMD", "").strip(),
                   log_path=os.environ.get("SCOUT_LOG", "").strip(), run_id=run_id, inject_p=inject_p,
                   delay_s=delay_s, cx_queue=cx_queue)


DELAY_MAX_CALLS = 3


def list_files_answer(paths: list[str] | None, root: Path) -> Verdict:
    """The ``list_files`` kind (PREREG-v5 R7): text files under ``paths`` (default the workdir) with line counts."""
    rows, total, why = tools.list_files(root, paths)
    if why:
        return Verdict(False, why, failed(why))
    where = ", ".join(paths) if paths else "the working directory"
    shown = f"{len(rows)} shown of {total}" if total > len(rows) else f"{total}"
    return validate_listing(f"Text files under {where}: {shown}.", rows, root.resolve())


def inject_draw(run_id: str, call_index: int) -> float:
    """Uniform [0, 1) draw for one scout call: sha256 of ``<run_id>:<call_index>`` (v4.1 item 2 seed)."""
    h = hashlib.sha256(f"{run_id}:{call_index}".encode()).digest()
    return int.from_bytes(h[:8], "big") / 2.0 ** 64


def injected(run_id: str, call_index: int, p: float) -> bool:
    """True with probability 1-P: the call returns ``SCOUT FAILED (injected)``."""
    return p < 1.0 and inject_draw(run_id, call_index) >= p


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Job:
    id: str
    kind: str
    question: str
    paths: list[str] | None
    done: threading.Event = field(default_factory=threading.Event)
    final: str = ""
    final_valid: bool = False
    final_reason: str = ""
    final_delivered: bool = False
    rows: list[tuple[str, int, str]] = field(default_factory=list)
    delivered_rows: int = 0
    increments: list[str] = field(default_factory=list)
    delegate: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


class Scout:
    """The tool logic, independent of MCP (tests drive it directly)."""

    def __init__(self, cfg: Config, qwen: delegates.QwenDelegate | None = None,
                 codex: delegates.CodexDelegate | None = None, stream_return_s: float = STREAM_RETURN_S,
                 stream_deadline_s: float = STREAM_DEADLINE_S, end_deadline_s: float = END_DEADLINE_S):
        self.cfg = cfg
        self.qwen = qwen or (delegates.QwenDelegate() if cfg.arm.startswith("qwen") else None)
        self.codex = codex or (delegates.CodexDelegate(exec_fn=delegates.broker_client(cfg.cx_queue))
                               if cfg.arm == "codex-end" else None)
        self.n_calls = 0
        self._count_lock = threading.Lock()
        self.memo: dict[tuple, str] = {}
        self.jobs: dict[str, Job] = {}
        self._log_lock = threading.Lock()
        self._memo_lock = threading.Lock()
        self.stream_return_s = stream_return_s
        self.stream_deadline_s = stream_deadline_s
        self.end_deadline_s = end_deadline_s

    # ------------------------------------------------------------------ log
    def log(self, row: dict) -> None:
        if not self.cfg.log_path:
            return
        line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
        with self._log_lock:
            fd = os.open(self.cfg.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)

    def _row(self, tool: str, t0: float, kind: str, question: str, paths, text: str, valid: bool, reason: str,
             **extra) -> dict:
        t1 = time.time()
        row = {"ts_start": _iso(t0), "ts_end": _iso(t1), "dur_s": round(t1 - t0, 3), "arm": self.cfg.arm,
               "task_id": self.cfg.task_id, "tool": tool, "kind": kind, "question": question, "paths": paths,
               "valid": valid, "reason": reason, "result_chars": len(text), "result_tokens_est": est_tokens(text),
               "delegate": None, "codex": None, "job_id": None, "increment": None, "memo_hit": False,
               "run_id": self.cfg.run_id, "inject_p": self.cfg.inject_p, "injected": False, "call_index": None,
               "delay_s": 0.0}
        row.update(extra)
        return row

    # ------------------------------------------------------------------ scout
    def call(self, kind: str, question: str, paths: list[str] | None = None) -> str:
        """One scout call: the injected-failure draw (v4.1 item 2), the real work, then the ORACLE-DELAY sleep."""
        t0 = time.time()
        with self._count_lock:
            idx = self.n_calls
            self.n_calls += 1
        paths = [str(p) for p in paths] if paths else None
        if injected(self.cfg.run_id, idx, self.cfg.inject_p):
            text = failed("injected")
            row = self._row("scout", t0, str(kind), question, paths, text, False, "injected", injected=True)
        else:
            text, row = self._call(t0, kind, question, paths)
        row["call_index"] = idx
        row["work_s"] = row["dur_s"]
        if self.cfg.delay_s > 0 and idx < DELAY_MAX_CALLS:  # PREREG v4.1 item 25: first 3 calls only
            time.sleep(self.cfg.delay_s)
            row["delay_s"] = self.cfg.delay_s
            t1 = time.time()
            row["ts_end"], row["dur_s"] = _iso(t1), round(t1 - t0, 3)
        self.log(row)
        return text

    def _call(self, t0: float, kind: str, question: str, paths: list[str] | None) -> tuple[str, dict]:
        if kind not in KINDS:
            text = failed(f"unknown kind {str(kind)[:40]!r}; use one of {', '.join(KINDS)}")
            return text, self._row("scout", t0, str(kind), question, paths, text, False, "unknown kind")
        try:
            chash = tools.content_hash(self.cfg.workdir)
        except OSError as exc:
            text = failed(f"workdir unreadable ({type(exc).__name__})")
            return text, self._row("scout", t0, kind, question, paths, text, False, "workdir unreadable")
        key = (self.cfg.arm, chash, kind, question, tuple(paths) if paths else None)
        with self._memo_lock:
            hit = self.memo.get(key)
        if hit is not None:
            return hit, self._row("scout", t0, kind, question, paths, hit, not hit.startswith("SCOUT FAILED"),
                                  "memo", memo_hit=True, content_hash=chash[:16])
        try:
            text, row = self._dispatch(t0, kind, question, paths)
        except Exception as exc:  # noqa: BLE001 -- a broken call is a failed scout call, never a crash
            text = failed(f"internal error ({type(exc).__name__})")
            row = self._row("scout", t0, kind, question, paths, text, False, f"internal error: {exc!r}"[:200])
        row["content_hash"] = chash[:16]
        with self._memo_lock:
            text = self.memo.setdefault(key, text)
        return text, row

    def _tests(self) -> tuple[str, int, str, float] | None:
        if not self.cfg.test_cmd:
            return None
        rc, out, secs = tools.run_tests(self.cfg.test_cmd, self.cfg.workdir)
        return self.cfg.test_cmd, rc, out, secs

    def _validate(self, kind: str, text: str, test) -> Verdict:
        p = parse(text, kind)
        if kind == "run_tests":
            return validate_tests(p, test[1], test[2])
        return validate_paths(p.answer, p.entries, self.cfg.workdir)

    def _dispatch(self, t0: float, kind: str, question: str, paths) -> tuple[str, dict]:
        arm = self.cfg.arm
        root = self.cfg.workdir
        if kind == "list_files":   # PREREG-v5 R7: deterministic in every arm, no delegate call
            v = list_files_answer(paths, root)
            return v.text, self._row("scout", t0, kind, question, paths, v.text, v.valid, v.reason,
                                     delegate={"model": "deterministic", "steps": 0, "tokens_in": 0, "tokens_out": 0})
        if arm == "oracle":
            v = oracle.answer(kind, question, paths, root, self.cfg.test_cmd)
            return v.text, self._row("scout", t0, kind, question, paths, v.text, v.valid, v.reason,
                                     delegate={"model": "oracle", "steps": 0, "tokens_in": 0, "tokens_out": 0})
        bad = tools.resolve_paths(paths, root)[1]
        if bad:
            text = failed(bad)
            return text, self._row("scout", t0, kind, question, paths, text, False, bad)
        test = None
        if kind == "run_tests":
            test = self._tests()
            if test is None:
                text = failed("no test command configured")
                return text, self._row("scout", t0, kind, question, paths, text, False, "no test command")
        if arm == "qwen-stream":
            return self._stream_start(t0, kind, question, paths, test)
        deadline = time.monotonic() + self.end_deadline_s - (time.time() - t0)
        extra: dict = {}
        if arm == "codex-end":
            # the codex meter is read by the harness outside the sandbox (before/after each CX run)
            extra["codex"] = {"caller": delegates.CODEX_CALLER, "via": "broker"}
            res = self.codex.run(kind, question, paths, root, deadline, test=test and test[:3])
            extra["codex"].update(tokens=res.extra.get("usage"), thread_id=res.extra.get("thread_id"),
                                  exec_rc=res.extra.get("rc"), exec_secs=res.extra.get("secs"),
                                  broker_id=res.extra.get("broker_id"), model=res.model)
        else:
            try:
                res = self.qwen.run(kind, question, paths, root, deadline, test=test and test[:3])
            except delegates.DelegateError as exc:
                res = delegates.DelegateResult(error=str(exc), model=self.qwen.model)
        extra["delegate"] = {"model": res.model, "steps": res.steps, "tokens_in": res.tokens_in,
                             "tokens_out": res.tokens_out}
        if test:
            extra["tests"] = {"rc": test[1], "secs": test[3]}
        if res.error:
            text = failed(res.error)
            return text, self._row("scout", t0, kind, question, paths, text, False, res.error, **extra)
        v = self._validate(kind, res.text, test)
        extra["raw_chars"] = len(res.text)
        return v.text, self._row("scout", t0, kind, question, paths, v.text, v.valid, v.reason, **extra)

    # ------------------------------------------------------------------ stream
    def _stream_start(self, t0: float, kind: str, question: str, paths, test) -> tuple[str, dict]:
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, question=question, paths=paths)
        self.jobs[job.id] = job
        deadline = time.monotonic() + self.stream_deadline_s - (time.time() - t0)

        def on_progress(grep_out: str) -> None:
            rows = parse("GROUNDING:\n" + grep_out, "search").entries
            with job.lock:
                have = {(r[0], r[1]) for r in job.rows}
                job.rows += [r for r in rows if (r[0], r[1]) not in have]

        def work() -> None:
            try:
                res = self.qwen.run(kind, question, paths, self.cfg.workdir, deadline,
                                    test=test and test[:3], on_progress=on_progress)
            except delegates.DelegateError as exc:
                res = delegates.DelegateResult(error=str(exc), model=self.qwen.model)
            except Exception as exc:  # noqa: BLE001
                res = delegates.DelegateResult(error=f"internal error ({type(exc).__name__})", model=self.qwen.model)
            job.delegate = {"model": res.model, "steps": res.steps, "tokens_in": res.tokens_in,
                            "tokens_out": res.tokens_out}
            if res.error:
                job.final, job.final_valid, job.final_reason = failed(res.error), False, res.error
            else:
                v = self._validate(kind, res.text, test)
                job.final, job.final_valid, job.final_reason = v.text, v.valid, v.reason
            job.done.set()

        threading.Thread(target=work, name=f"scout-job-{job.id}", daemon=True).start()
        wait = max(0.0, self.stream_return_s - (time.time() - t0))
        text, valid, reason = self._next_increment(job, wait)
        return text, self._row("scout", t0, kind, question, paths, text, valid, reason, job_id=job.id,
                               increment=len(job.increments) - 1, delegate=job.delegate or None,
                               final=job.final_delivered)

    def _next_increment(self, job: Job, wait_s: float) -> tuple[str, bool, str]:
        """Wait up to ``wait_s`` for the job; return (and append) its next increment. Never rewrites an earlier one."""
        job.done.wait(wait_s)
        with job.lock:
            n = len(job.increments)
            if job.done.is_set():
                job.final_delivered = True
                job.increments.append(job.final)
                return job.final, job.final_valid, job.final_reason
            new = job.rows[job.delivered_rows:job.delivered_rows + PROGRESS_MAX_ROWS]
            job.delivered_rows += len(new)
        good, _ = [], ""
        for r in new:  # per-row validation: a row whose file changed since it was seen is dropped, not fatal
            ok, why = check_entries([r], self.cfg.workdir)
            if not why:
                good += ok
        head = (f"SCOUT PROGRESS (job {job.id}, increment {n}): still running; call scout_wait(\"{job.id}\") "
                "for the next increment.")
        text = render_paths(head, good) if good else head + "\nNo new validated findings in this increment."
        with job.lock:
            job.increments.append(text)
        return text, True, "progress"

    def wait(self, job_id: str) -> str:
        t0 = time.time()
        job = self.jobs.get(job_id)
        if job is None:
            text = failed("unknown job id")
            self.log(self._row("scout_wait", t0, "", "", None, text, False, "unknown job id", job_id=job_id))
            return text
        if job.final_delivered:
            text = f"SCOUT JOB {job.id} COMPLETE: no further increments."
            self.log(self._row("scout_wait", t0, job.kind, job.question, job.paths, text, True, "complete",
                               job_id=job.id))
            return text
        text, valid, reason = self._next_increment(job, self.stream_return_s)
        self.log(self._row("scout_wait", t0, job.kind, job.question, job.paths, text, valid, reason, job_id=job.id,
                           increment=len(job.increments) - 1, delegate=job.delegate or None,
                           final=job.final_delivered))
        return text


def build_app(scout: Scout):
    import asyncio

    from mcp.server.mcpserver import MCPServer

    app = MCPServer("scout")

    @app.tool(name="scout", description=TOOL_DESCRIPTION, structured_output=False)
    async def scout_tool(kind: str, question: str, paths: list[str] | None = None) -> str:
        return await asyncio.to_thread(scout.call, kind, question, paths)

    if scout.cfg.arm == "qwen-stream":
        @app.tool(name="scout_wait", description=WAIT_DESCRIPTION, structured_output=False)
        async def scout_wait_tool(job_id: str) -> str:
            return await asyncio.to_thread(scout.wait, job_id)

    return app


def main() -> int:
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"scout: refusing to serve: {exc}", file=sys.stderr)
        return 2
    if cfg.arm == "codex-end":
        delegates.ensure_node_on_path()
    if cfg.arm.startswith("qwen"):
        ctx = delegates.ollama_ps_context()
        if ctx != delegates.NUM_CTX:
            print(f"scout: refusing to serve: {delegates.QWEN_MODEL} on {delegates.OLLAMA_HOST} must be resident with "
                  f"CONTEXT {delegates.NUM_CTX} (ollama ps: {ctx})", file=sys.stderr)
            return 2
    build_app(Scout(cfg)).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
