"""Loop guard: stop the proxy from serving the same broken step forever.

Evidence (live trial, 2026-09-28, 3 real ``claude -p`` tasks through the
proxy, golden fixtures c001-c003): one Claude Code session (``ec919061``)
made 62 calls through the proxy, 54 served, with a run of 44 CONSECUTIVE
served replies where the local model (``ollama/qwen3-coder:30b``) kept
re-issuing the same ``Read`` of the same file rather than making progress.
The task still finished — all golden tests passed at the end — but took
195s, and the loop inflated the routed share (63/81 = 77.8%) and the
"est. avoided $2.93" metric (the pre-2026-09-28 formula; see ``ledger``'s
"NET AVOIDED" docstring for why it was replaced) with calls that exist only
because of the loop.
Two healthy sessions in the same trial never exceeded a served run of 6
(``cf5ef91c``: runs of 2, 3, 1; ``d9743217``: runs of 1, 1, 1).

Two guards, both scoped per Claude Code session (``session_id``), both
cleared by ANY non-served step for that session (a real Anthropic call, or a
policy decision to keep the step on Anthropic, is "progress" and breaks the
streak):

``LLM_ROUTER_PROXY_LOOP_MAX_CONSECUTIVE`` (default 8)
    Caps served-in-a-row for a session before the *next* eligible step is
    forced to Anthropic without even trying the backend, whether or not
    anything repeats. Set above the largest healthy consecutive-served run
    observed in the evidence (6) with margin, and far below the runaway run
    (44) this guard exists to cut short.

``LLM_ROUTER_PROXY_LOOP_REPEAT_WINDOW`` (default 3)
    How many of the session's most recently served tool calls (name + input,
    exact match) a new served tool call is checked against before it is
    allowed to serve. The runaway session repeated the identical ``Read`` on
    the very next step, so even the smallest useful window (the immediately
    prior step) would have caught it on step 2 of the run; 3 adds a small
    margin for a call that repeats with one different step in between,
    without over-triggering on legitimately revisiting a file two turns
    apart. ``0`` disables the repeat check.

Both guards are in-memory only, scoped to one proxy process, keyed by
``session_id``. A session's state is dropped once its streak breaks, so
memory does not grow with the number of sessions the proxy has ever seen —
only with the sessions currently mid-streak.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict, deque
from dataclasses import dataclass, field

REASON_LOOP_GUARD = "loop_guard"
# Hand-off to Claude because a further local step would push the content blocks added since the last Claude
# call past LLM_ROUTER_LOCAL_MAX_BLOCKS (see BlockCap). Not a failure: it never pins the session to Claude.
REASON_CACHE_BLOCK_CAP = "cache_block_cap"
# Hand-off to Claude because a MAIN-thread local run reached LLM_ROUTER_LOCAL_MAIN_MAX_STEPS consecutive local
# steps (see local_main_max_steps). Not a failure: it never pins the session to Claude.
REASON_MAIN_STEP_CAP = "main_step_cap"
# Refusal to START a local run because the request carries fewer than LLM_ROUTER_LOCAL_MIN_MSGS messages (see
# local_min_msgs). Not a failure: it never pins the session to Claude.
REASON_MIN_MSGS = "min_msgs"
# Refusal to START a local run because the requested model matches LLM_ROUTER_LOCAL_SKIP_MODELS. Never pins.
REASON_MODEL_SKIP = "model_skip"
# Which trigger tripped; the proxy reads this structured value (row["loop_guard_trigger"]), never the detail string.
TRIGGER_CAP = "cap"
TRIGGER_REPEAT = "repeat"
# Flag-on only: a second cap trip whose window mostly re-issued the previous window's calls is a loop.
TRIGGER_CAP_CYCLE = "cap_cycle"
# Share of the new window's tool signatures that must also be in the union of the last CYCLE_WINDOWS cap
# windows for "cap_cycle", and the fewest signatures a window needs to be judged (loops of 3 or fewer
# calls are the repeat check's job). A false positive falls back to today's pin.
CYCLE_OVERLAP = 0.5
CYCLE_WINDOWS = 3
CYCLE_MIN_SIGS = 3
DEFAULT_MAX_CONSECUTIVE = 8
DEFAULT_REPEAT_WINDOW = 3


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return int(raw)


def _tool_signatures(message: dict) -> list[str]:
    """One signature per ``tool_use`` block: name + canonical JSON of its
    input. Text/thinking blocks carry no repeatable "step" and are ignored."""
    sigs = []
    for block in message.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            try:
                canon = json.dumps(block.get("input"), sort_keys=True, default=str)
            except (TypeError, ValueError):
                canon = str(block.get("input"))
            sigs.append(f"{block.get('name')}:{canon}")
    return sigs


def _sig_hash(sig: str) -> str:
    return hashlib.sha256(sig.encode("utf-8", "replace")).hexdigest()[:10]


@dataclass
class _SessionState:
    consecutive_served: int = 0
    recent_tool_sigs: deque = field(default_factory=deque)
    # sha256[:10] of each tool signature served since the last reset; filled only when cycle tracking is on
    window_sigs: deque = field(default_factory=deque)


class LoopGuard:
    """Per-process, per-session loop tracking. One instance per proxy app."""

    def __init__(self, max_consecutive: int | None = None, repeat_window: int | None = None,
                 max_states: int | None = None):
        self.max_consecutive = (_env_int("LLM_ROUTER_PROXY_LOOP_MAX_CONSECUTIVE", DEFAULT_MAX_CONSECUTIVE)
                                 if max_consecutive is None else max_consecutive)
        self.repeat_window = (_env_int("LLM_ROUTER_PROXY_LOOP_REPEAT_WINDOW", DEFAULT_REPEAT_WINDOW)
                               if repeat_window is None else repeat_window)
        self.max_states = max_states
        self._sessions: dict[str, _SessionState] = OrderedDict()
        # hashes of the tool signatures of the last CYCLE_WINDOWS cap windows (flag on only)
        self._prev_window: dict[str, deque] = OrderedDict()

    def _state(self, session_id: str) -> _SessionState:
        st = self._sessions.get(session_id)
        if st is None:
            st = _SessionState(recent_tool_sigs=deque(maxlen=max(self.repeat_window, 1)))
            self._sessions[session_id] = st
        if self.max_states is not None:
            self._sessions.move_to_end(session_id)
        self._bound(self._sessions)
        return st

    def _bound(self, states) -> None:
        if self.max_states is not None:
            while len(states) > self.max_states:
                states.popitem(last=False)

    def exhausted(self, session_id: str | None) -> str | None:
        """A fallback detail string when this session already hit the
        consecutive-served cap (the caller must not even try the backend),
        else ``None``."""
        if not session_id or self.max_consecutive <= 0:
            return None
        n = self._sessions.get(session_id).consecutive_served if session_id in self._sessions else 0
        if n >= self.max_consecutive:
            return f"consecutive_served_exceeded:{n}"
        return None

    def served_count(self, session_id: str | None) -> int:
        """Consecutive local steps served in this session's current streak (0 when none)."""
        st = self._sessions.get(session_id) if session_id else None
        return st.consecutive_served if st is not None else 0

    def repeat_hit(self, session_id: str | None, message: dict) -> tuple[str, str] | None:
        """``(tool name, sha256[:10] of the repeated signature)`` when this served
        candidate repeats a recent one, else ``None``. The hash makes a repeat
        auditable without writing the call's arguments (user text) anywhere. The
        10-hex sha256 prefix is UNSALTED: a short input (a file path, a brief
        command) can be confirmed by guessing it. It stays in the local ledger."""
        if not session_id or self.repeat_window <= 0:
            return None
        recent = self._sessions[session_id].recent_tool_sigs if session_id in self._sessions else ()
        for sig in _tool_signatures(message):
            if sig in recent:
                return sig.split(":", 1)[0], _sig_hash(sig)
        return None

    def repeat_reason(self, session_id: str | None, message: dict) -> str | None:
        """A fallback detail string naming the tool call this served
        candidate repeats, or ``None`` if it is new (or cannot be checked)."""
        hit = self.repeat_hit(session_id, message)
        return None if hit is None else f"repeat:{hit[0]}"

    def record_served(self, session_id: str | None, message: dict, track_window: bool = False) -> None:
        """The candidate was actually served: extend the streak. ``track_window`` (the
        cap-no-pin flag) also keeps the signature hashes for ``cap_trip``; off, nothing extra is stored."""
        if not session_id:
            return
        st = self._state(session_id)
        st.consecutive_served += 1
        sigs = _tool_signatures(message)
        st.recent_tool_sigs.extend(sigs)
        if track_window:
            if st.window_sigs.maxlen is None:
                st.window_sigs = deque(st.window_sigs, maxlen=max(self.max_consecutive, 1) * 2)
            st.window_sigs.extend(_sig_hash(x) for x in sigs)

    def reset(self, session_id: str | None) -> None:
        """A non-served step for this session: the streak is broken."""
        if session_id:
            self._sessions.pop(session_id, None)
            self._prev_window.pop(session_id, None)

    def cap_trip(self, session_id: str | None) -> str:
        """The cap tripped: end the window like ``reset`` but remember its tool signature
        hashes. Returns ``TRIGGER_CAP_CYCLE`` when at least ``CYCLE_MIN_SIGS`` distinct
        signatures of the window, and at least ``CYCLE_OVERLAP`` of its distinct ones, are in the union of the last
        ``CYCLE_WINDOWS`` cap windows (a loop longer than the repeat window, or alternating
        windows), else ``TRIGGER_CAP``. A text-only window gives no verdict and keeps the history."""
        if not session_id:
            return TRIGGER_CAP
        st = self._sessions.pop(session_id, None)
        cur = list(st.window_sigs) if st else []
        if not cur:
            return TRIGGER_CAP
        hist = self._prev_window.get(session_id)
        if hist and len(cur) >= CYCLE_MIN_SIGS:
            seen = set().union(*hist)
            uniq = set(cur)
            ov = uniq & seen
            # distinct hashes only: one re-run command (e.g. pytest between edits) cannot trip it alone
            if len(ov) >= CYCLE_MIN_SIGS and len(ov) / len(uniq) >= CYCLE_OVERLAP:
                self._prev_window.pop(session_id, None)
                return TRIGGER_CAP_CYCLE
        if hist is None:
            hist = self._prev_window[session_id] = deque(maxlen=CYCLE_WINDOWS)
        hist.append(frozenset(cur))
        if self.max_states is not None:
            self._prev_window.move_to_end(session_id)
        self._bound(self._prev_window)
        return TRIGGER_CAP


