"""Claude-tier rewrite: which Claude model a forwarded call runs on (opt-in).

Every Claude tier speaks one Anthropic schema, so moving a call from Opus to
Sonnet or Haiku is a ``body["model"]`` rewrite with client tools untouched.
The Phase 0.4 probe (2026-09-29, n=5 calls per model) found Max quota is one
shared weekly pool that drains in proportion to per-call cost, with Opus at
1.68x Sonnet and 6.15x Haiku per call, so an easy turn moved down a tier
drains that pool more slowly.

The decision, per call, in order (the first that applies wins):

``unknown_model``   the requested model is not a configured tier: unchanged.
                    The row's ``tier`` is the configured tier whose name is a
                    word of the id (a Haiku 5.5 id -> ``haiku``), a label
                    only: the call is never moved onto that tier's model
                    (docs/BUGS.md HAIKU55-1). None when no tier name matches.
``config_pinned``   the requested id is in ``pinned_models``: unchanged. Checked
                    BEFORE ``explicit_opus_pin``, deliberately: an admin-level
                    pin outranks a user's ``opus:`` text, so a request on a
                    pinned id stays ``config_pinned`` (not escalated) even
                    with that prefix -- a fail-TO-escalate, never a downgrade.
``side_call``       no client tools (titles, probes): unchanged.
``explicit_opus_pin`` the newest human turn starts with ``opus:``
                    (``proxy/escalation.py``): pinned to the Opus tier,
                    bypassing ``allow_upgrade`` the same way ``config_pinned``
                    does. Checked BEFORE ``user_pinned`` so it can still
                    escalate a conversation that ran ``/model`` earlier.
``explicit_prefix_pin`` ``sonnet:`` or ``haiku:`` pins that tier with the same
                    precedence as ``opus:`` and bypasses the soft quota cap.
                    An unservable Haiku body keeps the requested model;
                    supported bodies are rewritten for Haiku when necessary.
``user_pinned``     the transcript shows the user ran ``/model``: unchanged.
``agent_type``      only with an ``agent_types`` rule in the policy (off by default,
                    ``proxy/agent_types.py``): the call comes from a sub-agent of
                    a listed type, on a tier the rule names (Opus). Every call of
                    it goes to the rule's tier (Sonnet), whatever its text says.
``agent_kept``      same rule, any OTHER sub-agent on such a tier (not listed, not
                    recognised, or holding a tool that can write): unchanged,
                    never classified and not capped by quota pressure.
``long_first_prompt_floor`` the conversation's first call, and the prompt is
                    long or multi-part (``proxy/escalation.py``,
                    ``is_long_or_multi_part``): unchanged, in EVERY mode
                    (unlike ``first_call`` below, this applies in conversation
                    mode too). Safety default paraphrasing the trial's one
                    unacceptable answer (t7-northstar) -- see that module's
                    docstring.
``first_call``      the conversation's first call, **in per-turn mode only**
                    (``--tiers on``): unchanged. In conversation mode
                    (``--tiers conversation``, ``conversation_level=True``)
                    the first call is classified and rewritten exactly like
                    any other call below -- there is no exemption -- and the
                    tier it lands on then rides stickiness for the rest of
                    the conversation. This is the Phase 1.2b change: the Key
                    finding (1.2) was that per-turn switching loses money
                    under prompt caching, so the decision that matters is the
                    one made once, at the conversation's start.
``policy``          the router's own classifier (``backends.tier_classify`` ->
                    ``classify_signals(GATEWAY_POLICY)``; no provider chain
                    is built on this path, P0.9-e) over the newest human
                    prompt gives (task_type, complexity); ``route`` maps that
                    to a tier. Never above the requested tier unless
                    ``allow_upgrade``. A future Phase 2 kNN scorer replaces
                    this call only: pass ``classify=`` to ``decide()`` (or a
                    ``classify`` constructor argument), never a callsite
                    change in ``server.py``.
``thinking_floor``  as ``policy``, raised to the cheapest tier that accepts
                    the request's ``thinking.type`` and, if it sets one,
                    ``output_config.effort`` (Haiku 4.5 takes neither adaptive
                    thinking nor effort; Claude Code sends both).
``haiku_rewrite``   opt-in (``haiku_rewrite: true`` in the policy YAML, OFF
                    by default): when the floor above would otherwise move a
                    ``haiku``-targeted call up to ``sonnet`` purely because
                    of ``thinking``/``effort``, AND the call is eligible
                    (``ClaudeTierPolicy._haiku_eligible`` -- no image/document
                    content anywhere in the transcript, only custom client
                    tools, and the body's approximate size under
                    ``HAIKU_MAX_CONTEXT_TOKENS``), the call stays on
                    ``haiku`` and ``TierDecision.body_rewrite`` is set so
                    ``server.py`` rewrites the body with
                    ``proxy.translate.for_haiku`` before forwarding instead
                    of raising the tier. Never bypasses ``allow_upgrade``,
                    stickiness, or the escalation check below -- it only
                    changes what happens when the policy already landed on
                    ``haiku``.
``haiku_fold_system`` opt-in (``haiku_fold_system: true`` in the policy YAML, OFF
                    by default, only effective with ``haiku_rewrite``): a body
                    with mid-conversation ``role: "system"`` messages is
                    eligible for the rewrite too, because ``for_haiku`` folds
                    them into user messages (M0.7).
``escalation``      checked after ``thinking_floor``, on EVERY call (not just
                    the first): ``escalation.correction_signal`` found a
                    contradiction, a ``claude:`` re-ask, or a run of failed
                    tool calls in the newest turn. Forces the Opus tier and is
                    treated as a class change so the ``sticky`` branch below
                    cannot immediately pull it back down; ``detail`` carries
                    which signal fired. Runs on every call, so it fires the
                    moment the signal appears -- "immediately", a superset of
                    "at the next cold point".
``sticky``          the policy wanted a different tier, but the conversation
                    stays where it was (``cache_cost``): same complexity
                    class and the cache is warm.

``quota_pressure``  the LAST step, applied to whatever the steps above chose
                    (including a tier ``sticky`` would hold, and the
                    ``first_call`` / ``long_first_prompt_floor`` keeps, whose
                    own reason then moves to ``detail``). The Claude
                    subscription's pressure -- max(session %, weekly %) from
                    the cached ``usage.json`` (``proxy/quota_pressure.py``,
                    never a network call) -- at or above ``cap_at`` moves any
                    tier above Sonnet down to Sonnet; at or above
                    ``moderate_at`` a ``moderate`` turn also moves to Haiku when
                    Haiku accepts the body as sent or ``haiku_rewrite`` makes
                    it eligible (otherwise the thinking floor keeps it on
                    Sonnet). Max quota drains in proportion to per-call cost,
                    so this spends the remaining quota more slowly; a cache
                    re-write on the switch is minor next to running out.
                    Exempt: ``unknown_model``, ``config_pinned``,
                    ``side_call``, ``explicit_opus_pin`` and ``user_pinned``
                    (they return before it), and ``escalation`` -- which still
                    reaches Opus, recorded as ``escalation_under_pressure``
                    when pressure is at or above ``cap_at``. An unknown,
                    stale or switched-off reading changes nothing (fail open);
                    the reading's value and state are on every decision.
                    Nothing changes at 98%+ either: the proxy forwards Claude
                    Code's calls to Anthropic only, so there is no non-Claude
                    tier to move to.

In conversation mode, a mid-conversation move (``class_changed``) only breaks
stickiness when the new class ranks a HIGHER tier than the one the
conversation is already sitting on (an escalation) -- never a downgrade back
toward a cheaper tier once committed. A cold point (``cold_gap_s`` with no
call) still resets stickiness either way, same as per-turn mode: "escalate
within a conversation only at a cold point, or when the complexity class
clearly rises."

Model ids come from the YAML policy (``claude_tiers.yaml`` beside this module,
or the file ``--tier-policy`` / ``LLM_ROUTER_PROXY_TIER_POLICY`` names), never from literals here.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from llm_router import session_kind
from llm_router.proxy import agent_types, escalation, haiku_arm, lane_a
from llm_router.proxy import quota_pressure as quota_pressure_mod
from llm_router.proxy.cache_cost import ConvState, Stickiness, cold_cache_only, conversation_key, switch_cost_usd
from llm_router.proxy.translate import HAIKU55_MAX_OUTPUT_TOKENS, haiku_is_legacy
from llm_router.proxy.steps import (
    STEP_CONTINUATION, STEP_HARNESS_TURN, STEP_SUBAGENT_FIRST, STEP_SUBAGENT_TURN, STEP_TURN_FIRST, has_client_tools,
    is_first_call, is_main_thread, is_subagent_request, non_system, prev_tool_class, step_kind, tier_text,
    user_pinned_model,
)

DEFAULT_POLICY_PATH = Path(__file__).with_name("claude_tiers.yaml")
THINKING_TYPES = ("enabled", "adaptive")

# Claude Haiku 4.5's context window is 200K tokens, against 1M on Sonnet
# 5.5/Opus 5.5/Fable 5.1 (platform.claude.com/docs/en/about-claude/models/
# overview, fetched 2026-10-02). The limit below leaves a 25% margin under
# that ceiling for the system prompt, tool schemas, and output this
# chars/4 estimate (``token_budget.estimate_tokens``, a hot-path
# approximation, not an exact count) does not see.
HAIKU_MAX_CONTEXT_TOKENS = 150_000
# Claude Haiku 5.5 (owner decision 2026-10-10: any call that fits the window may go to it).
# The window is 1M tokens (platform.claude.com/docs/en/models/haiku-5-5/overview) and the
# estimate below is chars/4, in units of the 4.5-era tokenizer; 5.5's tokenizer counts ~30%
# more tokens for the same text (migration guide, "Recount tokens"). A request fits when
#     estimate * 1.3 + max_tokens <= 1_000_000
# so the limit is ``(1_000_000 - max_tokens) / 1.3`` estimated tokens, with max_tokens the
# request's own (at most the 128K output cap, which ``haiku_block_reason`` also enforces),
# or the 128K cap when it sets none: 670,769 at the worst case. Calls over 100,000 real
# prompt tokens bill at the higher card, $0.50/$2.50 per MTok (up to 100K: $0.10/$0.50).
HAIKU55_WINDOW_TOKENS = 1_000_000
HAIKU55_TOKENIZER_FACTOR = 1.3
HAIKU55_MAX_CONTEXT_TOKENS = int((HAIKU55_WINDOW_TOKENS - HAIKU55_MAX_OUTPUT_TOKENS) / HAIKU55_TOKENIZER_FACTOR)


def haiku55_context_limit(body: dict) -> int:
    """Largest estimated-token context that still fits Haiku 5.5's window for this request."""
    mt = body.get("max_tokens")
    mt = min(mt, HAIKU55_MAX_OUTPUT_TOKENS) if isinstance(mt, int) and mt > 0 else HAIKU55_MAX_OUTPUT_TOKENS
    return int((HAIKU55_WINDOW_TOKENS - mt) / HAIKU55_TOKENIZER_FACTOR)
