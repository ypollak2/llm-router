"""Cache-aware admission (flag ``LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS``): refuse a local step that would re-prefill
too much of its prompt.

WHY. On 2026-12-06 the live runner log (``local-ollama.err.log``) showed the local model on Ollama's MLX engine with
parallel=1 and ONE prefix cache. When two conversations alternate, each switch re-prefills most of a 56-108k token
prompt (``prefix_cache.go ... msg="cache hit" total=108483 matched=23908 left=84575``) at a prefill speed far below
the step budget's needs, ending in queue timeouts and budget fallbacks. The same conversation again leaves very few
tokens to prefill.

MODEL OF THE CACHE. The runner holds ONE resident prefix: the prompt of the last request dispatched to it. This module
keeps its fingerprint per runner URL: one hash per unit of the EXACT payload sent to ``/api/chat`` (tools, then each
message; after trim, context injection and translation, nothing normalised away) plus cumulative token estimates. A
step's uncached tokens = its estimate minus the estimate of the longest common prefix of units with the resident one.
The resident fingerprint is set when a request is dispatched, whatever its outcome (served, validation failure,
timeout): the runner loaded that prefix either way.

WHERE. ``OllamaBackend.complete`` calls ``RunnerState.dispatch`` after it holds the local queue slot (if the queue is
on) and before the HTTP call. The check and the resident update are one synchronous step, so concurrent steps are
serialised by it: the second is judged against what the first just made resident. Over the threshold the slot is
released and ``PrefillRefused`` is raised; the proxy falls back to Claude with reason ``cache_miss_prefill``, no pin.
A refusal changes nothing resident.

STARVATION RULE. A cold prompt is admitted when the runner is idle: no other request of this process in flight or
queued, and the last one finished at least ``IDLE_S`` seconds ago (or none yet). Without it a refused conversation
could never start. Cost: one long prefill on an idle runner. Activity of other processes sharing the runner is not
seen. Estimates only; the state is per process.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

REASON_CACHE_MISS_PREFILL = "cache_miss_prefill"
#: Default threshold for a model flagged slow-prefill in SLOW_PREFILL. Owner decision 2026-12-06.
SLOW_PREFILL_DEFAULT_TOKENS = 15000
#: Seconds since the last request finished before the runner counts as idle (and a cold prompt is admitted).
IDLE_S = 180.0

#: Models whose prefill is too slow for a cold long prompt to fit the step budget. Bare name with tag; matched with
#: warm.model_matches after dropping a provider prefix.
#: qwen4:latest: Ollama MLX engine, parallel=1, one prefix cache; steps of 56-108k tokens re-prefilled most of the
#: prompt on a conversation switch (live runner log ~/.llm-router/logs/local-ollama.err.log, 2026-12-06).
SLOW_PREFILL: frozenset[str] = frozenset({"qwen4:latest"})


class PrefillRefused(Exception):
    """The step would re-prefill too much; raised by the backend before any HTTP call. ``fields`` are ledger fields."""

    def __init__(self, fields: dict) -> None:
        super().__init__(f"{REASON_CACHE_MISS_PREFILL}:{fields.get('prefill_est')}>{fields.get('prefill_max')}")
        self.fields = fields


def _int(raw, default: int) -> int:
    try:
        if raw is None or not str(raw).strip():
            return default
        return max(0, int(str(raw).strip()))
    except ValueError:
        return default


def slow_prefill(model) -> bool:
    if not isinstance(model, str):
        return False
    from llm_router.warm import model_matches

    bare = model.split("/", 1)[1] if model.startswith("ollama/") else model
    return any(model_matches(m, bare) for m in SLOW_PREFILL)


def max_prefill_tokens(model=None) -> int:
    """LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS: tokens a step may leave uncached. Explicit 0 or garbage = off; unset = off
    unless ``model`` is flagged slow-prefill (then SLOW_PREFILL_DEFAULT_TOKENS)."""
    raw = os.environ.get("LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS")
    if raw is None or not str(raw).strip():
        return SLOW_PREFILL_DEFAULT_TOKENS if slow_prefill(model) else 0
    return _int(raw, 0)


def fingerprint_payload(payload: dict) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """(unit hashes, cumulative token estimates) of the exact Ollama ``/api/chat`` payload: tools, then each message."""
    from llm_router.local_context_guard import estimate_payload_tokens

    units = [payload.get("tools") or []] + list(payload.get("messages") or [])
    hashes, cum, total = [], [], 0
    for u in units:
        raw = json.dumps(u, sort_keys=True, separators=(",", ":"), default=str)
        hashes.append(hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16])
        total += estimate_payload_tokens({"u": u})
        cum.append(total)
    return tuple(hashes), tuple(cum)


class RunnerState:
    """What this process knows about one runner: the resident prefix, requests in flight, when it last went quiet."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.resident: tuple[tuple[str, ...], tuple[int, ...]] | None = None
        self.inflight = 0
        self.last_done: float | None = None

    def enter(self) -> None:
        with self._lock:
            self.inflight += 1

    def exit(self, now: float | None = None) -> None:
        with self._lock:
            self.inflight = max(0, self.inflight - 1)
            self.last_done = time.monotonic() if now is None else now

    def dispatch(self, payload: dict, limit: int, *, refuse: bool = True, now: float | None = None) -> dict | None:
        """Called by a request that has entered (``enter``) and holds the slot, just before it sends. Sets the
        resident prefix to this request's. Returns ledger fields (None when ``limit`` is 0: nothing is computed or
        recorded). With ``refuse`` False (a background warm-up) it only records. Raises PrefillRefused, leaving the resident prefix untouched, when the uncached part exceeds
        ``limit`` and the runner is not idle."""
        if limit <= 0:
            return None
        fp = fingerprint_payload(payload)
        t = time.monotonic() if now is None else now
        with self._lock:
            res = self.resident
            best = 0
            if res is not None:
                k = 0
                for a, b in zip(res[0], fp[0]):
                    if a != b:
                        break
                    k += 1
                best = res[1][k - 1] if k else 0
            total = fp[1][-1] if fp[1] else 0
            est = max(0, total - best)
            idle = (res is None or (self.inflight <= 1 and (self.last_done is None or t - self.last_done >= IDLE_S)))
            fields = {"prefill_est": est, "prefill_max": limit, "prefill_total_est": total}
            if refuse and est > limit and not idle:
                raise PrefillRefused(fields)
            self.resident = fp
            return fields


_RUNNERS: dict[str, RunnerState] = {}
_RUNNERS_LOCK = threading.Lock()


def runner(base_url: str) -> RunnerState:
    with _RUNNERS_LOCK:
        st = _RUNNERS.get(base_url)
        if st is None:
            st = _RUNNERS[base_url] = RunnerState()
        return st
