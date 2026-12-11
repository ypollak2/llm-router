"""Host-side Codex broker for the scout CX-END arm (PREREG-v4.1 item 14).

codex's own read-only seatbelt cannot start inside the bench's sandbox-exec ("sandbox execution failed with Operation not
permitted"), so the scout server (inside the sandbox) does not run codex: it writes ``req-<id>.json`` into a file queue
inside the run dir, and this broker -- started by the bench harness OUTSIDE sandbox-exec, one per CX-END run -- runs
``codex exec --json --sandbox read-only`` (``delegates.codex_exec`` -> ``codex_agent.codex_exec_args``: --ignore-user-config,
--ignore-rules, web search off) in the run's workdir with the given model, and writes ``resp-<id>.json`` atomically.

Usage: ``python -m llm_router.scout.broker --queue DIR --workdir DIR [--model M] [--timeout 270] [--log FILE]
[--parent-pid PID]``. It exits when ``DIR/STOP`` exists or the parent pid is gone. Every request is logged (JSONL):
id, received/claimed/done times, secs, rc, error, usage (turn.completed), thread id, prompt sha256 and length.

Containment: the request's cwd is ignored -- codex always runs in ``--workdir`` -- and the timeout is capped at
``--timeout``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

from llm_router.scout import delegates

POLL_S = 0.2


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


class Broker:
    def __init__(self, queue: Path, workdir: Path, model: str = delegates.CODEX_MODEL,
                 timeout: float = delegates.CODEX_TIMEOUT_S, log_path: str = "", exec_fn=None, parent_pid: int = 0):
        self.queue, self.workdir, self.model, self.timeout = Path(queue), Path(workdir).resolve(), model, float(timeout)
        self.log_path, self.parent_pid = log_path, parent_pid
        self.exec_fn = exec_fn or (lambda prompt, cwd, t: delegates.codex_exec(prompt, cwd, t, model=self.model))
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    def log(self, row: dict) -> None:
        if not self.log_path:
            return
        with self._lock, open(self.log_path, "a") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def handle(self, claimed: Path, rid: str) -> None:
        t_claim = time.time()
        row = {"id": rid, "t_claim": t_claim, "model": self.model}
        try:
            req = json.loads(claimed.read_text())
            prompt = str(req.get("prompt") or "")
            timeout = max(1.0, min(self.timeout, float(req.get("timeout") or self.timeout)))
            row.update(t_req=req.get("ts"), prompt_sha16=hashlib.sha256(prompt.encode()).hexdigest()[:16],
                       prompt_chars=len(prompt), timeout=timeout)
            out = self.exec_fn(prompt, self.workdir, timeout)
        except Exception as exc:  # noqa: BLE001 -- a broken request is a failed scout call, never a dead broker
            out = {"error": f"broker error ({type(exc).__name__}: {str(exc)[:120]})"}
        out = dict(out or {})
        out["model"] = self.model
        _write_atomic(self.queue / f"resp-{rid}.json", out)
        row.update(t_done=time.time(), secs=out.get("secs"), rc=out.get("rc"), error=out.get("error") or "",
                   usage=out.get("usage") or {}, thread_id=out.get("thread_id") or "", text_chars=len(out.get("text") or ""))
        self.log(row)

    def poll_once(self) -> int:
        n = 0
        for req in sorted(self.queue.glob("req-*.json")):
            rid = req.name[len("req-"):-len(".json")]
            claimed = self.queue / f"work-{rid}.json"
            try:
                os.replace(req, claimed)
            except OSError:
                continue
            th = threading.Thread(target=self.handle, args=(claimed, rid), daemon=True)
            th.start()
            self.threads.append(th)
            n += 1
        return n

    def alive(self) -> bool:
        if (self.queue / "STOP").exists():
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
        self.log({"event": "start", "t": time.time(), "pid": os.getpid(), "workdir": str(self.workdir),
                  "model": self.model, "timeout": self.timeout})
        while self.alive():
            self.poll_once()
            time.sleep(POLL_S)
        for th in self.threads:
            th.join(timeout=self.timeout + 15)
        self.log({"event": "stop", "t": time.time()})
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scout-broker")
    ap.add_argument("--queue", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--model", default=delegates.CODEX_MODEL)
    ap.add_argument("--timeout", type=float, default=delegates.CODEX_TIMEOUT_S)
    ap.add_argument("--log", default="")
    ap.add_argument("--parent-pid", type=int, default=0)
    a = ap.parse_args(argv)
    if not os.path.isdir(a.queue) or not os.path.isdir(a.workdir):
        print("scout-broker: --queue and --workdir must be existing directories", file=sys.stderr)
        return 2
    delegates.ensure_node_on_path()
    return Broker(Path(a.queue), Path(a.workdir), a.model, a.timeout, a.log, parent_pid=a.parent_pid).serve()


if __name__ == "__main__":
    sys.exit(main())