def local_max_blocks() -> int:
    """LLM_ROUTER_LOCAL_MAX_BLOCKS: integer, unset/0/garbage = off (today's behaviour). The cap on content blocks
    added to a conversation since the last Claude-served step. Anthropic's prompt-cache prefix lookup reaches only
    ~20 blocks back from the client's breakpoint, so a local run that adds more makes the next Claude call re-write
    the whole conversation (~/.rsi/research/primary-plan/v16/coord/realsave/CACHE-WRITE-RCA-20261125.md: 80% of
    cache-write tokens on 39 post-local Claude rows were redundant). Suggested value 14; not defaulted."""
    try:
        raw = os.environ.get("LLM_ROUTER_LOCAL_MAX_BLOCKS")
        if raw is None or not str(raw).strip():
            return 0
        return max(0, int(raw.strip()))
    except ValueError:
        return 0


def local_main_max_steps() -> int:
    """LLM_ROUTER_LOCAL_MAIN_MAX_STEPS: integer, unset/0/garbage = off (today's behaviour). On the MAIN thread a
    local run is handed back to Claude after this many consecutive local steps (the effective cap is
    min(loop guard cap, N)); sub-agent threads keep the loop guard cap. D-640: coord/design/
    RESEARCH-FABLE-GAPS-QUALITY-20261126.md section C, returns to Claude after 6-8 local steps missed the prompt
    cache 8 of 8 while runs of 5 or fewer hit 15 of 23. Suggested value 5; not defaulted."""
    try:
        raw = os.environ.get("LLM_ROUTER_LOCAL_MAIN_MAX_STEPS")
        if raw is None or not str(raw).strip():
            return 0
        return max(0, int(raw.strip()))
    except ValueError:
        return 0