REWRITE_HAIKU = "haiku"

REASON_UNKNOWN_MODEL = "unknown_model"
REASON_CONFIG_PINNED = "config_pinned"
REASON_SIDE_CALL = "side_call"
REASON_USER_PINNED = "user_pinned"
REASON_FIRST_CALL = "first_call"
REASON_POLICY = "policy"
REASON_THINKING_FLOOR = "thinking_floor"
REASON_STICKY = "sticky"
REASON_DECISION_ERROR = "decision_error"
REASON_UNSEEN = "unseen"  # internal state marker, never a row's tier_reason
STEP_ERROR = "step_error"  # tier_detail of decide_unclassified: the call could not be labelled
# Phase "proxy-default": explicit/automatic escalation (proxy/escalation.py)
# and the long-first-prompt safety floor. See that module's docstring for the
# trial evidence behind each one.
REASON_EXPLICIT_OPUS_PIN = "explicit_opus_pin"
REASON_EXPLICIT_PREFIX_PIN = "explicit_prefix_pin"
REASON_ESCALATION = "escalation"  # detail carries escalation.REASON_* (contradiction/claude_reask/tool_failures)
REASON_LONG_FIRST_PROMPT = "long_first_prompt_floor"
# ``agent_types`` rule (proxy/agent_types.py): a listed read-only sub-agent moved / any other one kept.
REASON_AGENT_TYPE = "agent_type"
REASON_AGENT_KEPT = "agent_kept"
# Phase "haiku-tier": opt-in body rewrite in place of the thinking floor, see
# the module docstring's ``haiku_rewrite`` entry.
REASON_HAIKU_REWRITE = "haiku_rewrite"
# Haiku 5.5 only: the target was Haiku, the body as sent is one it cannot take (see
# ``haiku_block_reason``), so the call moved up a tier; the ledger's ``tier_haiku_block`` says why.
REASON_HAIKU_BODY = "haiku_body_blocked"
# Quota-aware tiers (proxy/quota_pressure.py), see the module docstring's
# ``quota_pressure`` entry. Defaults pending owner approval (2026-10-03).
REASON_QUOTA_PRESSURE = "quota_pressure"
REASON_ESCALATION_UNDER_PRESSURE = "escalation_under_pressure"
DEFAULT_QUOTA_CAP_AT = 0.70
DEFAULT_QUOTA_MODERATE_AT = 0.90


@dataclass(frozen=True)
class Tier:
    name: str
    model: str
    also: tuple[str, ...] = ()
    thinking: frozenset = frozenset()
    effort: bool = True


@dataclass
class TierDecision:
    requested_model: str | None
    served_model: str | None
    tier: str | None
    reason: str
    switched: bool = False
    switch_cost_usd: float | None = None
    task_type: str | None = None
    complexity: str | None = None
    chain_head: list = field(default_factory=list)
    complexity_score: float | None = None  # complexity_knn P(needs frontier), when consulted
    detail: str | None = None  # e.g. escalation.REASON_* when reason == REASON_ESCALATION
    body_rewrite: str | None = None  # REWRITE_HAIKU when server.py must run translate.for_haiku on the body
    quota_pressure: float | None = None  # max(session, weekly) 0-1 the decision saw, when readable
    quota_state: str | None = None  # quota_pressure.STATE_* (ok / stale / unknown / off)
    # What the policy table said for (task_type, complexity), BEFORE the no-upgrade
    # clamp, the thinking floor, escalation, stickiness and quota pressure moved it.
    # None where the classifier never ran (the early keep / pin returns): not computed.
    proposed_tier: str | None = None
    # Milliseconds per DECISION_PHASES name that ran (P0.9-e); a phase that did
    # not run is absent, never 0.
    phases_ms: dict = field(default_factory=dict)
    # D-31 experiment arm (``proxy/haiku_arm.py``). None unless the turn fell inside the
    # arm's hash share: then ``arm`` is the arm name, ``arm_assignment`` is ``treatment``
    # (served on Haiku despite the pin) or ``ineligible`` (stayed pinned), ``arm_reason``
    # says why, ``arm_bucket`` is the hash position (re-computable from the ids).
    arm: str | None = None
    arm_assignment: str | None = None
    arm_reason: str | None = None
    arm_bucket: float | None = None
    arm_turn: int | None = None  # the turn id hashed with the session id
    # ``haiku_block_reason(body)`` when the decision consulted the Haiku tier and so
    # computed it (P0.9-e: computed at most once, and only then); None = not computed.
    # The proxy reuses it for the ledger's ``tier_haiku_block`` instead of a second pass.
    haiku_block: str | None = None
    # W0-1: which classifier layer decided the class, and its confidence (None = not measured, or
    # the call never reached the classifier). Written to the ledger as cls_layer / cls_confidence.
    cls_layer: str | None = None
    cls_confidence: float | None = None

    # Lane A (``proxy/lane_a.py``): the closed reason and the engine confidence (or None) for a
    # continuation step on a pinned model. None = the lane was not evaluated for this decision.
    lane_a_reason: str | None = None
    lane_a_conf: float | None = None
    # PR3 (N5): which half-open probe this serve is (``LaneABreaker.probe_seq``), so a late outcome of a
    # probe that timed out cannot settle the next one. None = not a probe.
    lane_a_probe_id: int | None = None

    @property
    def rewritten(self) -> bool:
        return self.served_model is not None and self.served_model != self.requested_model


def policy_version(path: str | Path | None = None) -> str:
    """Identity of the tier policy a ledger row was decided under: a 12-hex
    sha256 over the policy file's bytes plus the router version. Changes when
    either the YAML or the router release changes, so rows from before and
    after a policy edit are separable. ``"unreadable"`` if the file cannot be
    read (never raises: it is called at proxy start and must not cost a call)."""
    from llm_router import __version__

    target = Path(path or DEFAULT_POLICY_PATH).expanduser()
    try:
        raw = target.read_bytes()
    except OSError:
        return "unreadable"
    return hashlib.sha256(raw + b"\0" + str(__version__).encode("utf-8")).hexdigest()[:12]


def tier_model(name: str, path: str | Path | None = None) -> str | None:
    """Model id of tier ``name`` in the policy the proxy loads, or None.

    Same file the proxy reads: ``path``, else ``LLM_ROUTER_PROXY_TIER_POLICY``,
    else the bundled ``claude_tiers.yaml``; parsed by ``ClaudeTierPolicy.load``.
    Hooks use this instead of a literal model id (plan v16 P0.2: auto-route
    kept sending ``/model claude-opus-4-6`` after the opus tier moved on).
    None when the file is missing or invalid, or has no such tier.
    """
    import os

    target = path or os.environ.get("LLM_ROUTER_PROXY_TIER_POLICY") or None
    try:
        tier = ClaudeTierPolicy.load(target).by_name.get(name)
    except (OSError, ValueError, TypeError, ImportError):
        return None
    return tier.model if tier is not None else None


def _pure_rules(text: str) -> dict:
    from llm_router.proxy import backends

    return backends.tier_classify_pure(text)


def _pure_engine(text: str):
    from llm_router import engine

    return engine.compute(text, cache=False)


async def _default_classify(text: str) -> dict:
    # Looked up at call time so tests can stub ``backends.tier_classify``.
    from llm_router.proxy import backends

    return await backends.tier_classify(text, None, anthropic=True)


#: The decision's phases (PLAN v16 P0.9-e), in milliseconds on
#: ``TierDecision.phases_ms`` and the ledger's ``tier_phases_ms``. Their sum is
#: the "proxy decision" the PRD's 50 ms heuristic bar applies to.
DECISION_PHASES: tuple[str, ...] = ("classify", "quota_read", "stickiness", "haiku_checks")


class _Phases:
    """Wall time per named phase. ``with phases("classify"): ...``."""

    __slots__ = ("ms", "_name", "_t")

    def __init__(self) -> None:
        self.ms: dict[str, float] = {}

    def __call__(self, name: str) -> "_Phases":
        self._name = name
        return self

    def __enter__(self) -> "_Phases":
        self._t = time.perf_counter()
        return self

    def __exit__(self, *exc: object) -> bool:
        self.add(self._name, (time.perf_counter() - self._t) * 1000.0)
        return False

    def add(self, name: str, ms: float) -> None:
        self.ms[name] = self.ms.get(name, 0.0) + ms


