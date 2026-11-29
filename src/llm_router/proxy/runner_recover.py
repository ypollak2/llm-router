"""Built-in recovery of the dedicated local runner after a Metal out-of-memory wedge (D-601).

WHY. A wedged runner (``kIOGPUCommandBufferCallbackErrorOutOfMemory``, then ``decode() failed:
Compute error`` on every request) served 0 local calls for hours four times since 2026-11-21 (the
longest 22:24Z-02:54Z) until a human killed its llama-server child and reloaded the model. The
breaker in ``backend_health`` already detects the wedge from the reply (crash_signature,
fast_empty, empty_burst); this module is the repair that ``BackendRecycle`` runs.

WHAT. :class:`RunnerRecover` is awaited by ``BackendRecycle`` (which owns the 1-per-10-min limit,
the in-flight drain and the ledger event). Steps, each fail-closed:
1. read the pid in ``LLM_ROUTER_RUNNER_PIDFILE``; missing or not a pid -> ``skipped``. With no pidfile path and
   ``LLM_ROUTER_RUNNER_LAUNCHD_LABEL`` set (what ``setup-local`` writes), the pid is read at repair time from
   ``launchctl print gui/<uid>/<label>`` ("pid = N"); no pid -> ``skipped`` (``launchd_pid_missing``);
2. ``lsof -nP -iTCP:<port> -sTCP:LISTEN``: the listener must be that same pid, else ``skipped``.
   The pid is never taken from the port, only checked against it;
3. SIGTERM only that pid's ``llama-server`` / ``ollama runner`` children (``pgrep -P``, then
   ``ps -o command=`` must name one of them); no child -> ``skipped``;
4. empty ``POST /api/generate`` {model, prompt "", keep_alive -1, num_ctx} reloads the model.
At most ``MAX_PER_HOUR`` attempts per rolling hour; the next one returns ``skipped`` with
``reason=hourly_cap`` and ``alarm=True`` and nothing else is done.

D-650 (2026-11-26) -- THE GAP. The 2026-11-26 19:50Z wedge was never repaired by the above: the breaker
opened with ``trigger=consecutive_invalid`` and ``error_kind=empty_body`` (one ledger row, 19:51:11Z, read
from proxy_calls.jsonl), and ``server.py`` started the recycler only for ``fast_empty``, ``crash_signature``
and ``empty_burst``. The wedge ran until a human repaired it at 20:17Z
(~/.rsi/research/primary-plan/v16/coord/realsave/DEVIATION-CAP2-RUNNER-WEDGE-20261126.md). Slow empties
(each over ``EMPTY_BURST_MAX_ELAPSED_S``) therefore never reached the repair.
:func:`trip_wants_recover` widens the trigger behind ``LLM_ROUTER_RUNNER_RECOVER_ON_EMPTY`` (default off).
A slow empty reply can also come from a healthy runner, so when ``LLM_ROUTER_RUNNER_LOG`` names the
runner log (or a ``*.logpath`` file holding that path) the wider trigger also needs new
``kIOGPUCommandBufferCallbackErrorOutOfMemory`` lines in it since the last repair (:class:`OomLogWatch`).
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import signal
import subprocess
import time
from urllib.parse import urlparse

MAX_PER_HOUR = 3
HOUR_S = 3600.0
RELOAD_TIMEOUT_S = 120.0
CMD_TIMEOUT_S = 10.0


def _is_runner_cmd(command: str) -> bool:
    """True only when the executable (argv0 basename) is llama-server, or ``ollama runner ...``."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    exe = os.path.basename(argv[0])
    return exe == "llama-server" or (exe == "ollama" and len(argv) > 1 and argv[1] == "runner")


def enabled() -> bool:
    """Kill flag LLM_ROUTER_RUNNER_AUTORECOVER (default on; inert without a pidfile path or a launchd label)."""
    return os.environ.get("LLM_ROUTER_RUNNER_AUTORECOVER", "1").strip().lower() not in {"0", "false", "off", "no"}


