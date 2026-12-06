"""C3: run-start cool-down on the local lane after a failed local step (shadow first).

After a local step ends ``budget_exceeded`` or ``local_queue_timeout``, new local RUNS are not started for
``LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S`` seconds (they go straight to Claude, reason ``local_cooldown``). Mid-run
steps are never refused. This is not a step cap. Evidence: coord C-DESIGN C3 backtest, 30d run starts N=971,
cool-down 60 s: precision 0.80, recall 0.51 (in-sample, qwen4:latest era), so it ships in SHADOW mode.

Flags (both read literally, registered in env_registry.py):
  LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S  float seconds; unset / 0 / garbage / negative / nan = off (no behaviour change)
  LLM_ROUTER_LOCAL_FAILFAST_MODE        "enforce" refuses starts in the window; anything else (default) = shadow:
                                        decision unchanged, the ledger row gets cooldown_would_refuse + cooldown_left_s

State is process memory (a restart clears it). Refusals never write the clock, so the window cannot extend itself;
``local_busy`` / ``cache_miss_prefill`` / ``memory_budget`` never open it. Everything fails open.
"""

from __future__ import annotations

import math
import os
import time

REASON_LOCAL_COOLDOWN = "local_cooldown"
OPENING_REASONS = ("budget_exceeded", "local_queue_timeout")


def cooldown_s() -> float:
    raw = os.environ.get("LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S")
    if raw is None:
        return 0.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def enforcing() -> bool:
    return str(os.environ.get("LLM_ROUTER_LOCAL_FAILFAST_MODE", "")).strip().lower() == "enforce"


class LaneCooldown:
    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self._last: float | None = None
        self.opened_by: str | None = None
        self._shadow_runs: dict = {}  # insertion-ordered: oldest evicted first

    def reset(self) -> None:
        self._last = None
        self.opened_by = None
        self._shadow_runs.clear()

    def mark_run(self, key, would_refuse: bool) -> None:
        """Shadow only: remember that this run start WOULD have been refused under enforce, so the steps it
        goes on to serve (which enforce would have sent to Claude) do not re-open the window."""
        self._shadow_runs.pop(key, None)
        if would_refuse:
            self._shadow_runs[key] = True
            while len(self._shadow_runs) > 1024:
                self._shadow_runs.pop(next(iter(self._shadow_runs)))

    def note(self, reason, key=None) -> None:
        """Record the completion of a local step; only the two opening reasons write the clock, and never a
        step of a run shadow mode marked would-refuse (enforce would not have run it)."""
        if reason not in OPENING_REASONS or cooldown_s() <= 0 or (key is not None and key in self._shadow_runs):
            return
        self.opened_by = reason
        try:
            self._last = float(self.clock())
        except Exception:  # noqa: BLE001 - fail open
            self._last = None

    def left_s(self) -> float:
        """Seconds of cool-down remaining (0.0 = closed, off, or any anomaly)."""
        window = cooldown_s()
        if window <= 0 or self._last is None:
            return 0.0
        try:
            elapsed = float(self.clock()) - self._last
        except Exception:  # noqa: BLE001
            return 0.0
        if elapsed < 0 or not math.isfinite(elapsed):  # clock anomaly
            return 0.0
        return max(0.0, window - elapsed)


LANE = LaneCooldown()