#: Where ``_approx_context_tokens`` leaves its result while a ``_HaikuBlock`` runs the body check (PR3, N4).
_CTX_SINK: "contextvars.ContextVar[list[int] | None]" = contextvars.ContextVar("lr_ctx_sink", default=None)


class _HaikuBlock:
    """``haiku_block_reason`` of one request body, computed at most once per decision
    and only when the decision actually consults the Haiku tier, timed into the
    ``haiku_checks`` phase (P0.9-e).

    The check serializes the whole body (``_approx_context_tokens``): 3-12 ms on the
    0.5-2.8 MB bodies Claude Code sends, and it ran on every classified call -- twice
    when the classifier proposed Haiku (the proxy re-ran it for ``tier_haiku_block``)
    and up to three times with ``haiku_rewrite`` and quota pressure on. The verdict
    is a pure function of the body, so computing it lazily and once changes no
    decision."""

    __slots__ = ("_body", "_fold", "_model", "_phases", "reason", "tokens")

    def __init__(self, body: dict, fold_system: bool, phases: "_Phases", model: str | None = None) -> None:
        self._body, self._fold, self._model, self._phases = body, fold_system, model, phases
        self.reason: str | None = None
        # The chars/4 context estimate the check made on the way, or None when it stopped before it (a
        # media / tools block). Lane A's cache rule reuses it instead of serializing the body again (PR3 N4).
        self.tokens: int | None = None

    def __call__(self) -> str:
        if self.reason is None:
            sink: list[int] = []
            token = _CTX_SINK.set(sink)
            try:
                with self._phases("haiku_checks"):
                    self.reason = haiku_block_reason(self._body, fold_system=self._fold, model=self._model)
            finally:
                _CTX_SINK.reset(token)
            self.tokens = sink[-1] if sink else None
        return self.reason


class _Lazy:
    """A bool computed on first use (``bool(x)``), then remembered."""

    __slots__ = ("_fn", "_value")

    def __init__(self, fn) -> None:
        self._fn, self._value = fn, None

    def __bool__(self) -> bool:
        if self._value is None:
            self._value = bool(self._fn())
        return self._value


class _TimedSticky:
    """The decision's view of ``Stickiness``: every lookup and write is timed
    into the ``stickiness`` phase."""

    __slots__ = ("_s", "_p")

    def __init__(self, sticky: Stickiness, phases: _Phases) -> None:
        self._s, self._p = sticky, phases

    def get(self, key):
        with self._p("stickiness"):
            return self._s.get(key)

    def record(self, *args, **kwargs):
        with self._p("stickiness"):
            return self._s.record(*args, **kwargs)

    def is_cold(self, state) -> bool:
        with self._p("stickiness"):
            return self._s.is_cold(state)

    def note_served(self, *args, **kwargs):
        with self._p("stickiness"):
            return self._s.note_served(*args, **kwargs)

    def served_warm(self, *args, **kwargs):
        with self._p("stickiness"):
            return self._s.served_warm(*args, **kwargs)


def with_complexity_knn(base=None):
    """Wrap a ``classify`` callable with the Phase 2.1 learned score.

    The wrapped result's ``complexity`` is moved across the frontier boundary
    by ``complexity_knn`` (``frontier_complexity``) and carries
    ``complexity_score``; when the score abstains (no artifact, embedder down)
    the base classification is returned unchanged with ``complexity_score``
    None. The module is looked up at call time so tests can stub it.
    """
    base = base or _default_classify

    async def classify(text: str) -> dict:
        from llm_router import complexity_knn

        choice = dict(await base(text))
        ks = await complexity_knn.complexity_score(text)
        if ks is None:
            choice["complexity_score"] = None
            return choice
        from llm_router import classifier_health

        # P3.6-b: both live deciders answered; one text-free row {ts, rules_tier, knn_tier, source}
        classifier_health.record_agreement(choice.get("complexity"), ks.needs_frontier)
        moved = complexity_knn.frontier_complexity(choice.get("complexity"), ks.needs_frontier)
        if moved != choice.get("complexity"):
            choice["layer"], choice["confidence"] = "knn", None  # W0-1: the kNN score decided the tier
        choice["complexity"] = moved
        choice["complexity_score"] = round(ks.score, 4)
        return choice

    return classify


def _canonical(model: str | None) -> str | None:
    if not model:
        return None
    from llm_router import pricing

    return pricing.resolve(model) or model.strip().lower()


def _has_media(body: dict) -> bool:
    """True when any message in the WHOLE transcript (not just the newest
    turn -- ``steps._newest_turn_has_media`` is a different, narrower check
    used for step eligibility) carries an image or document, including one
    nested inside a ``tool_result``. Haiku serving is excluded on sight of
    either: this rewrite only targets the narrow text-only class."""
    for m in non_system(body.get("messages") or []):
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("image", "document"):
                return True
            inner = block.get("content")
            if block.get("type") == "tool_result" and isinstance(inner, list):
                if any(isinstance(x, dict) and x.get("type") in ("image", "document") for x in inner):
                    return True
    return False


def _has_mid_conversation_system_message(body: dict) -> bool:
    """True when any entry in ``messages`` -- including the ones
    ``non_system()`` filters out, which is the point here -- has
    ``role: "system"``.

    Found live, not in any doc: Claude Code 2.1.285 (beta flags
    ``mid-conversation-system-2026-04-07`` and ``per-turn-control-2026-07-01``)
    sends one of these on every call, carrying the per-turn
    ``output_config.effort`` -- it is not an occasional mid-conversation
    event, it is standard shape. ``for_haiku`` strips a top-level
    ``output_config``, but this one lives on the message, which
    ``non_system()``-based scans (``_has_media``, ``_only_custom_tools``)
    never see, since they exist to skip exactly this role. Haiku 4.5
    rejects the role outright -- a live smoke call got back
    ``{"type":"invalid_request_error","message":"role 'system' is not
    supported on this model"}`` -- and dropping the message instead of
    the whole rewrite would silently discard real content (environment
    info, reminders) and/or an effort change the turn actually made, so
    by default this is an eligibility exclusion. With ``haiku_fold_system:
    true`` (M0.7, off by default, smoke-tested only) ``for_haiku`` instead
    folds each such message into a ``<system-reminder>`` text block of a user
    message, keeping the text and dropping only the effort control. Whether
    the CURRENT Claude Code still sends the message on every call is not
    checked by this docstring: ``has_mid_system`` in the proxy ledger (M0.5)
    measures it."""
    return any(isinstance(m, dict) and m.get("role") == "system" for m in body.get("messages") or [])


# Public name for the ledger (proxy/server.py); the tests keep the private one.
has_mid_conversation_system_message = _has_mid_conversation_system_message

#: Why a body cannot go to Haiku, as ``tier_haiku_block`` in the ledger (M0.5).
HAIKU_BLOCK_SYSTEM_MESSAGE = "system_message"
HAIKU_BLOCK_MEDIA = "media"
HAIKU_BLOCK_BUILTIN_TOOLS = "builtin_tools"
HAIKU_BLOCK_CONTEXT = "context"
HAIKU_BLOCK_PARAMS = "params"  # Haiku 5.5 only: sampling parameters or an assistant prefill it 400s on
HAIKU_BLOCK_NONE = "none"


def haiku_block_reason(body: dict, *, fold_system: bool = False, model: str | None = None) -> str:
    """The first reason this body cannot be sent to Haiku, else ``"none"``.

    One of ``system_message | media | builtin_tools | context | none``. The checks
    are the ones ``ClaudeTierPolicy._haiku_body_ok`` has always made, so a body is
    eligible exactly when this returns ``"none"``. The mid-conversation system
    message is listed first so the ledger attributes a body that fails several
    checks to the one the fold (M0.7) would remove. With ``fold_system`` (the policy's
    ``haiku_folds_system``) that check is skipped: ``translate.for_haiku`` folds the
    message into a user message. The policy's own question ("is there a haiku tier at
    all") is not a body property and is not asked here.

    ``model`` is the Haiku the tier serves (``ClaudeTierPolicy.haiku_model``). Anything but
    ``claude-haiku-5-5`` gets the 4.5 checks above. Haiku 5.5 accepts the system role
    (platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages, fetched
    2026-10-10: "available on ... Claude Sonnet 5.5, and Claude Haiku 5.5"), so that check is
    skipped, and the context limit is ``haiku55_context_limit(body)``; instead a body that sets
    ``temperature`` != 1, ``top_p`` != 0.99, any ``top_k``, or ends on an assistant turn
    (prefill) is ``params``: each is a 400 there (migration guide, "Remove sampling
    parameters", "Replace assistant prefill")."""
    legacy = haiku_is_legacy(model)
    if legacy and not fold_system and _has_mid_conversation_system_message(body):
        return HAIKU_BLOCK_SYSTEM_MESSAGE
    if _has_media(body):
        return HAIKU_BLOCK_MEDIA
    if not _only_custom_tools(body):
        return HAIKU_BLOCK_BUILTIN_TOOLS
    if not legacy and _has_haiku55_rejected_params(body):
        return HAIKU_BLOCK_PARAMS
    if _approx_context_tokens(body) > (HAIKU_MAX_CONTEXT_TOKENS if legacy else haiku55_context_limit(body)):
        return HAIKU_BLOCK_CONTEXT
    return HAIKU_BLOCK_NONE


