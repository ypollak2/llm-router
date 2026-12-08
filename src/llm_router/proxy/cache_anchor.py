"""Cache anchor (``LLM_ROUTER_CACHE_ANCHOR``, default off): after local steps, put a ``cache_control`` breakpoint
back on the block where the last Claude-served request of the conversation ended.

Why: Anthropic's prompt-cache lookup reaches only ~20 content blocks back from a breakpoint. Claude Code marks
the LAST block of each request, so after a local run that added more blocks than that, the next Claude call finds
no earlier cache entry and re-writes the whole conversation (2026-12-06 ledger estimate: 73 runs credited $1.56,
toll $3.06; proxy/ledger.py ``_net_avoided_detail``). The block cap (``LLM_ROUTER_LOCAL_MAX_BLOCKS``) fixed the hit
rate but cost quality (coord/realsave/RECOMPUTE-CAP2-20261126.md, AB_HARM), so this lever keeps the run and moves
the cache read instead: a breakpoint on the old boundary reads the entry the previous Claude call wrote there.

Rules (all must hold, else the body is forwarded unchanged and the reason is logged):
- the conversation (``cache_cost.conversation_key``) had a local step since its last Claude call ON THIS MODEL
  (the cache is per model; marks are kept per conversation and model);
- the remembered prefix (tools, system, messages[:n], ``cache_control`` removed) hashes the same in this request;
- the request has more than n messages and the boundary block can carry a marker (a list block, not thinking,
  not an empty text);
- fewer than 4 breakpoints in the request; with 4, one message-level marker that sits BEFORE the boundary is
  moved to it (its prefix is a prefix of the anchor's), never a tools/system marker; otherwise skip.
The new marker copies the nearest later message marker (same ``ttl``), so TTL order (longer first) stays valid.
State is in memory, bounded, keys and hashes only (no text).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from dataclasses import dataclass

ENV = "LLM_ROUTER_CACHE_ANCHOR"
ROW_KEY = "cache_anchor"
MAX_BREAKPOINTS = 4
_MAX_STATES = 4096

APPLIED = "applied"
APPLIED_MOVED = "applied_moved_oldest"
R_NO_MARK = "no_mark"
R_MODEL_CHANGED = "model_changed"
R_PREFIX_CHANGED = "prefix_changed"
R_NOT_EXTENDED = "not_extended"
R_ALREADY_MARKED = "already_marked"
R_UNMARKABLE = "unmarkable_block"
R_LIMIT = "breakpoint_limit"
R_ERROR = "error"
R_UPSTREAM_400 = "upstream_400"

_UNMARKABLE_TYPES = frozenset({"thinking", "redacted_thinking"})


def enabled() -> bool:
    """Read per request, so the flag needs no restart of the proxy process."""
    return os.environ.get("LLM_ROUTER_CACHE_ANCHOR", "").strip().lower() in ("1", "on", "true", "yes")


def _plain(node):
    if isinstance(node, dict):
        return {k: _plain(v) for k, v in node.items() if k != "cache_control"}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    return node


def _feed(h, part) -> None:
    h.update(json.dumps(_plain(part), sort_keys=True, separators=(",", ":"), default=str).encode())
    h.update(b"\x1e")


def digests(body: dict, at: int | None) -> tuple[str | None, str]:
    """(hash of tools+system+messages[:at], hash of tools+system+all messages), in one pass. Markers removed."""
    msgs = body.get("messages") or []
    h = hashlib.sha256()
    _feed(h, body.get("tools"))
    _feed(h, body.get("system"))
    prefix = h.hexdigest() if at == 0 else None
    for i, m in enumerate(msgs):
        _feed(h, m)
        if at is not None and i + 1 == at:
            prefix = h.hexdigest()
    return prefix, h.hexdigest()


def _markers(body: dict) -> list[tuple[str, int, int]]:
    """Every ``cache_control`` in request order: (where, message index or -1, block index or -1)."""
    out: list[tuple[str, int, int]] = []
    if isinstance(body.get("cache_control"), dict):
        out.append(("top", -1, -1))
    for j, t in enumerate(body.get("tools") or []):
        if isinstance(t, dict) and "cache_control" in t:
            out.append(("tools", -1, j))
    system = body.get("system")
    if isinstance(system, list):
        for j, b in enumerate(system):
            if isinstance(b, dict) and "cache_control" in b:
                out.append(("system", -1, j))
    for i, m in enumerate(body.get("messages") or []):
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for j, b in enumerate(c):
                if isinstance(b, dict) and "cache_control" in b:
                    out.append(("messages", i, j))
                inner = b.get("content") if isinstance(b, dict) and b.get("type") == "tool_result" else None
                if isinstance(inner, list):  # a marker inside a tool_result counts toward the limit; never moved
                    out.extend(("nested", i, j) for x in inner if isinstance(x, dict) and "cache_control" in x)
    return out


def _n_blocks(messages: list) -> int:
    n = 0
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        n += len(c) if isinstance(c, list) else 1
    return n


@dataclass(frozen=True)
class Mark:
    n_messages: int
    digest: str


@dataclass
class Plan:
    """What ``decide`` returned. ``body`` is the anchored copy (None = send unchanged); ``mark`` is what
    ``commit`` stores once the call succeeded; ``fields`` goes on the ledger row (None = not a candidate)."""
    body: dict | None
    mark: Mark
    fields: dict | None


class Tracker:
    """Per (conversation key, model): the end of the last Claude-served request and whether local steps followed."""

    def __init__(self, max_states: int = _MAX_STATES):
        self._marks: OrderedDict[tuple[str, str], tuple[Mark, bool]] = OrderedDict()
        self.max_states = max_states

    def _put(self, k, v) -> None:
        self._marks[k] = v
        self._marks.move_to_end(k)
        while len(self._marks) > self.max_states:
            self._marks.popitem(last=False)

    def note_local(self, key: str | None) -> None:
        """A step of this conversation was served locally: every model's mark now has blocks after it."""
        if not key:
            return
        for k in [k for k in self._marks if k[0] == key]:
            self._marks[k] = (self._marks[k][0], True)

    def forget(self, key: str | None, model) -> None:
        self._marks.pop((key, model), None)

    def commit(self, key: str | None, model, mark: Mark) -> None:
        """The Claude call ended with a 200: its full prefix is the new boundary, with no local step after it. A call
        on this model (e.g. a Haiku-served step) also adds blocks after every OTHER model's mark of the conversation,
        so those count as having steps since their mark, like a local step (review finding 2)."""
        if key and isinstance(model, str):
            self.note_local(key)
            self._put((key, model), (mark, False))

    def lookup(self, key: str | None, model) -> tuple[tuple[Mark, bool] | None, bool]:
        """On the event loop (the dict is not shared with worker threads): this model's (mark, local since),
        and whether any OTHER model of the conversation has local steps since its mark."""
        if not key:
            return None, False
        entry = self._marks.get((key, model)) if isinstance(model, str) else None
        other = entry is None and any(k[0] == key and v[1] for k, v in self._marks.items())
        return entry, other


