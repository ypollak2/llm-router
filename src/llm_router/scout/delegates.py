"""Scout delegates (PREREG-v4 R5): the resident local model (own minimal read-only tool loop) and Codex (read-only
sandbox). Neither sees Claude's conversation; each works in its own conversation in the task's workdir.

Local model safety: only the model already resident on 127.0.0.1:11435 is used, with ``num_ctx`` equal to the CONTEXT
that ``ollama ps`` reports for it (so a call can never reload it); ``ollama ps`` is checked before EVERY call and a
call is refused when the model is not resident at that context. Every call holds a cross-process file lock, so local
calls are serial across processes, and is harness-tagged (header and first system line). OllamaBackend / PayloadPack /
ensure_fits are deliberately not used: they can load or evict models.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from llm_router.scout import tools

OLLAMA_HOST = "127.0.0.1:11435"
OLLAMA_URL = f"http://{OLLAMA_HOST}"
QWEN_MODEL = "qwen4:q2kxl"
NUM_CTX = 131072
HARNESS = "condense-R5 scout"
HARNESS_LINE = f"harness: {HARNESS}"
LOCK_PATH = "/tmp/scout-ollama.lock"
MAX_STEPS = 8
CALL_TIMEOUT_S = 60
CODEX_MODEL = "gpt-6.1-sol"   # PREREG-v4.1 item 14: the account default; gpt-5.5/5.4 are rejected for this account
CODEX_TIMEOUT_S = 270
CODEX_CALLER = "scout"
TEST_OUTPUT_HEAD = 4000
TEST_OUTPUT_TAIL = 12000
_OLLAMA_BINS = (os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/bin/ollama"), "/opt/homebrew/bin/ollama", "/usr/local/bin/ollama")


class DelegateError(Exception):
    """A delegate failure with a short reason (becomes ``SCOUT FAILED (<reason>)``)."""


@dataclass
class DelegateResult:
    text: str = ""
    error: str = ""
    steps: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    extra: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- prompts

_KIND_TASK = {
    "locate": "Find where the described behaviour is implemented (or where the described bug is).",
    "search": "Find the lines that contain the described text, pattern or construct.",
    "list_usages": "List where the named symbol is used (call sites, imports, references) and where it is defined.",
    "read_summarize": "Read the given file(s) or line ranges and summarize what they do.",
}

_PATH_FORMAT = """When you are done, reply WITHOUT a tool call, in exactly this format:
ANSWER: <1-4 short sentences>
GROUNDING:
<path>:<line>: <the exact text of that line>
<path>:<line>: <the exact text of that line>

Rules for GROUNDING: 1 to 15 entries that support the answer; paths relative to the repository root; the line text
copied exactly as it appears in the file (without any line-number prefix); never cite a line you have not seen."""

_TEST_FORMAT = """Reply in exactly this format:
ANSWER: <1-3 short sentences: how many tests fail and why>
GROUNDING:
exit_code: <the exit code>
failing: <a failing test id, copied exactly as printed in the output>
error: <an error or assertion line, copied exactly from the output>