def _has_haiku55_rejected_params(body: dict) -> bool:
    """Per the migration guide: ``temperature`` != 1, ``top_p`` != 0.99, any ``top_k``, both
    ``temperature`` and ``top_p``, an assistant prefill, ``thinking`` other than adaptive
    (``enabled`` is rewritten to adaptive, so it passes; ``disabled`` 400s at effort xhigh/max;
    ``between_tools`` is Sonnet 5.5 only), and ``max_tokens`` over 128K."""
    if body.get("temperature") is not None and body.get("top_p") is not None:
        return True
    th = body.get("thinking")
    ttype = th.get("type") if isinstance(th, dict) else None
    if ttype not in (None, "adaptive", "enabled"):
        oc = body.get("output_config")
        effort = oc.get("effort") if isinstance(oc, dict) else None
        if ttype != "disabled" or effort in ("xhigh", "max"):
            return True
        if ttype == "disabled":
            # "With thinking: disabled, effort can't change mid-conversation: a per-message
            # output_config.effort that differs from the level in effect returns a 400"
            # (build-with-claude/effort, Haiku 5.5). In effect: the top-level effort, else
            # the default `medium`, then each earlier per-message level.
            level = effort or "medium"
            for m in body.get("messages") or []:
                moc = m.get("output_config") if isinstance(m, dict) and m.get("role") == "system" else None
                if isinstance(moc, dict) and moc.get("effort") is not None:
                    if moc["effort"] != level:
                        return True
    if isinstance(body.get("max_tokens"), int) and body["max_tokens"] > HAIKU55_MAX_OUTPUT_TOKENS:
        return True
    if body.get("temperature") not in (None, 1):
        return True
    if body.get("top_p") not in (None, 0.99):
        return True
    if body.get("top_k") is not None:
        return True
    msgs = body.get("messages")
    return bool(msgs) and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "assistant"


def _only_custom_tools(body: dict) -> bool:
    """True when every client tool is a plain custom function (no ``type``,
    or ``type: "custom"``). Anthropic's built-in server tools (bash,
    text_editor, computer, web_search, code_execution, ...) carry a
    model-specific ``type`` id and are excluded from this narrow rewrite --
    Claude Code's own tool calls are all custom (``tests/fixtures/proxy/
    continuation_request.json`` has none with a ``type``)."""
    for t in body.get("tools") or []:
        if isinstance(t, dict) and t.get("type") not in (None, "custom"):
            return False
    return True


def _approx_context_tokens(body: dict) -> int:
    """Fast chars/4 estimate (``token_budget.estimate_tokens``) of what the
    call sends as context: messages, system prompt, and tool schemas. A
    hot-path approximation, not a token count Anthropic would bill -- the
    eligibility check below leaves a 25% margin under Haiku's real 200K
    window specifically because of this estimate's error."""
    from llm_router.token_budget import estimate_tokens

    parts = [json.dumps(body.get("messages") or []), json.dumps(body.get("system") or ""),
             json.dumps(body.get("tools") or [])]
    n = estimate_tokens("".join(parts))
    sink = _CTX_SINK.get()
    if sink is not None:
        sink.append(n)  # a ``_HaikuBlock`` is watching: it keeps the estimate for lane A's cache rule
    return n