def local_min_msgs() -> int:
    """LLM_ROUTER_LOCAL_MIN_MSGS: integer, unset/0/garbage/negative = off (today's behaviour). A local run is not
    STARTED when the request payload holds fewer than N messages (mid-run steps are never refused); the call goes to
    Claude with reason min_msgs and no pin. Evidence: coord/PLAN-LOCAL-SAVINGS-LEVERS-20261204.md L1 (retrospective:
    a ~20-message floor removes ~60% of failed-run loss while keeping most successful-run credit, on two separate
    weeks). Suggested value 20; not defaulted."""
    try:
        raw = os.environ.get("LLM_ROUTER_LOCAL_MIN_MSGS")
        if raw is None or not str(raw).strip():
            return 0
        return max(0, int(raw.strip()))
    except ValueError:
        return 0


def local_min_msgs_arm() -> float:
    """LLM_ROUTER_LOCAL_MIN_MSGS_ARM: float in [0, 1], the share of conversations the MIN_MSGS gate applies to
    (the rest are "control"). Unset/garbage/out of range = 1.0 (gate applies to all)."""
    try:
        raw = os.environ.get("LLM_ROUTER_LOCAL_MIN_MSGS_ARM")
        if raw is None or not str(raw).strip():
            return 1.0
        v = float(raw.strip())
        return v if 0.0 <= v <= 1.0 else 1.0  # also rejects nan
    except ValueError:
        return 1.0


