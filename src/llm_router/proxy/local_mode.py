"""Opt-in ``--serve local-agent`` mode: Claude Code served by a local model.

Redesign PR 1 (``~/.rsi/research/harness-parity/PROXY_REDESIGN_PLAN.md``). The
2026-10-04 route probes found that Claude Code -> proxy -> Ollama served 0 of 9
steps locally as designed, and 7 of 11 capabilities at >=19/20 only after three
in-memory patches (P1-P3) plus ``--trim none``. This module makes those patches
real, in this mode ONLY. With ``--serve off`` (the default) none of it runs and
the proxy is byte-identical to before (``tests/test_proxy_off_golden.py``).

What the mode changes, each tied to the failure it fixes:

* P1  ``is_agent_turn``: every tool-carrying main-loop call is eligible, not
  only calls whose newest turn is all ``tool_result`` blocks. Without it the
  FIRST call of every turn (where the model picks Skill / Agent / MCP / Bash)
  always went to Anthropic.
* P2  the policy (``choose_model``) is not consulted: the pinned ``--model``
  serves. The policy could return "keep on Claude" for a step the owner chose
  to run locally.
* P3  an Edit/Write reply is served: through the validated edit protocol when
  the file qualifies, else raw, and every served edit is checked AFTER it is
  applied (``check_applied``, run at the next step against the file on disk).
* whole conversations are pinned at their first call and stay put
  (``LocalModeState.pins``): moving a conversation mid-way re-writes the whole
  prompt cache on the other side, and a conversation that started on Claude
  is never moved to the local model.

``--local-with-tiers`` (NS-L, D-447) runs this mode together with ``--tiers``: a turn ``decide_local`` allows is
served as above, every other turn takes the unchanged tier path. ``decide_local`` also refuses an exempt session
(D-448): a coordinator session listed in ``session_kind_overrides.json`` or a sub-agent thread, as far as
``LLM_ROUTER_LOCAL_EXEMPT`` says (D-455; the default exempts both).

Never silent: every step that is not served locally carries a ledger reason
and prints an egress notice; a kill switch (a file) takes effect on the next
request without a restart; the startup banner states the mode; an input the
local path cannot handle (media, a prompt over the cap) is escalated
explicitly with a reason, never replaced by a placeholder.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from llm_router import local_models
from llm_router.local_context_guard import (
    DEFAULT_RESERVED_OUTPUT_TOKENS,
    effective_window,
    estimate_payload_tokens,
)
from llm_router.proxy.steps import non_system

ENV_MODE = "LLM_ROUTER_PROXY_LOCAL_AGENT_MODE"
SERVE_OFF = "off"
SERVE_LOCAL_AGENT = "local-agent"
SERVE_MODES = (SERVE_OFF, SERVE_LOCAL_AGENT)

#: Estimated prompt tokens above which a conversation cannot continue locally.
#: Phase 1 of the probes: 13 of 14 sessions that reached ~25-27k tokens ended
#: wrong, because history compaction loses the task. Checked by ``over_prompt_cap``
#: with a calibrated estimate; ``local_context_guard`` stays the 32k window backstop
#: inside the backend (see the estimator note below for why it cannot decide this one).
PROMPT_CAP_TOKENS = 25_000


#: Share of the free window the raised cap admits (only used with LLM_ROUTER_WINDOW_STEP).
CAP_SAFETY_FACTOR = 0.9


def _prompt_ceiling() -> float:
    """``LLM_ROUTER_LOCAL_PROMPT_CAP``: a ceiling that can only LOWER the cap. Unset, not an integer or < 1: none."""
    try:
        n = int(os.environ.get("LLM_ROUTER_LOCAL_PROMPT_CAP", ""))
    except ValueError:
        return float("inf")
    return n if n >= 1 else float("inf")


def prompt_cap_tokens() -> int:
    """The cap in force: ``PROMPT_CAP_TOKENS`` unless ``LLM_ROUTER_WINDOW_STEP`` raises the
    window, then 0.9 x (window - reply tokens - reserved prompt overhead - the OKF block). The 0.9 keeps the
    margin the 25k cap has against the estimator (``estimate_prompt_tokens`` can under-count real
    tokens), because Ollama silently drops the head of an overflowing prompt."""
    window = local_models.raised_window()
    if window is None:
        return min(PROMPT_CAP_TOKENS, _prompt_ceiling())
    from llm_router.local_context_guard import DEFAULT_RESERVED_OUTPUT_TOKENS as reserved
    from llm_router.proxy.okf_context import MAX_BLOCK_TOKENS
    return min(int(CAP_SAFETY_FACTOR * (window - LOCAL_NUM_PREDICT - reserved - MAX_BLOCK_TOKENS)), _prompt_ceiling())


#: ``num_ctx`` the mode requires of the resident model (the owner's 32k decision).
MIN_NUM_CTX = 32_768
#: In this mode a step is not given up on at 8 s / 30 s: the first call of a
#: conversation pays 14-25 s of prompt evaluation on a 12k-token prompt (route
#: A, n=438: first-token median 2.4 s, p90 15.9 s, max 25.6 s).
#: 900 s (owner, 2026-12-25): long conversations (25k-110k est tokens) were measured at a 900 s limit;
#: 19 of 75 such steps went back to Claude there, and a flat 120 s would have sent back 24 of 75
#: (routing-56 round 2b). Cost: a runner that sends no response headers holds its step for the whole budget
#: (the first-token hedge starts only after the headers). A silent wait this long also needs ``LLM_ROUTER_PROXY_KEEPALIVE``, or Claude Code's idle watchdog (~300 s) ends it first.
DEFAULT_STEP_BUDGET_S = 900.0

#: Output cap per local step. The stock 200 (after Read/Bash) and 700 caps were sized for
#: the trimmed request; with the full prompt, 3 of 3 ``triple_read`` soak sessions had their
#: first reply (three parallel Read calls) rejected as "truncated at num_predict" at 200.
LOCAL_NUM_PREDICT = 2048
#: Larger cap for long organic main-thread continuations (D-582a). 56/4,975 local attempts (1.13%, 11-07..11-21)
#: were rejected "truncated at num_predict" at exactly 2,048 tokens; 55/56 were continuations, median prompt
#: 74.6k est vs 45.4k (DIAG-TRUNCATION-20261121T2348Z). Used only when ``long_continuation`` holds.
LOCAL_NUM_PREDICT_LONG = 4096
#: Pre-send prompt estimate (est tokens) above which a long continuation gets ``LOCAL_NUM_PREDICT_LONG``.
LONG_PROMPT_EST = 60_000


def num_predict_for_step(session_kind: str | None, is_main_thread: bool | None, step_class: str | None,
                         est_tokens: int | None) -> int:
    """Output cap for one local step: ``LOCAL_NUM_PREDICT_LONG`` for an organic, main-thread continuation whose
    estimate is above ``LONG_PROMPT_EST``; ``LOCAL_NUM_PREDICT`` for everything else (unknown fields included).
    ``prompt_cap_tokens`` still subtracts only ``LOCAL_NUM_PREDICT``: the 0.9 safety factor (about 12.9k tokens of
    the 131072 window) absorbs the extra 2,048, so the prompt cap is unchanged for these steps."""
    if (session_kind == "organic" and is_main_thread is True and step_class == "continuation"
            and isinstance(est_tokens, int) and not isinstance(est_tokens, bool) and est_tokens > LONG_PROMPT_EST):
        return LOCAL_NUM_PREDICT_LONG
    return LOCAL_NUM_PREDICT

KILL_SWITCH_NAME = "local_agent_kill"

# Ledger reasons written by this mode (in addition to the existing ones).
REASON_KILL_SWITCH = "kill_switch"
REASON_PINNED_CLAUDE = "pinned_claude"
REASON_CLAUDE_MARKER = "claude_marker"  # PR-A: the conversation's first user message carries CLAUDE_MARKER
#: PR-C (LLM_ROUTER_PIN_SCOPE=turn): the D-442 fallback pin covers the rest of the CURRENT human turn only. HARD for
#: its turn: the classifier authority (PR-B) does not waive it, so a failed step is not retried that turn.
REASON_PINNED_TURN = "pinned_turn"
#: PR-C: after LLM_ROUTER_PIN_TURN_MAX_FALLBACKS fallbacks in one conversation the pin is sticky again. HARD, for good:
#: not ``pinned_claude``, so it is never the one SOFT rule the classifier authority may override.
REASON_PINNED_STICKY = "pinned_sticky"
HARD_PIN_REASONS = frozenset({REASON_PINNED_TURN, REASON_PINNED_STICKY})
REASON_STARTED_ELSEWHERE = "conversation_started_on_claude"
REASON_MEDIA = "media_present"
REASON_PROMPT_CAP = "prompt_over_cap"
#: SAVEFIX-A3 (LLM_ROUTER_CLAUDE_STICKY, default on): Claude has already answered a step of this conversation, so
#: it is never served locally again (a local run after a Claude answer makes the next Claude call re-write its cache).
REASON_CLAUDE_ANSWERED = "claude_answered"
#: Pin reasons the under-cap release (not the once-only P7 lift) may lift. ``REASON_STARTED_ELSEWHERE`` is stored as a
#: pin reason only by the ``started_elsewhere`` branch (a process that never saw the conversation start, e.g. after a
#: restart); a failed local step stores no reason or a pinned_turn/sticky one, so it is never in this set.
UNDERCAP_RELEASABLE_REASONS = frozenset({REASON_PROMPT_CAP, REASON_STARTED_ELSEWHERE})
#: LLM_ROUTER_CAP_GUARD_RECONCILE: under the cap, but the backend's window guard would refuse it.
REASON_PROMPT_GUARD = "prompt_over_guard"
REASON_PROMPT_UNMEASURABLE = "prompt_unmeasurable"  # ESTREC-1: nested past the recursion limit; no token count exists
REASON_BREAKER_OPEN = "breaker_open"
REASON_BACKEND_UNHEALTHY = "backend_unhealthy"
REASON_NOT_ELIGIBLE = "not_eligible"
#: NS-A2: the per-turn classifier vetoed this turn (detail: veto_tier / veto_lane). The turn goes to
#: Claude; the conversation pin is NOT touched.
REASON_CLASSIFIER_VETO = "classifier_veto"
#: NS-L (D-448): the session is a coordinator / non-organic session listed in
#: ``session_kind_overrides.json`` (detail ``coordinator_session``), or the call comes from a sub-agent
#: thread (detail ``subagent_thread``). Never served locally; the pin goes to Claude like any refusal.
COMBINED_FIRST_TOKEN_S = 30.0  # combined mode default first-token deadline (--hedge-s overrides)
REASON_EXEMPT_SESSION = "exempt_session"
REASON_EXP_OFF = "exp_off"  # offload experiment (proxy/offload_experiment.py): this task's sub-agent request stays on Claude
REASON_COLD_OVER_DEADLINE = "cold_over_deadline"  # P22: this turn only, never pins
REASON_PREFLIGHT_REFUSED = "preflight_refused"  # combined mode only: local serving off for the process lifetime
EXEMPT_COORDINATOR = "coordinator_session"
EXEMPT_SUBAGENT = "subagent_thread"
EXEMPT_COORDINATOR_MAIN = "exempt_coordinator_main"  # PR-D: a coordinator session's main thread only
EXEMPT_MAIN = "exempt_main_thread"  # D-649: ANY session's main thread
EXEMPT_HEADLESS = "headless_session"  # SAVEFIX-A2: a sub-agent thread of a headless (claude -p / SDK) session

#: D-455: which exempt classes refuse local serving. Read per request from this variable.
EXEMPT_POLICY_ENV = "LLM_ROUTER_LOCAL_EXEMPT"
EXEMPT_POLICY_DEFAULT = "coordinator,subagent"


def exempt_policy(raw: str | None = None) -> tuple[str, bool, bool, str | None]:
    """``(effective, coordinator_exempt, subagent_exempt, invalid)`` for ``raw`` (default: the env var).

    Case-insensitive, whitespace tolerated. Unset or empty is the default (both exempt). A value that is
    not ``none`` or a comma list of ``coordinator`` / ``coordinator_main`` / ``subagent`` falls back to the
    default and is returned in ``invalid`` so the row can record it. ``coordinator_main`` (PR-D) exempts only
    the main thread of a coordinator session; it cannot be combined with ``coordinator`` (that would be
    ambiguous: invalid). The tuple shape is unchanged: ``coordinator_exempt`` is True only for the whole-session
    ``coordinator`` token; ``coordinator_main`` shows in ``effective`` (``coordinator_main_exempt(effective)``).
    D-649: ``main`` (alone or with the others) refuses local serving for ANY session's main thread, and
    ``main_exempt(effective)`` reads it; with ``coordinator_main`` it wins. Its refusal never touches a sub-agent call.
    KPI classification does not read this."""
    if raw is None:
        raw = os.environ.get(EXEMPT_POLICY_ENV)
    text = (raw or "").strip().lower()
    if not text:
        return EXEMPT_POLICY_DEFAULT, True, True, None
    tokens = [t.strip() for t in text.split(",")]
    if tokens == ["none"]:
        return "none", False, False, None
    if (tokens and all(t in ("coordinator", "coordinator_main", "main", "subagent") for t in tokens)
            and not ("coordinator" in tokens and "coordinator_main" in tokens)):
        coord, main, sub = "coordinator" in tokens, "main" in tokens, "subagent" in tokens
        # D-649: ``main`` covers every session's main thread, so ``coordinator_main`` beside it is redundant
        # (allowed; ``main`` wins and the token is dropped from the effective value).
        cmain = "coordinator_main" in tokens and not main
        return (",".join(n for n, on in (("coordinator", coord), ("coordinator_main", cmain), ("main", main),
                                         ("subagent", sub)) if on), coord, sub, None)
    return EXEMPT_POLICY_DEFAULT, True, True, (raw or "").strip()[:80]


#: SAVEFIX-A2: sub-agent threads of a session whose kind is ``headless`` (``session_kind.kind_of``: the owner's
#: override first, then the tag) are refused local serving, whatever ``LLM_ROUTER_LOCAL_EXEMPT`` says (the live
#: plist sets that variable explicitly, so a new default there would not reach it). ``off`` / ``0`` / ``false``
#: / ``no`` opt out; anything else, unset included, is on. Read per request. ECON audit 2026-12-10 (7.1 row 2):
#: such sub-agents served locally were mostly handed back to Claude and cost more than all-Claude.
HEADLESS_EXEMPT_ENV = "LLM_ROUTER_LOCAL_EXEMPT_HEADLESS"


def headless_exempt() -> bool:
    """False only when ``LLM_ROUTER_LOCAL_EXEMPT_HEADLESS`` is ``off`` / ``0`` / ``false`` / ``no``."""
    raw = os.environ.get("LLM_ROUTER_LOCAL_EXEMPT_HEADLESS", "")
    return raw.strip().lower() not in ("off", "0", "false", "no")


def _headless_subagent(body: dict, session_id: str | None) -> str | None:
    """``EXEMPT_HEADLESS`` for a sub-agent call (positive evidence only, MAINLABEL-1: a ``claude -p --tools ...``
    main thread has no launcher and must not read as a sub-agent) of a ``headless`` session, while
    :func:`headless_exempt`; else None. An error reading either signal refuses nothing (the behaviour before)."""
    if not headless_exempt():
        return None
    from llm_router import session_kind
    from llm_router.proxy.steps import is_subagent_request
    try:
        if session_kind.kind_of(session_id) == session_kind.KIND_HEADLESS and is_subagent_request(body):
            return EXEMPT_HEADLESS
    except Exception:  # noqa: BLE001 - a read error keeps the pre-A2 behaviour (not exempt)
        return None
    return None


def main_exempt(effective: str) -> bool:
    """True when ``exempt_policy()[0]`` holds the ``main`` token (D-649)."""
    return "main" in effective.split(",")


def coordinator_main_exempt(effective: str) -> bool:
    """True when ``exempt_policy()[0]`` holds the ``coordinator_main`` token (PR-D)."""
    return "coordinator_main" in effective.split(",")


PIN_LOCAL = "local"
PIN_CLAUDE = "claude"

#: Under-cap releases of a ``prompt_over_cap`` pin per session; after this many the pin stays (bounds Claude<->local
#: oscillation of a session hovering at the cap, each move re-pays the prompt cache). No hysteresis margin: it would
#: halve the gain (115 under-cap pinned rows in 24 h, 64 of them at <= 0.9 x cap).
UNDERCAP_RELEASES_MAX = 3

#: Reasons that make a conversation permanently Claude's (the local path
#: cannot ever take it back). Transient ones (kill switch, backend, breaker)
#: forward the step only for a conversation already pinned local. A NEW
#: conversation (no pin yet) refused for ANY reason except a veto is pinned
#: to Claude, because its prompt cache starts there (proxy/server.py,
#: ``pinned is None`` branch of the refusal path).
STRUCTURAL_REASONS = frozenset({REASON_MEDIA, REASON_PROMPT_CAP, REASON_PROMPT_GUARD})


def parse_serve_mode(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    if value in ("", "0", "off", "false", "no"):
        return SERVE_OFF
    if value in (SERVE_LOCAL_AGENT, "local_agent", "localagent"):
        return SERVE_LOCAL_AGENT
    raise ValueError(f"expected one of {SERVE_MODES}, got {raw!r}")


def kill_switch_path() -> Path:
    from llm_router import paths

    return paths.state_path(KILL_SWITCH_NAME)


# ── eligibility ──────────────────────────────────────────────────────────────


def _blocks(content) -> list:
    return content if isinstance(content, list) else []


def has_media(body: dict) -> bool:
    """An image or document anywhere in the conversation, tool results included.

    The stock path replaces older-turn media with a text placeholder and the
    model then answers confidently about an image it never saw (route A F2:
    answered "6006", truth 7351). This mode never lets that happen."""
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        for b in _blocks(m.get("content")):
            if not isinstance(b, dict):
                continue
            if b.get("type") in ("image", "document"):
                return True
            if b.get("type") == "tool_result":
                if any(isinstance(x, dict) and x.get("type") in ("image", "document")
                       for x in _blocks(b.get("content"))):
                    return True
    return False


def is_agent_turn(body: dict) -> bool:
    """P1. A main-loop call this mode may serve: client tools present, no forced
    tool choice, and the newest non-system turn is the user's (a prompt or tool
    results). Media is judged by ``decide_local`` so it gets its own reason."""
    if not any(isinstance(t, dict) and t.get("name") and "input_schema" in t for t in body.get("tools") or []):
        return False
    tc = body.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") in ("tool", "any"):
        return False
    msgs = non_system(body.get("messages") or [])
    return bool(msgs) and msgs[-1].get("role") == "user"


# Estimator: ``token_estimate.est_tokens`` (constants, calibration and evidence live there).
# ``local_context_guard``'s chars/3.04 was 1.4x high on JSON tool schemas (it would refuse the
# 18.5k-token MCP body at ~26k) and 0.90x LOW on a 450-line log, so it cannot decide the cap;
# it stays the hard window backstop inside the backend.
from llm_router.token_estimate import est_tokens  # noqa: E402  (one formula, shared)


#: PR-A: with ``LLM_ROUTER_CLAUDE_MARKER`` on, a conversation whose FIRST user message carries this exact token
#: on the first line of a text is never served locally (reason ``claude_marker``). Per conversation: only that
#: message is looked at.
CLAUDE_MARKER = "[[llm-router:claude-only]]"


def claude_marker_on() -> bool:
    return os.environ.get("LLM_ROUTER_CLAUDE_MARKER", "").strip().lower() in ("1", "true", "yes", "on")


#: Leading ``<system-reminder>`` sections a client may put in the same text as the prompt (D-519 review).
_LEADING_REMINDERS = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*)*", re.S)


def _first_line(text: str) -> str:
    """The first non-blank line of ``text`` after any leading system-reminder sections."""
    return text[_LEADING_REMINDERS.match(text).end():].lstrip().split("\n", 1)[0]


def has_claude_marker(body: dict) -> bool:
    """True when the first user message carries :data:`CLAUDE_MARKER` anywhere on the first non-blank line of
    its string content or of one of its text blocks (leading system-reminder sections skipped).

    D-519: only the first line counts. A compaction summary that quotes the marker further down (2026-11-16:
    1,856 coordinator calls read ``claude_marker`` that way) does not mark the conversation."""
    for m in body.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return CLAUDE_MARKER in _first_line(c)
        return any(isinstance(b, dict) and b.get("type") == "text"
                   and CLAUDE_MARKER in _first_line(b.get("text") or "")
                   for b in _blocks(c))
    return False


def estimate_prompt_tokens(payload: dict) -> int:
    return est_tokens(payload)


def over_prompt_cap(payload: dict, cap: int | None = None) -> int | None:
    """The estimate when ``payload`` is over ``cap`` (default :func:`prompt_cap_tokens`), else ``None``."""
    if cap is None:
        cap = prompt_cap_tokens()
    estimate = estimate_prompt_tokens(payload)
    return estimate if estimate > cap else None


@dataclass(frozen=True)
class LocalSession:
    """What ``decide_local`` knows besides the request: a snapshot, so the
    decision itself is a pure function (the resolver, redesign PR 9, replaces
    the rules but keeps this shape)."""

    key: str = ""
    pinned: str | None = None
    kill_switch: bool = False
    backend_healthy: bool = True
    breaker_closed: bool = True
    breaker_detail: str = ""
    payload: dict | None = None  # the Ollama payload, for the size check
    #: NS-A2: the classifier's veto for THIS turn (``cls_decide.veto_of``: "veto_tier" /
    #: "veto_lane"), or None. Per turn, never stored in the pin.
    verdict: str | None = None
    #: NS-L (D-448): ``exempt_reason(...)``'s detail (coordinator_session / subagent_thread), or None.
    exempt: str | None = None
    #: PR-B (LLM_ROUTER_CLASSIFIER_AUTHORITY=positive): a decided ``local`` verdict waives the conversation pin
    #: (the one SOFT rule) for this turn. Every other rule still applies. Default False: unchanged.
    cls_local: bool = False
    #: PR-C: why the stored claude pin exists (``LocalModeState.pin_reason_of``). Only a HARD_PIN_REASONS value matters here.
    pin_reason: str | None = None
    #: Offload experiment: a sub-agent request of an ``off`` task. Refused after the exempt check, before any pin.
    exp_off: bool = False
    #: SAVEFIX-A3: Claude has answered a step of this conversation (``LocalModeState.claude_answered``).
    claude_answered: bool = False


# Fixed experiment salt: stable across requests and proxy restarts.
PINFIX_SALT = "llm-router-pinfix-v1:"


def pinfix_arm(key: str) -> str | None:
    """Only ``ab`` labels rows; ``on`` treats every conversation without a label."""
    if os.environ.get("LLM_ROUTER_PINFIX", "").strip().lower() != "ab":
        return None
    return "T" if int(hashlib.sha256((PINFIX_SALT + key).encode()).hexdigest(), 16) % 100 < 50 else "C"


def pinfix_treatment(key: str) -> bool:
    return os.environ.get("LLM_ROUTER_PINFIX", "").strip().lower() == "on" or pinfix_arm(key) == "T"


def claude_sticky_on() -> bool:
    """``LLM_ROUTER_CLAUDE_STICKY``, default ON; ``0``/``off``/``false``/``no`` restores the earlier behaviour (a
    hand-off that does not pin, or a released ``prompt_over_cap`` pin, lets the conversation go local again)."""
    return os.environ.get("LLM_ROUTER_CLAUDE_STICKY", "").strip().lower() not in ("0", "off", "false", "no")


def pinfix_limits() -> tuple[int, int]:
    def bounded(raw, default, maximum):
        try:
            value = int(raw)
        except ValueError:
            return default
        return value if 1 <= value <= maximum else default
    return (bounded(os.environ.get("LLM_ROUTER_PINFIX_K", ""), 3, 10),
            bounded(os.environ.get("LLM_ROUTER_PINFIX_MAX_FALLBACKS", ""), 8, 50))


def pin_scope_turn_on() -> bool:
    """``LLM_ROUTER_PIN_SCOPE=turn``: a fallback pin lasts one human turn. Unset (default) or anything else: sticky as before."""
    return os.environ.get("LLM_ROUTER_PIN_SCOPE", "").strip().lower() == "turn"


def pin_turn_max_fallbacks() -> int:
    """``LLM_ROUTER_PIN_TURN_MAX_FALLBACKS`` (default 3, minimum 1; invalid is the default)."""
    try:
        return max(1, int(os.environ.get("LLM_ROUTER_PIN_TURN_MAX_FALLBACKS", "").strip() or 3))
    except ValueError:
        return 3


def _easy_waives(body: dict) -> bool:
    """LLM_ROUTER_EASY_ROUTE: a sub-agent call of the easy class (``easy_route.classify``) is not exempt. Used only
    where ``exempt_reason`` would return EXEMPT_SUBAGENT / EXEMPT_HEADLESS; flag off, no classification is made."""
    from llm_router.proxy import easy_route
    try:
        return easy_route.enabled() and easy_route.classify(body).easy
    except Exception:  # noqa: BLE001 - the exemption stands
        return False


def exempt_reason(body: dict, session_id: str | None,
                  parent_main: bool | None = None,
                  policy: tuple[str, bool, bool, str | None] | None = None,
                  waive_easy: bool = True) -> tuple[str | None, str | None]:
    """``(detail, overrides_problem)`` for D-448. ``waive_easy=False`` asks what the answer would be without the
    LLM_ROUTER_EASY_ROUTE waiver (the ledger's ``waived`` field). ``detail`` is ``coordinator_session`` when the
    session is listed in ``session_kind_overrides.json`` with a kind other than ``organic`` (the same
    reader the KPI code uses: ``session_kind.override_of``), else ``subagent_thread`` when the request
    carries the proxy's own sub-agent evidence (``steps.is_main_thread`` is False, i.e. no Agent launcher or ``steps.is_subagent_request``: the sub-agent system-prompt
    markers Claude Code appends to every spawned agent, or a sub-agent-only tool), else None. That wide reading
    (a missing launcher counts) is used only by the ``subagent`` token, where a doubtful call stays on Claude
    anyway; the ``main`` and ``coordinator_main`` tokens (MAINLABEL-1) ask for ``is_subagent_request`` alone, so
    a tool-restricted main thread (``claude -p --tools Read,Edit``) is never read as a sub-agent.

    ``overrides_problem`` is ``missing`` / ``unreadable`` when the overrides file could not be read as an
    object. That case FAILS CLOSED (coordinator decision): every session is refused with ``exempt_session``,
    detail ``missing`` or ``overrides_unreadable``, and the row records ``local_mode.overrides_unreadable``.
    Nothing is served locally while the file cannot be read; organic sessions are unaffected while it can.

    D-455: ``policy`` (``exempt_policy()``, read from ``LLM_ROUTER_LOCAL_EXEMPT`` when None) switches each
    class off. PR-D: the ``coordinator_main`` token returns ``EXEMPT_COORDINATOR_MAIN`` for a coordinator
    session's non-sub-agent call; its sub-agent calls fall to the ``subagent`` token (served locally without it).
    The overrides file is read, and the fail-closed rule applies, only while coordinators are
    exempt (``coordinator`` or ``coordinator_main``); with ``subagent`` or ``none`` an unreadable file refuses nothing.
    SAVEFIX-A2: without the ``subagent`` token, a sub-agent call of a ``headless`` session still returns
    ``EXEMPT_HEADLESS`` unless ``LLM_ROUTER_LOCAL_EXEMPT_HEADLESS`` is off (:func:`_headless_subagent`)."""
    from llm_router import session_kind
    from llm_router.proxy.steps import is_main_thread, is_subagent_request

    effective, coord_exempt, sub_exempt, _ = policy if policy is not None else exempt_policy()
    cmain_exempt = coordinator_main_exempt(effective)  # PR-D
    problem = None
    if main_exempt(effective):
        # D-649: every session's main thread stays on Claude; same thread evidence as coordinator_main below
        # (unknown or unreadable evidence counts as main). It reads no overrides file, so it cannot fail closed.
        # A sub-agent call falls through to the checks below. The pin is per thread (cache_cost.conversation_key
        # hashes the thread's first message), so this refusal does not pin a sub-agent's conversation.
        # MAINLABEL-1: only POSITIVE sub-agent evidence (the markers Claude Code appends to every spawned agent)
        # lets a call through; a missing Agent launcher does not (a tool-restricted main thread has none).
        try:
            is_sub = is_subagent_request(body)
        except Exception:  # noqa: BLE001
            is_sub = False
        if not is_sub:
            return EXEMPT_MAIN, None
    if coord_exempt or cmain_exempt:
        try:
            problem = session_kind.overrides_problem()
            kind = session_kind.override_of(session_id)
        except Exception:  # noqa: BLE001 - never costs a call; recorded as unreadable
            kind, problem = None, "unreadable"
        if problem:
            # Coordinator decision (fail closed): an overrides file that cannot be read means no session's
            # status can be established, so NO session is served locally.
            return (problem if problem == "missing" else "overrides_unreadable"), problem
        if kind is not None and kind != session_kind.KIND_ORGANIC:
            if coord_exempt:
                return EXEMPT_COORDINATOR, problem
            # PR-D: coordinator_main exempts the session's MAIN thread only. Positive sub-agent evidence only
            # (MAINLABEL-1, as the ``main`` branch above); an unknown thread counts as main and stays exempt
            # (fail closed toward Claude). Before MAINLABEL-1 a main thread with no Agent/Task launcher in its
            # tools read as not-main here and was NOT exempt (docs/bugs/MAINLABEL-1.md).
            try:
                is_sub = is_subagent_request(body)
            except Exception:  # noqa: BLE001 - unreadable evidence: treat as main, stay on Claude
                is_sub = False
            if not is_sub:
                return EXEMPT_COORDINATOR_MAIN, problem
    if not sub_exempt:
        headless = _headless_subagent(body, session_id)  # SAVEFIX-A2; with ``subagent`` the check below covers it
        return (None if headless and waive_easy and _easy_waives(body) else headless), problem
    try:
        if is_subagent_request(body):
            return (None if waive_easy and _easy_waives(body) else EXEMPT_SUBAGENT), problem
        # rv40: the proxy's own thread evidence (the signal behind the row's is_main_thread and
        # turn_origin=subagent_brief) says this is not the main thread. ``None`` (unknown) is not exempt.
        if is_main_thread(body, parent_main) is False:
            return (None if waive_easy and _easy_waives(body) else EXEMPT_SUBAGENT), problem
    except Exception:  # noqa: BLE001
        pass
    return None, problem


@dataclass(frozen=True)
class LocalDecision:
    local: bool
    reason: str
    detail: str = ""
    est_tokens: int | None = None

    def as_row(self) -> dict:
        row = {"local": self.local, "reason": self.reason}
        if self.detail:
            row["detail"] = self.detail
        if self.est_tokens is not None:
            row["est_prompt_tokens"] = self.est_tokens
        return row


def decide_local(body: dict, session: LocalSession) -> LocalDecision:
    """Rule stub (redesign PR 1). May this call be served locally?

    Order matters: the kill switch beats everything; an exempt session (D-448)
    is not served (as far as ``LLM_ROUTER_LOCAL_EXEMPT`` exempts that class, D-455); a conversation already on Claude stays there; then the input rules (media, prompt size), then the
    live state (backend, quality breaker)."""
    if session.kill_switch:
        return LocalDecision(False, REASON_KILL_SWITCH)
    if claude_marker_on() and has_claude_marker(body):
        return LocalDecision(False, REASON_CLAUDE_MARKER)
    if session.exempt:
        return LocalDecision(False, REASON_EXEMPT_SESSION, session.exempt)
    if session.exp_off:
        return LocalDecision(False, REASON_EXP_OFF)
    if session.pinned == PIN_CLAUDE and session.pin_reason in HARD_PIN_REASONS:
        return LocalDecision(False, session.pin_reason)  # PR-C: a verdict (cls_local) never waives these
    if session.pinned == PIN_CLAUDE and not session.cls_local:
        return LocalDecision(False, REASON_PINNED_CLAUDE)
    if has_media(body):
        return LocalDecision(False, REASON_MEDIA, "image or document in the conversation")
    est = None
    if session.payload is not None:
        est = over_prompt_cap(session.payload)
        if est is not None:
            return LocalDecision(False, REASON_PROMPT_CAP, f"~{est} tokens > {prompt_cap_tokens()}", est)
        est = estimate_prompt_tokens(session.payload)
    if session.verdict:
        return LocalDecision(False, REASON_CLASSIFIER_VETO, session.verdict, est)
    if not session.backend_healthy:
        return LocalDecision(False, REASON_BACKEND_UNHEALTHY, est_tokens=est)
    if not session.breaker_closed:
        return LocalDecision(False, REASON_BREAKER_OPEN, session.breaker_detail, est)
    if session.claude_answered:
        # SAVEFIX-A3: last, so it replaces only what would have been a local serve; every earlier reason (pins,
        # structural refusals, health) keeps its row label. A cleared pin (under-cap release, classifier waiver,
        # turn pin expiry) still ends here, so nothing re-opens local for this conversation.
        return LocalDecision(False, REASON_CLAUDE_ANSWERED, est_tokens=est)
    return LocalDecision(True, "local", est_tokens=est)


# ── per-process state ────────────────────────────────────────────────────────


class LocalModeState:
    """Conversation pins, the kill switch and the post-apply edit checks. One
    per proxy process: the proxy is one long-lived process, so memory is the
    whole truth (a restart forgets pins; a conversation seen again mid-way is
    then pinned to Claude, never moved local)."""

    def __init__(self, kill_path: Path | None = None, *, max_pins: int = 4096,
                 max_pending: int = 256, disabled: str | None = None) -> None:
        self.disabled = disabled  # preflight refusals joined; set => every turn takes the tier path
        self.lock = threading.Lock()  # guards ``disabled`` against the recovery task (server.local_recovery_loop)
        self.kill_path = kill_path if kill_path is not None else kill_switch_path()
        self.max_pins = max_pins
        self.max_pending = max_pending
        self.pins: OrderedDict[str, str] = OrderedDict()
        # P7: why a claude pin was stored, only for structural reasons (prompt_over_cap / media_present).
        # ``unpinned_once``: sessions whose prompt_over_cap pin was lifted; never lifted a second time.
        # Memory only, like the pins: a restart forgets both (a conversation seen again mid-way is then
        # pinned to Claude by ``started_elsewhere``, so no marker is needed across a restart).
        self.pin_reasons: dict[str, str] = {}
        self.unpinned_once: OrderedDict[str, bool] = OrderedDict()
        self.undercap_releases: OrderedDict[str, int] = OrderedDict()  # releases used per session (<= UNDERCAP_RELEASES_MAX)
        self.pending: OrderedDict[str, dict] = OrderedDict()
        # NS-A2: conversations whose first turn this process saw and the classifier vetoed.
        # A veto stores no pin, so without this the next call would read ``started_elsewhere``.
        self.seen_keys: OrderedDict[str, bool] = OrderedDict()
        # PR-C (LLM_ROUTER_PIN_SCOPE=turn): the human-turn index a ``pinned_turn`` pin was set in, and the
        # number of fallback pins a conversation has had. Memory only, bounded like the pins.
        self.turn_pins: OrderedDict[str, int] = OrderedDict()
        self.fallback_counts: OrderedDict[str, int] = OrderedDict()
        # Observability (proxy/obs_fields.py): why a conversation was pinned to Claude, and rows since. Memory only.
        self.pin_obs: OrderedDict[str, dict] = OrderedDict()
        self.pinfix_counts: OrderedDict[str, tuple[int, int]] = OrderedDict()
        # SAVEFIX-A3: conversations Claude has answered a step of. Never released; bounded like the pins (the
        # oldest key is forgotten past ``max_pins``). Memory only: a restart forgets it, and a conversation seen
        # again mid-way is pinned to Claude by ``started_elsewhere``, whose forwarded step marks it again.
        self.claude_answered_keys: OrderedDict[str, bool] = OrderedDict()

    def mark_claude_answered(self, key: str) -> None:
        self.claude_answered_keys[key] = True
        self.claude_answered_keys.move_to_end(key)
        while len(self.claude_answered_keys) > self.max_pins:
            self.claude_answered_keys.popitem(last=False)

    def claude_answered(self, key: str) -> bool:
        return key in self.claude_answered_keys

    def pinfix_outcome(self, key: str, failed: bool) -> str | None:
        """Bounded (streak, total); success never clears the lifetime ceiling."""
        streak, total = self.pinfix_counts.get(key, (0, 0))
        streak, total = (streak + 1, total + 1) if failed else (0, total)
        self.pinfix_counts[key] = streak, total
        self.pinfix_counts.move_to_end(key)
        while len(self.pinfix_counts) > self.max_pins:
            self.pinfix_counts.popitem(last=False)
        k, ceiling = pinfix_limits()
        return "fallback_ceiling" if total >= ceiling else "last_failure" if streak >= k else None

    def set_pin_obs(self, key: str, cause: str) -> None:
        self.pin_obs[key] = {"cause": cause, "age": 0}
        self.pin_obs.move_to_end(key)
        while len(self.pin_obs) > self.max_pins:
            self.pin_obs.popitem(last=False)

    def note_fallback(self, key: str) -> int:
        """PR-C: count one failed local step of this conversation; returns the new count."""
        n = self.fallback_counts.get(key, 0) + 1
        self.fallback_counts[key] = n
        self.fallback_counts.move_to_end(key)
        while len(self.fallback_counts) > self.max_pins:
            self.fallback_counts.popitem(last=False)
        return n

    def set_turn_pin(self, key: str, turn_idx: int) -> None:
        """PR-C: pin to Claude for human turn ``turn_idx`` only."""
        self.set_pin(key, PIN_CLAUDE, REASON_PINNED_TURN)
        self.turn_pins[key] = turn_idx
        self.turn_pins.move_to_end(key)
        while len(self.turn_pins) > self.max_pins:
            self.turn_pins.popitem(last=False)

    def expire_turn_pin(self, key: str, turn_idx: int | None) -> bool:
        """PR-C: lift a ``pinned_turn`` pin when the conversation is on a STRICTLY later human turn (a lower index,
        e.g. after a client compaction, lifts nothing). True when lifted. Any other pin or an unknown current turn:
        nothing changes. A ``pinned_turn`` pin whose turn entry was evicted degrades to the plain pin (today's
        soft ``pinned_claude``), never to a permanent hard one. The conversation is marked seen, so a lifted pin is
        not read as ``conversation_started_on_claude``."""
        if self.pins.get(key) != PIN_CLAUDE or self.pin_reasons.get(key) != REASON_PINNED_TURN:
            return False
        stored = self.turn_pins.get(key)
        if stored is None:
            self.pin_reasons.pop(key, None)
            return False
        if turn_idx is None or turn_idx <= stored:
            return False
        del self.pins[key]
        self.pin_reasons.pop(key, None)
        self.turn_pins.pop(key, None)
        self.mark_seen(key)
        return True

    def mark_seen(self, key: str) -> None:
        self.seen_keys[key] = True
        self.seen_keys.move_to_end(key)
        while len(self.seen_keys) > self.max_pins:
            self.seen_keys.popitem(last=False)

    def seen(self, key: str) -> bool:
        return key in self.seen_keys

    def killed(self) -> bool:
        return self.kill_path.exists()

    def pin_of(self, key: str) -> str | None:
        return self.pins.get(key)

    def set_pin(self, key: str, pin: str, reason: str | None = None) -> None:
        self.pins[key] = pin
        self.pins.move_to_end(key)
        if reason is not None:
            self.pin_reasons[key] = reason
        else:
            self.pin_reasons.pop(key, None)
        while len(self.pins) > self.max_pins:
            old, _ = self.pins.popitem(last=False)
            self.pin_reasons.pop(old, None)
            self.turn_pins.pop(old, None)

    def clear_pin(self, key: str) -> None:
        """Forget the pin of ``key`` (an admission refusal undoing the optimistic local pin of its first call)."""
        self.pins.pop(key, None)
        self.pin_reasons.pop(key, None)

    def pin_reason_of(self, key: str) -> str | None:
        return self.pin_reasons.get(key)

    def undercap_release_left(self, key: str) -> bool:
        used = self.undercap_releases.get(key)  # absent: no release spent yet, an explicit branch (not 0)
        return used is None or used < UNDERCAP_RELEASES_MAX

    def unpin_over_cap(self, key: str, once: bool = True) -> bool:
        """Lift a ``prompt_over_cap`` claude pin. P7 (``once=True``): at most once per session. The under-cap
        release (``once=False``) may repeat up to ``UNDERCAP_RELEASES_MAX`` times: each lift needs the turn to go local. False (nothing changed)
        for any other pin, no pin, or (``once``) a session already unpinned once."""
        reason = self.pin_reasons.get(key)
        if (self.pins.get(key) != PIN_CLAUDE
                or reason != REASON_PROMPT_CAP and (once or reason not in UNDERCAP_RELEASABLE_REASONS)
                or (once and key in self.unpinned_once)
                or (not once and not self.undercap_release_left(key))):
            return False
        if not once:
            used = self.undercap_releases.get(key)
            self.undercap_releases[key] = 1 if used is None else used + 1
            self.undercap_releases.move_to_end(key)
            while len(self.undercap_releases) > self.max_pins:
                self.undercap_releases.popitem(last=False)
        del self.pins[key]
        self.pin_reasons.pop(key, None)
        self.unpinned_once[key] = True
        while len(self.unpinned_once) > self.max_pins:
            self.unpinned_once.popitem(last=False)
        self.mark_seen(key)
        return True

    def remember_edits(self, message: dict) -> None:
        for b in message.get("content") or []:
            if b.get("type") == "tool_use" and b.get("name") in ("Edit", "Write", "MultiEdit"):
                self.pending[b["id"]] = {"name": b["name"], "input": b.get("input") or {}}
        while len(self.pending) > self.max_pending:
            self.pending.popitem(last=False)


# ── post-apply check of a served edit ────────────────────────────────────────


def _result_text(block: dict) -> str:
    c = block.get("content")
    if isinstance(c, str):
        return c
    return " ".join(x.get("text", "") for x in _blocks(c) if isinstance(x, dict))


def check_applied(pending: dict, result_block: dict, cwd: str | None = None) -> str | None:
    """``None`` when the served edit is in place and the file still parses, else
    a short reason. Run at the step AFTER the edit, against the file on disk:
    that is the first moment the client has applied it."""
    from llm_router.edit import check_syntax

    if result_block.get("is_error"):
        return None  # the client rejected it; nothing was applied, the model sees the error
    inp = pending["input"]
    path = inp.get("file_path")
    if not isinstance(path, str) or not path:
        return "edit without a file_path"
    p = Path(path).expanduser()
    if not p.is_absolute():
        # Claude Code's Write/Edit take absolute paths. A relative one is the
        # local model dropping the leading "/" ("private/tmp/..."): the client
        # resolves it under the working directory and reports success, so the
        # file exists but not where the model meant (route A write probe, 2026-10-05).
        return (f"file_path {path!r} is not absolute; it was resolved under the working directory, "
                f"which is probably not the file you meant. Use the full absolute path")
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"{path} unreadable after the edit ({type(exc).__name__})"
    name = pending["name"]
    if name == "Write":
        if text != str(inp.get("content", "")):
            return f"{path} does not hold the content that was written"
    else:
        pairs = inp.get("edits") if isinstance(inp.get("edits"), list) else [inp]
        for e in pairs:
            new = (e or {}).get("new_string") if isinstance(e, dict) else None
            if isinstance(new, str) and new and new not in text:
                return f"{path} does not contain the new text after the edit"
    err = check_syntax(str(p), text)
    return err


def annotate_failed_checks(body: dict, state: LocalModeState, cwd: str | None) -> tuple[dict, list[dict]]:
    """Run the pending post-apply checks against the tool results in ``body``;
    return a copy whose failing results carry the failure (so the local model
    can repair the file) and the check records for the ledger. ``body`` itself
    (what Anthropic would get on a fallback) is never modified."""
    records: list[dict] = []
    msgs = body.get("messages") or []
    out = None
    for mi, m in enumerate(msgs):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        for bi, b in enumerate(_blocks(m.get("content"))):
            if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                continue
            pend = state.pending.get(b.get("tool_use_id"))
            if pend is None:
                continue
            state.pending.pop(b["tool_use_id"], None)
            failure = check_applied(pend, b, cwd)
            records.append({"tool": pend["name"], "ok": failure is None,
                            **({"failure": failure[:160]} if failure else {})})
            if failure:
                if out is None:
                    import copy

                    out = copy.deepcopy(body)
                tr = out["messages"][mi]["content"][bi]
                note = f"[llm-router post-apply check FAILED: {failure}. Re-read the file and fix it.]"
                if isinstance(tr.get("content"), list):
                    tr["content"].append({"type": "text", "text": note})
                else:
                    tr["content"] = (tr.get("content") or "") + "\n" + note
    return (out if out is not None else body), records


# ── egress notice ────────────────────────────────────────────────────────────


def egress_notice(reason: str, session_id: str | None) -> str:
    sid = (session_id or "-")[:8]
    return (f"llm-router proxy [local-agent]: a step of session {sid} is being SENT TO ANTHROPIC "
            f"(reason: {reason}). Its prompt, files and tool output leave this machine.")


def banner_lines(*, model: str | None, num_ctx: int | None, kill_path: Path, killed: bool,
                 with_tiers: bool = False) -> list[str]:
    num_ctx = resolve_num_ctx(model, num_ctx)
    effective, _, _, invalid = exempt_policy()
    lines = [
        f"llm-router proxy: SERVE MODE = local-agent (opt-in). Claude Code steps are answered by "
        f"{model} on this machine; conversations are pinned local at their first call.",
        f"  egress: a step goes to Anthropic only when it is not eligible (reason in the ledger, notice on "
        f"stderr): media, prompt > {prompt_cap_tokens()} tokens, backend unhealthy, quality breaker open, a "
        f"failed local step, a conversation that began on Claude, or an exempt session (coordinator in "
        f"session_kind_overrides.json, or a sub-agent thread; which of the two is set by {EXEMPT_POLICY_ENV}, "
        f"default both, see the line below). Never a placeholder, never silent.",
        f"  exempt policy ({EXEMPT_POLICY_ENV}): {effective}"
        + (f" (invalid value {invalid!r}, default applied)" if invalid else "")
        + "; a class not listed is served locally.",
        f"  headless sub-agents ({HEADLESS_EXEMPT_ENV}): {'on' if headless_exempt() else 'off'}"
        "; on keeps sub-agents of claude -p / SDK sessions on Claude (off opts out).",
        f"  kill switch: touch {kill_path} (remove to re-enable); takes effect on the next request.",
    ]
    if with_tiers:
        lines.append("  COMBINED with --tiers (--local-with-tiers): a step that is not served locally follows the "
                     "Claude-tier policy exactly as under --tiers alone (it may be rewritten to a cheaper Claude tier).")
    if killed:
        lines.append("  KILL SWITCH IS ENGAGED: every step is going to Anthropic until it is removed.")
    return lines


# ── startup preflight ────────────────────────────────────────────────────────

Runner = Callable[[list[str]], str]


def _run(cmd: list[str]) -> str:
    from llm_router.safe_subprocess import get_delegated_env

    try:
        # Fixed argv (lsof / ps), but it still gets the allowlisted environment:
        # nothing here needs a credential, and the R4 scan counts every site
        # that inherits the whole environment.
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, env=get_delegated_env()).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _port_of(url: str) -> tuple[str, int]:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)


_NP_RE = re.compile(r"(?:^|\s)-np\s+(\d+)\b")
_ENV_NP_RE = re.compile(r"(?:^|\s)OLLAMA_NUM_PARALLEL=(\d+)(?=\s|$)")


def server_num_parallel(base_url: str, runner: Runner = _run) -> tuple[int | None, str]:
    """``OLLAMA_NUM_PARALLEL`` of the ``ollama serve`` process listening at
    ``base_url`` (read from its environment with ``ps eww``), and a note. Only a
    loopback server can be checked; anything else is ``(None, why)``."""
    host, port = _port_of(base_url)
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None, f"{host} is not loopback: cannot read the server's environment"
    pids = runner(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"]).split()
    if not pids:
        return None, f"no process found listening on port {port}"
    env = runner(["ps", "eww", "-o", "command=", "-p", pids[0]])
    m = _ENV_NP_RE.search(env)
    if m is None:
        return None, f"OLLAMA_NUM_PARALLEL not set in the environment of pid {pids[0]} (server default applies)"
    return int(m.group(1)), f"pid {pids[0]}"


def runner_np_values(runner: Runner = _run) -> list[int]:
    """``-np`` of every running ``llama-server`` (Ollama's runner processes)."""
    out = []
    for line in runner(["ps", "-axo", "command="]).splitlines():
        if "llama-server" in line:
            m = _NP_RE.search(line)
            if m:
                out.append(int(m.group(1)))
    return out


def resolve_num_ctx(model: str | None, num_ctx: int | None) -> int:
    """An explicit window wins; None (no --num-ctx, no env) is the table value
    for *model* (M3.4). ``ProxyConfig.num_ctx`` stays None when no model is
    pinned, and the startup checks run before that is refused."""
    return num_ctx if num_ctx is not None else local_models.num_ctx(model)


def overflow_guard_active(num_ctx: int) -> str | None:
    """``None`` when the local-context guard really refuses an oversized prompt
    on this proxy's backend, else the reason it does not. A self-test, not a
    flag read: it sends the guard a payload over the window and expects the
    refusal, and checks the backend calls the guard."""
    import inspect

    from llm_router.proxy import backends

    # ``complete`` wraps ``_complete`` (in-flight accounting for proxy/prefill_gate.py); the guard call lives in the latter.
    if "check_overflow" not in inspect.getsource(backends.OllamaBackend._complete):
        return "OllamaBackend.complete does not call the overflow guard"
    # The same two numbers check_overflow compares, without calling it: a call
    # that refuses records a fail-open event, and a startup self-test must not
    # leave a phantom overflow in the operator's counters.
    probe = {"model": "x", "messages": [{"role": "user", "content": "a" * (num_ctx * 5)}]}
    window, _source = effective_window(num_ctx=num_ctx)
    if estimate_payload_tokens(probe) <= window - DEFAULT_RESERVED_OUTPUT_TOKENS:
        return "the overflow guard's estimate did not exceed the window for a payload larger than it"
    return None


def writable(path: Path) -> str | None:
    """``None`` when ``path``'s directory accepts a write (created, then removed)."""
    probe = path.parent / f".preflight-{os.getpid()}-{path.name}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        return f"{path.parent} is not writable ({type(exc).__name__}: {exc})"
    return None


def resident_context(base_url: str, model: str, get: Callable[[str], dict]) -> tuple[int | None, str]:
    """``(context_length, note)`` of ``model`` in the server's ``/api/ps``."""
    from llm_router.warm import model_matches

    try:
        data = get(base_url.rstrip("/") + "/api/ps")
    except Exception as exc:  # noqa: BLE001 - reported to the operator as a refusal
        return None, f"cannot reach {base_url} ({type(exc).__name__})"
    bare = model.split("/", 1)[1] if model.startswith("ollama/") else model
    for m in data.get("models") or []:
        name = str(m.get("name") or m.get("model") or "")
        if model_matches(bare, name):
            ctx = m.get("context_length")
            return (ctx if isinstance(ctx, int) else None), name
    return None, f"{bare} is not resident on {base_url}"


def preflight(*, model: str | None, trim: str | None, ollama_url: str, num_ctx: int | None, ledger_path: Path,
              kill_path: Path, tiers_off: bool, compaction_off: bool,
              get: Callable[[str], dict], runner: Runner = _run, with_tiers: bool = False,
              profile_window: int | None = None) -> list[str]:
    """Every reason local-agent mode must not start; empty means go. Each reason
    names what to change. ``llm-router proxy`` prints them and exits non-zero."""
    num_ctx = resolve_num_ctx(model, num_ctx)
    problems: list[str] = []
    if not model or not model.startswith("ollama/"):
        problems.append("--model ollama/<tag> is required (the policy is not consulted in this mode)")
    if (trim or "").strip().lower() != "none":
        problems.append(f"trim must be 'none' (got {trim!r}): the 'fast' trim swaps Claude Code's system "
                        f"prompt for 366 characters and keeps only 4 tools")
    if with_tiers:
        # NS-L combined mode (--local-with-tiers): the tier policy serves every turn that is not local,
        # so tiers must be ON; this is the only place the tiers-off requirement is dropped.
        if tiers_off:
            problems.append("--local-with-tiers needs --tiers on or conversation (there is no tier path to fall to)")
    elif not tiers_off:
        problems.append("--tiers must be off in local-agent mode (or pass --local-with-tiers to combine them)")
    if not compaction_off:
        problems.append("--local-agent / LLM_ROUTER_LOCAL_AGENT compaction must be off in local-agent mode "
                        "(history compaction loses the task, probes 2026-10-04)")
    if num_ctx < MIN_NUM_CTX:
        problems.append(f"--num-ctx {num_ctx} < {MIN_NUM_CTX}")
    if model and model.startswith("ollama/"):
        ctx, note = resident_context(ollama_url, model, get)
        if ctx is None:
            problems.append(f"model not resident with a known context: {note}")
        elif ctx < MIN_NUM_CTX:
            problems.append(f"{note} is resident with num_ctx {ctx} < {MIN_NUM_CTX}")
        elif profile_window is not None and ctx != profile_window:
            # R6: no proxy-only clamp; every caller must use the one window, so the service is rewritten.
            problems.append(f"resident window {ctx} != profile window {profile_window}; "
                            "run `llm-router setup-local --yes`")
    np_server, note = server_num_parallel(ollama_url, runner)
    if np_server is None:
        problems.append(f"OLLAMA_NUM_PARALLEL=1 not verifiable: {note}")
    elif np_server != 1:
        problems.append(f"OLLAMA_NUM_PARALLEL={np_server} on the Ollama server ({note}); must be 1")
    bad_np = sorted({n for n in runner_np_values(runner) if n != 1})
    if bad_np:
        problems.append(f"a running llama-server has -np {bad_np[0]} (must be 1)")
    guard = overflow_guard_active(num_ctx)
    if guard:
        problems.append(f"overflow guard not active: {guard}")
    for what, path in (("ledger", ledger_path), ("kill switch", kill_path)):
        err = writable(path)
        if err:
            problems.append(f"{what} not writable: {err}")
    return problems