class ClaudeTierPolicy:
    """(task_type, complexity) -> Claude tier, with the no-downgrade rules."""

    def __init__(self, tiers: list[Tier], route: dict[str, dict[str, str]], *,
                 allow_upgrade: bool = False, pinned_models: tuple[str, ...] = (),
                 cold_gap_s: float = 3600.0, switch_after_first_call: bool = False,
                 conversation_level: bool = False, classify=None,
                 complexity_knn: bool = False, haiku_rewrite: bool = False,
                 haiku_fold_system: bool = False, quota_pressure: dict | None = None, quota=None,
                 haiku_arm_share: float = 0.0, haiku_arm_eligible=None,
                 lane_a_config: lane_a.LaneAConfig | None = None,
                 agent_types_rule: agent_types.AgentTypes | None = None) -> None:
        if not tiers:
            raise ValueError("tier policy has no tiers")
        self.tiers = tiers
        self.rank = {t.name: i for i, t in enumerate(tiers)}
        self.by_name = {t.name: t for t in tiers}
        for task, table in route.items():
            for cx, name in table.items():
                if name not in self.by_name:
                    raise ValueError(f"route {task}.{cx} names unknown tier {name!r}")
        if "default" not in route:
            raise ValueError("tier policy route needs a `default` table")
        self.route = route
        self.allow_upgrade = allow_upgrade
        self.pinned = frozenset(filter(None, (_canonical(m) for m in pinned_models)))
        self.cold_gap_s = cold_gap_s
        self.switch_after_first_call = switch_after_first_call
        self.conversation_level = conversation_level
        # Phase 2 hook point: a kNN scorer replaces this callable only, never
        # a callsite in server.py. ``decide()``'s own ``classify=`` argument
        # (per call, mainly for tests) wins over this one when both are given.
        # ``complexity_knn: true`` in the policy YAML plugs the Phase 2.1 score
        # in exactly here, as a wrapper on that callable (off by default).
        self.complexity_knn = complexity_knn
        # ``haiku_rewrite: true`` serves eligible turns on the Haiku tier by
        # rewriting the body (see ``_haiku_eligible``); OFF by default.
        self.haiku_rewrite = haiku_rewrite
        # Set by ``load`` (and the proxy's Haiku guard) when the guard's override file
        # (``proxy/haiku_guard.py``, ``tier_overrides.json``) turned the rewrite off: the
        # override's {haiku_rewrite, reason, ts}. None = the YAML value stands.
        self.haiku_override: dict | None = None
        # ``haiku_fold_system: true`` (M0.7, OFF by default) makes a body with a
        # mid-conversation ``role: "system"`` message eligible for Haiku: the rewrite
        # folds it into a user message (``translate.fold_system_messages``). Only
        # effective together with ``haiku_rewrite`` (``haiku_folds_system``).
        if not isinstance(haiku_fold_system, bool):
            raise ValueError(f"haiku_fold_system must be true or false, got {haiku_fold_system!r}")
        self.haiku_fold_system = haiku_fold_system
        # D-31: share of simple Q&A turns served on Haiku despite ``pinned_models``. 0 = off.
        # Read once at load: changing it needs a proxy restart.
        self.haiku_arm_share = haiku_arm.parse_share(haiku_arm_share)
        self.haiku_arm_eligible = haiku_arm.parse_eligible(haiku_arm_eligible)
        # Lane A: Haiku for confident continuation steps despite ``pinned_models``. Needs this
        # YAML key AND ``LLM_ROUTER_PROXY_LANE_A=on`` AND ``haiku_rewrite`` to serve (default off).
        self.lane_a = lane_a_config or lane_a.LaneAConfig()
        # PR2: the conversation memory (cache rule, consecutive cap) and, only when the YAML switch is
        # on, the breaker + failure feed. A lane that is off holds neither state nor files nor tasks.
        self._lane_turns = lane_a.TurnMemory()
        self.lane_runtime = None
        if self.lane_a.enabled:
            from llm_router.proxy.lane_a_breaker import LaneARuntime

            self.lane_runtime = LaneARuntime(self.lane_a.breaker)
        self.agent_types = agent_types_rule  # None = off: sub-agents get the same policy as any call
        self._classify = with_complexity_knn(classify) if complexity_knn else classify
        # Quota pressure step (``quota_pressure:`` in the policy YAML). ``quota``
        # is a ``() -> QuotaReading`` hook for tests; the default reads the
        # cached usage.json with the configured staleness limit.
        if quota_pressure is not None and not isinstance(quota_pressure, dict):
            raise ValueError("quota_pressure must be a mapping")
        qp = dict(quota_pressure or {})
        self.quota_enabled = bool(qp.get("enabled", True))
        self.quota_cap_at = float(qp.get("cap_at", DEFAULT_QUOTA_CAP_AT))
        self.quota_moderate_at = float(qp.get("moderate_at", DEFAULT_QUOTA_MODERATE_AT))
        self.quota_max_age_s = float(qp.get("max_age_s", quota_pressure_mod.DEFAULT_MAX_AGE_S))
        if not 0.0 <= self.quota_cap_at <= self.quota_moderate_at:
            raise ValueError("quota_pressure needs 0 <= cap_at <= moderate_at")
        self._quota = quota
        # Stamped on every proxy ledger row (tier_policy_version). ``load`` sets
        # it from the file; a policy built from a dict has no file to hash.
        self.policy_version: str | None = None
        self._ids: dict[str, Tier] = {}
        for t in tiers:
            for mid in (t.model, *t.also):
                self._ids[_canonical(mid)] = t

    # ── construction ────────────────────────────────────────────────────────

    @classmethod
    def from_dict(cls, data: dict, *, conversation_level: bool = False, classify=None,
                  quota=None) -> "ClaudeTierPolicy":
        tiers = []
        for t in data.get("tiers") or []:
            if not isinstance(t, dict) or not t.get("name") or not t.get("model"):
                raise ValueError(f"tier entry needs name and model: {t!r}")
            thinking = frozenset(t.get("thinking") or ())
            bad = thinking - set(THINKING_TYPES)
            if bad:
                raise ValueError(f"tier {t['name']}: unknown thinking type(s) {sorted(bad)}")
            tiers.append(Tier(str(t["name"]), str(t["model"]), tuple(t.get("also") or ()), thinking,
                              bool(t.get("effort", True))))
        stick = data.get("stickiness") or {}
        return cls(tiers, {str(k): dict(v or {}) for k, v in (data.get("route") or {}).items()},
                   allow_upgrade=bool(data.get("allow_upgrade", False)),
                   pinned_models=tuple(data.get("pinned_models") or ()),
                   cold_gap_s=float(stick.get("cold_gap_s", 3600.0)),
                   switch_after_first_call=bool(stick.get("switch_after_first_call", False)),
                   conversation_level=conversation_level, classify=classify,
                   complexity_knn=bool(data.get("complexity_knn", False)),
                   haiku_rewrite=bool(data.get("haiku_rewrite", False)),
                   haiku_fold_system=data.get("haiku_fold_system", False),
                   quota_pressure=data.get("quota_pressure"), quota=quota,
                   haiku_arm_share=data.get("haiku_arm_share"),
                   haiku_arm_eligible=data.get("haiku_arm_eligible"),
                   lane_a_config=lane_a.parse_config(data.get("lane_a")),
                   agent_types_rule=agent_types.parse(data.get("agent_types"), [t.name for t in tiers]))

    @classmethod
    def load(cls, path: str | Path | None = None, *, conversation_level: bool = False,
              classify=None) -> "ClaudeTierPolicy":
        import yaml

        target = Path(path or DEFAULT_POLICY_PATH)
        try:
            data = yaml.safe_load(target.expanduser().read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ValueError(f"tier policy {target} is not valid YAML: {exc}") from None
        if not isinstance(data, dict):
            raise ValueError(f"tier policy {target} is not a mapping")
        policy = cls.from_dict(data, conversation_level=conversation_level, classify=classify)
        policy.policy_version = policy_version(target)
        # The Haiku guard's override file beats the YAML (P0.11, D-20): it can turn
        # ``haiku_rewrite`` off, never on. Deleting the file restores the YAML value.
        from llm_router.proxy import haiku_guard

        haiku_guard.apply_override(policy)
        return policy

    # ── lookups ─────────────────────────────────────────────────────────────

    def tier_of(self, model: str | None) -> Tier | None:
        return self._ids.get(_canonical(model)) if model else None

    def family_tier(self, model: str | None) -> str | None:
        """The ledger label for a model that is NOT a configured tier: the name of
        the configured tier that is a word of the id (a Haiku 5.5 id -> ``haiku``),
        else None. A label only, never a routing target: serving such a request on
        the tier's ``model`` would move Haiku 5.5 onto whatever older Haiku the
        policy configures, a different and, for Haiku 4.5, ten times pricier model
        (docs/BUGS.md HAIKU55-1). Model ids stay in the policy YAML, not here."""
        words = set(re.split(r"[^a-z0-9]+", model.lower())) if model else set()
        return next((t.name for t in self.tiers if t.name.lower() in words), None)

    def tier_for(self, task_type: str | None, complexity: str | None) -> Tier | None:
        name = (self.route.get(task_type or "") or {}).get(complexity or "") or \
            self.route["default"].get(complexity or "")
        return self.by_name.get(name) if name else None

    @staticmethod
    def _accepts(tier: Tier, thinking: str | None, effort: bool) -> bool:
        return (thinking is None or thinking in tier.thinking) and (not effort or tier.effort)

    def _allowed(self, tier: Tier, requested: Tier, thinking: str | None, effort: bool,
                 haiku_ok: bool = False) -> bool:
        if not self.allow_upgrade and self.rank[tier.name] > self.rank[requested.name]:
            return False
        return self._accepts(tier, thinking, effort) or self._rewritable(tier, haiku_ok)

    @property
    def haiku_model(self) -> str | None:
        """The model the ``haiku`` tier serves (None without a haiku tier)."""
        tier = self.by_name.get("haiku")
        return tier.model if tier is not None else None

    @property
    def haiku_folds_system(self) -> bool:
        """True when a mid-conversation system message is folded for Haiku: the fold
        runs inside the Haiku rewrite, so it needs ``haiku_rewrite`` as well. Never for
        Haiku 5.5, which takes the system role as sent (and the fold would drop the
        per-turn effort it carries)."""
        return self.haiku_fold_system and self.haiku_rewrite and haiku_is_legacy(self.haiku_model)

    def _rewritable(self, tier: Tier, haiku_ok) -> bool:
        """True when ``tier`` is the Haiku tier and this body may be rewritten for it.
        ``haiku_ok`` is read last: in ``_decide`` it is lazy (``_Lazy``), so the body
        check runs only when the Haiku tier is the one being considered."""
        haiku = self.by_name.get("haiku")
        return haiku is not None and tier.name == haiku.name and bool(haiku_ok)

    def _haiku_eligible(self, body: dict, block: "_HaikuBlock | None" = None) -> bool:
        """The narrow class of turns the Haiku rewrite may serve.

        Needs ``haiku_rewrite`` on, a ``haiku`` tier in the policy, no images or
        documents anywhere in the conversation, only custom (client-defined)
        tools -- Anthropic built-in/server tools are not assumed to be
        supported -- no mid-conversation ``role: "system"`` message
        (``_has_mid_conversation_system_message`` -- Haiku 400s on the role
        itself, and this is the gate that currently excludes real Claude Code
        2.1.285 traffic, which sends one on every call) -- and an approximate
        context under ``HAIKU_MAX_CONTEXT_TOKENS`` (Haiku 4.5's window is
        200K, the other tiers' is 1M; ``haiku55_context_limit`` for Haiku 5.5). Whether the turn is simple/mechanical
        is the classifier's call, made by ``decide``.
        """
        if not self.haiku_rewrite:
            return False
        return self._haiku_body_ok(body, block)

    def _haiku_body_ok(self, body: dict, block: "_HaikuBlock | None" = None) -> bool:
        """Body-shape eligibility for Haiku (no media, custom tools only, no
        mid-conversation system message, size), independent of the
        ``haiku_rewrite`` flag: a body Haiku would 400 must never be sent to it,
        rewritten or not."""
        if "haiku" not in self.by_name:
            return False
        reason = block() if block is not None else haiku_block_reason(
            body, fold_system=self.haiku_folds_system, model=self.haiku_model)
        return reason == HAIKU_BLOCK_NONE

    # ── the decision ────────────────────────────────────────────────────────

    def _read_quota(self) -> "quota_pressure_mod.QuotaReading":
        """The pressure reading for this call; any failure is ``unknown``."""
        if not self.quota_enabled:
            return quota_pressure_mod.QuotaReading(None, quota_pressure_mod.STATE_OFF)
        try:
            if self._quota is not None:
                return self._quota()
            return quota_pressure_mod.read(max_age_s=self.quota_max_age_s)
        except Exception:  # noqa: BLE001 - fail open: a bad reading never costs a call
            return quota_pressure_mod.QuotaReading(None, quota_pressure_mod.STATE_UNKNOWN)

    def _pressure_cap(self, tier: Tier, pressure: float | None, thinking: str | None,
                      effort: bool) -> Tier | None:
        """The Sonnet tier when ``pressure`` is at or above ``cap_at`` and
        ``tier`` ranks above Sonnet, else None (no change)."""
        cap = self.by_name.get("sonnet")
        if pressure is None or pressure < self.quota_cap_at or cap is None:
            return None
        if self.rank[tier.name] <= self.rank[cap.name] or not self._accepts(cap, thinking, effort):
            return None
        return cap

    def _lane_on(self) -> bool:
        """All three switches: YAML ``lane_a.enabled``, env ``LLM_ROUTER_PROXY_LANE_A``, ``haiku_rewrite``."""
        return bool(self.lane_a.enabled and lane_a.env_on() and self.haiku_rewrite)

    def lane_a_unserved(self, body: dict, session_id: str | None) -> None:
        """The proxy sent a lane A step to Haiku but the pinned model answered it (retry): the prefix
        was not moved, so the cache rule must not count this step as a Haiku step."""
        self._lane_turns.forget(conversation_key(body, session_id))

    async def _lane_a(self, body: dict, session_id: str | None, classify, requested: str | None, req_tier: Tier,
                      phases: _Phases, block: "_HaikuBlock | None") -> "lane_a.LaneAOutcome":
        """Lane A on a ``pinned_models`` request: why the step stays pinned, or that it may be
        served on the Haiku tier. The gates run in this order (first failure wins) WHETHER OR NOT
        a switch is on, so the ledger measures the eligible share with serving off; the switches
        (YAML ``lane_a.enabled``, env ``LLM_ROUTER_PROXY_LANE_A``, ``haiku_rewrite``) are read last.
        Never raises: any error is reason ``error`` and the step stays pinned."""
        out = lane_a.LaneAOutcome
        try:
            kind = step_kind(body)
            if kind != STEP_CONTINUATION:
                return out(lane_a.R_PINNED_TURN if kind in (STEP_TURN_FIRST, STEP_SUBAGENT_FIRST,
                                                           STEP_SUBAGENT_TURN, STEP_HARNESS_TURN)
                           else lane_a.R_NOT_CONTINUATION)
            if not has_client_tools(body):
                return out(lane_a.R_NOT_CONTINUATION)
            if not is_main_thread(body):
                return out(lane_a.R_NOT_MAIN_THREAD)
            try:
                skind = await asyncio.to_thread(session_kind.kind_of, session_id)  # tag-file read
            except Exception:  # noqa: BLE001 - unknown kind: not organic
                skind = "unknown"
            if skind not in haiku_arm.ORGANIC_KINDS:
                return out(lane_a.R_SESSION_KIND)
            if escalation.explicit_pin(body) is not None or user_pinned_model(body):
                return out(lane_a.R_PINNED_BY_USER)
            if escalation.correction_signal(body) is not None:
                return out(lane_a.R_CORRECTION)
            if prev_tool_class(body) not in self.lane_a.prev_tool_classes:
                return out(lane_a.R_NOT_ALLOWLISTED)
            haiku = self.by_name.get("haiku")
            if haiku is None or self.rank[req_tier.name] <= self.rank[haiku.name]:
                return out(lane_a.R_NO_HAIKU_TIER)
            text = tier_text(body)
            key = conversation_key(body, session_id)
            sig = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]

            def done(*a, **kw):
                o = out(*a, **kw)
                o.key, o.sig = key, sig
                return o

            with phases("classify"):
                # Side-effect free (PR1 repair): no shadow row, no decision cache or ledger row, no
                # Ollama embed, no classifier_health write, no sqlite on the event loop. An explicit
                # ``classify`` (the test seam) is honoured; the knn wrapper never is.
                seam = classify or (None if self.complexity_knn else self._classify)
                rules = await seam(text) if seam is not None else await asyncio.to_thread(_pure_rules, text)
                dec = await asyncio.to_thread(_pure_engine, text) if text else None
            conf = lane_a.clean_conf(dec.confidence) if dec is not None else None
            if dec is None or conf is None or dec.layer == "fallback":
                return done(lane_a.R_CONF_UNAVAILABLE)
            # L1 only (a cache hit counts when it was an L1 verdict); abstain or below tau is low.
            if not str(dec.reason).startswith("L1 ") or dec.abstain or conf < self.lane_a.tau:
                return done(lane_a.R_LOW_CONF, conf)
            task, cx = rules.get("task_type"), rules.get("complexity")
            tier = self.tier_for(task, cx)
            if (dec.tier != "haiku" or tier is None or tier.name != "haiku"
                    or (dec.task_type, dec.complexity) != (task, cx)):
                return done(lane_a.R_ENGINE_DISAGREE, conf)
            if not self._haiku_body_ok(body, block):
                return done(lane_a.R_HAIKU_BODY, conf)
            # Loop guard, then the cache rule (PR2): both are read-only on the conversation memory.
            run = self._lane_turns.get(key, sig)
            if run >= self.lane_a.max_consecutive:
                return done(lane_a.R_CONSEC_CAP, conf)
            if run == 0:  # not on Haiku yet this turn: the prefix would be written again there
                # PR3 (N4): the body check above already estimated the context size; reuse it, so no second
                # serialization of the whole body runs on the loop (also with the lane off).
                ctx = block.tokens if block is not None and block.tokens is not None else _approx_context_tokens(body)
                cost = switch_cost_usd(haiku.model, ctx)
                if cost is None or cost >= self.lane_a.max_switch_usd:
                    return done(lane_a.R_SWITCH_COST, conf)
            if not self._lane_on():
                return done(lane_a.R_ELIGIBLE, conf)
            # Serve branch: every switch is on and the step is otherwise eligible. Only here may the
            # veto embed (D-297) or the breaker be consulted, so a lane that is off does neither.
            if self.complexity_knn:
                from llm_router import complexity_knn

                ks = await complexity_knn.complexity_score(text)
                if ks is not None and ks.needs_frontier:
                    return done(lane_a.R_KNN_VETO, conf)
            allowed, probe = (await self.lane_runtime.breaker.admit()) if self.lane_runtime else (False, False)
            if not allowed:
                return done(lane_a.R_BREAKER_OPEN, conf)
            o = done(lane_a.R_SERVED, conf, True, task, cx, list(rules.get("chain_head") or [])[:4])
            o.probe = probe
            # No await between admit() and here: probe_seq is the id admit() just issued.
            o.probe_id = self.lane_runtime.breaker.probe_seq if probe else None
            return o
        except Exception:  # noqa: BLE001 - lane A never costs a call: stay pinned
            return out(lane_a.R_ERROR)

    async def _pinned_or_arm(self, body: dict, session_id: str | None, classify, requested: str | None,
                             req_tier: Tier, phases: _Phases,
                             block: "_HaikuBlock | None" = None, sticky=None) -> TierDecision:
        """A ``pinned_models`` request: lane A may serve a confident continuation step on Haiku
        (default off); otherwise the request goes to the D-31 arm (``_pinned_arm_or_keep``), and
        the lane's reason and confidence ride on the decision either way."""
        lane = await self._lane_a(body, session_id, classify, requested, req_tier, phases, block)
        if lane.key is not None and self._lane_on():
            self._lane_turns.note(lane.key, lane.sig, served=lane.serve, capped=lane.reason == lane_a.R_CONSEC_CAP)
        if lane.serve:
            haiku = self.by_name["haiku"]
            return TierDecision(requested, haiku.model, haiku.name, REASON_HAIKU_REWRITE, switched=True,
                                task_type=lane.task_type, complexity=lane.complexity,
                                body_rewrite=REWRITE_HAIKU, proposed_tier=haiku.name,
                                chain_head=lane.chain_head, lane_a_reason=lane.reason,
                                lane_a_conf=lane.conf, detail=lane_a.DETAIL_PROBE if lane.probe else None,
                                lane_a_probe_id=lane.probe_id)
        decision = await self._pinned_arm_or_keep(body, session_id, classify, requested, req_tier, phases, block,
                                                  sticky)
        decision.lane_a_reason, decision.lane_a_conf = lane.reason, lane.conf
        return decision

    async def _pinned_arm_or_keep(self, body: dict, session_id: str | None, classify, requested: str | None,
                                  req_tier: Tier, phases: _Phases,
                                  block: "_HaikuBlock | None" = None, sticky=None) -> TierDecision:
        """A ``pinned_models`` request: kept, unless the D-31 arm takes the turn.

        The hash decides first, so the classifier runs only for the in-bucket turns
        (about ``haiku_arm_share`` of them). Every gate below reuses an existing rule.
        Stickiness is neither read nor written: a pinned conversation has no tier state, except that
        with ``LLM_ROUTER_TIER_COLD_CACHE_ONLY`` the cache age of the requested model is read (see
        ``cache_cost.cold_cache_only``): a warm cache keeps the pin (``WHY_WARM_CACHE``)."""
        def keep() -> TierDecision:
            return TierDecision(requested, requested, req_tier.name, REASON_CONFIG_PINNED)

        # haiku_rewrite off (YAML, or the Haiku guard's override file) switches the arm off too.
        if self.haiku_arm_share <= 0.0 or not self.haiku_rewrite:
            return keep()
        turn_id = len(non_system(body.get("messages") or []))
        bucket = haiku_arm.in_arm(session_id, turn_id, self.haiku_arm_share)
        if bucket is None:
            return keep()

        def stay(why: str, task: str | None = None, cx: str | None = None) -> TierDecision:
            d = keep()
            d.arm, d.arm_assignment, d.arm_reason, d.arm_bucket = (
                haiku_arm.ARM_NAME, haiku_arm.INELIGIBLE, why, bucket)
            d.arm_turn = turn_id
            d.task_type, d.complexity = task, cx
            return d

        haiku = self.by_name.get("haiku")
        if not has_client_tools(body):
            return stay(haiku_arm.WHY_SIDE_CALL)
        kind = step_kind(body)
        if kind == STEP_SUBAGENT_TURN:
            return stay(haiku_arm.WHY_NOT_MAIN_THREAD)  # sub-agent follow-up: SendMessage, notification
        if kind == STEP_HARNESS_TURN:
            return stay(haiku_arm.WHY_HARNESS_TURN)  # main thread, newest turn only a notification / echo
        if kind != STEP_TURN_FIRST:
            return stay(haiku_arm.WHY_NOT_TURN_FIRST)  # continuation or sub-agent first call
        if not haiku_arm.is_main_thread(body):
            return stay(haiku_arm.WHY_NOT_MAIN_THREAD)  # unreachable since TURNFIRST-1; kept as a guard
        try:
            kind = session_kind.kind_of(session_id)
        except Exception:  # noqa: BLE001 - unknown kind: do not arm
            kind = "unknown"
        if kind not in haiku_arm.ORGANIC_KINDS:
            return stay(haiku_arm.WHY_SESSION_KIND)
        if haiku is None:
            return stay(haiku_arm.WHY_NO_HAIKU_TIER)
        if self.rank[req_tier.name] <= self.rank[haiku.name]:
            return stay(haiku_arm.WHY_NOT_ABOVE_HAIKU)
        pin = escalation.explicit_pin(body)
        if pin is not None:
            return stay(haiku_arm.WHY_OPUS_PIN if pin == "opus"
                        else haiku_arm.WHY_PREFIX_PIN)
        if user_pinned_model(body):
            return stay(haiku_arm.WHY_USER_PIN)
        first = is_first_call(body)
        if first and escalation.first_prompt_is_long_or_multi_part(body):
            return stay(haiku_arm.WHY_LONG_FIRST_PROMPT)
        if first and not self.conversation_level:
            return stay(haiku_arm.WHY_FIRST_CALL)  # per-turn mode exempts the first call
        if escalation.correction_signal(body) is not None:
            return stay(haiku_arm.WHY_CORRECTION)
        if not self._haiku_body_ok(body, block):  # _HaikuBlock times itself under haiku_checks
            return stay(haiku_arm.WHY_BODY)
        classify = classify or self._classify or _default_classify
        try:
            with phases("classify"):
                choice = await classify(tier_text(body))
        except Exception:  # noqa: BLE001 - fail pinned: an arm error never moves a pinned call
            return stay(haiku_arm.WHY_CLASSIFY_ERROR)
        task, cx = choice.get("task_type"), choice.get("complexity")
        matched = haiku_arm.match(self.haiku_arm_eligible, task, cx)
        if matched is None:
            return stay(haiku_arm.WHY_NOT_SIMPLE_QA, task, cx)
        if sticky is not None and cold_cache_only() and sticky.served_warm(
                conversation_key(body, session_id), requested, unseen_warm=not first):
            # D-643: the rewrite would write this conversation's prefix again on Haiku while the
            # requested model's cache is still warm. Keep the pin; the ledger says why.
            return stay(haiku_arm.WHY_WARM_CACHE, task, cx)
        return TierDecision(requested, haiku.model, haiku.name, REASON_HAIKU_REWRITE, switched=True,
                            task_type=task, complexity=cx, body_rewrite=REWRITE_HAIKU,
                            proposed_tier=haiku.name, arm=haiku_arm.ARM_NAME,
                            arm_assignment=haiku_arm.ASSIGNED, arm_reason=haiku_arm.WHY_MATCHED + matched,
                            arm_bucket=bucket, arm_turn=turn_id,
                            chain_head=list(choice.get("chain_head") or [])[:4],
                            cls_layer=choice.get("layer"), cls_confidence=choice.get("confidence"))

    def decide_unclassified(self, body: dict, session_id: str | None, sticky: Stickiness,
                            agent_thread: bool = False) -> TierDecision:
        """The decision for a call the proxy could not label (``step_class == unknown``,
        ``step_error``): no classifier, no D-31 arm. This method reads stickiness and
        writes it only for an honoured prefix pin (P2.7); the request path's usage and
        tier-retry hooks may still write too. In ``_decide``'s order: a
        ``pinned_models`` model stays pinned; a side call is kept; an ``opus:`` pin is
        served on the Opus tier; a ``/model`` choice is kept (never downgraded); the
        ``agent_types`` rule answers for the sub-agents it covers;
        otherwise the conversation's last served tier holds when the body is accepted on
        it as sent (a Haiku tier, which may need a body rewrite, does not hold);
        otherwise the call is forwarded as sent (``decision_error``). ``detail`` is
        ``step_error`` on every path. A pin check that raises on the same malformed
        body propagates and ``decide_tier`` forwards the call as sent."""
        requested = body.get("model") if isinstance(body.get("model"), str) else None
        req_tier = self.tier_of(requested)
        name = req_tier.name if req_tier else None
        if req_tier is None:
            return TierDecision(requested, requested, self.family_tier(requested), REASON_UNKNOWN_MODEL,
                                detail=STEP_ERROR)
        if _canonical(requested) in self.pinned:
            decision = TierDecision(requested, requested, name, REASON_CONFIG_PINNED, detail=STEP_ERROR)
            self._note_pinned_served(body, session_id, sticky, decision)
            return decision
        if not has_client_tools(body):
            return TierDecision(requested, requested, name, REASON_SIDE_CALL, detail=STEP_ERROR)
        pin = escalation.explicit_pin(body)
        pin_tier = self.by_name.get(pin)
        if pin_tier is not None:
            decision = self._prefix_decision(body, requested, req_tier, pin_tier)
            if decision.reason != REASON_HAIKU_BODY:
                sticky.record(conversation_key(body, session_id), decision.served_model,
                              None, decision.reason)
            if decision.detail is None:
                decision.detail = STEP_ERROR
            return decision
        if user_pinned_model(body):
            return TierDecision(requested, requested, name, REASON_USER_PINNED, detail=STEP_ERROR)
        thinking = (body.get("thinking") or {}).get("type") if isinstance(body.get("thinking"), dict) else None
        thinking = thinking if thinking in THINKING_TYPES else None
        oc = body.get("output_config")
        effort = isinstance(oc, dict) and oc.get("effort") is not None
        agent = self._agent_decision(body, requested, req_tier, thinking, effort, agent_thread)
        if agent is not None:
            agent.detail = STEP_ERROR
            return agent
        state = sticky.get(conversation_key(body, session_id))
        prev = self.tier_of(state.model) if state is not None else None
        if (prev is not None and prev.name != "haiku" and self._accepts(prev, thinking, effort)
                and (self.allow_upgrade or self.rank[prev.name] <= self.rank[req_tier.name])):
            served = requested if _canonical(state.model) == _canonical(requested) else state.model
            return TierDecision(requested, served, prev.name, REASON_STICKY, detail=STEP_ERROR)
        return TierDecision(requested, requested, name, REASON_DECISION_ERROR, detail=STEP_ERROR)

    def _prefix_decision(self, body, requested, req_tier, target, block=None):
        def keep(reason, **kw):
            return TierDecision(requested, requested, req_tier.name, reason, **kw)

        rewrite = None
        if target.name == "haiku":
            if not self._haiku_body_ok(body, block):
                return keep(REASON_HAIKU_BODY, detail="prefix_unservable:haiku_body")
            thinking = body.get("thinking")
            thinking = thinking.get("type") if isinstance(thinking, dict) else None
            thinking = thinking if thinking in THINKING_TYPES else None
            oc = body.get("output_config")
            effort = isinstance(oc, dict) and oc.get("effort") is not None
            if (not self._accepts(target, thinking, effort)
                    or (self.haiku_folds_system
                        and _has_mid_conversation_system_message(body))):
                rewrite = REWRITE_HAIKU
        reason = (REASON_EXPLICIT_OPUS_PIN if target.name == "opus"
                  else REASON_EXPLICIT_PREFIX_PIN)
        return TierDecision(requested, target.model, target.name, reason,
                            switched=_canonical(target.model) != _canonical(requested),
                            body_rewrite=rewrite, cls_layer="prefix")

    def _agent_rule_applies(self, body: dict, req_tier: Tier, agent_thread: bool) -> bool:
        rule = self.agent_types
        return rule is not None and req_tier.name in rule.from_tiers and (agent_thread or is_subagent_request(body))

    def _agent_decision(self, body: dict, requested: str | None, req_tier: Tier, thinking: str | None,
                        effort: bool, agent_thread: bool) -> TierDecision | None:
        """The ``agent_types`` rule's answer for a sub-agent call, or None when the rule does not apply (off, another
        tier, not a sub-agent). ``agent_thread``: the request named an agent id, which also marks a fork."""
        if not self._agent_rule_applies(body, req_tier, agent_thread):
            return None
        rule = self.agent_types
        name, to = rule.identify(body), self.by_name[rule.to]
        if name is None or not self._accepts(to, thinking, effort):
            return TierDecision(requested, requested, req_tier.name, REASON_AGENT_KEPT, detail=name)
        return TierDecision(requested, to.model, to.name, REASON_AGENT_TYPE, detail=name)

    async def decide(self, body: dict, session_id: str | None, sticky: Stickiness,
                     classify=None, agent_thread: bool = False) -> TierDecision:
        """``classify(text) -> {"task_type", "complexity", "chain_head", ...}``
        defaults to ``backends.tier_classify(text, None, anthropic=True)``: the
        class only, no provider chain built (P0.9-e), so ``chain_head`` / ``model``
        are ``[]`` / None until another caller has cached that chain."""
        phases = _Phases()
        with phases("quota_read"):
            reading = self._read_quota()
        # Only a fresh measurement drives the step; stale/unknown/off fail open.
        pressure = reading.pressure if reading.state == quota_pressure_mod.STATE_OK else None
        block = _HaikuBlock(body, self.haiku_folds_system, phases, self.haiku_model)
        # P1.6-h: in decide mode the classifier reuses the hook's Decision. Shadow and off keep the
        # hot path free of engine work; a bind/unbind failure is recorded and never reaches routing.
        from llm_router import engine_door

        bound = engine_door.bind_session(session_id)
        try:
            decision = await self._decide(body, session_id, _TimedSticky(sticky, phases), classify,
                                          pressure, phases, block, agent_thread)
        finally:
            engine_door.unbind_session(bound)
        decision.quota_pressure, decision.quota_state = reading.pressure, reading.state
        if decision.lane_a_reason is None and self.tier_of(decision.requested_model) is not None \
                and _canonical(decision.requested_model) not in self.pinned:
            decision.lane_a_reason = lane_a.R_NOT_PINNED  # lane A only ever applies to a pinned model
        decision.phases_ms = phases.ms
        decision.haiku_block = block.reason
        self._note_pinned_served(body, session_id, sticky, decision)
        return decision

    def _note_pinned_served(self, body: dict, session_id: str | None, sticky, decision: TierDecision) -> None:
        """Cold-cache gate input: a pinned conversation's call that stayed on its requested model
        re-armed that model's cache; one rewritten to another tier did not. Off = no work."""
        try:
            if (cold_cache_only() and _canonical(decision.requested_model) in self.pinned
                    and _canonical(decision.served_model) == _canonical(decision.requested_model)):
                sticky.note_served(conversation_key(body, session_id), decision.requested_model)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never cost a call
            from llm_router import failopen

            failopen.record("LR-FO-PROXY-TIER-COLD-NOTE", exc)

    async def _decide(self, body: dict, session_id: str | None, sticky: Stickiness,
                      classify, pressure: float | None, phases: _Phases | None = None,
                      block: _HaikuBlock | None = None, agent_thread: bool = False) -> TierDecision:
        phases = phases if phases is not None else _Phases()
        block = block if block is not None else _HaikuBlock(body, self.haiku_folds_system, phases, self.haiku_model)
        requested = body.get("model") if isinstance(body.get("model"), str) else None
        req_tier = self.tier_of(requested)

        def keep(reason: str, **kw) -> TierDecision:
            return TierDecision(requested, requested, req_tier.name if req_tier else None, reason, **kw)

        if req_tier is None:
            return TierDecision(requested, requested, self.family_tier(requested), REASON_UNKNOWN_MODEL)
        if _canonical(requested) in self.pinned:
            if self._agent_rule_applies(body, req_tier, agent_thread):
                return keep(REASON_CONFIG_PINNED)  # neither lane A nor the Haiku arm may take a sub-agent
            return await self._pinned_or_arm(body, session_id, classify, requested, req_tier, phases, block, sticky)
        if not has_client_tools(body):
            return keep(REASON_SIDE_CALL)
        with phases("stickiness"):
            key = conversation_key(body, session_id)
        opus_tier = self.by_name.get("opus")
        pin = escalation.explicit_pin(body)
        pin_tier = self.by_name.get(pin)
        if pin_tier is not None:
            decision = self._prefix_decision(body, requested, req_tier, pin_tier, block)
            if decision.reason != REASON_HAIKU_BODY:
                sticky.record(key, decision.served_model, None, decision.reason)
            return decision
        if user_pinned_model(body):
            return keep(REASON_USER_PINNED)
        thinking = (body.get("thinking") or {}).get("type") if isinstance(body.get("thinking"), dict) else None
        thinking = thinking if thinking in THINKING_TYPES else None
        oc = body.get("output_config")
        effort = isinstance(oc, dict) and oc.get("effort") is not None

        agent = self._agent_decision(body, requested, req_tier, thinking, effort, agent_thread)
        if agent is not None:
            # Not recorded in ``sticky``: the rule never reads it, and a fork can share its parent's key.
            return agent

        def keep_first(reason: str) -> TierDecision:
            # A first-call keep, unless quota pressure caps it: then the capped
            # tier is served and remembered (with the keep's own reason, so the
            # post-first-call handoff still recognises it), and the keep's
            # reason moves to ``detail``. Not a switch: nothing is cached yet.
            cap = self._pressure_cap(req_tier, pressure, thinking, effort)
            if cap is None:
                sticky.record(key, requested, None, reason)
                return keep(reason)
            sticky.record(key, cap.model, None, reason)
            return TierDecision(requested, cap.model, cap.name, REASON_QUOTA_PRESSURE, detail=reason)

        first = is_first_call(body)
        if first and escalation.first_prompt_is_long_or_multi_part(body):
            # Safety default: a first prompt that reads as a multi-part brief
            # rather than a quick question is exactly the shape the trial's
            # own tiering got wrong once (proxy/escalation.py docstring,
            # t7-northstar). Skip the rewrite for THIS call and keep whatever
            # model Claude Code itself requested; the policy still applies
            # normally to every later call in the conversation.
            return keep_first(REASON_LONG_FIRST_PROMPT)
        if first and not self.conversation_level:
            # Per-turn mode: the first call is exempt (the switch cost of a
            # rewrite on the not-yet-cached prefix is the whole prompt).
            return keep_first(REASON_FIRST_CALL)

        if classify is None:
            classify = self._classify
        if classify is None:
            classify = _default_classify

        with phases("classify"):
            choice = await classify(tier_text(body))
        task, cx = choice.get("task_type"), choice.get("complexity")
        from llm_router import classifier_health

        # P3.6-b: conservative mode looks the tier up one level higher; the ledger keeps the measured class
        target = self.tier_for(task, classifier_health.bias_complexity(cx)) or req_tier
        proposed = target.name  # pre-override: the policy table's own answer
        reason = REASON_POLICY
        if not self.allow_upgrade and self.rank[target.name] > self.rank[req_tier.name]:
            target = req_tier
        # Lazy: the body check runs (once, timed as haiku_checks) only if a step
        # below actually considers the Haiku tier.
        haiku_ok = _Lazy(lambda: self._haiku_eligible(body, block))
        if not self._accepts(target, thinking, effort):
            if self._rewritable(target, haiku_ok):
                reason = REASON_HAIKU_REWRITE  # stay on Haiku; the body is rewritten for it
            else:
                floor = next((t for t in self.tiers[self.rank[target.name]:]
                              if self._allowed(t, req_tier, thinking, effort, haiku_ok)), None)
                target = floor or req_tier
                reason = REASON_THINKING_FLOOR

        detail = None
        if opus_tier is not None and self.rank[opus_tier.name] >= self.rank[target.name]:
            # Automatic escalation (proxy/escalation.py): a contradiction, a
            # `claude:` re-ask, or a run of failed tool calls means the prior
            # answer needs redoing. Applied AFTER the no-upgrade cap above —
            # like the explicit `opus:` pin, this is a deliberate bypass of
            # "policy only ever moves down", not a bug in it. Runs on every
            # call (not just the first), so it fires the moment the signal
            # appears rather than waiting for a cold point.
            signal = escalation.correction_signal(body)
            if signal is not None and self._accepts(opus_tier, thinking, effort):
                target, reason, detail = opus_tier, REASON_ESCALATION, signal

        state = sticky.get(key)
        if state is None and not first:
            # Mid-conversation but unseen (e.g. the proxy restarted): treat it as
            # last served on the requested model, class unknown, cache warm, so
            # the stickiness rules below apply instead of an immediate switch.
            state = ConvState(requested, None, time.time(), REASON_UNSEEN)
        # ``state`` stays None only for a genuine conversation-mode first call:
        # there is no prior decision to be sticky to, so the classified target
        # below applies directly -- this IS the conversation-level decision.
        prev_model = state.model if state is not None else None
        prev_tier = self.tier_of(prev_model) if state is not None else None
        served = target.model
        cold = state is not None and sticky.is_cold(state)
        # A first-call state carries no class (it was never classified), so it
        # is not a "class change": the conversation stays unless handed off.
        class_changed = state is not None and state.complexity is not None and state.complexity != cx
        if self.conversation_level and class_changed and prev_tier is not None:
            # Conversation mode only escalates (a class that ranks a HIGHER
            # tier breaks stickiness); a class that would rank the same or a
            # cheaper tier never pulls a committed conversation back down.
            class_changed = self.rank[target.name] > self.rank[prev_tier.name]
        if detail is not None:
            # A correction-signal escalation must not be pulled back down by
            # the "no class change -> stay sticky" branch below just because
            # the CLASSIFIED complexity of this turn happens to match the
            # conversation's last one — the signal is an escalation event in
            # its own right, independent of what the classifier said.
            class_changed = True
        handoff = state is not None and self.switch_after_first_call and state.reason == REASON_FIRST_CALL
        if (state is not None and _canonical(prev_model) != _canonical(served)
                and not class_changed and not cold and not handoff):
            if prev_tier is not None and self._allowed(prev_tier, req_tier, thinking, effort, haiku_ok):
                served, target, reason = prev_model, prev_tier, REASON_STICKY
        if detail is not None:
            # Escalation is exempt from the cap and still reaches Opus; under
            # pressure that is recorded, since it spends the scarce quota.
            if pressure is not None and pressure >= self.quota_cap_at and target is opus_tier:
                reason = REASON_ESCALATION_UNDER_PRESSURE
        else:
            # Quota pressure, last: it caps whatever was chosen above, a tier
            # stickiness would hold included.
            cap = self._pressure_cap(target, pressure, thinking, effort)
            if cap is not None:
                target, served, reason = cap, cap.model, REASON_QUOTA_PRESSURE
            haiku = self.by_name.get("haiku")
            if (pressure is not None and pressure >= self.quota_moderate_at and cx == "moderate"
                    and haiku is not None and self.rank[target.name] > self.rank[haiku.name]
                    and self._allowed(haiku, req_tier, thinking, effort, haiku_ok)):
                if self._haiku_body_ok(body, block):
                    target, served, reason = haiku, haiku.model, REASON_QUOTA_PRESSURE
        haiku = self.by_name.get("haiku")
        if (haiku is not None and target.name == haiku.name and not haiku_is_legacy(haiku.model)
                and not self._haiku_body_ok(body, block)):
            # Haiku 5.5 takes adaptive thinking and effort as sent, so ``_accepts`` lets a
            # body through without the body checks the rewrite path makes (cost line,
            # sampling parameters, prefill, media, built-in tools). Run them here, on the
            # final target, so no path (policy, stickiness, quota pressure) skips them.
            up = next((t for t in self.tiers[self.rank[target.name] + 1:]
                       if self._allowed(t, req_tier, thinking, effort, haiku_ok)), None) or req_tier
            target, served, reason = up, up.model, REASON_HAIKU_BODY
        if _canonical(served) == _canonical(requested):
            served = requested  # keep the client's own spelling when nothing changes

        # A genuine first decision (state is None) is not a "switch": nothing
        # was previously cached on a different model to re-write.
        switched = state is not None and _canonical(served) != _canonical(prev_model)
        cost = None
        if switched:
            cost = 0.0 if cold else switch_cost_usd(served, state.prefix_tokens if state else None)
        sticky.record(key, served, cx, reason)
        # Rewrite exactly when the FINAL target is Haiku and the body as sent
        # would not be accepted by it (escalation / stickiness that moved the
        # target off Haiku clear this).
        # With the fold on, a body that carries a system message needs the rewrite even
        # when Haiku takes its thinking/effort as sent.
        rewritable = self._rewritable(target, haiku_ok)
        with phases("haiku_checks"):
            needs_rewrite = rewritable and (
                not self._accepts(target, thinking, effort)
                or (self.haiku_folds_system and _has_mid_conversation_system_message(body)))
        body_rewrite = REWRITE_HAIKU if needs_rewrite else None
        return TierDecision(requested, served, target.name, reason, switched=switched, switch_cost_usd=cost,
                            body_rewrite=body_rewrite,
                            task_type=task, complexity=cx, chain_head=list(choice.get("chain_head") or [])[:4],
                            complexity_score=choice.get("complexity_score"), detail=detail,
                            proposed_tier=proposed,
                            cls_layer=choice.get("layer"), cls_confidence=choice.get("confidence"))