def pidfile_path() -> str:
    return os.environ.get("LLM_ROUTER_RUNNER_PIDFILE", "").strip()


def launchd_label() -> str:
    """LLM_ROUTER_RUNNER_LAUNCHD_LABEL: the launchd job that supervises the runner's server (the
    ``setup-local`` service has no pidfile). Used only when no pidfile path is set."""
    return os.environ.get("LLM_ROUTER_RUNNER_LAUNCHD_LABEL", "").strip()


def repair_configured() -> bool:
    return bool(pidfile_path() or launchd_label())


STRONG_TRIGGERS = frozenset({"fast_empty", "crash_signature", "empty_burst"})   # always recover (D-601)
OOM_MARK = b"kIOGPUCommandBufferCallbackErrorOutOfMemory"
MAX_LOG_SCAN = 8 * 1024 * 1024


def empty_trip_enabled() -> bool:
    """New flag LLM_ROUTER_RUNNER_RECOVER_ON_EMPTY (default off): also recover on consecutive_invalid trips."""
    return os.environ.get("LLM_ROUTER_RUNNER_RECOVER_ON_EMPTY", "0").strip().lower() in {"1", "true", "on", "yes"}


class OomLogWatch:
    """Counts new Metal-OOM lines in the runner log since a baseline. Reads bytes only; never raises."""

    def __init__(self, path: str, *, read=None) -> None:
        self.path = path
        self._read = read or self._read_file
        self.baseline = self._size()

    def _target(self) -> str:
        if self.path.endswith(".logpath"):
            try:
                return open(self.path).read().strip()
            except OSError:
                return ""
        return self.path

    def _size(self) -> int:
        try:
            return os.stat(self._target()).st_size
        except OSError:
            return 0

    def _read_file(self, start: int, n: int) -> bytes:
        with open(self._target(), "rb") as f:
            f.seek(start)
            return f.read(n)

    def grew(self) -> bool:
        """True when OOM lines exist after the baseline. A shrunk or replaced log is read from byte 0."""
        try:
            size = self._size()
            start = self.baseline if size >= self.baseline else 0
            return OOM_MARK in self._read(max(start, size - MAX_LOG_SCAN), MAX_LOG_SCAN)
        except Exception:  # noqa: BLE001 - an unreadable log means "not corroborated": no kill
            return False

    def mark(self) -> None:
        self.baseline = self._size()


def trip_wants_recover(trigger: str | None, error_kind: str | None, *, watch: "OomLogWatch | None" = None,
                       widen: bool | None = None) -> bool:
    """True when a breaker trip should start the runner repair. Strong triggers always do (D-601).
    A ``consecutive_invalid`` trip of kind empty_body / runner_* does only with the new flag on, and
    only with new OOM lines in the watched runner log. With no log watched it fails closed (no repair):
    a slow-but-healthy runner can also produce empty replies, and a repair restarts it (review D-650 S1)."""
    if trigger in STRONG_TRIGGERS:
        return True
    if not (empty_trip_enabled() if widen is None else widen):
        return False
    if trigger != "consecutive_invalid" or error_kind not in {"empty_body", "runner_oom", "runner_compute_error",
                                                               "runner_empty_burst"}:
        return False
    return False if watch is None else watch.grew()


