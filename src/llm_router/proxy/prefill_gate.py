"""Cache-aware admission (flag ``LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS``): refuse a local step that would re-prefill
too much of its prompt.

WHY. The local runner (Ollama on its MLX engine, parallel=1) holds ONE prefix cache. When two conversations alternate,
each switch re-prefills most of the prompt, which at the runner's prefill speed outlasts the step budget and ends in
queue timeouts and budget fallbacks; a step that continues the resident conversation prefills only its new tail.
(Observed in the live runner log ``~/.llm-router/logs/local-ollama.err.log``, ``prefix_cache.go ... cache hit``
lines, 2026-12-06.)

MODEL OF THE CACHE. The runner holds the prompt of the last request dispatched to it. This module keeps its
fingerprint per runner URL: a head unit (model and the options that force a reload, so a model or window switch reads
as fully uncached), then one hash per prompt unit of the payload dispatched to ``/api/chat`` (tools, then each message; after
trim, context injection and translation, nothing normalised away) with cumulative token estimates. Fields that do
not affect the prefix, such as the ``format`` that ``constrain.with_edit_format`` adds, are not part of it. A step's uncached
tokens = its estimate minus the estimate of the longest common prefix of units with the resident fingerprint. EVERY
prompt the backend sends (steps, warm-up, health probe) sets the resident fingerprint at dispatch, whatever its
outcome: the runner loaded that prefix either way.

WHERE. ``OllamaBackend.complete`` calls ``RunnerState.dispatch`` after it holds the local queue slot (if the queue is
on) and before the HTTP call. The check and the resident update are one synchronous step, so concurrent steps are
serialised by it: the second is judged against what the first just made resident. Over the threshold the slot is
released and ``PrefillRefused`` is raised; the proxy falls back to Claude with reason ``cache_miss_prefill``, no pin.
A refusal changes nothing resident and does not count as runner work.

STARVATION RULE. A cold prompt is admitted when the runner is idle: no other request of this process in flight or
queued and, once the runner has done any work, the last dispatched request finished at least ``IDLE_S`` seconds ago.
With no resident prefix yet (startup) only the first condition applies. Refusals never move the idle clock. Cost: one
long prefill on an idle runner.

A forced local step (``local:`` prefix) that the gate refuses goes to Claude like any other refused step.
The edit protocol's own prompt, the health probe and the warm-up are recorded as resident too (never refused).

KNOWN LIMITS. Estimates only (character based), per process. Other processes that call the same runner (the MCP
router, prompt hooks using LLM_ROUTER_DECISION_MODEL) can evict the prefix without the proxy seeing it.
The startup preflight ``/api/chat`` (server.py) is not recorded; harmless, the resident prefix is None at boot.
MR-summary map calls (server.py, only with PROXY_MR) run at interactive priority and can be refused; ``PrefillRefused``
then lands in the summarizer's ``except Exception``, which falls back to Claude.
The resident fingerprint is the prompt only: the runner also caches its own reply, so the next step's estimate is
overstated by about one reply. That errs toward refusing.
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
#: qwen4:latest: Ollama MLX engine, parallel=1, one prefix cache; long steps re-prefilled most of the prompt on a
#: conversation switch (live runner log ~/.llm-router/logs/local-ollama.err.log, 2026-12-06; owner decision).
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


#: Request options that make the runner reload or re-allocate (a change reads as a fully uncached prompt).
_RELOAD_OPTIONS = ("num_ctx", "num_gpu", "num_thread", "num_batch", "use_mmap")


def fingerprint_payload(payload: dict, estimate: bool = True) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """(unit hashes, cumulative token estimates) of the exact Ollama ``/api/chat`` payload: tools, then each message."""
    from llm_router.local_context_guard import estimate_payload_tokens

    opts = payload.get("options") or {}
    head = {"model": payload.get("model"), **{k: opts.get(k) for k in _RELOAD_OPTIONS}}
    units = [head, payload.get("tools") or []] + list(payload.get("messages") or [])
    hashes, cum, total = [], [], 0
    for i, u in enumerate(units):
        raw = json.dumps(u, sort_keys=True, separators=(",", ":"), default=str)
        hashes.append(hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16])
        if i and estimate:  # the head costs no prompt tokens; with admission off only the hashes are needed
            total += estimate_payload_tokens({"u": u})
        cum.append(total)
    return tuple(hashes), tuple(cum)


class Ticket:
    """One request's stay in flight; ``dispatched`` once it really reached the runner."""

    __slots__ = ("dispatched",)

    def __init__(self) -> None:
        self.dispatched = False


class RunnerState:
    """What this process knows about one runner: the resident prefix, requests in flight, when it last did work."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.resident: tuple[tuple[str, ...], tuple[int, ...]] | None = None
        self.inflight = 0
        self.last_done: float | None = None

    def enter(self) -> Ticket:
        with self._lock:
            self.inflight += 1
        return Ticket()

    def exit(self, ticket: Ticket, now: float | None = None) -> None:
        """Leave flight. Only a request that was dispatched moves the idle clock: a refusal did no work."""
        with self._lock:
            self.inflight = max(0, self.inflight - 1)
            if ticket.dispatched:
                self.last_done = time.monotonic() if now is None else now

    def dispatch(self, ticket: Ticket, payload: dict, limit: int, *, refuse: bool = True,
                 now: float | None = None) -> dict | None:
        """Called by an entered request that holds the slot, just before it sends. Sets the resident prefix to this
        request's whatever ``limit`` is: the runner holds that prefix even when admission is off for this model
        (another model's request evicts a flagged model's prefix unseen otherwise). Returns ledger fields (None when
        ``limit`` is 0). With ``refuse`` False (warm-up, probe) or ``limit`` 0 it only records. Raises PrefillRefused, leaving the resident prefix and the
        idle clock untouched, when the uncached part exceeds ``limit`` and the runner is not idle."""
        fp = fingerprint_payload(payload, estimate=limit > 0)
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
                best = fp[1][k - 1] if k else 0   # the matched units are identical: this request's own estimate
            total = fp[1][-1] if fp[1] else 0
            est = max(0, total - best)
            quiet = self.inflight <= 1
            idle = quiet and (res is None or self.last_done is None or t - self.last_done >= IDLE_S)
            fields = {"prefill_est": est, "prefill_max": limit, "prefill_total_est": total}
            if limit > 0 and refuse and est > limit and not idle:
                raise PrefillRefused(fields)
            self.resident = fp
            ticket.dispatched = True
            return fields if limit > 0 else None


_RUNNERS: dict[str, RunnerState] = {}
_RUNNERS_LOCK = threading.Lock()


def runner(base_url: str) -> RunnerState:
    """The state of one runner, keyed like the local queue keys it (``local_gate.canonical_url``), so every alias of
    the same server shares one resident prefix and one in-flight count."""
    from llm_router.toolkit.local_gate import canonical_url

    try:
        key = canonical_url(base_url)
    except Exception:  # noqa: BLE001 - an unparsable URL keeps its own raw key
        key = base_url
    with _RUNNERS_LOCK:
        st = _RUNNERS.get(key)
        if st is None:
            st = _RUNNERS[key] = RunnerState()
        return st
