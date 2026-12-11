"""CX-WHOLE / CX-SOLO (PREREG-v5 R6): Codex does each task round in its OWN copy of the workdir; Claude reviews.

Two processes, one file protocol, no model call in this module itself (Codex runs through ``delegates.codex_exec``):

* ``broker`` -- started by the bench harness OUTSIDE sandbox-exec, one per run. It owns two directories:
  ``--codex-work`` (Codex's copy, outside every path the agent sandbox can read) and ``--claude-work`` (the agent's
  workdir, the one the hidden check reads at the end). Jobs arrive as ``req-<id>.json`` in two queues and are run
  strictly one at a time:
    - ``--ctl`` (harness only; outside the agent sandbox): ``round`` {k, request}, ``final``, ``ping``.
    - ``--fixq`` (the agent-side MCP server; inside the run dir): ``fix`` {instructions}. Any other type is refused.
  A ``round`` / ``fix`` job: (1) record which files Claude changed since the last Codex sync (rescue evidence),
  (2) mirror claude-work -> codex-work, (3) ``codex exec`` workspace-write in codex-work, (4) diff, (5) run the
  visible test command in codex-work, (6) mirror codex-work -> claude-work, (7) answer with the review text.
  At most ``--max-fix`` fix jobs per round (counter reset by every ``round``); a further fix is refused WITHOUT
  calling Codex. ``final`` only records Claude's own changes after the last sync.
* ``serve`` -- the stdio MCP server ``cx`` that Claude Code starts inside the agent sandbox. One tool,
  ``codex_fix(instructions)``: writes a ``fix`` request into ``CXW_FIXQ`` and returns the broker's text.

The prompts and the review layout below are frozen with the module (its sha256 is recorded per bench row).
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import shutil
import stat
import sys
import time
import uuid
from pathlib import Path

EXCLUDE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".llm-router-codex-tmp"})
EXCLUDE_SUFFIXES = (".pyc", ".pyo")
CODEX_TIMEOUT_S = 600
TEST_TIMEOUT_S = 120
MAX_FIX = 2
DIFF_MAX_CHARS = 24000
TEST_HEAD_CHARS, TEST_TAIL_CHARS = 2000, 6000
POLL_S = 0.2
FIX_WAIT_S = CODEX_TIMEOUT_S + TEST_TIMEOUT_S + 120

ROUND_PROMPT = """You are a software engineer working in the repository in the current directory. Do the request below \
completely by editing the files directly. {tests}Do not ask questions. When you are done, reply with a short summary \
of what you changed.
{history}
REQUEST:
{request}
"""

FIX_PROMPT = """You are a software engineer working in the repository in the current directory. A reviewer checked \
your change for the request below and asks for the corrections that follow. Apply them exactly by editing the files. \
{tests}Do not ask questions. When you are done, reply with a short summary of what you changed.

REVIEWER INSTRUCTIONS:
{instructions}

REQUEST (you already worked on it; the repository contains your earlier change):
{request}
{history}"""

ROUND_TURN = """{request}

---
CODEX HAS ALREADY WORKED ON THIS REQUEST in your working directory. Review its change (codex_fix calls left for this \
request: {fix_left}).

{block}"""

FIX_REPLY = """CODEX FIX {n} of {max_fix} done (codex_fix calls left for this request: {fix_left}).