async def _run(argv: list[str]) -> str:
    """Run one read-only helper (lsof, pgrep, ps); stdout only, '' on any failure."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=CMD_TIMEOUT_S)
        # A failed helper's partial stdout is not evidence (e.g. a `launchctl print` error with a stray pid line).
        return out.decode("utf-8", "replace") if proc.returncode == 0 else ""
    except asyncio.TimeoutError:
        if proc is not None:   # kill and reap: no orphan, no zombie
            try:
                proc.kill()
                await proc.wait()
            except (OSError, ProcessLookupError):
                pass
        return ""
    except (OSError, ValueError):
        return ""


async def _reload(url: str, body: dict) -> bool:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=RELOAD_TIMEOUT_S) as c:
            r = await c.post(url, json=body)
        return r.status_code == 200
    except Exception:  # noqa: BLE001 - a failed reload is a failed row, not a crash
        return False


class RunnerRecover:
    def __init__(self, pidfile: str, base_url: str, model: str, num_ctx: int | None, *,
                 run=None, kill=None, reload=None, clock=None, launchd_label: str = "", uid: int | None = None) -> None:
        self.pidfile = pidfile
        self.launchd_label = "" if pidfile else launchd_label   # a pidfile path wins
        self._uid = os.getuid() if uid is None else uid
        self._base = base_url   # str, or a callable resolved at recovery time
        self.model = model.removeprefix("ollama/")
        self.num_ctx = num_ctx
        self._run = run or _run
        self._kill = kill or os.kill
        self._reload = reload or _reload
        self.clock = clock or time.monotonic
        self.starts: list[float] = []

    async def _snapshot(self, cp: str) -> tuple[str, str] | None:
        out = (await self._run(["ps", "-o", "ppid=,command=", "-p", cp])).strip()
        parts = out.split(None, 1)
        return (parts[0], parts[1]) if len(parts) == 2 else None

    @staticmethod
    def _row(status: str, reason: str, t0: float, clock, **extra) -> dict:
        return {"recycle": status, "runner_recover": status, "reason": reason, "exit_code": None,
                "duration_s": round(max(0.0, clock() - t0), 3), **extra}

    async def __call__(self) -> dict:
        t0 = self.clock()
        base = (self._base() if callable(self._base) else self._base).rstrip("/")
        port = urlparse(base).port or 11434
        self.starts = [t for t in self.starts if t0 - t < HOUR_S]
        if len(self.starts) >= MAX_PER_HOUR:
            return self._row("skipped", "hourly_cap", t0, self.clock, alarm=True)
        if self.launchd_label:
            # Read at repair time: the job may have restarted since the proxy started.
            out = await self._run(["launchctl", "print", f"gui/{self._uid}/{self.launchd_label}"])
            m = re.search(r"^\s*pid = (\d+)\s*$", out, re.M)
            pid = int(m.group(1)) if m else 0
            if pid <= 1:
                return self._row("skipped", "launchd_pid_missing", t0, self.clock)
        else:
            try:
                pid = int(open(self.pidfile).read().split()[0])
            except (OSError, ValueError, IndexError):
                return self._row("skipped", "pidfile_missing_or_invalid", t0, self.clock)
            if pid <= 1:
                return self._row("skipped", "pidfile_missing_or_invalid", t0, self.clock)
        listeners = {int(m) for m in re.findall(
            r"^p(\d+)$", await self._run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"]), re.M)}
        if listeners != {pid}:
            return self._row("skipped", "listener_not_pidfile_pid", t0, self.clock)
        children: dict[int, tuple[str, str]] = {}
        for cp in re.findall(r"\d+", await self._run(["pgrep", "-P", str(pid)])):
            snap = await self._snapshot(cp)
            if snap and snap[0] == str(pid) and _is_runner_cmd(snap[1]):
                children[int(cp)] = snap
        if not children:
            return self._row("skipped", "no_runner_child", t0, self.clock)
        if not self.model or not self.num_ctx:   # S5: decided before any signal is sent
            return self._row("skipped", "no_model", t0, self.clock)
        self.starts.append(t0)   # counts only attempts that reach the kill
        try:
            for cp, snap in children.items():
                if await self._snapshot(str(cp)) != snap:   # S2: ppid or command changed since the scan
                    return self._row("skipped", "child_changed", t0, self.clock)
                self._kill(cp, signal.SIGTERM)
        except OSError:
            return self._row("failed", "kill_failed", t0, self.clock)
        body = {"model": self.model, "prompt": "", "keep_alive": -1}
        if self.num_ctx:
            body["options"] = {"num_ctx": self.num_ctx}
        ok = await self._reload(f"{base}/api/generate", body)
        return self._row("ok" if ok else "failed", "reloaded" if ok else "reload_failed", t0, self.clock)
