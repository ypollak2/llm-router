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
        self.sampling = False
        self.samples: list = []
        self.marks: list = []
        gc.callbacks.append(self._gc)
        threading.Thread(target=self._heartbeat, name="i4-diag-heartbeat", daemon=True).start()
        threading.Thread(target=self._sampler, name="i4-diag-sampler", daemon=True).start()

    def _sampler(self) -> None:
        """Every 4 ms while a shadow test runs: where every other thread is (6 innermost frames)."""
        me = threading.get_ident()
        while not self.stop.wait(0.004):
            if not self.sampling:
                continue
            now = time.monotonic()
            names = {t.ident: t.name for t in threading.enumerate()}
            snap = {}
            for tid, frame in sys._current_frames().items():
                name = names.get(tid, str(tid))
                if tid == me or name == "i4-diag-heartbeat":
                    continue
                stack = []
                while frame is not None and len(stack) < 6:
                    code = frame.f_code
                    stack.append(f"{os.path.basename(code.co_filename)}:{frame.f_lineno}:{code.co_name}")
                    frame = frame.f_back
                snap[name] = tuple(stack)
            self.samples.append((now, snap))

    def _runs(self, t0: float) -> list:
        """Per thread: consecutive identical stacks merged; runs of 12 ms or more, in ms from ``t0``."""
        out = []
        cur: dict = {}
        for now, snap in self.samples:
            for name, stack in snap.items():
                c = cur.get(name)
                if c is not None and c[2] == stack:
                    c[1] = now
                else:
                    if c is not None and c[1] - c[0] >= 0.012:
                        out.append([name, round((c[0] - t0) * 1000), round((c[1] - t0) * 1000), list(c[2])])
                    cur[name] = [now, now, stack]
        for name, c in cur.items():
            if c[1] - c[0] >= 0.012:
                out.append([name, round((c[0] - t0) * 1000), round((c[1] - t0) * 1000), list(c[2])])
        return sorted(out, key=lambda r: r[1])

    def _patch(self) -> list:
        """Timestamps of the steps of a shadow test, taken where the real test passes (nothing else changes)."""
        from llm_router.proxy import local_mode, local_shadow
        from llm_router.proxy import server as ps
        from tests import test_proxy_local_shadow as T

        undo = []

        def wrap(owner, attr, label, is_async=False):
            real = getattr(owner, attr)
            if is_async:
                async def spy(*a, **k):
                    self.marks.append((label + ":in", time.monotonic(), threading.current_thread().name))
                    try:
                        return await real(*a, **k)
                    finally:
                        self.marks.append((label + ":out", time.monotonic(), threading.current_thread().name))
            else:
                def spy(*a, **k):
                    self.marks.append((label + ":in", time.monotonic(), threading.current_thread().name))
                    try:
                        return real(*a, **k)
                    finally:
                        self.marks.append((label + ":out", time.monotonic(), threading.current_thread().name))
            setattr(owner, attr, spy)
            undo.append((owner, attr, real))

        wrap(local_shadow.ShadowRunner, "submit", "submit")
        wrap(local_shadow, "write_record", "write_record")
        wrap(local_mode, "has_media", "has_media")
        wrap(local_mode, "over_prompt_cap", "over_prompt_cap")
        wrap(ps, "to_ollama", "to_ollama")
        wrap(T.Upstream, "__call__", "upstream", is_async=True)
        wrap(T.Backend, "complete", "backend", is_async=True)
        wrap(T, "_post", "post", is_async=True)
        return undo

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
        deep = "test_proxy_local_shadow.py" in item.nodeid
        undo: list = []
        if deep:
            self.samples, self.marks = [], []
            try:
                undo = self._patch()
            except Exception as exc:  # noqa: BLE001 - a diagnostic never fails a test
                state["patch_error"] = repr(exc)
            self.sampling = True
        t0, c0 = time.monotonic(), time.process_time()
        yield
        self.sampling = False
        for owner, attr, real in undo:
            setattr(owner, attr, real)
        if deep:
            state["marks"] = [[label, round((t - t0) * 1000, 1), thread] for label, t, thread in self.marks]
            state["runs"] = self._runs(t0)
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
