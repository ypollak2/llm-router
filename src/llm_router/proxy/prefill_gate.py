"""Cache-aware admission (flag ``LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS``): refuse a local step that would re-prefill
too much of its prompt.

WHY. Measured 2026-12-06 on the live runner log (``local-ollama.err.log``): the local model runs on Ollama's MLX engine
with parallel=1 and ONE prefix cache, prefilling about 700-800 tokens/s. Steps are 56-108k tokens, of which the
system+tools prefix (~24k) is shared by every conversation. When two conversations alternate, each switch re-prefills
60-87k tokens (``prefix_cache.go ... msg="cache hit" total=108483 matched=23908 left=84575``): 80-115 s per step,
queue timeouts and budget fallbacks. The same conversation again leaves ~160 tokens: 1-3 s.

MODEL OF THE CACHE. The proxy remembers the fingerprints of the last ``LLM_ROUTER_LOCAL_PREFILL_LRU`` (default 2)
requests it SERVED: one hash per unit (system text without the varying billing line, tools, each message;
``cache_control`` ignored) plus the cumulative token estimate. A new step's uncached tokens = its total estimate minus
the largest estimated common prefix with any remembered request. Over the threshold: the step goes to Claude with reason
``cache_miss_prefill`` and no pin (a later step of the same conversation may be cheap once it is cached).

NOT A FAILURE, NOT A DEADLOCK. Unknown is not cold: with nothing served in the last ``FRESH_S`` seconds (proxy just
started, or the runner idle) nobody else owns the cache, so the step is admitted; otherwise a refused conversation
could never be served and never populate the model. Estimates only (tokens/4-ish); per-process state; fails open.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import OrderedDict

REASON_CACHE_MISS_PREFILL = "cache_miss_prefill"
#: Default threshold for a model flagged slow-prefill in SLOW_PREFILL. Owner decision 2026-12-06.
SLOW_PREFILL_DEFAULT_TOKENS = 15000
DEFAULT_LRU = 2
#: A remembered request older than this no longer counts as a competing cache owner (seconds).
FRESH_S = 180.0

#: Models whose prefill is slow enough that a cold prompt cannot be served inside the step budget. Bare name with
#: tag; matched with warm.model_matches after dropping a provider prefix.
#: qwen4:latest: ~700-800 prompt tokens/s on Ollama's MLX engine, parallel=1, prefix cache (measured 2026-12-06 from
#: the live runner log ~/.llm-router/logs/local-ollama.err.log, steps of 56-108k tokens re-prefilling 60-87k).
SLOW_PREFILL: frozenset[str] = frozenset({"qwen4:latest"})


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


def _strip_cache_control(obj):
    if isinstance(obj, dict):
        return {k: _strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [_strip_cache_control(v) for v in obj]
    return obj


def fingerprint(body: dict) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """(unit hashes, cumulative token estimates) of an Anthropic request body: system, tools, each message."""
    from llm_router.local_context_guard import estimate_payload_tokens
    from llm_router.proxy.history_layout import _system_text

    units = [_system_text(body.get("system")), _strip_cache_control(body.get("tools") or [])]
    units += [_strip_cache_control(m) for m in body.get("messages") or []]
    hashes, cum, total = [], [], 0
    for u in units:
        raw = json.dumps(u, sort_keys=True, separators=(",", ":"), default=str)
        hashes.append(hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16])
        total += estimate_payload_tokens({"u": u})
        cum.append(total)
    return tuple(hashes), tuple(cum)


class PrefillCache:
    """The last few served requests' fingerprints (LRU). Thread-safe, per process."""

    def __init__(self, size: int | None = None) -> None:
        self._size = size
        self._entries: OrderedDict[int, tuple[tuple[str, ...], tuple[int, ...], float]] = OrderedDict()
        self._seq = 0
        self._lock = threading.Lock()

    def size(self) -> int:
        return max(1, self._size if self._size is not None else _int(os.environ.get("LLM_ROUTER_LOCAL_PREFILL_LRU"), DEFAULT_LRU))

    def uncached_tokens(self, fp, now: float | None = None) -> tuple[int, bool]:
        """(estimated tokens the runner would prefill, whether any fresh entry exists). With no fresh entry the
        full estimate is returned and the flag is False: the caller treats that as unknown, not cold."""
        hashes, cum = fp
        total = cum[-1] if cum else 0
        t = time.monotonic() if now is None else now
        best, fresh = 0, False
        with self._lock:
            entries = list(self._entries.values())
        for h, c, ts in entries:
            if t - ts > FRESH_S:
                continue
            fresh = True
            k = 0
            for a, b in zip(h, hashes):
                if a != b:
                    break
                k += 1
            if k:
                best = max(best, c[k - 1])
        return max(0, total - best), fresh

    def note_served(self, fp, now: float | None = None) -> None:
        """Remember a served request; an older entry that is a prefix of it (same conversation) is replaced."""
        hashes, cum = fp
        if not hashes:
            return
        t = time.monotonic() if now is None else now
        with self._lock:
            for key, (h, _c, _ts) in list(self._entries.items()):
                if len(h) <= len(hashes) and hashes[:len(h)] == h:
                    del self._entries[key]
            self._seq += 1
            self._entries[self._seq] = (hashes, cum, t)
            while len(self._entries) > self.size():
                self._entries.popitem(last=False)


def admit(cache: PrefillCache, body: dict, model) -> tuple[bool, dict | None, tuple | None]:
    """(admit, ledger fields or None when the gate is off/failed, fingerprint to record once served)."""
    try:
        limit = max_prefill_tokens(model)
        if limit <= 0:
            return True, None, None
        fp = fingerprint(body)
        est, fresh = cache.uncached_tokens(fp)
        fields = {"prefill_est": est, "prefill_max": limit, "prefill_total_est": fp[1][-1] if fp[1] else 0}
        return (not fresh or est <= limit), fields, fp
    except Exception:  # noqa: BLE001 - a gate that cannot measure admits (today's behaviour)
        return True, None, None