def decide(snapshot: tuple[tuple[Mark, bool] | None, bool], body: dict) -> Plan:
    """Pure (safe in a worker thread): hash the request once and decide whether to anchor it."""
    entry, other_pending = snapshot
    msgs = body.get("messages") or []
    if entry is None or not entry[1]:
        _, full = digests(body, None)
        # local steps followed a call on another model only: nothing cached on this model to anchor to
        fields = {"applied": False, "reason": R_MODEL_CHANGED} if entry is None and other_pending else None
        return Plan(None, Mark(len(msgs), full), fields)
    mark = entry[0]
    n = mark.n_messages
    prefix, full = digests(body, n if n <= len(msgs) else None)
    new_mark = Mark(len(msgs), full)
    fields: dict = {"applied": False, "reason": None, "at_msg": n - 1}
    markers = _markers(body)
    fields["breakpoints"] = len(markers)
    if prefix != mark.digest:
        fields["reason"] = R_PREFIX_CHANGED
        return Plan(None, new_mark, fields)
    if len(msgs) <= n or n < 1:
        fields["reason"] = R_NOT_EXTENDED
        return Plan(None, new_mark, fields)
    fields["blocks_after"] = _n_blocks(msgs[n:])
    content = msgs[n - 1].get("content") if isinstance(msgs[n - 1], dict) else None
    last = content[-1] if isinstance(content, list) and content else None
    if (not isinstance(last, dict) or last.get("type") in _UNMARKABLE_TYPES
            or (last.get("type") == "text" and not last.get("text"))):
        fields["reason"] = R_UNMARKABLE
        return Plan(None, new_mark, fields)
    if "cache_control" in last:
        fields["reason"] = R_ALREADY_MARKED
        return Plan(None, new_mark, fields)
    drop = None
    if len(markers) >= MAX_BREAKPOINTS:
        earlier = [(i, j) for where, i, j in markers if where == "messages" and i < n - 1]
        if len(markers) > MAX_BREAKPOINTS or not earlier:
            fields["reason"] = R_LIMIT
            return Plan(None, new_mark, fields)
        drop = earlier[0]
    later = [(i, j) for where, i, j in markers if where == "messages" and i >= n - 1]
    cc = {"type": "ephemeral"}
    if later:
        src = msgs[later[0][0]]["content"][later[0][1]].get("cache_control")
        if isinstance(src, dict):
            cc = dict(src)
    new_msgs = list(msgs)
    if drop is not None:
        di, dj = drop
        dc = list(new_msgs[di]["content"])
        dc[dj] = {k: v for k, v in dc[dj].items() if k != "cache_control"}
        new_msgs[di] = dict(new_msgs[di], content=dc)
    bc = list(new_msgs[n - 1]["content"])
    bc[-1] = dict(bc[-1], cache_control=cc)
    new_msgs[n - 1] = dict(new_msgs[n - 1], content=bc)
    fields.update(applied=True, reason=APPLIED_MOVED if drop is not None else APPLIED)
    return Plan(dict(body, messages=new_msgs), new_mark, fields)
