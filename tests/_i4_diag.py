"""TEMPORARY diagnostic for SHADOW-TIMING-1. Removed by the next commit on this branch.

``tests/test_proxy_local_shadow.py::test_local_runs_in_parallel_with_claude_not_after_it`` fails in the
serial ``timing (3.13)`` job with 0.2 to 0.8 s between two points that are 2 ms apart on a developer
machine. This plugin records, for one serial run, what stalled the process:

* every generation-2 garbage collection and every collection longer than 20 ms (test, phase, pause);
* every gap longer than 100 ms seen by a 5 ms heartbeat thread (a stop-the-world pause, a descheduled
  process, or a C call that held the GIL);
* for the tests around the failing one: call time, process CPU time, the largest heartbeat gap, the
  threads alive, the child processes, the collector counters and the size of the oldest generation.

It only runs in the serial timing lane (``-m "timing and ..."``) and prints ``I4DIAG`` lines in the
terminal summary. It changes no verdict.
"""

from __future__ import annotations

import gc
import json
import os
import sys
import threading
import time

import pytest

WATCH = ("test_proxy_local_recovery", "test_proxy_local_shadow", "test_proxy_okf_context")
NOTES: list[dict] = []          # the probe tests in test_proxy_local_shadow_zz_i4diag.py append here


def _children() -> int | None:
    try:
        n = 0
        base = f"/proc/{os.getpid()}/task"
        for tid in os.listdir(base):
            with open(f"{base}/{tid}/children") as fh:
                n += len(fh.read().split())
        return n
    except Exception:  # noqa: BLE001 - not Linux
        return None


class Diag:
    def __init__(self) -> None:
        self.cur = ("", "")
        self.lines: list[dict] = []
        self.g0 = 0.0
        self.gcount = None
        self.maxgap = 0.0
        self.stop = threading.Event()
        self.t_start = time.monotonic()
        gc.callbacks.append(self._gc)
        threading.Thread(target=self._heartbeat, name="i4-diag-heartbeat", daemon=True).start()

    def _gc(self, phase, info) -> None:
        if phase == "start":
            self.g0 = time.monotonic()
            self.gcount = gc.get_count()
            return
        ms = (time.monotonic() - self.g0) * 1000
        if info.get("generation", 0) >= 2 or ms > 20:
            self.lines.append({"k": "gc", "node": self.cur[0], "when": self.cur[1], "gen": info.get("generation"),
                               "ms": round(ms, 1), "count_before": self.gcount,
                               "thread": threading.current_thread().name,
                               "t": round(time.monotonic() - self.t_start, 3)})

    def _heartbeat(self) -> None:
        last = time.monotonic()
        while not self.stop.wait(0.005):
            now = time.monotonic()
            gap = now - last
            if gap > self.maxgap:
                self.maxgap = gap
            if gap > 0.1:
                self.lines.append({"k": "stall", "node": self.cur[0], "when": self.cur[1],
                                   "ms": round(gap * 1000, 1), "t": round(now - self.t_start, 3)})
            last = now

    def pytest_runtest_logstart(self, nodeid, location) -> None:
        self.cur = (nodeid, "setup")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        watched = any(w in item.nodeid for w in WATCH)
        state = {}
        if watched:
            try:
                state = {"threads": sorted(t.name for t in threading.enumerate()), "children": _children(),
                         "gc_count": gc.get_count(), "gen2": len(gc.get_objects(generation=2)),
                         "gc_collections": [s["collections"] for s in gc.get_stats()],
                         "load": [round(x, 2) for x in os.getloadavg()]}
            except Exception as exc:  # noqa: BLE001 - a diagnostic never fails a test
                state = {"state_error": repr(exc)}
        self.cur = (item.nodeid, "call")
        self.maxgap = 0.0
        t0, c0 = time.monotonic(), time.process_time()
        yield
        if watched:
            self.lines.append({"k": "test", "node": item.nodeid, "t": round(t0 - self.t_start, 3),
                               "call_ms": round((time.monotonic() - t0) * 1000, 1),
                               "proc_cpu_ms": round((time.process_time() - c0) * 1000, 1),
                               "max_hb_gap_ms": round(self.maxgap * 1000, 1), **state})
        self.cur = (item.nodeid, "teardown")

    def pytest_runtest_logreport(self, report) -> None:
        if report.when == "call" and report.failed:
            self.lines.append({"k": "failed", "node": report.nodeid, "msg": str(report.longrepr)[-300:]})

    def pytest_terminal_summary(self, terminalreporter) -> None:
        self.stop.set()
        head = {"k": "env", "python": sys.version.split()[0], "gc_threshold": gc.get_threshold(),
                "cpus": os.cpu_count(), "tracked_objects": len(gc.get_objects()),
                "gc_stats": gc.get_stats(), "session_s": round(time.monotonic() - self.t_start, 1)}
        for line in [head, *self.lines, *NOTES]:
            terminalreporter.write_line("I4DIAG " + json.dumps(line, default=str))


def register(config) -> None:
    if str(config.getoption("markexpr", "") or "").strip().startswith("timing"):
        config.pluginmanager.register(Diag(), "i4-diag")