One `failing:` line for EVERY failing test (none when all pass); up to 8 `error:` lines."""


def path_prompt(kind: str, question: str, paths: list[str] | None, *, codex: bool) -> str:
    scope = f"\nStart from these paths: {', '.join(paths)}" if paths else ""
    how = ("Inspect the repository in the current directory with read-only commands (ls, rg/grep, sed -n, cat -n). "
           "Do not modify, create or delete any file and do not run tests or builds."
           if codex else "Use the tools list_dir, grep and read_file. You cannot modify anything.")
    return (f"You are a read-only code scout. {how}\n\nTask ({kind}): {_KIND_TASK[kind]}\nQuestion: {question}{scope}\n\n"
            + _PATH_FORMAT)


def clip_output(out: str) -> str:
    if len(out) <= TEST_OUTPUT_HEAD + TEST_OUTPUT_TAIL:
        return out
    return out[:TEST_OUTPUT_HEAD] + "\n[... output cut ...]\n" + out[-TEST_OUTPUT_TAIL:]


def test_prompt(question: str, cmd: str, rc: int, out: str, *, codex: bool) -> str:
    extra = " Do not run any command; report only on the output below." if codex else ""
    return (f"You are a scout reporting on a test run that already happened.{extra}\nRequest: {question}\n"
            f"Command: {cmd}\nExit code: {rc}\nOutput:\n<<<\n{clip_output(out)}\n>>>\n\n" + _TEST_FORMAT)


# --------------------------------------------------------------------------- local model

def ollama_ps_context(model: str = QWEN_MODEL, host: str = OLLAMA_HOST) -> int | None:
    """CONTEXT column of ``ollama ps`` for ``model`` on ``host``, or None when it is not resident / unreadable."""
    binary = shutil.which("ollama") or next((b for b in _OLLAMA_BINS if os.access(b, os.X_OK)), None)
    if not binary:
        return None
    env = {"PATH": "/usr/bin:/bin", "HOME": pwd.getpwuid(os.getuid()).pw_dir, "OLLAMA_HOST": host}
    try:
        r = subprocess.run([binary, "ps"], env=env, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_ps_context(r.stdout, model)


def parse_ps_context(table: str, model: str) -> int | None:
    rows = [re.split(r"\s{2,}", ln.strip()) for ln in table.splitlines() if ln.strip()]
    if not rows or "CONTEXT" not in rows[0]:
        return None
    ci = rows[0].index("CONTEXT")
    for row in rows[1:]:
        if row and row[0] == model and len(row) > ci and row[ci].isdigit():
            return int(row[ci])
    return None


@contextmanager
def file_lock(path: str, deadline: float):
    """Exclusive cross-process lock on ``path``, waited for until ``deadline`` (monotonic)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DelegateError("local model busy (lock wait timeout)") from None
                time.sleep(0.2)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


_TOOLS = [
    {"type": "function", "function": {
        "name": "list_dir", "description": "List files under a directory of the repository (recursive).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "grep", "description": "Fixed-string search; returns path:line: text rows (smart case).",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "path": {"type": "string", "description": "optional file or directory"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read lines of a file; returns '<line>: <text>' rows.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
            "required": ["path"]}}},
]