def min_msgs_arm_of(key: str, share: float) -> str:
    """"gated" when sha256(key) mapped to [0, 1) is below ``share``, else "control". Deterministic per key."""
    u = int.from_bytes(hashlib.sha256(key.encode("utf-8", "replace")).digest()[:8], "big") / 2.0 ** 64
    return "gated" if u < share else "control"


def local_skip_models() -> tuple[str, ...]:
    """LLM_ROUTER_LOCAL_SKIP_MODELS: comma-separated, case-insensitive substrings; unset/empty = off (today's
    behaviour). A local run is not STARTED when the request's model contains one of them (e.g. "opus"); the call
    goes to Claude with reason model_skip and no pin; mid-run steps are never refused. Evidence:
    coord/l1/RESULT-L1-W1-W2-DECOMP-20261204.md (Opus-requested local runs netted -$4.84, n=60, and -$3.74, n=43,
    in the two weeks to 12-03). Not defaulted."""
    raw = os.environ.get("LLM_ROUTER_LOCAL_SKIP_MODELS")
    if raw is None:
        return ()
    return tuple(t for t in (p.strip().lower() for p in str(raw).split(",")) if t)


def model_skipped(requested_model, needles: tuple[str, ...]) -> bool:
    """True when ``requested_model`` (a string) contains any needle, case-insensitively."""
    if not needles or not isinstance(requested_model, str):
        return False
    m = requested_model.lower()
    return any(n in m for n in needles)


def incoming_blocks(body: dict) -> int:
    """Content blocks the client added since the previous reply: the ``tool_result`` blocks of the final user
    message. Structure only; no text is read or kept."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not msgs or not isinstance(msgs[-1], dict) or msgs[-1].get("role") != "user":
        return 0
    content = msgs[-1].get("content")
    if not isinstance(content, list):
        return 0
    return sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result")


#: Assistant blocks reserved for the step being decided: the common local reply is text + tool_use (2). The
#: reply size is unknown until the backend answers; a bigger reply (parallel tool calls) can still overshoot.
RESERVED_REPLY_BLOCKS = 2


class BlockCap:
    """Count of content blocks since the last Claude-served step (assistant blocks served locally plus the
    client's tool_result blocks), keyed by CONVERSATION (cache_cost.conversation_key), not session id: side calls
    and sub-agents share the session id but have their own first message, so their non-served rows must not reset
    the main thread's count. In memory, bounded; only keys and integers.

    Not counted: Claude's own reply block(s) and the tool_result that answers them after a reset, so the real
    lookback distance at the next Claude call runs about 1-2 blocks above the counter. A cap of 14 plus that
    margin plus the reserved reply (RESERVED_REPLY_BLOCKS) stays under the ~20-block lookback."""

    def __init__(self, max_states: int = 4096):
        self._n: dict[str, int] = OrderedDict()
        self.max_states = max_states

    def pending(self, session_id: str | None, incoming: int) -> int:
        n = self._n.get(session_id) if session_id else None
        return (n if n is not None else 0) + incoming

    def would_reach(self, session_id: str | None, incoming: int, cap: int) -> int | None:
        """The pending count when serving one more local step (RESERVED_REPLY_BLOCKS assistant blocks) would
        reach ``cap``, else ``None``."""
        if cap <= 0 or not session_id:
            return None
        n = self.pending(session_id, incoming)
        return n if n + RESERVED_REPLY_BLOCKS >= cap else None

    def settle(self, session_id: str | None, incoming: int, served_blocks: int | None) -> int | None:
        """A step finished. ``served_blocks`` is the block count when served locally, ``None`` when Claude takes
        the call (the count resets). Returns the count to record on the row: blocks since the last Claude step
        as that step's request saw them, plus the served ones."""
        if not session_id:
            return None
        n = self.pending(session_id, incoming)
        if served_blocks is None:
            self._n.pop(session_id, None)
            return n
        n += served_blocks
        self._n[session_id] = n
        self._n.move_to_end(session_id)
        while len(self._n) > self.max_states:
            self._n.popitem(last=False)
        return n