{block}"""

FIX_REFUSED = ("CODEX FIX REFUSED: the {max_fix} codex_fix calls for this request are used up. Make the remaining "
               "changes yourself with your own tools.")

TOOL_DESCRIPTION = ("Send exact fix instructions to Codex for the current request. Codex applies them in the working "
                    "directory and you get its new diff and the visible test output. At most 2 calls per request.")


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    return any(p in EXCLUDE_DIRS for p in parts[:-1]) or parts[-1] in EXCLUDE_DIRS or rel.endswith(EXCLUDE_SUFFIXES)


def contents(root: Path) -> dict[str, bytes]:
    """Every file (symlink target text for links) under ``root`` except caches, keyed by relative path."""
    root = Path(root)
    out: dict[str, bytes] = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in EXCLUDE_DIRS)
        for fn in sorted(fns):
            p = Path(dp) / fn
            r = str(p.relative_to(root))
            if _skip(r):
                continue
            try:
                out[r] = (b"symlink:" + os.readlink(p).encode()) if p.is_symlink() else p.read_bytes()
            except OSError:
                out[r] = b"<unreadable>"
    return out


def state(root: Path) -> dict[str, str]:
    return {k: hashlib.sha256(v).hexdigest()[:16] for k, v in contents(root).items()}


def state_sha(st: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(st, sort_keys=True).encode()).hexdigest()[:16]


def changed_files(a: dict[str, str], b: dict[str, str]) -> list[str]:
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def mirror(src: Path, dst: Path) -> list[str]:
    """Make ``dst`` equal to ``src`` (caches excluded on both sides); returns the relative paths that changed."""
    src, dst = Path(src), Path(dst)
    s, d = contents(src), contents(dst)
    changed = []
    for r in sorted(set(d) - set(s)):
        p = dst / r
        if p.is_symlink() or p.is_file():
            p.unlink()
        changed.append(r)
    for r in sorted(s):
        if d.get(r) == s[r]:
            continue
        sp, dp = src / r, dst / r
        dp.parent.mkdir(parents=True, exist_ok=True)
        if dp.is_symlink() or dp.is_file():
            dp.unlink()
        if sp.is_symlink():
            os.symlink(os.readlink(sp), dp)
        else:
            shutil.copy2(sp, dp)
        changed.append(r)
    for dp_, dns, _ in os.walk(dst, topdown=False):   # children first: drop dirs that exist only in dst, now empty
        p = Path(dp_)
        if p != dst and not any(p.iterdir()) and not (src / p.relative_to(dst)).is_dir():
            p.rmdir()
    return sorted(set(changed))


def make_diff(before: dict[str, bytes], after: dict[str, bytes], max_chars: int = DIFF_MAX_CHARS
              ) -> tuple[str, list[tuple[str, str]]]:
    """Unified diff (a/ b/ prefixes) of two ``contents`` maps; returns (text capped at max_chars, [(status, path)])."""
    files: list[tuple[str, str]] = []
    chunks: list[str] = []
    for r in sorted(set(before) | set(after)):
        a, b = before.get(r), after.get(r)
        if a == b:
            continue
        status = "added" if a is None else "deleted" if b is None else "modified"
        files.append((status, r))
        try:
            at = [] if a is None else a.decode("utf-8").splitlines(keepends=True)
            bt = [] if b is None else b.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            chunks.append(f"Binary file {r} {status}\n")
            continue
        lines = list(difflib.unified_diff(at, bt, "/dev/null" if a is None else f"a/{r}",
                                          "/dev/null" if b is None else f"b/{r}", n=3))
        chunks.append("".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in lines))
    text = "".join(chunks)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n[... diff cut at {max_chars} chars; {len(''.join(chunks)) - max_chars} more ...]\n"
    return text, files


def clip(out: str, head: int = TEST_HEAD_CHARS, tail: int = TEST_TAIL_CHARS) -> str:
    return out if len(out) <= head + tail else out[:head] + "\n[... output cut ...]\n" + out[-tail:]


def render_block(res: dict, diff_text: str, files: list[tuple[str, str]], tests) -> str:
    """The review material Claude sees after a Codex job."""
    lines = []
    if res.get("error"):
        lines.append(f"Codex status: FAILED ({res['error'][:200]}). Any partial change is in the diff below.")
    else:
        lines.append(f"Codex status: finished in {res.get('secs') or 0:.0f} s.")
        summary = (res.get("text") or "").strip()
        if summary:
            lines.append("Codex summary:\n" + clip(summary, 1500, 500))
    if files:
        lines.append("Files changed: " + ", ".join(f"{p} ({s})" for s, p in files))
        lines.append("DIFF:\n```diff\n" + diff_text.rstrip("\n") + "\n```")
    else:
        lines.append("Files changed: none.")
    if tests is None:
        lines.append("VISIBLE TESTS: no visible test command for this task.")
    else:
        cmd, rc, out, secs = tests
        lines.append(f"VISIBLE TESTS: `{cmd}` -> exit code {rc} ({secs:.1f} s)\n```\n" + clip(out).rstrip("\n")
                     + "\n```")
    return "\n\n".join(lines)


def history_text(requests: list[str]) -> str:
    if not requests:
        return ""
    body = "\n\n".join(f"Earlier request {i}:\n{r.strip()}" for i, r in enumerate(requests, 1))
    return "\nEarlier requests in this task (their changes are already in the repository):\n\n" + body + "\n"


def tests_text(test_cmd: str) -> str:
    if test_cmd:
        return f"Check your work with the visible test command `{test_cmd}`; it must pass. "
    return "There is no visible test command; check your work by running the code. "


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def default_tests(cmd: str, root: Path) -> tuple[int, str, float]:
    from llm_router.scout import tools

    return tools.run_tests(cmd, root, timeout=TEST_TIMEOUT_S)


class WholeBroker:
    """The host-side job runner (see the module docstring). ``exec_fn(prompt, cwd, timeout) -> dict`` is
    ``delegates.codex_exec`` in workspace-write mode; tests pass a stub."""

    def __init__(self, ctl: Path, fixq: Path | None, claude_work: Path, codex_work: Path, *, model: str,
                 timeout: float = CODEX_TIMEOUT_S, test_cmd: str = "", log_path: str = "", max_fix: int = MAX_FIX,
                 exec_fn=None, test_fn=None, parent_pid: int = 0):
        self.ctl, self.fixq = Path(ctl), (Path(fixq) if fixq else None)
        self.claude_work, self.codex_work = Path(claude_work).resolve(), Path(codex_work).resolve()
        self.model, self.timeout, self.test_cmd = model, float(timeout), test_cmd
        self.log_path, self.max_fix, self.parent_pid = log_path, int(max_fix), parent_pid
        self.exec_fn = exec_fn or self._codex
        self.test_fn = test_fn or default_tests
        self.k, self.request, self.history, self.fix_used = 0, "", [], 0
        self.last_state = state(self.claude_work)
        self.jobs = 0

    def _codex(self, prompt: str, cwd: Path, timeout: float) -> dict:
        from llm_router.scout import delegates

        return delegates.codex_exec(prompt, cwd, timeout, model=self.model, sandbox="workspace-write")

    def log(self, row: dict) -> None:
        if self.log_path:
            with open(self.log_path, "a") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")

    # ------------------------------------------------------------------ jobs
    def handle(self, req: dict, source: str) -> dict:
        typ = str(req.get("type") or "")
        t0 = time.time()
        base = {"id": req.get("id"), "type": typ, "source": source, "t_start": t0, "k": self.k}
        if source == "fixq" and typ != "fix":
            row = dict(base, refused=f"type {typ!r} not accepted from the agent queue")
            self.log(row)
            return {"text": "CODEX FIX REFUSED: bad request.", "refused": True}
        if source == "ctl" and typ == "ping":
            st = state(self.claude_work)
            self.log(dict(base, event="ping", claude_state_sha=state_sha(st), n_files=len(st)))
            return {"ok": True, "n_files": len(st), "claude_state_sha": state_sha(st)}
        if source == "ctl" and typ == "final":
            now = state(self.claude_work)
            ch = changed_files(self.last_state, now)
            self.log(dict(base, event="final", claude_changed=ch, fix_used=self.fix_used, claude_state_sha=state_sha(now)))
            return {"ok": True, "claude_changed": ch, "fix_used": self.fix_used}
        if source == "ctl" and typ == "round":
            self.history = self.history + ([self.request] if self.request else [])
            self.k, self.request, self.fix_used = int(req.get("k") or self.k + 1), str(req.get("request") or ""), 0
            prompt = ROUND_PROMPT.format(tests=tests_text(self.test_cmd), history=history_text(self.history),
                                         request=self.request.strip())
            out = self._job("round", prompt, base)
            out["turn_text"] = ROUND_TURN.format(request=self.request.rstrip(), fix_left=self.max_fix,
                                                 block=out["block"])
            return out
        if typ == "fix":
            instr = str(req.get("instructions") or "").strip()
            if self.k == 0:
                self.log(dict(base, refused="no round started"))
                return {"text": "CODEX FIX REFUSED: no request has started yet.", "refused": True}
            if self.fix_used >= self.max_fix:
                self.log(dict(base, refused="fix rounds used up", fix_used=self.fix_used,
                              claude_changed_since_sync=changed_files(self.last_state, state(self.claude_work))))
                return {"text": FIX_REFUSED.format(max_fix=self.max_fix), "refused": True}
            if not instr:
                self.log(dict(base, refused="empty instructions"))
                return {"text": "CODEX FIX REFUSED: empty instructions (this did not use a fix round).",
                        "refused": True}
            self.fix_used += 1
            prompt = FIX_PROMPT.format(tests=tests_text(self.test_cmd), instructions=instr,
                                       request=self.request.strip(), history=history_text(self.history))
            out = self._job("fix", prompt, dict(base, fix_index=self.fix_used, instructions_chars=len(instr)))
            out["text"] = FIX_REPLY.format(n=self.fix_used, max_fix=self.max_fix,
                                           fix_left=self.max_fix - self.fix_used, block=out["block"])
            return out
        self.log(dict(base, refused=f"unknown type {typ!r}"))
        return {"text": "CODEX FIX REFUSED: unknown request.", "refused": True}

    def _job(self, kind: str, prompt: str, base: dict) -> dict:
        self.jobs += 1
        # an open job_start lets the harness credit in-flight Codex seconds to the agent's wall cap
        self.log({"event": "job_start", "kind": kind, "k": self.k, "id": base.get("id"), "t_start": base["t_start"]})
        claude_now = state(self.claude_work)
        claude_changed = changed_files(self.last_state, claude_now)
        mirror(self.claude_work, self.codex_work)
        before = contents(self.codex_work)
        t_ex = time.time()
        try:
            res = dict(self.exec_fn(prompt, self.codex_work, self.timeout) or {})
        except Exception as exc:  # noqa: BLE001 -- a broken job is a failed Codex round, never a dead broker
            res = {"error": f"broker error ({type(exc).__name__}: {str(exc)[:120]})"}
        exec_s = round(time.time() - t_ex, 2)
        res.setdefault("secs", exec_s)
        after = contents(self.codex_work)
        diff_text, files = make_diff(before, after)
        tests = None
        if self.test_cmd:
            rc, out, secs = self.test_fn(self.test_cmd, self.codex_work)
            tests = (self.test_cmd, rc, out, secs)
        mirror(self.codex_work, self.claude_work)
        self.last_state = state(self.claude_work)
        block = render_block(res, diff_text, files, tests)
        row = dict(base, event=kind, k=self.k, prompt_sha16=hashlib.sha256(prompt.encode()).hexdigest()[:16],
                   prompt_chars=len(prompt), exec_s=exec_s, codex_secs=res.get("secs"), rc=res.get("rc"),
                   error=res.get("error") or "", usage=res.get("usage") or {}, thread_id=res.get("thread_id") or "",
                   model=self.model, commands=res.get("commands") or [], file_changes=res.get("file_changes") or [],
                   files_changed=files, diff_chars=len(diff_text), tests_rc=tests[1] if tests else None,
                   tests_secs=tests[3] if tests else None, claude_changed_before=claude_changed,
                   fix_used=self.fix_used, claude_state_sha=state_sha(self.last_state), block_chars=len(block),
                   t_end=time.time())
        row["job_s"] = round(row["t_end"] - base["t_start"], 2)
        self.log(row)
        return {"ok": not res.get("error"), "block": block, "error": res.get("error") or "", "job_s": row["job_s"],
                "usage": res.get("usage") or {}, "fix_left": self.max_fix - self.fix_used, "files_changed": files,
                "tests_rc": row["tests_rc"]}

    # ------------------------------------------------------------------ loop
    def _claim(self, q: Path, source: str) -> bool:
        for req in sorted(q.glob("req-*.json")):
            rid = req.name[len("req-"):-len(".json")]
            claimed = q / f"work-{rid}.json"
            try:
                os.replace(req, claimed)
                if not stat.S_ISREG(os.lstat(claimed).st_mode):   # a symlink / FIFO from the agent queue is dropped
                    claimed.unlink()
                    continue
                data = json.loads(claimed.read_text())
            except (OSError, ValueError):
                continue
            data = data if isinstance(data, dict) else {}
            data["id"] = rid
            try:
                out = self.handle(data, source)
            except Exception as exc:  # noqa: BLE001
                out = {"text": f"CODEX FIX FAILED (broker error {type(exc).__name__}).", "error": str(exc)[:200]}
                self.log({"id": rid, "source": source, "event": "broker_exception", "error": repr(exc)[:300]})
            _write_atomic(q / f"resp-{rid}.json", out)
            return True
        return False

    def alive(self) -> bool:
        if (self.ctl / "STOP").exists():
            return False
        if self.parent_pid:
            try:
                os.kill(self.parent_pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
        return True

    def serve(self) -> int:
        self.log({"event": "start", "t": time.time(), "pid": os.getpid(), "claude_work": str(self.claude_work),
                  "codex_work": str(self.codex_work), "model": self.model, "timeout": self.timeout,
                  "max_fix": self.max_fix, "test_cmd": self.test_cmd, "module_sha16": module_sha16()})
        while self.alive():
            busy = self._claim(self.ctl, "ctl")
            if self.fixq is not None and self._claim(self.fixq, "fixq"):
                busy = True
            if not busy:
                time.sleep(POLL_S)
        self.log({"event": "stop", "t": time.time(), "jobs": self.jobs})
        return 0


def module_sha16() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------------- client side

def submit(queue: Path, req: dict, wait_s: float, poll_s: float = 0.25, claim_s: float = 30.0) -> dict:
    """Write ``req`` into ``queue`` and wait for the broker's response (used by the MCP server; the harness has a
    stdlib twin). A request nobody claims within ``claim_s`` is withdrawn."""
    q = Path(queue)
    rid = uuid.uuid4().hex[:16]
    tmp = q / f".req-{rid}.tmp"
    tmp.write_text(json.dumps(dict(req, ts=time.time())))
    os.replace(tmp, q / f"req-{rid}.json")
    t0 = time.monotonic()
    resp = q / f"resp-{rid}.json"
    while True:
        if resp.exists():
            try:
                return json.loads(resp.read_text())
            except (OSError, ValueError):
                pass
        waited = time.monotonic() - t0
        if waited > claim_s and (q / f"req-{rid}.json").exists():
            try:
                (q / f"req-{rid}.json").unlink()
            except OSError:
                pass
            return {"text": "CODEX FIX FAILED (broker did not pick up the request). Make the change yourself.",
                    "error": "unclaimed"}
        if waited > wait_s:
            return {"text": "CODEX FIX FAILED (broker timeout). Make the change yourself.", "error": "timeout"}
        time.sleep(poll_s)


def fix_tool_text(fixq: str, instructions: str, wait_s: float = FIX_WAIT_S) -> str:
    if not fixq or not os.path.isdir(fixq):
        return "CODEX FIX FAILED (no broker queue). Make the change yourself."
    out = submit(Path(fixq), {"type": "fix", "instructions": str(instructions)}, wait_s)
    return str(out.get("text") or "CODEX FIX FAILED (empty broker answer). Make the change yourself.")


def build_app(fixq: str):
    import asyncio

    from mcp.server.mcpserver import MCPServer

    app = MCPServer("cx")

    @app.tool(name="codex_fix", description=TOOL_DESCRIPTION, structured_output=False)
    async def codex_fix(instructions: str) -> str:
        return await asyncio.to_thread(fix_tool_text, fixq, instructions)

    return app


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scout-cxwhole")
    sub = ap.add_subparsers(dest="mode", required=True)
    b = sub.add_parser("broker")
    b.add_argument("--ctl", required=True)
    b.add_argument("--fixq", default="")
    b.add_argument("--claude-work", required=True)
    b.add_argument("--codex-work", required=True)
    b.add_argument("--model", required=True)
    b.add_argument("--timeout", type=float, default=CODEX_TIMEOUT_S)
    b.add_argument("--test-cmd", default="")
    b.add_argument("--max-fix", type=int, default=MAX_FIX)
    b.add_argument("--log", default="")
    b.add_argument("--parent-pid", type=int, default=0)
    b.add_argument("--dry", action="store_true", help="stub Codex (no model call): the harness probe")
    sub.add_parser("serve")
    a = ap.parse_args(argv)
    if a.mode == "serve":
        if os.environ.get("LLM_ROUTER_SCOUT", "").strip().lower() != "on":
            print("cx: refusing to serve: set LLM_ROUTER_SCOUT=on", file=sys.stderr)
            return 2
        fixq = os.environ.get("CXW_FIXQ", "").strip()
        if not fixq or not os.path.isdir(fixq):
            print(f"cx: refusing to serve: CXW_FIXQ must be an existing directory (got {fixq!r})", file=sys.stderr)
            return 2
        build_app(fixq).run("stdio")
        return 0
    for d in (a.ctl, a.claude_work, a.codex_work) + ((a.fixq,) if a.fixq else ()):
        if not os.path.isdir(d):
            print(f"scout-cxwhole: not a directory: {d}", file=sys.stderr)
            return 2
    exec_fn = None
    if a.dry:
        def exec_fn(prompt, cwd, timeout):   # noqa: ARG001 -- probe stub: no model, no edit
            return {"text": "dry run: no change", "usage": {}, "secs": 0.0, "rc": 0, "commands": [], "file_changes": []}
    else:
        from llm_router.scout import delegates

        delegates.ensure_node_on_path()
    return WholeBroker(Path(a.ctl), Path(a.fixq) if a.fixq else None, Path(a.claude_work), Path(a.codex_work),
                       model=a.model, timeout=a.timeout, test_cmd=a.test_cmd, log_path=a.log, max_fix=a.max_fix,
                       exec_fn=exec_fn, parent_pid=a.parent_pid).serve()


if __name__ == "__main__":
    sys.exit(main())