class QwenDelegate:
    """The resident local model with an own read-only tool loop (<= MAX_STEPS model calls)."""

    def __init__(self, base_url: str = OLLAMA_URL, model: str = QWEN_MODEL, num_ctx: int = NUM_CTX,
                 lock_path: str = LOCK_PATH, resident: Callable[[], int | None] | None = None,
                 call_timeout: float = CALL_TIMEOUT_S):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.num_ctx = num_ctx
        self.lock_path = lock_path
        self.resident = resident or (lambda: ollama_ps_context(model))
        self.call_timeout = call_timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def chat(self, messages: list[dict], deadline: float, with_tools: bool) -> dict:
        if deadline - time.monotonic() < 0.2:
            raise DelegateError("deadline reached")
        with file_lock(self.lock_path, deadline):
            ctx = self.resident()
            if ctx != self.num_ctx:
                raise DelegateError(f"local model not resident at num_ctx {self.num_ctx} (ollama ps: {ctx})")
            timeout = min(self.call_timeout, deadline - time.monotonic())
            if timeout < 0.2:
                raise DelegateError("deadline reached")
            body = {"model": self.model, "messages": messages, "stream": False, "think": False,
                    "options": {"num_ctx": self.num_ctx, "temperature": 0, "seed": 1}, "keep_alive": -1}
            if with_tools:
                body["tools"] = _TOOLS
            req = urllib.request.Request(self.base_url + "/api/chat", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Harness": HARNESS})
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8", "replace"))
            except TimeoutError:
                raise DelegateError("local model call timeout") from None
            except urllib.error.HTTPError as exc:
                raise DelegateError(f"local model HTTP {exc.code}") from None
            except (urllib.error.URLError, OSError, ValueError) as exc:
                if "timed out" in str(exc):
                    raise DelegateError("local model call timeout") from None
                raise DelegateError(f"local model call failed ({type(exc).__name__})") from None

    def _tool(self, root: Path, name: str, args: dict, on_progress) -> str:
        try:
            if name == "list_dir":
                return tools.list_dir(root, str(args.get("path") or "."))
            if name == "grep":
                out = tools.tool_grep(root, str(args.get("pattern") or ""), args.get("path") or None)
                if on_progress and not out.startswith(("error", "(no")):
                    on_progress(out)
                return out
            if name == "read_file":
                return tools.read_file(root, str(args.get("path") or ""), int(args.get("start") or 1),
                                       int(args["end"]) if args.get("end") else None)
        except (OSError, ValueError, TypeError) as exc:
            return f"error: {type(exc).__name__}"
        return f"error: unknown tool {name}"

    def run(self, kind: str, question: str, paths: list[str] | None, root: Path, deadline: float,
            test: tuple[str, int, str] | None = None, on_progress: Callable[[str], None] | None = None
            ) -> DelegateResult:
        res = DelegateResult(model=self.model)
        system = {"role": "system", "content": HARNESS_LINE + "\nYou are a precise, read-only code scout."}
        if kind == "run_tests":
            cmd, rc, out = test
            msgs = [system, {"role": "user", "content": test_prompt(question, cmd, rc, out, codex=False)}]
            data = self._step(msgs, deadline, False, res)
            res.text = (data.get("message") or {}).get("content") or ""
            return res
        msgs = [system, {"role": "user", "content": path_prompt(kind, question, paths, codex=False)}]
        for step in range(MAX_STEPS):
            last = step == MAX_STEPS - 1
            if last:
                msgs.append({"role": "user", "content": "Step limit reached. Give your final answer now, in the format."})
            data = self._step(msgs, deadline, not last, res)
            msg = data.get("message") or {}
            calls = msg.get("tool_calls") or []
            if not calls or last:
                res.text = msg.get("content") or ""
                return res
            msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                out = self._tool(root, str(fn.get("name")), args if isinstance(args, dict) else {}, on_progress)
                msgs.append({"role": "tool", "tool_name": str(fn.get("name")), "content": out[:20000]})
        return res

    def _step(self, msgs: list[dict], deadline: float, with_tools: bool, res: DelegateResult) -> dict:
        data = self.chat(msgs, deadline, with_tools)
        res.steps += 1
        res.tokens_in += int(data.get("prompt_eval_count") or 0)
        res.tokens_out += int(data.get("eval_count") or 0)
        return data


# --------------------------------------------------------------------------- codex

CMD_OUTPUT_MAX = 100_000   # chars of one command's aggregated_output kept in the job log (leak scan input)


def codex_exec(prompt: str, cwd: Path, timeout: float, model: str = CODEX_MODEL, sandbox: str = "read-only") -> dict:
    """One ``codex exec --json`` run (argv from ``codex_agent.codex_exec_args``), read-only by default. Returns
    ``{text, usage, thread_id, error, rc, secs, commands, file_changes}``; the JSONL reading mirrors
    ``codex_agent.run_codex`` (agent messages, error / turn.failed events, turn.completed usage, thread.started id).
    ``commands`` (command, exit code, aggregated output <= CMD_OUTPUT_MAX chars) / ``file_changes`` (command_execution /
    file_change items) are kept for the leak scan.

    ``sandbox="workspace-write"`` (PREREG-v5 R6 CX-WHOLE / CX-SOLO: Codex edits its own copy of the task): as
    ``run_codex`` does, the child's TMPDIR is a per-run dir inside ``cwd`` (``make_run_tmpdir``; removed afterwards)
    and PYTHONPATH is dropped so the harness's own source tree never reaches the task's code or tests."""
    from llm_router import codex_agent
    from llm_router.safe_subprocess import get_safe_env

    if sandbox not in ("read-only", "workspace-write"):
        return {"error": f"unsupported sandbox {sandbox!r}"}
    binary = codex_agent.find_codex_binary()
    if not binary:
        return {"error": "codex CLI not found"}
    # codex_supports_ignore_rules, not unprotected_refusal: same check (BIND-8), but no fail-open row is written
    if not codex_agent.codex_supports_ignore_rules(binary):
        return {"error": "codex CLI cannot ignore execpolicy rules (or its help could not be read)"}
    args = codex_agent.codex_exec_args(binary, model=model, cwd=str(cwd), prompt=prompt, sandbox=sandbox)
    env = get_safe_env()
    env.setdefault("LLM_ROUTER_API_KEY", "unused-placeholder")  # same reason as run_codex: a stray provider env_key
    run_tmp = None
    if sandbox == "workspace-write":
        env.pop("PYTHONPATH", None)
        run_tmp = codex_agent.make_run_tmpdir(str(cwd))
        if run_tmp:
            env["TMPDIR"] = run_tmp
    try:
        return _codex_run(args, cwd, env, timeout)
    finally:
        if run_tmp:
            shutil.rmtree(run_tmp, ignore_errors=True)


def _codex_run(args: list[str], cwd: Path, env: dict, timeout: float) -> dict:
    from llm_router import codex_agent

    t0 = time.monotonic()
    proc = subprocess.Popen(args, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    st = {"messages": [], "errors": [], "usage": {}, "thread_id": "", "commands": [], "file_changes": []}

    def _read() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type", "")
            if t == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "error":
                    st["errors"].append(str(item.get("message", "")).strip())
                elif item.get("type") == "agent_message" and item.get("text"):
                    st["messages"].append(item["text"])
                elif item.get("type") == "command_execution":
                    outp = str(item.get("aggregated_output") or "")
                    # the output is kept for the harness leak scan (REVIEW-PREREG-v5 R2), capped per command
                    st["commands"].append({"command": str(item.get("command") or "")[:2000],
                                           "exit_code": item.get("exit_code"), "output": outp[:CMD_OUTPUT_MAX],
                                           "output_chars": len(outp)})
                elif item.get("type") == "file_change":
                    st["file_changes"] += [str(c.get("path") or "")[:300] for c in item.get("changes") or []
                                           if isinstance(c, dict)]
            elif t == "turn.completed":
                u = ev.get("usage") or {}
                for k, v in u.items():
                    if isinstance(v, (int, float)):
                        st["usage"][k] = st["usage"].get(k, 0) + v
            elif t in ("error", "turn.failed"):
                err = ev.get("error")
                msg = str((err.get("message") if isinstance(err, dict) else ev.get("message")) or "").strip()
                if msg and msg not in st["errors"]:
                    st["errors"].append(msg)
            elif t == "thread.started" and not st["thread_id"]:
                tid = ev.get("thread_id")
                if isinstance(tid, str) and codex_agent._THREAD_ID.fullmatch(tid):
                    st["thread_id"] = tid

    def _drain_err() -> None:
        assert proc.stderr is not None
        for _ in proc.stderr:
            pass

    reader = threading.Thread(target=_read, daemon=True)
    drain = threading.Thread(target=_drain_err, daemon=True)
    reader.start()
    drain.start()
    reader.join(timeout)
    timed_out = reader.is_alive()
    if timed_out:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the process group this call started
        except OSError:
            pass
    try:
        rc = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        rc = None
    reader.join(5)
    out = {"text": st["messages"][-1] if st["messages"] else "", "usage": st["usage"], "thread_id": st["thread_id"],
           "rc": rc, "secs": round(time.monotonic() - t0, 2), "error": "", "commands": st["commands"],
           "file_changes": st["file_changes"]}
    if timed_out:
        out["error"] = "timeout"
    elif not out["text"]:
        out["error"] = ("codex error: " + "; ".join(e for e in st["errors"] if e)[:120]) if st["errors"] else \
            f"codex returned no answer (exit {rc})"
    return out


class CodexDelegate:
    """Codex in a read-only sandbox; timeout CODEX_TIMEOUT_S. Never calls ``codex_meter.refusal`` (it writes)."""

    def __init__(self, exec_fn: Callable[[str, Path, float], dict] = codex_exec):
        self.exec_fn = exec_fn

    def run(self, kind: str, question: str, paths: list[str] | None, root: Path, deadline: float,
            test: tuple[str, int, str] | None = None, on_progress=None) -> DelegateResult:
        if kind == "run_tests":
            cmd, rc, out = test
            prompt = test_prompt(question, cmd, rc, out, codex=True)
        else:
            prompt = path_prompt(kind, question, paths, codex=True)
        timeout = max(1.0, min(CODEX_TIMEOUT_S, deadline - time.monotonic()))
        r = self.exec_fn(prompt, root, timeout)
        u = r.get("usage") or {}
        return DelegateResult(text=r.get("text") or "", error=r.get("error") or "", steps=1,
                              tokens_in=int(u.get("input_tokens") or 0), tokens_out=int(u.get("output_tokens") or 0),
                              model=r.get("model") or CODEX_MODEL,
                              extra={"usage": u, "thread_id": r.get("thread_id") or "", "rc": r.get("rc"),
                                     "secs": r.get("secs"), "broker_id": r.get("broker_id")})


# --------------------------------------------------------------------------- codex via the host-side broker

BROKER_CLAIM_S = 20.0      # the broker must pick a request up within this many seconds
BROKER_GRACE_S = 30.0      # extra wait past the codex timeout for the broker's own kill + write
BROKER_POLL_S = 0.25


def broker_client(queue_dir: str, claim_s: float = BROKER_CLAIM_S, grace_s: float = BROKER_GRACE_S,
                  poll_s: float = BROKER_POLL_S) -> Callable[[str, Path, float], dict]:
    """An ``exec_fn`` for :class:`CodexDelegate` that never runs codex itself: it writes ``req-<id>.json`` into the
    host-side broker's queue (``llm_router.scout.broker``, started outside the agent sandbox) and polls for
    ``resp-<id>.json``. codex's own read-only seatbelt cannot start inside sandbox-exec, so it runs on the host."""
    q = Path(queue_dir) if queue_dir else None

    def exec_fn(prompt: str, cwd: Path, timeout: float) -> dict:
        if q is None or not q.is_dir():
            return {"error": "codex broker queue missing"}
        rid = uuid.uuid4().hex[:16]
        req = {"id": rid, "prompt": prompt, "cwd": str(cwd), "timeout": float(timeout), "ts": time.time()}
        tmp = q / f".req-{rid}.tmp"
        tmp.write_text(json.dumps(req))
        os.replace(tmp, q / f"req-{rid}.json")
        t0 = time.monotonic()
        resp = q / f"resp-{rid}.json"
        while True:
            if resp.exists():
                try:
                    out = json.loads(resp.read_text())
                except (OSError, ValueError):
                    time.sleep(poll_s)
                    continue
                out["broker_id"] = rid
                return out
            waited = time.monotonic() - t0
            if waited > claim_s and (q / f"req-{rid}.json").exists():
                with contextlib.suppress(OSError):
                    (q / f"req-{rid}.json").unlink()
                return {"error": "codex broker did not pick up the request", "broker_id": rid}
            if waited > timeout + grace_s:
                return {"error": "codex broker timeout", "broker_id": rid}
            time.sleep(poll_s)

    return exec_fn


def ensure_node_on_path() -> None:
    """The npm Codex CLI is ``#!/usr/bin/env node``: with a minimal PATH (an MCP server's env) neither its ``exec --help``
    probe nor the run can start. Put the user's node bin dir on this process's PATH when it exists and is missing."""
    path = os.environ.get("PATH", "")
    if os.path.isdir(tools.NODE_BIN) and tools.NODE_BIN not in path.split(os.pathsep):
        os.environ["PATH"] = tools.NODE_BIN + (os.pathsep + path if path else "")


def meter_snapshot() -> dict | None:
    """Read-only snapshot of the Codex Plus meter (``codex_meter.read_meter``), or None."""
    try:
        from llm_router import codex_meter

        m = codex_meter.read_meter()
    except Exception:  # noqa: BLE001 -- a snapshot is diagnostic only
        return None
    if m is None:
        return None
    return {"observed_at": m.observed_at, "weekly_used_pct": m.weekly_used_pct,
            "five_hour_used_pct": m.five_hour_used_pct, "plan": m.plan}
