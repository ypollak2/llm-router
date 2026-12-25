"""The proxy app: pass-through to Anthropic, per-step serving, fallback.

Enable for ONE Claude Code session, never globally::

    llm-router proxy --port 8787            # terminal 1
    ANTHROPIC_BASE_URL=http://127.0.0.1:8787 ENABLE_TOOL_SEARCH=true claude    # terminal 2

Auth: the client's ``authorization`` / ``x-api-key`` headers are forwarded to
Anthropic unchanged and are never written anywhere. ``accept-encoding`` is
forced to ``identity`` upstream: httpx otherwise asks for gzip, and relaying
the raw gzip bytes without their header broke Claude Code with "JSON Parse
error" in the spike.

``ENABLE_TOOL_SEARCH=true`` matters as much as ``ANTHROPIC_BASE_URL`` and is
not optional polish. Claude Code disables its Tool Search / dynamic-tool-
loading feature the moment ``ANTHROPIC_BASE_URL`` is not a first-party
Anthropic host — it cannot tell that THIS proxy forwards every ``/v1/messages``
body byte-for-byte (see ``forward()`` below). With Tool Search off, Claude
Code inlines every deferred MCP/skill tool schema into every request instead
of the handful the step actually needs, which enlarges the cacheable prefix
and, on a cache miss, is billed at the cache-write rate (2x input for the 1h
TTL Claude Code uses). Measured 2026-09-28 on 3 fixture tasks: proxied
sessions cost 3.5x a same-task baseline with no proxy, driven almost entirely
by this (docs/proxy.md "Cost parity"). Because ``forward()`` never inspects or
rewrites the tools array, it forwards the resulting ``tool_reference`` blocks
unchanged, so setting ``ENABLE_TOOL_SEARCH=true`` is safe here and restores
first-party token usage.

Prefixes beat classification, stickiness and soft quota pressure. Admin
pinned_models, side calls and local hard stops (kill switch, media, prompt
cap, backend health and quality breaker) take precedence over a prefix.

Safety rules, each enforced here:
  * a served reply must pass ``translate.from_ollama`` validation;
  * a backend error, a validation failure, or a miss of the per-step latency
    budget falls back to Anthropic with the original request, and the ledger
    row says why;
  * served replies are never cached (there is no cache on this path at all);
  * a request whose history holds a proxy-served turn is forwarded unchanged;
    if Anthropic rejects it over thinking blocks, it is retried once with
    thinking (and ``clear_thinking`` context edits) off.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import json
import logging
import os
import sys
import time
from collections import OrderedDict
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from llm_router.local_agent import DEFAULT_MAX_PROMPT_TOKENS, LocalAgentConfig, enabled_from_env
from llm_router.local_agent import capability as la_capability
from llm_router.local_agent.compact import session_cwd as la_session_cwd
from llm_router import authority, failopen, lane_a_shadow, local_models, prompt_key, shadow_frontier
from llm_router import prefixes as user_prefixes
from llm_router.proxy import keepalive as proxy_keepalive
from llm_router.proxy.keepalive import KEEPALIVE_WRITTEN
from llm_router.proxy import chunk_store, cls_decide, cls_embed, cls_embed_authority, cls_embed_shadow, compact_worker, cold_guard, deadline, haiku_arm, haiku_guard, history_layout, lane_a, ledger, llm_shadow, local_gate, local_mode, local_shadow, mr_summary, okf_context, prefill_gate, prefix_hash
from llm_router.proxy import cache_anchor, easy_route, escalation, permcheck_capture, r1_gate

from llm_router.proxy.backend_health import (
    DEFAULT_COOLDOWN_S,
    DEFAULT_FAIL_N,
    DEFAULT_RUNNER_COOLDOWN_S,
    KIND_OTHER,
    KIND_XML_PARSE,
    REASON_BACKEND_UNHEALTHY,
    BackendHealth,
    begin_stream_progress,
    error_kind,
)
from llm_router.proxy.backends import (
    BACKENDS,
    DEFAULT_HEDGE_S,
    DEFAULT_KEEP_ALIVE,
    REASON_LOCAL_BUSY,
    local_queue_start_max_wait_s,
    HedgeTimeout,
    apply_trims,
    choose_model,
    policy_chain,
    resolve_trims,
    tool_capable,
)
from llm_router.local_context_guard import ContextOverflow
from llm_router.proxy.loop_guard import (
    DEFAULT_MAX_CONSECUTIVE,
    DEFAULT_REPEAT_WINDOW,
    REASON_CACHE_BLOCK_CAP,
    REASON_LOOP_GUARD,
    REASON_MAIN_STEP_CAP,
    REASON_MIN_MSGS,
    REASON_MODEL_SKIP,
    BlockCap,
    incoming_blocks,
    local_main_max_steps,
    local_max_blocks,
    local_min_msgs,
    local_min_msgs_arm,
    local_skip_models,
    model_skipped,
    min_msgs_arm_of,
    TRIGGER_CAP,
    TRIGGER_REPEAT,
    LoopGuard,
)
from llm_router.proxy import local_alarm, obs_fields
from llm_router.proxy.prefill_gate import REASON_CACHE_MISS_PREFILL
from llm_router.proxy import lane_cooldown, toll_gate
from llm_router.proxy.lane_cooldown import REASON_LOCAL_COOLDOWN
from llm_router.proxy.cache_cost import ReadOnlyStickiness, Stickiness, conversation_key
from llm_router.proxy.steps import (
    STEP_CLASSES, classify_text, has_client_tools, is_first_call, is_thread_continue, newest_human_text, session_id_of,
    step_class, step_fields, thread_parent, turn_fields,
)
from llm_router import call_identity, session_kind
from llm_router.proxy import offload_experiment
from llm_router.proxy import cost_accounting
from llm_router.proxy.tiers import (
    REASON_DECISION_ERROR, REASON_HAIKU_REWRITE, REWRITE_HAIKU, ClaudeTierPolicy, haiku_block_reason, has_mid_conversation_system_message,
)
from llm_router.token_estimate import Unmeasurable
from llm_router.proxy.translate import (
    for_haiku,
    to_ollama,
    has_served_turn,
    is_thinking_rejection,
    new_msg_id,
    parse_sse_usage,
    sse_from_message,
    sse_response_model,
    without_thinking,
)

#: Upper bound on attaching repo knowledge to a local step (several git calls).
OKF_ATTACH_TIMEOUT_S = 2.0


ANTHROPIC_UPSTREAM = "https://api.anthropic.com"
DEFAULT_PORT = 8787
LANE_A_FLIP_BACKOFF_S = 60.0  # after a failed flip/identity write, wait this long before the next try
DEFAULT_STEP_BUDGET_S = 30.0
DEFAULT_NUM_CTX = local_models.DEFAULT_NUM_CTX
#: Replies remembered for Message Threads continues (STEP-SIDECALL-1). Two ids per human turn at most.
_THREAD_MAIN_MAX = 8192
_HOP = {"host", "content-length", "connection", "accept-encoding", "transfer-encoding",
        "keep-alive", "proxy-authorization", "te", "trailer", "upgrade"}

# ``--tiers`` / ``LLM_ROUTER_PROXY_TIERS`` modes.
#   off           the rewrite never runs.
#   on            per-turn (PR #215): the classifier decides on every eligible
#                 call; the conversation's first call is exempt (Key finding
#                 1.2: a mid-task switch re-writes the whole prompt cache, and
#                 the cheaper tier's per-call saving is a fraction of a cent,
#                 so a switch on a short task loses money).
#   conversation  Phase 1.2b: the first call IS classified, and its tier holds
#                 for the whole conversation via stickiness (escalating only
#                 at a cold point or a clear rise in complexity).
TIERS_OFF = "off"
TIERS_ON = "on"
TIERS_CONVERSATION = "conversation"
TIER_MODES = (TIERS_OFF, TIERS_ON, TIERS_CONVERSATION)


def _env_num_ctx() -> int | None:
    """``LLM_ROUTER_PROXY_NUM_CTX`` as an int, or None when unset (the table
    value for the model then applies; see ``ProxyConfig.__post_init__``)."""
    raw = os.environ.get("LLM_ROUTER_PROXY_NUM_CTX", "").strip()
    return int(raw) if raw else None


def validate_upstream(url: str) -> str:
    """Only Anthropic itself or a loopback test double may receive the client's
    credentials. Anything else is refused at startup."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname == "api.anthropic.com":
        return url.rstrip("/")
    if parts.scheme in ("http", "https") and parts.hostname in ("127.0.0.1", "localhost", "::1"):
        return url.rstrip("/")
    raise ValueError(f"refusing upstream {url!r}: only {ANTHROPIC_UPSTREAM} or a loopback address")


def _note_prefix(row: dict, body: dict, usage: dict | None) -> None:
    """Move the backend's prefix observation into flat ledger fields (prefix_hash). Never raises."""
    try:
        obs = usage.pop("prefix_obs", None) if isinstance(usage, dict) else None
        if obs:
            row.update(prefix_hash.TRACKER.fields(
                conversation_key(body, row.get("session_id")), obs))
            if history_layout.enabled():  # P14: counts only; flag off adds no field
                stats = history_layout.take_stats(history_layout.conv_key(body))
                if stats:
                    row["layout"] = stats
            if cold_guard.enabled():
                cold_guard.GUARD.note_resident(obs)  # P22: the post-trim prefix the runner actually holds
    except Exception:  # noqa: BLE001 - measurement only
        pass


def identity_fields(session_id: str | None) -> dict:
    """P1.10: the ``task_id`` (the session's current human turn, else generated) and the
    per-call ``trace_id`` of a proxy row. Null both when identity cannot be computed."""
    try:
        task_id, trace_id = call_identity.row_ids(session_id)
    except Exception:  # noqa: BLE001 -- a ledger row never fails over identity
        task_id = trace_id = None
    return {"task_id": task_id, "trace_id": trace_id}


XML_RETRY_TEMPERATURE = 0.2
XML_RETRY_SEED = 1729


def xml_retry_enabled() -> bool:
    """Same-step retry on an Ollama xml_parse failure; default on, ``LLM_ROUTER_XML_RETRY=0|off|false|no`` disables."""
    return os.environ.get("LLM_ROUTER_XML_RETRY", "").strip().lower() not in ("0", "off", "false", "no")


@dataclass
class ProxyConfig:
    steps: frozenset = field(default_factory=lambda: frozenset({"continuation"}))
    step_budget_s: float = DEFAULT_STEP_BUDGET_S
    model: str | None = None
    trim: str | None = None
    # None = the table value for the model that serves (llm_router.local_models,
    # M3.4). With ``model`` pinned it is resolved in __post_init__; with no pin
    # it stays None, and make_backend lets each policy-chosen model resolve its
    # own value. An explicit int (--num-ctx, env) applies to every model.
    num_ctx: int | None = None
    upstream: str = ANTHROPIC_UPSTREAM
    ollama_url: str | None = None
    ledger_path: Path | None = None
    hedge_s: float | None = DEFAULT_HEDGE_S
    keep_alive: int | str | None = DEFAULT_KEEP_ALIVE
    warm_up: bool = True
    loop_max_consecutive: int = DEFAULT_MAX_CONSECUTIVE
    loop_repeat_window: int = DEFAULT_REPEAT_WINDOW
    tiers: str = TIERS_OFF
    tier_policy: str | None = None
    # Capability gating + compaction (llm_router.local_agent); None = off.
    local_agent: LocalAgentConfig | None = None
    backend_fail_n: int = DEFAULT_FAIL_N
    backend_cooldown_s: float = DEFAULT_COOLDOWN_S
    # ``--serve``: "off" (default, byte-identical to before) or "local-agent"
    # (proxy.local_mode). ``kill_switch`` overrides the kill-switch file path.
    serve: str = local_mode.SERVE_OFF
    kill_switch: Path | None = None
    # D-445: combined mode only. Preflight refusals; non-empty => local serving is off for the process
    # lifetime and every turn takes the tier path (the proxy must never fail to start over the local model).
    local_disabled: str | None = None
    # ``--local-with-tiers`` (NS-L, D-447): ``--serve local-agent`` together with ``--tiers on|conversation``.
    # A turn the local mode may serve is served locally; every other turn follows the tier path unchanged.
    # Explicit on purpose: the old tiers-off local-agent mode keeps refusing a tiers setting that came in by
    # accident (an env var), and nothing here has an env spelling, so the live plist names it.
    local_with_tiers: bool = False
    # ``--shadow on`` (proxy.local_shadow): every step is served by Anthropic as
    # usual; the local model answers a copy in parallel and only a comparison
    # record is kept. ``shadow_path`` overrides the record file.
    shadow: bool = False
    shadow_budget_s: float = local_shadow.DEFAULT_BUDGET_S
    shadow_path: Path | None = None
    # LLM_ROUTER_LOCAL_CLASSIFIER=shadow (proxy.llm_shadow, M1.6): the local classifier's
    # verdict is logged next to the rules' and never applied. Overrides the record file.
    classifier_shadow_path: Path | None = None
    # ``--local-gate on`` (proxy.local_gate): a continuation is served locally only on a lane
    # that local_eligibility.json marks eligible. Off (default) = byte-identical to before.
    local_gate: bool = False

    def __post_init__(self) -> None:
        if self.model and self.model.startswith("ollama/"):
            # A copied plist can name another machine's model: the profile wins (unless decided_by=user).
            from llm_router import local_profile
            _bare = self.model.split("/", 1)[1]
            _fixed = local_profile.reconcile_model(_bare)
            if _fixed != _bare:
                import logging
                logging.getLogger(__name__).warning(
                    "WARN proxy model %s replaced by %s: this machine's local profile names it", _bare, _fixed)
                self.model = f"ollama/{_fixed}"
        if self.num_ctx is not None and self.model and local_models.raised_window() is not None:
            from llm_router.toolkit.adapters.ollama import shared_runner_opts
            if shared_runner_opts(self.model) and self.num_ctx != local_models.raised_window():
                import logging
                logging.getLogger(__name__).warning(
                    "WARN proxy num_ctx %s ignored for %s: LLM_ROUTER_WINDOW_STEP sets %s, and a different "
                    "num_ctx would reload the only runner", self.num_ctx, self.model, local_models.raised_window())
                self.num_ctx = None
        if self.num_ctx is not None and self.model:
            _table = local_models.num_ctx(self.model)
            if self.num_ctx != _table:
                import logging
                logging.getLogger(__name__).warning(
                    "WARN proxy num_ctx %s differs from the table value %s for %s: other processes "
                    "(classifier, edit path) call this model at %s, and with one Ollama slot each "
                    "differing call reloads the runner (thrash; docs/bugs/CLSCTX-1.md)",
                    self.num_ctx, _table, self.model, _table)
        if self.num_ctx is None and self.model:
            self.num_ctx = local_models.num_ctx(self.model)
        if self.model:   # one-model policy: never expire the shared runner (CLSCTX-1)
            from llm_router.toolkit.adapters.ollama import shared_runner_opts
            _shared = shared_runner_opts(self.model)
            if _shared:
                self.keep_alive = _shared[1]

    @classmethod
    def from_env(cls) -> "ProxyConfig":
        steps_raw = os.environ.get("LLM_ROUTER_PROXY_STEPS", "continuation")
        return cls(
            steps=parse_steps(steps_raw),
            step_budget_s=float(os.environ.get("LLM_ROUTER_PROXY_STEP_BUDGET_S", DEFAULT_STEP_BUDGET_S)),
            model=os.environ.get("LLM_ROUTER_PROXY_MODEL") or None,
            trim=os.environ.get("LLM_ROUTER_PROXY_TRIM") or None,
            num_ctx=_env_num_ctx(),
            upstream=os.environ.get("LLM_ROUTER_PROXY_UPSTREAM") or ANTHROPIC_UPSTREAM,
            hedge_s=parse_hedge(os.environ.get("LLM_ROUTER_PROXY_HEDGE_S", str(DEFAULT_HEDGE_S))),
            loop_max_consecutive=int(os.environ.get("LLM_ROUTER_PROXY_LOOP_MAX_CONSECUTIVE",
                                                      DEFAULT_MAX_CONSECUTIVE)),
            loop_repeat_window=int(os.environ.get("LLM_ROUTER_PROXY_LOOP_REPEAT_WINDOW",
                                                    DEFAULT_REPEAT_WINDOW)),
            tiers=parse_tiers_mode(os.environ.get("LLM_ROUTER_PROXY_TIERS", "off")),
            tier_policy=os.environ.get("LLM_ROUTER_PROXY_TIER_POLICY") or None,
            local_agent=LocalAgentConfig.from_env() if enabled_from_env() else None,
            backend_fail_n=int(os.environ.get("LLM_ROUTER_PROXY_BACKEND_FAIL_N", DEFAULT_FAIL_N)),
            backend_cooldown_s=float(os.environ.get("LLM_ROUTER_PROXY_BACKEND_COOLDOWN_S",
                                                    DEFAULT_COOLDOWN_S)),
            serve=local_mode.parse_serve_mode(os.environ.get("LLM_ROUTER_PROXY_LOCAL_AGENT_MODE", "off")),
            shadow=local_shadow.parse_on_off(os.environ.get("LLM_ROUTER_PROXY_LOCAL_SHADOW", "off")),
            local_gate=local_gate.parse_gate(os.environ.get("LLM_ROUTER_PROXY_LOCAL_GATE", "off")),
        )


def parse_on_off(raw: str) -> bool:
    value = str(raw or "").strip().lower()
    if value in ("1", "on", "true", "yes"):
        return True
    if value in ("", "0", "off", "false", "no"):
        return False
    raise ValueError(f"expected on/off, got {raw!r}")


def parse_tiers_mode(raw: str) -> str:
    """``off`` / ``on`` (per-turn) / ``conversation`` (Phase 1.2b). Accepts the
    old boolean spellings for ``off``/``on`` so a bare ``LLM_ROUTER_PROXY_TIERS=1``
    from before this flag had a third value keeps meaning per-turn."""
    value = str(raw or "").strip().lower()
    if value in ("", "0", "off", "false", "no"):
        return TIERS_OFF
    if value in ("1", "on", "true", "yes"):
        return TIERS_ON
    if value == TIERS_CONVERSATION:
        return TIERS_CONVERSATION
    raise ValueError(f"expected one of {TIER_MODES}, got {raw!r}")


def parse_hedge(raw: str) -> float | None:
    """Seconds to the first token before falling back; ``0``/``off`` disables."""
    if str(raw).strip().lower() in ("0", "off", "none", ""):
        return None
    return float(raw)


def parse_keep_alive(raw: str) -> int | str:
    """Ollama rejects a bare numeric STRING, so integers go as JSON numbers."""
    try:
        return int(raw)
    except ValueError:
        return raw


def parse_steps(raw: str) -> frozenset:
    names = {s.strip() for s in (raw or "").split(",") if s.strip()}
    if names <= {"off", "none"}:
        return frozenset()
    unknown = names - set(STEP_CLASSES)
    if unknown:
        raise ValueError(f"unknown step class(es) {sorted(unknown)}; known: {sorted(STEP_CLASSES)}")
    return frozenset(names)


def _upstream_error_type(body: bytes) -> str | None:
    """``error.type`` of an Anthropic error body (first 4 KB parsed), or None.

    The type string only, never the message text (D-281)."""
    try:
        data = json.loads(body[:4096])
        t = data["error"]["type"]
    except Exception:  # noqa: BLE001 - e.g. RecursionError on deeply nested JSON; never raise into the relay
        return None
    return t if isinstance(t, str) else None


def _error_json(message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": "api_error", "message": message}}).encode()


def refusal_message(text: str, model: str | None) -> dict:
    """A normal Anthropic message, usable for JSON and SSE responses."""
    return {"id": "msg_lr_prefix_refusal", "type": "message", "role": "assistant",
            "model": model, "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}


def mask_local_body(body: dict, row: dict) -> dict:
    """P5: the history-masked copy of ``body`` for the local path, or ``body`` itself when the flag is
    off (history_mask is then not even imported) or masking fails (failopen, never a 500). Writes counts
    only (no text) to ``row['history_mask']``; the caller copies the raw estimate next to local_mode's
    ``est_prompt_tokens`` once the local step has written it."""
    if os.environ.get("LLM_ROUTER_PROXY_MASK", "").strip().lower() not in ("1", "true", "yes", "on"):
        return body  # same parse as history_mask.enabled(), without importing it
    try:
        from llm_router.proxy import history_mask
        if not history_mask.enabled():
            return body
        masked, st = history_mask.mask_body(body)
    except Exception as exc:  # noqa: BLE001 - masking is an optimisation; the unmasked body is served
        failopen.record("LR-FO-PROXY-HISTORY-MASK", exc)
        return body
    row["history_mask"] = {"messages_masked": st.masked, "chars_saved": st.chars_saved,
                           "raw_est_prompt_tokens": st.est_tokens_before,
                           "est_prompt_tokens": st.est_tokens_after}
    return masked


def cap_after_reduce_on() -> bool:
    """P6: LLM_ROUTER_PROXY_CAP_AFTER_REDUCE, default off. On: the prompt-size cap tests the body that is
    sent locally (the masked copy when P5 masked it). Off: it tests the raw body, as before masking."""
    return os.environ.get("LLM_ROUTER_PROXY_CAP_AFTER_REDUCE", "").strip().lower() in ("1", "true", "yes", "on")


def cap_guard_reconcile_on() -> bool:
    """LLM_ROUTER_CAP_GUARD_RECONCILE, default off. On: admission also refuses a request the backend's
    window guard (``local_context_guard.overflow_estimate``) would refuse, instead of a wasted local attempt."""
    return os.environ.get("LLM_ROUTER_CAP_GUARD_RECONCILE", "").strip().lower() in ("1", "true", "yes", "on")


def okf_by_window_on() -> bool:
    """P21: LLM_ROUTER_OKF_BY_WINDOW, default off. On: the OKF block's ceiling is the window-derived
    prompt cap, not the ~5k local-agent compaction target. Off: the agent target, as before."""
    return os.environ.get("LLM_ROUTER_OKF_BY_WINDOW", "").strip().lower() in ("1", "true", "yes", "on")


def _okf_payload(send: dict, num_ctx: int) -> dict:
    """The Ollama payload the backend would build from *send* (for the real size estimators)."""
    return to_ollama(send, "okf-size-probe", num_ctx=num_ctx, max_predict=local_mode.LOCAL_NUM_PREDICT, stream=True)


def okf_fits(cap: int, num_ctx: int):
    """A ``fits`` check for ``okf_context.attach``: the finished request is under the admission cap
    (``local_mode.estimate_prompt_tokens``) AND inside the backend overflow guard's budget
    (``local_context_guard``), each measured with its own estimator."""
    from llm_router import local_context_guard as lcg

    budget = lcg.effective_window(num_ctx=num_ctx)[0] - lcg.DEFAULT_RESERVED_OUTPUT_TOKENS

    def _fits(candidate: dict) -> bool:
        payload = _okf_payload(candidate, num_ctx)
        return (local_mode.estimate_prompt_tokens(payload) <= cap
                and lcg.estimate_payload_tokens(payload) <= budget)
    return _fits


def okf_ceiling(cfg: ProxyConfig, send: dict | None = None, num_ctx: int | None = None) -> tuple[int, str]:
    """``(ceiling_tokens, source)`` for ``okf_context.attach``; source is "window" or "agent".

    On, the ceiling starts at ``local_mode.prompt_cap_tokens`` (the one canonical derivation) and,
    given *send* and *num_ctx*, shrinks to what both the admission estimator and the overflow guard
    leave: each token of slack is turned into characters with that estimator's own rate on this
    request, the smaller room wins, and attach's len//4 units are rebuilt from it. It only shrinks."""
    if not okf_by_window_on():
        return (cfg.local_agent.max_prompt_tokens if cfg.local_agent else DEFAULT_MAX_PROMPT_TOKENS), "agent"
    cap = local_mode.prompt_cap_tokens()
    if send is None or num_ctx is None:
        return cap, "window"
    from llm_router import local_context_guard as lcg
    from llm_router.token_estimate import dumps_measured

    payload = _okf_payload(send, num_ctx)
    chars = len(dumps_measured(payload))
    admit_est = max(1, local_mode.estimate_prompt_tokens(payload))
    guard_est = max(1, lcg.estimate_payload_tokens(payload))
    guard_budget = lcg.effective_window(num_ctx=num_ctx)[0] - lcg.DEFAULT_RESERVED_OUTPUT_TOKENS
    room_chars = min((cap - admit_est) * chars / admit_est, (guard_budget - guard_est) * chars / guard_est)
    room_chars = max(0, int(room_chars))
    return min(cap, okf_context.estimate_tokens(send) + room_chars // 4), "window"


def loop_guard_cap_no_pin_on() -> bool:
    """LLM_ROUTER_LOOP_GUARD_CAP_NO_PIN, default off. On: a loop_guard CAP trip sends that one step to
    Claude without pinning the session (the guard has already reset, so local gets a fresh budget)."""
    return os.environ.get("LLM_ROUTER_LOOP_GUARD_CAP_NO_PIN", "").strip().lower() in ("1", "true", "yes", "on")


def unpin_on() -> bool:
    """P7: LLM_ROUTER_UNPIN, default off. On (with masking applied and CAP_AFTER_REDUCE on): a
    ``prompt_over_cap`` pin is lifted, once per session, when the reduced estimate fits the cap."""
    return os.environ.get("LLM_ROUTER_UNPIN", "").strip().lower() in ("1", "true", "yes", "on")


def undercap_unpin_on() -> bool:
    """LLM_ROUTER_UNDERCAP_UNPIN, default ON; ``0``/``off``/``false``/``no`` disables the under-cap release of a
    ``prompt_over_cap`` pin (today's behaviour: the pin stays for the session)."""
    return os.environ.get("LLM_ROUTER_UNDERCAP_UNPIN", "").strip().lower() not in ("0", "off", "false", "no")


#: Seconds between start-up preflight re-checks while local serving is off in combined mode (R3).
LOCAL_RECOVER_INTERVAL_S = 30.0


def build_app(cfg: ProxyConfig, *, client=None, backend_factory=None, health_clock=None, breaker_fn=None,
              haiku_guard_run=None, local_gate_deps=None, local_preflight=None,
              local_recover_interval_s: float = LOCAL_RECOVER_INTERVAL_S, local_recover_clock=time.monotonic):
    """The Starlette app. ``client`` (an ``httpx.AsyncClient``),
    ``backend_factory(model) -> Backend``, the backend-health breaker's
    ``health_clock``, the quality breaker (``breaker_fn``, local-agent mode)
    and the Haiku guard's run function (``haiku_guard_run(policy)``) are
    injectable for tests, as are the start-up preflight the recovery task re-runs (``local_preflight(cfg)``,
    its interval and its clock); so are the local gate's dependencies (``local_gate_deps``,
    a ``local_gate.GateDeps``). With ``--local-gate`` on, ``breaker_fn(lever, task_type)``
    is the gate's breaker."""
    import httpx
    from starlette.applications import Starlette
    # Imported here, not at module level: the Ollama adapter pulls in llm_router.classify (via engine), which must
    # load at build_app, not at import (tests/test_p09e_decision_work.py pins that).
    from llm_router.toolkit.adapters.ollama import LocalModelConflict
    from starlette.requests import Request
    from starlette.responses import Response, StreamingResponse
    from starlette.routing import Route

    upstream = validate_upstream(cfg.upstream)
    trims = resolve_trims(cfg.trim)
    if cold_guard.enabled():
        cold_guard.GUARD.ttl_s = cold_guard.ttl_from_keep_alive(cfg.keep_alive)
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0))
    legacy_guard = LoopGuard(cfg.loop_max_consecutive, cfg.loop_repeat_window)
    block_cap = BlockCap()  # LLM_ROUTER_LOCAL_MAX_BLOCKS; inert (never consulted) while the flag is off
    # Stops sending steps to a crashed local backend (proxy.backend_health).
    from llm_router.proxy import runner_recover
    from llm_router.proxy.backend_recycle import BackendRecycle, recycle_after_failed_probe, recycle_command

    recycle_cmd = recycle_command()
    recover_action = None
    if not recycle_cmd and runner_recover.enabled() and runner_recover.repair_configured():
        recover_action = runner_recover.RunnerRecover(
            runner_recover.pidfile_path(), lambda: _ollama_url(), cfg.model or "", cfg.num_ctx,
            launchd_label=runner_recover.launchd_label())
    recycler = (BackendRecycle(recycle_cmd, clock=health_clock, action=recover_action)
                if recycle_cmd or recover_action else None)
    recycle_cmd = recycle_cmd or ("runner_recover" if recover_action else "")
    _runner_log = os.environ.get("LLM_ROUTER_RUNNER_LOG", "").strip()   # D-650: corroborates the wider trigger
    oom_watch = runner_recover.OomLogWatch(_runner_log) if _runner_log and recover_action else None
    if runner_recover.empty_trip_enabled() and oom_watch is None:
        print("llm-router proxy: LLM_ROUTER_RUNNER_RECOVER_ON_EMPTY=1 has no effect: it needs LLM_ROUTER_RUNNER_LOG "
              "and the runner repair (LLM_ROUTER_RUNNER_PIDFILE or LLM_ROUTER_RUNNER_LAUNCHD_LABEL, "
              "LLM_ROUTER_RUNNER_AUTORECOVER not 0, no LLM_ROUTER_BACKEND_RECYCLE_CMD)",
              file=sys.stderr, flush=True)
    health = BackendHealth(cfg.backend_fail_n, cfg.backend_cooldown_s, clock=health_clock,
                           fast_empty=bool(recycle_cmd),
                           # A broken runner (runner_oom / runner_compute_error) stays broken until reloaded: with
                           # no recycle command nothing reloads it, so do not probe it every cooldown_s (EKIND-1).
                           runner_cooldown_s=None if recycle_cmd else DEFAULT_RUNNER_COOLDOWN_S)
    # Claude-tier rewrite (opt-in). A bad policy file fails here, at startup,
    # never per call.
    tier_policy = (ClaudeTierPolicy.load(cfg.tier_policy, conversation_level=(cfg.tiers == TIERS_CONVERSATION))
                   if cfg.tiers != TIERS_OFF else None)
    sticky = Stickiness(tier_policy.cold_gap_s) if tier_policy is not None else None
    if tier_policy is not None:
        # P0.9-e: import the tier decision's classifier (its compiled pattern tables)
        # at start. Imported lazily, it cost the first classified call after every
        # proxy start ~8 ms inside the timed ``classify`` phase (--steps off, the
        # live mode, has no warm-up). Only the import: no classification runs here.
        import llm_router.classify  # noqa: F401
    # ``--serve local-agent`` (proxy.local_mode); None means off, and then nothing
    # below that mentions ``lm`` runs.
    turn_decisions = cls_decide.TurnDecisionStore()  # NS-A1: memory only, record only
    cls_elig_decisions = cls_decide.TurnDecisionStore()  # PR-B: eligible-call verdicts, never a veto
    lm = None
    alarm_box: list = [None]  # LLM_ROUTER_LOCAL_ALARM: the LocalAlarm, created on first use
    if cfg.local_with_tiers and (cfg.serve != local_mode.SERVE_LOCAL_AGENT or tier_policy is None):
        raise ValueError("--local-with-tiers needs --serve local-agent and --tiers on|conversation")
    if cfg.serve == local_mode.SERVE_LOCAL_AGENT:
        if (cfg.trim or "").strip().lower() != "none" or (tier_policy is not None and not cfg.local_with_tiers) \
                or cfg.local_agent is not None or not (cfg.model or "").startswith("ollama/"):
            raise ValueError("--serve local-agent needs --model ollama/<tag>, --trim none, --tiers off (or "
                             "--local-with-tiers) and local-agent compaction off")
        lm = local_mode.LocalModeState(cfg.kill_switch, disabled=cfg.local_disabled)
        lm_breaker = la_capability.BreakerCache(fn=breaker_fn)
    pinfix_guard = LoopGuard(cfg.loop_max_consecutive, cfg.loop_repeat_window,
                             max_states=lm.max_pins if lm is not None else 4096)
    # Backstop counts consecutive treatment serves across siblings; any Claude step resets it.
    session_guard = LoopGuard(pinfix_guard.max_consecutive * 4, 0, max_states=pinfix_guard.max_states)
    if cfg.shadow and (lm is not None or not (cfg.model or "").startswith("ollama/")):
        raise ValueError("--shadow on needs --model ollama/<tag> and --serve off (shadow never serves)")
    lane_gate = None
    if cfg.local_gate:
        if lm is not None:
            raise ValueError("--local-gate on does not combine with --serve local-agent (that mode pins its own model)")
        deps = local_gate_deps or local_gate.GateDeps()
        if breaker_fn is not None and local_gate_deps is None:
            deps.breaker = lambda lever, task_type, model: breaker_fn(lever, task_type)
        if local_gate_deps is None:
            deps.backend_open = lambda model: health.is_open(model)
        lane_gate = local_gate.LaneGate(cfg.steps, cfg.step_budget_s, deps)

    def _ollama_url() -> str:
        from llm_router.config import get_config, validate_ollama_url

        if cfg.ollama_url:
            return validate_ollama_url(cfg.ollama_url)
        return get_config().effective_ollama_base_url or "http://localhost:11434"

    def _make_backend(model: str, num_predict: int | None = None):
        if backend_factory is not None:
            return backend_factory(model)
        for prefix, cls in BACKENDS.items():
            if model.startswith(prefix):
                extra = ({"num_predict": num_predict or local_mode.LOCAL_NUM_PREDICT}
                         if lm is not None or cfg.shadow else {})
                if cfg.shadow:
                    extra["offload_cpu"] = True
                return cls(model, http, base_url=_ollama_url(), num_ctx=cfg.num_ctx,
                           hedge_s=cfg.hedge_s, keep_alive=cfg.keep_alive, **extra)
        raise ValueError(f"no backend for {model}")

    def make_backend(model: str, num_predict: int | None = None):
        backend = _make_backend(model, num_predict)
        return recycler.wrap(backend) if recycler else backend

    def recycle_event(result):
        # D-650 S2: OOM lines are spent only by a repair that finished ok, not by one that was skipped later.
        if oom_watch is not None and isinstance(result, dict) and result.get("recycle") == "ok":
            oom_watch.mark()
        write({"ts": time.time(), "event": "backend_recycle", "backend_health": result})

    async def warm_up() -> dict:
        """One throwaway call so the first real step does not pay the cold
        start (8-110 s in the local-speed spike). Never raises."""
        t0 = time.monotonic()
        try:
            model = cfg.model
            if not model:
                _task, _cx, chain = await policy_chain("continue the coding task after a tool result")
                model = next((m for m in chain if tool_capable(m)), None)
            if not model:
                return {"warm_up": "skipped", "reason": "no tool-capable model in chain"}
            backend = make_backend(model)
            seconds = await backend.warm_up() if hasattr(backend, "warm_up") else 0.0
            return {"warm_up": "ok", "model": model, "seconds": seconds}
        except Exception as exc:  # noqa: BLE001 - a failed warm-up only costs latency
            return {"warm_up": "failed", "error": ledger.scrub_detail(f"{type(exc).__name__}: {exc}"),
                    "seconds": round(time.monotonic() - t0, 2)}

    local_agent = None
    if cfg.local_agent is not None:
        from llm_router.local_agent.proxy_step import LocalAgent

        local_agent = LocalAgent(cfg.local_agent, http=http, ollama_url=_ollama_url)

    prefixes = cost_accounting.PrefixTracker()
    # STEP-SIDECALL-1: reply id -> whether the call that got it was the main thread's. A Message
    # Threads continue names its parent reply and carries no tools to tell main from sub-agent.
    # Bounded; a miss (restart, bypassed parent) leaves the call unproven, never main.
    thread_main: OrderedDict[str, bool] = OrderedDict()

    def remember_thread(row: dict) -> None:
        msg_id, main = row.get("msg_id"), row.get("is_main_thread")
        if isinstance(msg_id, str) and isinstance(main, bool):
            thread_main[msg_id] = main
            thread_main.move_to_end(msg_id)
            while len(thread_main) > _THREAD_MAIN_MAX:
                thread_main.popitem(last=False)

    def parent_main_of(body: dict) -> bool | None:
        return thread_main.get(thread_parent(body)) if is_thread_continue(body) else None

    # D-626: was the PREVIOUS Claude call of this session a tier rewrite? One bool per session on the next
    # row, so rewritten and non-rewritten steps can be compared by what follows them. Bounded; a miss
    # (restart, first call) leaves the field null, never False.
    last_rewritten: OrderedDict[str, bool] = OrderedDict()
    # LLM_ROUTER_CACHE_ANCHOR (default off): per conversation and model, where the last Claude-served request ended.
    anchors = cache_anchor.Tracker()

    def remember_rewrite(row: dict) -> None:
        sid = row.get("session_id")
        if row.get("event") or not isinstance(sid, str) or row.get("decision") not in (
                ledger.DECISION_FORWARDED, ledger.DECISION_FALLBACK) or not row.get("tier_reason"):
            return
        row["prev_tier_rewritten"] = last_rewritten.get(sid)
        last_rewritten[sid] = (row.get("served_model") or row.get("requested_model")) != row.get("requested_model")
        last_rewritten.move_to_end(sid)
        while len(last_rewritten) > _THREAD_MAIN_MAX:
            last_rewritten.popitem(last=False)

    def write(row: dict) -> None:
        remember_thread(row)
        remember_rewrite(row)
        # Event rows (lifecycle, health, alarms) must not get cost fields:
        # annotate() sets served_by="anthropic" when decision != "served",
        # which makes readers count them as Claude calls.
        if not row.get("event"):
            try:
                cost_accounting.annotate(row, prefixes.get(row.get("session_id")))
                prefixes.update(row)
            except Exception as exc:  # noqa: BLE001 - the ledger row matters more than its cost fields
                failopen.record("LR-FO-PROXY-LEDGER-COST", exc)
        row.pop("_anchor_key", None)  # set only with LLM_ROUTER_CACHE_ANCHOR on; never serialized
        blocks_key = row.pop("_blocks_key", None)
        blocks_in = row.pop("_blocks_in", None)  # set only with LLM_ROUTER_LOCAL_MAX_BLOCKS on; never serialized
        if blocks_in is not None and "blocks_since_claude" not in row:
            served = len(row.get("served_blocks") or []) if row.get("decision") == ledger.DECISION_SERVED else None
            row["blocks_since_claude"] = block_cap.settle(blocks_key, blocks_in, served)
        lane_a.ensure_fields(row)  # every continuation row, served or not, carries lane_a_reason/_conf
        row.pop(KEEPALIVE_WRITTEN, None)
        ledger.write_row(row, cfg.ledger_path)
        if row.get("committed_early"):
            row[KEEPALIVE_WRITTEN] = True  # set after the write: never serialized

    def _budget_left(t0: float, budget_s: float | None = None) -> float:
        """Seconds left of the step budget that started at ``t0`` (never negative)."""
        return max(0.0, t0 + (cfg.step_budget_s if budget_s is None else budget_s) - time.monotonic())

    async def _size_deadline(body: dict, row: dict, backend) -> float:
        """Size-aware deadline (LLM_ROUTER_DEADLINE_BY_SIZE): sets the backend's first-token hedge and returns
        the step budget. Never below the configured values; a hedge that is off stays off. Fail-open."""
        try:
            lmrow = row.get("local_mode") or {}
            est = lmrow.get("est_prompt_tokens") or await asyncio.to_thread(local_mode.estimate_prompt_tokens, body)
            d = await asyncio.to_thread(
                lambda: deadline.compute(est, keepalive=proxy_keepalive.enabled() and bool(row.get("stream"))))
        except Exception as exc:  # noqa: BLE001 -- a deadline estimate never fails the step
            failopen.record("LR-FO-PROXY-DEADLINE-BY-SIZE", exc)
            return cfg.step_budget_s
        budget = max(cfg.step_budget_s, d["deadline_s"])
        hedge = getattr(backend, "hedge_s", None)
        if hedge is not None:
            hedge = max(hedge, d["deadline_s"])
            try:
                backend.hedge_s = hedge
            except AttributeError:
                pass
        row["deadline"] = dict(d, step_budget_s=budget, hedge_s=hedge, base_step_budget_s=cfg.step_budget_s)
        return budget

    async def _build_send(body: dict, row: dict, backend, t0: float, step_budget_s: float, *,
                          consume_checks: bool = True) -> dict:
        """The request a live local turn sends: local_agent.prepare or the trims, then the OKF attach. One
        implementation for try_serve and the P22 cold guard. ``consume_checks=False`` (the guard's look-ahead)
        leaves the pending post-apply checks for the live turn: the only difference is a failure note in
        the last tool result, the tail of the prompt."""
        if local_agent is not None:
            send, row["compaction"] = await local_agent.prepare(body)
        else:
            src = body
            if lm is not None and consume_checks:
                # Post-apply check of the edits served at the previous step.
                src, checks = local_mode.annotate_failed_checks(body, lm, la_session_cwd(body))
                if checks:
                    row["post_apply_checks"] = checks
            # Off the event loop (D-94(a)): the ``fast`` trim builds the context pack
            # and estimates tokens over the whole prompt. Bounded by what is left of the
            # step budget, since it shares the default thread pool with okf attaches that
            # may outlive their own timeout: a stuck pool is a budget_exceeded fallback,
            # never a hang. An error still reaches the counted-fallback handler below.
            trim_t0 = time.perf_counter()
            send = await asyncio.wait_for(asyncio.to_thread(
                apply_trims, src, trims, target_window=getattr(backend, "num_ctx", None)),
                timeout=_budget_left(t0, step_budget_s))
            _add_phase(row, "trim", (time.perf_counter() - trim_t0) * 1000.0)
        # Repo knowledge for the local model (proxy.okf_context): the trimmed
        # request is all it sees. Local path only, never the pass-through;
        # fail-open; in a thread because retrieval and the repo-state line
        # do file and git I/O. ``body`` (the client's request) is untouched.
        # Bounded: repo_facts can run several git calls; a slow attach must
        # not eat the step budget. On timeout the step goes ahead without it
        # (the worker thread finishes on its own and its result is dropped).
        okf_t0 = time.perf_counter()
        # Within the step deadline: when the budget, not the attach's own 2 s cap, is
        # what cuts it short, the step is out of time; that is not an attach failure
        # and is not counted as one (status "budget", no failopen).
        okf_ceiling_tokens, okf_ceiling_src, okf_fit = (
            cfg.local_agent.max_prompt_tokens if cfg.local_agent else DEFAULT_MAX_PROMPT_TOKENS), "agent", None
        okf_on = okf_by_window_on()
        if okf_on:  # P21: nothing below runs, or costs a thread hop, with the flag off
            try:
                okf_num_ctx = getattr(backend, "num_ctx", None) or local_models.raised_window() or DEFAULT_NUM_CTX
                okf_ceiling_tokens, okf_ceiling_src = await asyncio.wait_for(
                    asyncio.to_thread(okf_ceiling, cfg, send, okf_num_ctx),
                    timeout=min(OKF_ATTACH_TIMEOUT_S, _budget_left(t0, step_budget_s)))
                okf_fit = okf_fits(local_mode.prompt_cap_tokens(), okf_num_ctx)
            except Exception as exc:  # noqa: BLE001 - fail-open: the step is served with the agent ceiling
                failopen.record("LR-FO-PROXY-OKF-CEILING", exc)
                okf_ceiling_tokens, okf_ceiling_src, okf_fit = (
                    cfg.local_agent.max_prompt_tokens if cfg.local_agent else DEFAULT_MAX_PROMPT_TOKENS
                ), "agent_fallback", None
        okf_cap = min(OKF_ATTACH_TIMEOUT_S, _budget_left(t0, step_budget_s))
        try:
            send, row["okf"] = await asyncio.wait_for(asyncio.to_thread(
                okf_context.attach, send, body, ceiling_tokens=okf_ceiling_tokens, fits=okf_fit,
                dedupe_session=okf_on),
                timeout=okf_cap)
        except asyncio.TimeoutError as exc:
            if okf_cap < OKF_ATTACH_TIMEOUT_S:
                row["okf"] = {"status": "budget"}
            else:
                failopen.record("LR-FO-PROXY-OKF-ATTACH-TIMEOUT", exc)
                row["okf"] = {"status": "timeout"}
        # P21: which ceiling decided the room, so the attached share can be split by it. Flag on
        # only: off-mode rows stay byte-identical to the golden (tests/test_proxy_off_golden.py).
        if okf_on and "status" not in row["okf"]:  # attach ran (not the timeout/budget stubs)
            row["okf"] = {**row["okf"], "ceiling_tokens": okf_ceiling_tokens, "ceiling_src": okf_ceiling_src}
        # P0.9: context building, not the decision; reported beside it (S6).
        _add_phase(row, "okf_attach", (time.perf_counter() - okf_t0) * 1000.0)
        return send

    async def try_serve(body: dict, row: dict, *, pinfix_key: str | None = None) -> dict | None:
        t0 = time.monotonic()
        session_id = row.get("session_id")
        guard = pinfix_guard if pinfix_key is not None else legacy_guard
        guard_key = pinfix_key if pinfix_key is not None else session_id
        exhausted = guard.exhausted(guard_key)
        if pinfix_key is not None and session_guard.exhausted(session_id) is not None:
            exhausted = session_guard.exhausted(session_id)
        if exhausted is not None:
            # Forced fallback: this session already hit the consecutive-served
            # cap, so the streak is broken WITHOUT trying the backend at all.
            if loop_guard_cap_no_pin_on():
                trigger = guard.cap_trip(guard_key)  # flag on: remembers the window to spot a cycle
            else:
                guard.reset(guard_key)
                trigger = TRIGGER_CAP
            row.update(decision=ledger.DECISION_FALLBACK, reason=REASON_LOOP_GUARD,
                       detail=exhausted, added_latency_s=round(time.monotonic() - t0, 3),
                       loop_guard_trigger=trigger)
            return None
        main_cap = local_main_max_steps()
        if main_cap > 0 and row.get("is_main_thread") is True and guard.served_count(guard_key) >= main_cap:
            # D-640: a main-thread local run ends at N steps so the return to Claude stays inside the prompt
            # cache; the guard streak ends with the Claude step, and the hand-off never pins (see below).
            n_run = guard.served_count(guard_key)
            guard.reset(guard_key)
            row.update(decision=ledger.DECISION_FALLBACK, reason=REASON_MAIN_STEP_CAP,
                       detail=f"main_step_cap:{n_run}", main_step_cap=n_run,
                       added_latency_s=round(time.monotonic() - t0, 3))
            return None
        blocks_in = row.get("_blocks_in")
        blocks_pending = block_cap.would_reach(row.get("_blocks_key"), blocks_in if blocks_in is not None else 0, local_max_blocks())
        if blocks_pending is not None:
            # Hand off before the cache's ~20-block lookback is lost; the guard streak ends with the Claude step.
            guard.reset(guard_key)
            row.update(decision=ledger.DECISION_FALLBACK, reason=REASON_CACHE_BLOCK_CAP,
                       detail=f"cache_block_cap:{blocks_pending}", added_latency_s=round(time.monotonic() - t0, 3))
            return None
        min_msgs, skip_models = local_min_msgs(), local_skip_models()
        if (min_msgs > 0 or skip_models) and guard.served_count(guard_key) == 0:
            # Run START only (no served step in this streak): mid-run steps are never refused by these gates.
            # coord/PLAN-LOCAL-SAVINGS-LEVERS-20261204.md L1. A refusal never pins (see pin_skipped below).
            refusal = None
            if min_msgs > 0:
                msgs = body.get("messages")
                arm = min_msgs_arm_of(conversation_key(body, session_id_of(body)), local_min_msgs_arm())
                row["min_msgs_arm"] = arm
                if arm == "gated" and isinstance(msgs, list) and len(msgs) < min_msgs:
                    refusal = (REASON_MIN_MSGS, f"min_msgs:{len(msgs)}<{min_msgs}")
            if refusal is None and model_skipped(body.get("model"), skip_models):
                refusal = (REASON_MODEL_SKIP, "model_skip")
            if refusal is not None:
                guard.reset(guard_key)
                row.update(decision=ledger.DECISION_FALLBACK, reason=refusal[0], detail=refusal[1],
                           added_latency_s=round(time.monotonic() - t0, 3))
                return None
        if guard.served_count(guard_key) == 0 and not (row.get("local_mode") or {}).get("forced"):
            # Run START only; a `local:` step is the user's and is never refused. Flag off: no call, no row key.
            try:
                tg_mode = toll_gate.mode()
                if tg_mode != "off":
                    tg_np = local_mode.num_predict_for_step(
                        row.get("session_kind"), row.get("is_main_thread"), row.get("step_class"),
                        row.get("est_prompt_tokens"))
                    # A conversation's first call has no earlier Claude row: the ledger charges no toll ("cold").
                    tg = toll_gate.decide(body.get("model"), row.get("est_prompt_tokens"), tg_np,
                                          0.0 if is_first_call(body) else 1.0)
                    row[toll_gate.ROW_KEY] = {"mode": tg_mode, "decision": tg[0], "saving": tg[1],
                                              "toll": tg[2], "reason": tg[3]}
                    if tg_mode == "enforce" and tg[0] == toll_gate.DECISION_SKIP:
                        guard.reset(guard_key)
                        row.update(decision=ledger.DECISION_FALLBACK, reason=toll_gate.REASON_TOLL_GATE,
                                   detail=f"toll_gate:{tg[2]:.4f}>{tg[1]:.4f}",
                                   added_latency_s=round(time.monotonic() - t0, 3))
                        return None
            except Exception as exc:  # noqa: BLE001 - fail open: behave as off, and say so
                failopen.record("LR-FO-PROXY-TOLL-GATE", exc)
                row.pop(toll_gate.ROW_KEY, None)
        start_cap = None   # C2: LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S, a run START only (served_count == 0), never a `local:` step
        try:
            _w = local_queue_start_max_wait_s()
            if _w > 0 and guard.served_count(guard_key) == 0 and not (row.get("local_mode") or {}).get("forced"):
                start_cap = _w
        except Exception:  # noqa: BLE001 - fail open: the full-budget wait
            start_cap = None
        if (lane_cooldown.cooldown_s() > 0 and guard.served_count(guard_key) == 0
                and (row.get("local_mode") or {}).get("forced")):
            lane_cooldown.LANE.mark_run(guard_key, False)  # a forced start is never refused: drop an earlier marker
        if (lane_cooldown.cooldown_s() > 0 and guard.served_count(guard_key) == 0
                and not (row.get("local_mode") or {}).get("forced")):  # a `local:` step is the user's: never refused
            # C3 run START only: a local step failed (budget_exceeded / local_queue_timeout) within the window.
            try:
                cd_left = lane_cooldown.LANE.left_s()
            except Exception:  # noqa: BLE001 - fail open
                cd_left = 0.0
            row.update(cooldown_checked=True, cooldown_would_refuse=cd_left > 0)
            if cd_left > 0:
                row.update(cooldown_left_s=round(cd_left, 1), cooldown_opened_by=lane_cooldown.LANE.opened_by)
            if lane_cooldown.enforcing():
                if cd_left > 0:
                    guard.reset(guard_key)
                    row.update(decision=ledger.DECISION_FALLBACK, reason=REASON_LOCAL_COOLDOWN,
                               detail=f"cooldown:{cd_left:.0f}s left",
                               added_latency_s=round(time.monotonic() - t0, 3))
                    return None
            else:
                lane_cooldown.LANE.mark_run(guard_key, cd_left > 0)  # shadow: log only, simulate enforce
        try:
            from llm_router import capability_filter
            needs = capability_filter.needs_from_anthropic_body(body) if capability_filter.enabled() else None
            if lm is not None:
                # P2: the pinned model serves; the policy is not consulted. F14: the pin is
                # still held to the capability filter, as in choose_model: a pin KNOWN to
                # lack what the request needs (tools array, images, window) keeps the call
                # on Claude (model None, forwarded as policy_kept).
                # F33: the window check counts irreducible tokens only. A pin with a known
                # small window that passes is forwarded the UNTRIMMED body; this path does
                # not trim history (docs/empty-chain-behaviour.md).
                # UN-02: the stored `prefer` exclusions (ban, hit cap, no paid API) hold this
                # pin too; an excluded pin keeps the call on Claude like a capability miss.
                from llm_router import user_rules
                pin_ok = (needs is None or bool(capability_filter.filter_chain([cfg.model], needs))) \
                    and user_rules.allows(cfg.model)
                choice = {"task_type": "local_agent", "complexity": "pinned",
                          "chain_head": [cfg.model] if pin_ok else [],
                          "model": cfg.model if pin_ok else None}
            else:
                choice = await choose_model(classify_text(body), cfg.model, needs=needs)
        except Exception as exc:  # noqa: BLE001 - any policy failure forwards the call
            guard.reset(guard_key)
            row.update(decision=ledger.DECISION_FALLBACK, reason="policy_error",
                       detail=ledger.scrub_detail(f"{type(exc).__name__}: {exc}"))
            row["added_latency_s"] = round(time.monotonic() - t0, 3)
            return None
        row.update(task_type=choice["task_type"], complexity=choice["complexity"],
                   chain_head=choice["chain_head"], model=choice["model"])
        gate_decision = None
        if lane_gate is not None:
            # The local gate decides alone: the policy's pick is replaced by the lane's
            # eligible model, and any forward reason ends the step on Claude.
            gate_decision = await lane_gate.decide(body, row, choice, needs)
            row["local_gate"] = gate_decision.as_row()
            if not gate_decision.serve:
                guard.reset(guard_key)
                row.update(decision=ledger.DECISION_FORWARDED, reason=gate_decision.reason,
                           added_latency_s=round(time.monotonic() - t0, 3))
                return None
            choice = dict(choice, model=gate_decision.model)
            row["model"] = gate_decision.model
        if choice["model"] is None:
            guard.reset(guard_key)
            row.update(decision=ledger.DECISION_FORWARDED, reason="policy_kept")
            row["added_latency_s"] = round(time.monotonic() - t0, 3)
            return None
        if local_agent is not None:
            gate = await local_agent.gate(body, cfg.steps, choice)
            row["local_agent"] = gate.as_row()
            if not gate.local:
                guard.reset(guard_key)
                row.update(decision=ledger.DECISION_FORWARDED, reason=gate.reason)
                row["added_latency_s"] = round(time.monotonic() - t0, 3)
                return None
        message, err, reason = None, None, None
        backend_t0, backend_outcome, stream_progress = None, None, None
        step_budget_s = cfg.step_budget_s
        try:
            # D-582a: 4096 for long organic main-thread continuations, else 2048; recorded on the row.
            step_np = local_mode.num_predict_for_step(
                row.get("session_kind"), row.get("is_main_thread"), row.get("step_class"),
                row.get("est_prompt_tokens") or (row.get("local_mode") or {}).get("est_prompt_tokens"))
            backend = make_backend(choice["model"], step_np if lm is not None else None)
            if lm is not None:
                row["num_predict"] = step_np
            if recycler and recycler.task is not None and not recycler.task.done():
                admitted, health_info = False, {"state": "open"}
            else:
                if deadline.enabled():
                    step_budget_s = await _size_deadline(body, row, backend)
                admitted, health_info = await health.admit(choice["model"], backend)
                recycle_after_failed_probe(recycler, health_info, recycle_event)
            if health_info is not None:
                row["backend_health"] = health_info
            if not admitted:
                # Skipped without an attempt (and before compaction's embedding
                # call): the backend is known to be broken.
                guard.reset(guard_key)
                row.update(decision=ledger.DECISION_FORWARDED, reason=REASON_BACKEND_UNHEALTHY,
                           added_latency_s=round(time.monotonic() - t0, 3))
                return None
            send = await _build_send(body, row, backend, t0, step_budget_s)
            backend_t0 = time.monotonic()
            # One deadline for the whole step (t0 + step_budget_s, as the edit protocol
            # below): the trim and the okf attach above spend from it, they do not add to it.
            left = _budget_left(t0, step_budget_s)
            if left <= 0:
                raise asyncio.TimeoutError
            if pinfix_key is not None:
                row["_pinfix_attempted"] = True
            stream_progress = begin_stream_progress()
            _t_try = time.monotonic()
            _cw = {"max_wait_s": start_cap} if start_cap else {}   # flag off: the call is unchanged
            message, err, backend_usage = await asyncio.wait_for(
                backend.complete(send, left, **_cw), timeout=left)
            _try_s = time.monotonic() - _t_try
            if (err and error_kind(err) == KIND_XML_PARSE and message is None and xml_retry_enabled()
                    and _budget_left(t0, step_budget_s) > _try_s):
                # Ollama could not parse the model's own tool-call XML (unclosed or mismatched tag): the
                # sample is bad. O2 v2 pilot 1: 3 of 3 failing steps had one such reply, every other step
                # served. A plain resend would repeat a deterministic failure (local calls carry no
                # seed), so the retry changes the sampling: temperature XML_RETRY_TEMPERATURE and a fixed
                # seed. One retry, only when what is left of the step budget covers a second attempt of
                # the first one's length; the budget is not extended and the reply still goes through every
                # check below. A second failure falls back as before. LLM_ROUTER_XML_RETRY=0 turns it off.
                row["xml_retry"] = 1
                row["xml_retry_first_s"] = round(_try_s, 3)
                left = _budget_left(t0, step_budget_s)
                stream_progress = begin_stream_progress()
                message, err, backend_usage = await asyncio.wait_for(
                    backend.complete(dict(send, temperature=XML_RETRY_TEMPERATURE, seed=XML_RETRY_SEED), left),
                    timeout=left)
            _note_prefix(row, body, backend_usage)
            if isinstance(backend_usage, dict) and "prefill" in backend_usage:
                row.update(backend_usage.pop("prefill") or {})
            row["backend_usage"] = backend_usage
            if isinstance(message, dict) and not message.get("id"):
                # BUG-IDLESS-1: the Backend protocol does not promise an id; every served message carries one.
                message["id"] = new_msg_id()
            if err:
                reason = "validation"
            # The backend's own outcome and time, captured before the capability
            # check below reuses ``err`` and the edit protocol adds its own calls.
            backend_outcome = (("zero-line stream", reason, backend_usage["zero_line_s"])
                               if recycler and "zero_line_s" in backend_usage
                               else (err, reason, time.monotonic() - backend_t0))
            if not err and message is not None:
                # The hard rule: an edit from the raw tool-call loop is never
                # served; it goes to the validated edit protocol or to Claude.
                verdict = la_capability.check_reply(
                    message, body, edit_mode=cfg.local_agent.edit_mode if local_agent else "claude",
                    raw_edit_checked=lm is not None)
                if local_agent is not None:
                    row["local_agent"] = dict(row.get("local_agent") or {}, reply=verdict.as_row())
                if lm is not None:
                    row["local_mode_reply"] = verdict.as_row()
                if gate_decision is not None and message is not None and la_capability._edit_calls(message):
                    # The local gate never serves an edit-shaped reply, protocol or not.
                    message, err, reason = None, "edit-shaped reply; the local gate serves none", "edit_to_claude"
                elif verdict.route == la_capability.ROUTE_CLAUDE:
                    message, err, reason = None, verdict.detail or verdict.reason, verdict.reason
                elif verdict.route == la_capability.ROUTE_EDIT and lm is not None:
                    # P3: the validated edit protocol; if it cannot produce a
                    # validated edit, the model's own raw edit is served and
                    # checked after it is applied.
                    from llm_router.local_agent.proxy_step import generator_for

                    edited, edit_err, row["edit_protocol"] = await la_capability.run_edit_protocol(
                        verdict, message, body, generator_for(backend), t0 + step_budget_s)
                    if edit_err:
                        row["edit_protocol"]["fallback"] = la_capability.REASON_RAW_EDIT_CHECKED
                        row["served_via"] = la_capability.REASON_RAW_EDIT_CHECKED
                    else:
                        message = edited
                        row["served_via"] = la_capability.ROUTE_EDIT
                elif verdict.route == la_capability.ROUTE_EDIT:
                    message, err, row["edit_protocol"] = await local_agent.edit_step(
                        verdict, message, body, backend, t0 + step_budget_s)
                    if err:
                        reason = "edit_protocol_failed"
                    else:
                        row["served_via"] = la_capability.ROUTE_EDIT
                elif lm is not None and verdict.reason == la_capability.REASON_RAW_EDIT_CHECKED:
                    row["served_via"] = la_capability.REASON_RAW_EDIT_CHECKED
        except prefill_gate.PrefillRefused as exc:
            # Cache-aware admission (raised by the backend under the queue slot, nothing sent): the step goes to
            # Claude now and never pins. Not a backend fault: the breaker is not fed.
            err, reason, backend_t0 = str(exc), REASON_CACHE_MISS_PREFILL, None
            row.update(exc.fields)
        except HedgeTimeout as exc:
            err, reason = str(exc), "hedge_timeout"
        except ContextOverflow as exc:
            # The backend refused to send a prompt Ollama would have silently
            # truncated. Distinct reason so an operator can tell this apart
            # from a genuine backend failure — see local_context_guard.
            err, reason = str(exc), "local_context_overflow"
        except (asyncio.TimeoutError, httpx.TimeoutException):
            err, reason = f"exceeded step budget {step_budget_s}s", "budget_exceeded"
        except LocalModelConflict as exc:
            # The memory guard refused the load, or (P13) the local queue expired: nothing was sent.
            # Not a backend fault: do not feed the breaker. Distinct reasons keep the two countable.
            from llm_router.toolkit.local_gate import LocalQueueBusy, LocalQueueTimeout
            err, backend_t0 = str(exc), None
            if isinstance(exc, LocalQueueBusy):   # C2: a run start's capped wait; tested before its parent LocalQueueTimeout
                reason, err = REASON_LOCAL_BUSY, "queue_busy"
                row.update(queue_max_wait_s=start_cap, queue_waited_ms=int(getattr(exc, "waited_s", 0.0) * 1000))   # the queue wait, not the whole try
            else:
                reason = "local_queue_timeout" if isinstance(exc, LocalQueueTimeout) else "memory_budget"
        except (Unmeasurable, RecursionError) as exc:
            err, reason = f"payload nested too deeply to process ({type(exc).__name__})", local_mode.REASON_PROMPT_UNMEASURABLE  # ESTREC-1: no count exists; Claude serves it
        except Exception as exc:  # noqa: BLE001 - any backend failure is a counted fallback
            err, reason = f"{type(exc).__name__}: {exc}", "backend_error"
        lane_cooldown.LANE.note(reason, guard_key)
        if backend_t0 is not None:
            _bo = backend_outcome or (err, reason, time.monotonic() - backend_t0)
            tripped = health.record(choice["model"], *_bo, _box=stream_progress)
            if tripped is not None:
                row["backend_health"] = dict(row.get("backend_health") or {}, **tripped,
                                             error_kind=health.error_kind_for(choice["model"]))
                if recycler and runner_recover.trip_wants_recover(
                        tripped["trigger"], row["backend_health"].get("error_kind"), watch=oom_watch):
                    started = recycler.start(recycle_event) or {}
                    row["backend_health"].update(started)
        _kind = error_kind((backend_outcome or (err,))[0]) if backend_t0 is not None else None
        if _kind not in (None, KIND_OTHER):   # fixed vocabulary, never the runner text; "other" adds nothing to ``detail``
            row["backend_error_kind"] = _kind
        elapsed = round(time.monotonic() - t0, 3)
        row["route_latency_s"] = elapsed
        r1_on = (r1_gate.enabled() and row.get("is_main_thread") is False
                 and not (row.get("local_mode") or {}).get("forced"))  # a `local:` step is the user's: never refused by R1
        if r1_on and not err and message is not None:
            # R1 (flag LLM_ROUTER_PROXY_R1_GATE): a SUB step's local reply is judged here, after generation and
            # before anything is delivered; a reject takes the ordinary local-failure fallback to Claude.
            r1_ok, r1_reason = r1_gate.check(message, body)
            row["r1_gate"], row["r1_reason"] = ("served" if r1_ok else "escalated"), r1_reason
            if not r1_ok:
                message, err, reason = None, r1_reason, r1_reason
                row["_r1_reject"] = True  # popped by _local_step: the gate routes per step, it never pins
        elif r1_on and (err or message is None):
            row["r1_gate"], row["r1_reason"] = "escalated", r1_gate.classify_upstream(err, reason)
        easy = row.get("easy_route")  # set by _local_step for an easy-class request only (never a `local:` step)
        if isinstance(easy, dict) and easy_route.enabled():
            if err or message is None:
                easy["check"] = "upstream_fail"  # local was attempted and failed before the check
            else:
                # LLM_ROUTER_EASY_ROUTE: judged after generation, before delivery; a reject takes the same per-step
                # fallback to Claude as an R1 reject (no pin). A check that raises is a reject.
                try:
                    easy_ok, easy_reason = easy_route.check(message, body)
                except Exception:  # noqa: BLE001
                    easy_ok, easy_reason = False, easy_route.E_CHECK_ERROR
                easy["check"] = "pass" if easy_ok else easy_reason
                if easy_reason == easy_route.E_BASH:
                    easy["rule_detail"] = easy_route.bash_detail(message) or "parse"  # rule name only, never the command
                if not easy_ok:
                    message, err, reason = None, easy_reason, easy_reason
                    row["_r1_reject"] = True
        if err or message is None:
            if gate_decision is not None and reason not in (REASON_CACHE_MISS_PREFILL, REASON_LOCAL_BUSY):
                row["local_gate"] = dict(row["local_gate"], reason=local_gate.R_LOCAL_FAILED)
            guard.reset(guard_key)
            row.update(decision=ledger.DECISION_FALLBACK, reason=reason or "validation",
                       detail=ledger.scrub_detail(err or "no message"), added_latency_s=elapsed)
            return None
        repeat_hit = guard.repeat_hit(guard_key, message)
        repeat = None if repeat_hit is None else f"repeat:{repeat_hit[0]}"
        if repeat is not None:
            # The candidate is real (passed validation) but repeats a recent
            # served step: served/avoided metrics must never see it.
            guard.reset(guard_key)
            if r1_on:
                row["r1_gate"], row["r1_reason"] = "escalated", f"r1_other:{REASON_LOOP_GUARD}"
            if gate_decision is not None:
                row["local_gate"] = dict(row["local_gate"], reason=local_gate.R_LOCAL_REPEAT)
            row.update(decision=ledger.DECISION_FALLBACK, reason=REASON_LOOP_GUARD,
                       detail=repeat, added_latency_s=elapsed, loop_guard_sig=repeat_hit[1],
                       loop_guard_trigger=TRIGGER_REPEAT)
            return None
        if not message.get("id"):  # IDLESS-1: also covers a reply the edit protocol put in place of the first one
            message["id"] = new_msg_id()
        guard.record_served(guard_key, message, track_window=loop_guard_cap_no_pin_on())
        if pinfix_key is not None:
            session_guard.record_served(session_id, message)
        if gate_decision is not None:
            lane_gate.note_served(session_id, gate_decision, message, row.get("session_kind"))
        if lm is not None:
            lm.remember_edits(message)
        row.update(decision=ledger.DECISION_SERVED, reason=None, msg_id=message.get("id"),
                   added_latency_s=0.0,
                   served_blocks=[b["type"] + (":" + b["name"] if b.get("name") else "")
                                  for b in message["content"]],
                   served_stop_reason=message["stop_reason"])
        return message

    _warm_tasks: set = set()

    async def _cold_check(body: dict, payload: dict, decision) -> dict | None:
        """P22 (LLM_ROUTER_COLD_GUARD). The ledger row, or None when the turn may go local as decided
        (predicted prefill within the cap, or warm). Otherwise the turn goes to Claude and, at most once per
        prefix key and one at a time, a prefill-only warm-up of the request the live path would send is queued.
        Warmth is judged on that prepared request (trim + OKF attach), because the runner's cache is keyed on
        the exact prefix it was sent. The look-ahead runs only for turns predicted over the cap (it costs the
        trim and the OKF retrieval) and consumes nothing: the live turn's post-apply checks stay pending.
        Fail-open: an error keeps the decision."""
        try:
            est = decision.est_tokens
            if est is None:
                est = await asyncio.to_thread(local_mode.estimate_prompt_tokens, payload)
            ka = proxy_keepalive.enabled() and bool(body.get("stream"))
            d = await asyncio.to_thread(lambda: deadline.compute(est, keepalive=ka))
            cap = deadline.cap_s(ka)
            if d["predicted_prefill_s"] <= cap:
                return None
            model = cfg.model.split("/", 1)[1]
            send = await _build_send(body, {}, make_backend(cfg.model), time.monotonic(),
                                     max(cfg.step_budget_s, 60.0), consume_checks=False)
            sent_payload = await asyncio.to_thread(to_ollama, send, model, num_ctx=cfg.num_ctx, max_predict=1)
            obs = cold_guard.GUARD.observe(sent_payload)
            if cold_guard.GUARD.is_warm(obs):
                return None
            started = cold_guard.GUARD.begin_warm_up(obs)
            if started is not None:
                wd = cold_guard.warm_deadline_s(cap, d["predicted_prefill_s"])
                task = asyncio.create_task(_run_warm_up(send, started[0], started[1], obs, wd))
                _warm_tasks.add(task)
                task.add_done_callback(_warm_tasks.discard)
            return {"predicted_prefill_s": d["predicted_prefill_s"], "cap_s": cap,
                    "warm_up_queued": started is not None,
                    "detail": f"cold, predicted prefill {d['predicted_prefill_s']}s > cap {cap:g}s"}
        except Exception as exc:  # noqa: BLE001 -- a guard error never changes the decision
            failopen.record("LR-FO-PROXY-COLD-GUARD", exc)
            return None

    async def _run_warm_up(send: dict, key: str, generation: int, obs: dict | None, warm_deadline: float) -> None:
        ok, sent = False, None
        try:
            backend = make_backend(cfg.model)  # same model and num_ctx as a live turn: no runner reload
            backend.num_predict = 1
            # Own deadline, not the live-turn hedge: nobody waits, and the first line only arrives after the
            # whole prefill. Hedge, queue deadline and HTTP timeout all derive from warm_deadline.
            backend.hedge_s = warm_deadline
            _msg, err, usage = await backend.complete(send, warm_deadline, priority="background")
            ok = err is None
            sent = usage.get("prefix_obs") if isinstance(usage, dict) else None  # what the runner got (post-trim)
            if err:
                logging.getLogger(__name__).warning("cold_guard warm-up failed: %s", ledger.scrub_detail(str(err)))
        except Exception as exc:  # noqa: BLE001 -- recorded as not warm; a warm-up never raises
            ok = False
            with contextlib.suppress(Exception):
                logging.getLogger(__name__).warning("cold_guard warm-up failed: %s",
                                                    ledger.scrub_detail(f"{type(exc).__name__}: {exc}"))
        finally:  # the in-flight marker is released whatever happens, cancellation included
            cold_guard.GUARD.end_warm_up(key, (sent or obs) if ok else None, ok, generation)

    async def mr_shorten(body: dict, row: dict, goal: int | None = None) -> dict | None:
        """P9 (LLM_ROUTER_PROXY_MR, default off). Called from ``local_step`` only for a turn whose every
        non-size rule already passed (``decide_local`` without the payload), so no map call is spent on a
        turn that goes to Claude anyway. Returns ``body`` with its oldest history replaced by map-reduce chunk
        summaries, or ``None`` (under the cap, or the summarizer failed / did not fit / timed out / raised: the
        turn then follows the unchanged path). The map call goes through the live backend, so it carries the
        live model and num_ctx and the same queue and memory guards. The whole phase is bounded by
        ``deadline.cap_s`` (the registered LLM_ROUTER_DEADLINE_CAP_S, 240 s, or its keepalive cap 600 s
        when keepalive is on); it runs inside ``attempt_local``, so a streaming client gets the keepalive pings
        live turns get."""
        t_mr = time.monotonic()
        progress = {"map_calls": 0}
        try:
            model = cfg.model.split("/", 1)[1]
            backend = make_backend(cfg.model)
            store = None
            if chunk_store.enabled():  # P10: only with PROXY_MR (this function is its only caller)
                store = chunk_store.ChunkStore()

            async def map_call(prompt: str, num_predict: int) -> str | None:
                reply, backend_err, _usage = await backend.complete(
                    {"model": cfg.model, "messages": [{"role": "user", "content": prompt}],
                     "max_tokens": num_predict, "temperature": 0}, mr_summary.MAP_TIMEOUT_S)
                out = (_usage or {}).get("output_tokens")
                if isinstance(out, int) and not isinstance(out, bool):
                    progress["map_output_tokens"] = out  # a count only; shorten() reads and resets it per call
                if reply is None:
                    progress["map_error_kind"] = mr_summary.error_kind(backend_err)  # kind only, never the text
                    return None
                return "".join(b.get("text", "") for b in reply.get("content") or [] if b.get("type") == "text")

            res = await asyncio.wait_for(mr_summary.shorten(
                body, map_call, cap=local_mode.prompt_cap_tokens(), goal=goal,
                est=lambda b: local_mode.estimate_prompt_tokens(to_ollama(b, model, num_ctx=cfg.num_ctx, max_predict=1)),
                store=store, model=cfg.model, progress=progress),
                timeout=deadline.cap_s(keepalive=proxy_keepalive.enabled()))
        except asyncio.TimeoutError:
            row["mr_summary"] = {"outcome": mr_summary.OUTCOME_TIMEOUT, "elapsed_s": round(time.monotonic() - t_mr, 3),
                                 "map_calls": progress["map_calls"]}
            return None
        except Exception as exc:  # noqa: BLE001 - the summarizer is an optimisation; Claude fallback, never a 500
            failopen.record("LR-FO-PROXY-MR", exc)
            row["mr_summary"] = {"outcome": mr_summary.OUTCOME_ERROR, "elapsed_s": round(time.monotonic() - t_mr, 3),
                                 "map_calls": progress["map_calls"]}
            return None
        if res is None:
            return None
        row["mr_summary"] = res.row
        return res.body if res.changed else None

    def build_compact_worker():
        """P18 (LLM_ROUTER_COMPACT_BG, default off): the one background compaction worker, or None. Needs the
        local queue (LLM_ROUTER_LOCAL_QUEUE): without it a background map could not be told to yield. It also needs
        P9 (LLM_ROUTER_PROXY_MR) and the chunk store (LLM_ROUTER_CHUNK_STORE): they are the only readers of what
        the worker maps, so without either its maps would be spent for nothing. Its map
        goes through the same backend as P9's (live model, live num_ctx) at the ``background`` priority."""
        from llm_router.toolkit import local_gate as queue_gate
        if lm is None or not (queue_gate.queue_enabled() and mr_summary.enabled() and chunk_store.enabled()):
            return None
        model = cfg.model.split("/", 1)[1]
        backend = make_backend(cfg.model)

        async def bg_map_call(prompt: str, num_predict: int) -> str | None:
            reply, _err, _usage = await backend.complete(
                {"model": cfg.model, "messages": [{"role": "user", "content": prompt}],
                 "max_tokens": num_predict, "temperature": 0}, mr_summary.MAP_TIMEOUT_S, priority="background")
            if reply is None:
                return None
            return "".join(b.get("text", "") for b in reply.get("content") or [] if b.get("type") == "text")

        return compact_worker.install(compact_worker.Worker(
            bg_map_call, model=cfg.model, limit_fn=local_mode.prompt_cap_tokens,
            est=lambda b: local_mode.estimate_prompt_tokens(to_ollama(b, model, num_ctx=cfg.num_ctx, max_predict=1)),
            yield_check=lambda: queue_gate.should_yield(backend.base_url)))

    async def local_step(*args, **kwargs):
        """P14: with the layout on, this request's layout state is written by the local-agent path only (the
        ``fast`` trim must not also write it); the marker is reset when the step ends, raised or not."""
        if not history_layout.enabled():
            return await _local_step(*args, **kwargs)
        token = history_layout.LOCAL_AGENT_OWNS.set(True)
        try:
            return await _local_step(*args, **kwargs)
        finally:
            history_layout.LOCAL_AGENT_OWNS.reset(token)

    async def _local_step(body: dict, row: dict, *, force=False, key_body: dict | None = None,
                          cap_body: dict | None = None) -> dict | None:
        """``--serve local-agent``: pin, decide, serve. Returns the served
        message, or ``None`` after writing the reason and the egress notice.
        ``key_body`` is the unstripped request a forced step keys its pin on,
        so every turn of the conversation shares one key. ``cap_body`` (P6, flag off, masking applied) is the
        raw body the size cap is tested on; ``body`` is still what is served."""
        row["serve_mode"] = local_mode.SERVE_LOCAL_AGENT
        if cold_guard.enabled():
            cold_guard.GUARD.ttl_s = cold_guard.ttl_from_keep_alive(cfg.keep_alive)
        if lm.disabled:
            row.update(decision=ledger.DECISION_FORWARDED, reason=local_mode.REASON_PREFLIGHT_REFUSED)
            row["local_mode"] = {"served": False, "reason": local_mode.REASON_PREFLIGHT_REFUSED,
                                 "detail": lm.disabled}
            return None
        if not local_mode.is_agent_turn(body):
            row.update(decision=ledger.DECISION_FORWARDED, reason=local_mode.REASON_NOT_ELIGIBLE)
            return None
        key = conversation_key(key_body or body, row.get("session_id"))
        treatment = local_mode.pinfix_treatment(key)
        # PINFIX wins over PIN_SCOPE=turn for treatment conversations.
        # A `local:` step is decided as if pinned local, but the stored pin is
        # left alone: the prefix forces this one step, never the conversation.
        turn_idx = None
        pin_cleared = False
        if not force and not treatment and local_mode.pin_scope_turn_on():
            # PR-C: the turn index #915 records (``cls_decide.turn_idx``, row ``cls_turn_idx``). A fallback pin of an
            # earlier human turn is lifted here, before the pin is read, so local may be tried again.
            turn_idx = row.get("cls_turn_idx")
            if turn_idx is None:
                try:
                    turn_idx = cls_decide.turn_idx(key_body or body)
                except Exception:  # noqa: BLE001 - never costs a call; an unknown turn lifts nothing
                    turn_idx = None
            pin_cleared = lm.expire_turn_pin(key, turn_idx)
        stored = lm.pin_of(key)
        pinned = local_mode.PIN_LOCAL if force else stored
        # Offload experiment: a sub-agent request of an OFF task goes to Claude without any pin (decide_local, reason exp_off).
        exp_off = not force and offload_experiment.routes_off(row, key_body or body)
        started_elsewhere = (not force and pinned is None and not is_first_call(body) and not lm.seen(key)
                             and not exp_off)
        if started_elsewhere:
            # Never migrate a conversation already on Claude (or one this
            # process never saw the start of): its prompt cache lives there.
            # The reason is recorded: a restart forgot why the conversation was on Claude, and a pin with no reason
            # is also what a failed local step leaves. Only this marker (not a bare pin) joins the under-cap release.
            lm.set_pin(key, local_mode.PIN_CLAUDE, local_mode.REASON_STARTED_ELSEWHERE)
            pinned = local_mode.PIN_CLAUDE
        payload = to_ollama(body, cfg.model.split("/", 1)[1], num_ctx=cfg.num_ctx, max_predict=1)
        breaker_ok, breaker_detail = await lm_breaker.allows(None)
        # NS-L (D-448): a coordinator session (session_kind_overrides.json) or a sub-agent thread is never
        # served locally. ``key_body`` is the unstripped request, the one the sub-agent markers live in.
        policy = local_mode.exempt_policy()  # D-455: LLM_ROUTER_LOCAL_EXEMPT, read per request
        exempt, overrides_problem = local_mode.exempt_reason(key_body or body, row.get("session_id"),
                                                                parent_main_of(key_body or body), policy)
        if not force and exempt is None and easy_route.enabled():  # LLM_ROUTER_EASY_ROUTE: ledger marker; try_serve runs the reply check
            _easy = easy_route.classify(key_body or body)
            if _easy.easy:
                _was = local_mode.exempt_reason(key_body or body, row.get("session_id"), parent_main_of(key_body or body),
                                                policy, waive_easy=False)[0]
                row["easy_route"] = {"easy": True, "rule": _easy.rule, "check": "not_run", "waived": _was is not None}
        # Moved above the P7 block unchanged: the size the cap is tested on, also what the under-cap release reads.
        cap_payload = payload if cap_body is None else await asyncio.to_thread(
            to_ollama, cap_body, cfg.model.split("/", 1)[1], num_ctx=cfg.num_ctx, max_predict=1)
        # SAVEFIX-A3: read once per step; a `local:` step is the user's and is decided as before.
        claude_answered = not force and local_mode.claude_sticky_on() and lm.claude_answered(key)
        unpin_try = False
        unpin_reason = "reduced_fits"
        if (stored == local_mode.PIN_CLAUDE and not force and not exempt and not lm.killed()
                and undercap_unpin_on() and lm.undercap_release_left(key)
                and lm.pin_reason_of(key) in local_mode.UNDERCAP_RELEASABLE_REASONS):
            # A pin whose only cause is the prompt size, or a conversation this process never saw start (a restart
            # forgot the cause), not a failed local step, is released as soon as the size the cap tests is back under the cap (DIAG-PIN-CAUSES-20261122: 127 of 556 pinned rows). The turn then takes
            # the normal decision; the release is spent below only when it actually goes local.
            reduced_est = await asyncio.to_thread(local_mode.estimate_prompt_tokens, cap_payload)
            cap = local_mode.prompt_cap_tokens()
            unpin_try = reduced_est <= cap
            if unpin_try:
                unpin_reason = "under_cap"
        # An absent count is "masking did not report", not zero masked: it never unpins.
        masked_n = (row.get("history_mask") or {}).get("messages_masked")
        if (not unpin_try and stored == local_mode.PIN_CLAUDE and not force and not exempt and not lm.killed()
                and isinstance(masked_n, int) and masked_n > 0
                and unpin_on() and cap_after_reduce_on()
                and lm.pin_reason_of(key) == local_mode.REASON_PROMPT_CAP and key not in lm.unpinned_once):
            # P7: ``payload`` is the masked body's (cap_body is None while CAP_AFTER_REDUCE is on).
            # The unpin is only tried here; it is spent below when the turn actually goes local.
            reduced_est = await asyncio.to_thread(local_mode.estimate_prompt_tokens, payload)
            cap = local_mode.prompt_cap_tokens()
            unpin_try = reduced_est <= cap
        def decide(cap_pl, cls_local=False, rules_only=False):
            # rules_only (PR-B): the input rules alone, as if there were no pin, exempt session or veto.
            return local_mode.decide_local(body, local_mode.LocalSession(
                key=key, pinned=None if unpin_try or rules_only else pinned, kill_switch=lm.killed(),
                backend_healthy=not health.is_open(cfg.model), breaker_closed=breaker_ok, breaker_detail=breaker_detail,
                payload=cap_pl, verdict=None if force or rules_only else cls_decide.veto_of(row),
                exempt=None if rules_only else exempt, cls_local=cls_local, pin_reason=lm.pin_reason_of(key), exp_off=exp_off,
                claude_answered=claude_answered))

        decision = decide(cap_payload)
        layout_event = None
        layout_key = history_layout.conv_key(body) if history_layout.enabled() else None  # the client's body, before P9
        if (decision.reason == local_mode.REASON_PROMPT_CAP and mr_summary.enabled()
                and decide(None).local):
            # P9: over the cap is the only refusal the summarizer cures. ``decide(None)`` is the same rule
            # set with the size check skipped, so exempt / pinned / media / veto / breaker / health turns
            # never reach a map call.
            layout_on = history_layout.enabled()
            held = None
            if layout_on:  # P14: last move's frozen layout, if it still fits: no map call, an append-only prefix
                held = history_layout.hold(layout_key, body.get("messages") or [], lambda msgs: local_mode.estimate_prompt_tokens(
                    to_ollama(dict(body, messages=msgs), cfg.model.split("/", 1)[1], num_ctx=cfg.num_ctx,
                              max_predict=1)) <= local_mode.prompt_cap_tokens())
            if held is not None:
                shorter, layout_event = dict(body, messages=held), (False, history_layout.REASON_HOLD)
                row["mr_summary"] = {"outcome": "layout_held"}
            else:
                # a move: with the layout on, aim below the cap so the next K turns fit (P9 still accepts the plain goal)
                shorter = await mr_shorten(body, row, goal=history_layout.move_goal(
                    layout_key, local_mode.prompt_cap_tokens()) if layout_on else None)
                if shorter is not None:
                    layout_event = (True, history_layout.REASON_OVER_CAP)
            if shorter is not None:
                body = shorter
                payload = cap_payload = await asyncio.to_thread(
                    to_ollama, body, cfg.model.split("/", 1)[1], num_ctx=cfg.num_ctx, max_predict=1)
                decision = decide(cap_payload)
        cls_flip = False
        rules_decision = decision  # F1: what the rules decided, before any classifier flip (the shadow records both)
        # PR-7: embed authority (own flag + kill file, default off). A verdict is asked for only on a soft pin
        # refusal of an agent turn; it replaces the backend of the block below, nothing else in it.
        embed_auth = not force and cls_embed_authority.active() and cls_embed_authority.allowed_row(row)
        if not force and (cls_decide.eligible_shadow_on() or cls_decide.authority_positive() or embed_auth):
            # PR-B: a call the input rules allow, or refuse only for a pin / exempt session, gets a classifier
            # verdict (recorded; budgeted, a timeout proceeds with the rules). Under AUTHORITY=positive a decided
            # ``local`` verdict waives the one SOFT refusal: a plain conversation pin (not a structural pin, not
            # started_elsewhere). Hard limits (kill switch, exempt, media, prompt cap, backend, breaker, veto)
            # are untouched: the re-decision runs every one of them.
            soft_pin = (decision.reason == local_mode.REASON_PINNED_CLAUDE and not started_elsewhere
                        and lm.pin_reason_of(key) not in local_mode.STRUCTURAL_REASONS)
            shadow_on = cls_decide.eligible_shadow_on()
            auth_on = cls_decide.authority_positive() or embed_auth
            # A verdict is asked for only where it can be used: recorded (shadow: allowed or pin-refused call) or
            # applied (authority: a soft pin). Exempt sessions never use one; an already-local call needs none
            # in authority-only mode.
            # SAVEFIX-A3: a conversation Claude has answered can never go local, so no verdict is asked for it.
            wanted = not claude_answered and (
                (shadow_on and (decision.local or decision.reason == local_mode.REASON_PINNED_CLAUDE))
                or (auth_on and soft_pin))
            if wanted and (decision.local or decide(cap_payload, rules_only=True).local):
                cv = await cls_decide.eligible_verdict(key_body or body, row, cls_elig_decisions,
                                                       parent_main_of(key_body or body), embed=embed_auth)
                if embed_auth and cv.get("emb"):
                    row.update(cv["emb"])  # text-free numbers and codes (cls_emb_*)
                if shadow_on:
                    row.update(cls_elig_verdict=cv["tier"], cls_elig_ms=cv["ms"],
                               cls_elig_ok=cv["decided"], cls_elig_source=cv["source"])
                if (soft_pin and auth_on and cv["decided"] and cv["tier"] == "local"
                        and not await asyncio.to_thread(cls_decide.proxy_lane_fails)):
                    flipped = decide(cap_payload, cls_local=True)
                    if flipped.local:
                        decision, cls_flip = flipped, True
                        row["cls_applied"], row["cls_source"] = True, cv["source"]
        if decision.local and cap_guard_reconcile_on():
            from llm_router.local_context_guard import overflow_estimate
            over = await asyncio.to_thread(overflow_estimate, payload,
                                           num_ctx=(payload.get("options") or {}).get("num_ctx"))
            if over is not None:
                decision = local_mode.LocalDecision(
                    False, local_mode.REASON_PROMPT_GUARD,
                    f"~{over[0]} guard tokens > window {over[1]} - reserve", decision.est_tokens)
        cold_row = None
        if decision.local and not force and cold_guard.enabled():
            cold_row = await _cold_check(body, payload, decision)
            if cold_row is not None:
                decision = local_mode.LocalDecision(False, local_mode.REASON_COLD_OVER_DEADLINE,
                                                    cold_row["detail"], decision.est_tokens)
        unpin_row = None
        if unpin_try and decision.local and lm.unpin_over_cap(key, once=unpin_reason != "under_cap"):
            stored = pinned = None
            unpin_row = {"reason": unpin_reason, "reduced_est": reduced_est, "cap": cap}
        if cls_flip and not decision.local:  # a later hard guard (cold / prompt guard) won: the verdict changed nothing
            row["cls_applied"], row["cls_source"] = False, "rules"
        vetoed = decision.reason == local_mode.REASON_CLASSIFIER_VETO
        if vetoed:
            row["cls_applied"] = True
            if cls_decide.authority_positive():
                row["cls_source"] = row.get("cls_turn_source") or "rules"  # PR-B: the verdict's source, either way
        if started_elsewhere and decision.reason == local_mode.REASON_PINNED_CLAUDE:
            decision = local_mode.LocalDecision(False, local_mode.REASON_STARTED_ELSEWHERE)
        row["local_mode"] = dict(decision.as_row(), pin=stored if force else pinned)
        if embed_auth:  # PR-7 ledger field (absent with the flag off): did the classifier open this call?
            row[cls_embed_authority.OPENED_FIELD] = bool(cls_flip and decision.local)
            if row[cls_embed_authority.OPENED_FIELD]:
                row[cls_embed_authority.OPENED_BY_FIELD] = cls_embed_authority.OPENED_BY
        # PR-4 (+F1): flag off returns at once; never awaited. After the flip block: it records the rules' decision
        # (pre-flip when a verdict flipped) AND the final one.
        cls_embed_shadow.schedule(key_body or body, row, decision, rules_decision=rules_decision if (cls_flip and decision.local) else None)
        if pin_cleared:
            row["local_mode"]["pin_cleared"] = "new_turn"  # PR-C: only with LLM_ROUTER_PIN_SCOPE=turn
        if cls_flip and decision.local:
            row["local_mode"]["cls_authority"] = "pin_waived"
        if cold_row is not None:
            row["local_mode"]["cold_guard"] = {k: v for k, v in cold_row.items() if k != "detail"}
        if unpin_row is not None:
            row["local_mode"]["unpin"] = unpin_row  # counts only: reason, reduced est, cap
        # P1: prompt-size bucket for every row that reached a local decision. Early exits (kill switch,
        # exempt, pinned, media) carry no estimate, so it is computed here (~25 ms on a 512 KB payload);
        # a payload that cannot be measured (circular, too deep, odd keys) becomes "unknown"; a KPI field
        # must never fail the request.
        est_tokens = decision.est_tokens
        if est_tokens is None:
            try:
                est_tokens = local_mode.estimate_prompt_tokens(payload)
            except Exception:
                est_tokens = None
        row["est_prompt_tokens"], row["size_bucket"] = est_tokens, ledger.size_bucket(est_tokens)
        row["local_mode"]["exempt_policy"] = policy[0]
        if policy[3]:
            row["local_mode"]["exempt_policy_invalid"] = policy[3]
        if overrides_problem:
            row["local_mode"]["overrides_unreadable"] = overrides_problem  # D-448: not exempt, and said so
        if force:
            row["local_mode"]["forced"] = True
        message = None
        if decision.local:
            if pinned is None:
                lm.set_pin(key, local_mode.PIN_LOCAL)
                row["local_mode"]["pin"] = local_mode.PIN_LOCAL
            cold_seq = cold_guard.GUARD.seq
            if history_layout.enabled():  # P14: the counter; flag off adds no field and no call
                ev = layout_event or (False, history_layout.REASON_UNDER_CAP)
                history_layout.observe(layout_key, body.get("messages") or [], moved=ev[0], reason=ev[1],
                                       freeze=layout_event is not None)
                row_layout = history_layout.take_stats(layout_key)
                if row_layout:
                    row["layout"] = row_layout
            message = await try_serve(body, row, pinfix_key=key if treatment else None)
            attempted = row.pop("_pinfix_attempted", False)
            r1_reject = row.pop("_r1_reject", False)
            if message is None and pinned is None and row.get("reason") in (REASON_MIN_MSGS, REASON_MODEL_SKIP, REASON_CACHE_MISS_PREFILL, REASON_LOCAL_BUSY, REASON_LOCAL_COOLDOWN, toll_gate.REASON_TOLL_GATE):
                # Admission refusal on a conversation this call just pinned local: undo that pin (it went to Claude,
                # and the next step is a run start again). Marked seen so it is not read as started_elsewhere.
                lm.clear_pin(key)
                lm.mark_seen(key)
                row["local_mode"]["pin"] = None
            if cold_guard.enabled():
                if message is None:
                    cold_guard.GUARD.clear()  # a failed or timed-out local call: the runner's state is unknown
                elif cold_guard.GUARD.seq == cold_seq:  # _note_prefix did not record the sent (post-trim) prefix
                    cold_guard.GUARD.note_resident(cold_guard.GUARD.observe(payload))
            if message is not None:
                if treatment and not force:
                    lm.pinfix_outcome(key, False)
                if force:
                    row["prefix_outcome"] = "served_local"
                    if stored is None and is_first_call(body):
                        # What the unforced path stores for a conversation's
                        # served first call; a refusal stores nothing.
                        lm.set_pin(key, local_mode.PIN_LOCAL)
                        row["local_mode"]["pin"] = local_mode.PIN_LOCAL
                return message
            if force:
                return refuse_local(row, row.get("reason") or "validation")
            if cls_flip and not r1_reject and row.get("reason") != REASON_CACHE_MISS_PREFILL:  # an R1 gate reject is this step's, never the turn's (it routes per step)
                # PR-B: a step the classifier flipped to local failed. The pin below is a plain one, so without
                # this the turn's next continuation would inherit the stored ``local`` verdict and retry local.
                cls_decide.mark_failed(cls_elig_decisions, row)
            # A failed local step: this step goes to Claude and the conversation
            # stays there (one logged move, never back and forth). NS-A2 residual, kept on
            # purpose: see the cls_decide module doc.
            if treatment and not r1_reject:
                # Gate forwards and pre-attempt refusals are neutral. Queue/memory
                # refusals can also arise inside complete(), before generation starts.
                failed = attempted and row.get("reason") not in {"local_queue_timeout", "memory_budget", REASON_CACHE_MISS_PREFILL, REASON_LOCAL_BUSY}
                cause = lm.pinfix_outcome(key, True) if failed else None
                if row.get("reason") == REASON_CACHE_BLOCK_CAP:
                    row["pin_skipped"] = "cache_block_cap"  # same ledger field as the control arm
                elif row.get("reason") == REASON_MAIN_STEP_CAP:
                    row["pin_skipped"] = "main_step_cap"
                elif row.get("reason") in (REASON_MIN_MSGS, REASON_MODEL_SKIP, REASON_CACHE_MISS_PREFILL, REASON_LOCAL_BUSY, REASON_LOCAL_COOLDOWN, toll_gate.REASON_TOLL_GATE):
                    row["pin_skipped"] = row["reason"]
                if cause is not None:
                    lm.set_pin(key, local_mode.PIN_CLAUDE, local_mode.REASON_PINNED_STICKY)
                    row["local_mode"]["pin_change"] = "local->claude"
                    if cause == "fallback_ceiling":
                        row["local_mode"]["pinfix_cause"] = cause
            elif row.get("reason") == REASON_CACHE_BLOCK_CAP:
                row["pin_skipped"] = "cache_block_cap"  # a hand-off for the prompt cache, not a local failure
            elif row.get("reason") == REASON_MAIN_STEP_CAP:
                row["pin_skipped"] = "main_step_cap"  # D-640 hand-off, not a local failure
            elif row.get("reason") in (REASON_MIN_MSGS, REASON_MODEL_SKIP, REASON_CACHE_MISS_PREFILL, REASON_LOCAL_BUSY, REASON_LOCAL_COOLDOWN, toll_gate.REASON_TOLL_GATE):
                row["pin_skipped"] = row["reason"]  # admission refusal, not a local failure
            elif (loop_guard_cap_no_pin_on() and row.get("reason") == REASON_LOOP_GUARD
                    and row.get("loop_guard_trigger") == TRIGGER_CAP):
                row["pin_skipped"] = "loop_guard_cap"
            elif r1_reject:
                row["pin_skipped"] = "r1_reject"  # this step only: no pin, no turn pin, no fallback count
            else:
                if local_mode.pin_scope_turn_on():
                    # PR-C: this turn only; after N fallbacks in the conversation, sticky under a reason of its own.
                    n_fb = lm.note_fallback(key)
                    if n_fb >= local_mode.pin_turn_max_fallbacks():
                        lm.set_pin(key, local_mode.PIN_CLAUDE, local_mode.REASON_PINNED_STICKY)
                        scope = "sticky"
                    elif turn_idx is not None:
                        lm.set_turn_pin(key, turn_idx)
                        scope = "turn"
                    else:  # the turn is unknown: keep today's plain pin rather than guess a boundary
                        lm.set_pin(key, local_mode.PIN_CLAUDE)
                        scope = "sticky_unknown_turn"
                    row["local_mode"]["pin_scope"], row["local_mode"]["pin_fallbacks"] = scope, n_fb
                else:
                    lm.set_pin(key, local_mode.PIN_CLAUDE)
                row["local_mode"]["pin_change"] = "local->claude"
            reason = row.get("reason") or "validation"
        else:
            if force:
                return refuse_local(row, decision.reason)
            reason = decision.reason
            row.update(decision=ledger.DECISION_FORWARDED, reason=reason, detail=decision.detail or None)
            if (vetoed or reason == local_mode.REASON_EXP_OFF or cold_row is not None or (treatment and reason in {
                    local_mode.REASON_BACKEND_UNHEALTHY, "budget_exceeded", "local_queue_timeout", REASON_LOCAL_BUSY,
                    "memory_budget", local_mode.REASON_COLD_OVER_DEADLINE})):
                # NS-A2: a veto is this turn's, never the conversation's. No pin; remember that the
                # conversation was seen so its next call is not `started_elsewhere`.
                lm.mark_seen(key)
            elif pinned is None or reason in local_mode.STRUCTURAL_REASONS:
                lm.set_pin(key, local_mode.PIN_CLAUDE,
                           str(reason) if reason in local_mode.STRUCTURAL_REASONS else None)
                row["local_mode"]["pin_change"] = f"{pinned or 'new'}->claude"
        mr_row = row.get("mr_summary")
        if isinstance(mr_row, dict) and mr_row.get("outcome") == mr_summary.OUTCOME_SUMMARIZED:
            mr_row.update(outcome=mr_summary.OUTCOME_WASTED, wasted_reason=str(reason))  # maps ran, the turn went to Claude
        elif isinstance(mr_row, dict) and mr_row.get("outcome") in (mr_summary.OUTCOME_TIMEOUT, mr_summary.OUTCOME_ERROR):
            mr_row.update(wasted=True, wasted_reason=str(reason))  # local time spent (elapsed_s), the turn went to Claude
        row["egress"] = True
        print(local_mode.egress_notice(str(reason), row.get("session_id")), file=sys.stderr, flush=True)
        return None

    def refuse_local(row: dict, reason: str) -> dict:
        row.update(decision=ledger.DECISION_SERVED, reason=reason, egress=False,
                   prefix_outcome=f"refused:{reason}")
        message = refusal_message(
            f"[llm_router] `local:` refused: {reason}; not sent to Claude.",
            row.get("requested_model"))
        row["msg_id"] = message["id"]
        return message

    async def shadow_local(body: dict):
        """The shadow job's local call, on a deep copy it is handed. Reads no file
        and executes nothing (no repo-knowledge attach, no post-apply check): the
        request is the only thing the model sees. ``(message, err, reason_code)``."""
        if await asyncio.to_thread(local_mode.has_media, body):
            return None, "media", local_mode.REASON_MEDIA
        if os.path.exists(cfg.kill_switch or local_mode.kill_switch_path()):
            return None, "kill switch", local_mode.REASON_KILL_SWITCH
        if health.is_open(cfg.model):
            return None, "backend unhealthy", local_mode.REASON_BACKEND_UNHEALTHY
        payload = await asyncio.to_thread(to_ollama, body, cfg.model.split("/", 1)[1],
                                          num_ctx=cfg.num_ctx, max_predict=1)
        if await asyncio.to_thread(local_mode.over_prompt_cap, payload) is not None:
            return None, "prompt over cap", local_mode.REASON_PROMPT_CAP
        try:
            sb = make_backend(cfg.model)
            # P13: a shadow call is not a live turn, so it queues behind real ones (backends without the knob ignore it).
            try:
                params = inspect.signature(sb.complete).parameters
            except (ValueError, TypeError):
                params = {}
            takes = "priority" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())
            kw = {"priority": "background"} if takes else {}
            message, err, _usage = await sb.complete(body, shadow.budget_s, **kw)
        except HedgeTimeout:
            return None, "hedge", "hedge_timeout"
        except ContextOverflow:
            return None, "overflow", "local_context_overflow"
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return None, "timeout", local_shadow.R_BUDGET
        except Exception:  # noqa: BLE001 - recorded as a reason code, never raised
            return None, "backend", local_shadow.R_BACKEND
        if err:
            backend_side = err.startswith(("empty response", "truncated", "ollama error"))
            return None, "invalid", local_shadow.R_BACKEND if backend_side else local_shadow.R_SCHEMA
        return message, None, None

    # M1.6: schedules a detached classification per turn-first call when the mode is
    # ``shadow``; a no-op (zero Ollama calls) when it is ``off``.
    cls_shadow = llm_shadow.ShadowScheduler(cfg.classifier_shadow_path)

    shadow = (local_shadow.ShadowRunner(shadow_local, budget_s=cfg.shadow_budget_s, path=cfg.shadow_path)
              if cfg.shadow else None)

    def start_shadow(body: dict, row: dict, raw_size: int):
        """Start the detached local job for an agent step and return the callback
        ``forward`` calls once Claude's reply is complete. Starts nothing for a
        call that is not an agent step; never raises into the request."""
        try:
            if not local_mode.is_agent_turn(body):
                return None
            fut = asyncio.get_running_loop().create_future()

            def _on_reply(status: int, buf: bytes, ctype: str) -> None:
                if not fut.done():
                    fut.set_result({"ok": status == 200,
                                    "calls": local_shadow.calls_of_reply(buf, ctype) if status == 200 else None,
                                    "msg_id": row.get("msg_id")})

            shadow.submit(body, session_id=row.get("session_id"), ts=row["ts"], claude_reply=fut,
                          eligible_reason=local_mode.REASON_PROMPT_CAP if raw_size > local_shadow.RAW_BYTES_CAP
                          else None)
            return _on_reply
        except Exception as exc:  # noqa: BLE001 - shadow must never cost a call
            failopen.record("LR-FO-PROXY-SHADOW-START", exc)
            return None

    # GE4 (PLAN v16, OD-4): the Frontier shadow, OFF unless LLM_ROUTER_SHADOW_FRONTIER is on
    # at startup. Off: None, nothing is attached, 0 Frontier calls.
    frontier = shadow_frontier.FrontierShadow() if shadow_frontier.enabled() else None

    pair_sha_cache: list = []

    def pair_identity_sha() -> str | None:
        """PR4: the sha of the identities THIS proxy runs with, stamped on every lane A pair at sample time so the
        writer can refuse a pair collected under another policy. Computed once; None when it cannot be."""
        if not pair_sha_cache:
            try:
                pair_sha_cache.append(lane_a_shadow.identity_sha(lane_a_shadow.identities_of(tier_policy)))
            except Exception as exc:  # noqa: BLE001 - a pair without a stamp is excluded, never a failed call
                failopen.record("LR-FO-LANE-A-PAIR-SHA", exc)
                return None
        return pair_sha_cache[0]

    flip_stamped = False
    flip_busy = False          # a write is in flight: concurrent first requests do not spawn another thread
    flip_retry_at = 0.0        # after a failed write, no new attempt before this monotonic time

    async def stamp_flip() -> None:
        """D-302: with the three serving switches on (YAML ``lane_a.enabled``, ``LLM_ROUTER_PROXY_LANE_A=on``,
        ``haiku_rewrite``) the first request records the identities of the policy THIS proxy loaded (D-303:
        ``lane_a_identity.json``), whatever file or flag it came from, eligible step or not; the owner flip needs
        all four (the shadow flag too) and is written by the same call. Any serving switch off: nothing is read
        from or written to disk. The
        write (first flip wins, 0600) runs in a worker thread, once per process, by one request at a time; after a
        failed write the next try waits ``LANE_A_FLIP_BACKOFF_S``. It never costs the call."""
        nonlocal flip_stamped, flip_busy, flip_retry_at
        if flip_stamped or flip_busy or tier_policy is None:
            return
        try:
            seen = dict(yaml_enabled=bool(tier_policy.lane_a.enabled), env_on=lane_a.env_on(),
                        haiku_rewrite=bool(tier_policy.haiku_rewrite),
                        shadow_on=frontier is not None and shadow_frontier.enabled())
            if not (seen["yaml_enabled"] and seen["env_on"] and seen["haiku_rewrite"]) \
                    or time.monotonic() < flip_retry_at:
                return
            flip_busy = True
            await asyncio.to_thread(lane_a_shadow.maybe_record_flip, time.time(), **seen,
                                    identity=lane_a_shadow.identities_of(tier_policy),
                                    task_groups=lane_a_shadow.task_groups_of(tier_policy))
            flip_stamped = True
        except Exception as exc:  # noqa: BLE001 - evidence bookkeeping must never cost the call
            flip_retry_at = time.monotonic() + LANE_A_FLIP_BACKOFF_S
            failopen.record("LR-FO-LANE-A-FLIP", exc)
        finally:
            flip_busy = False

    def frontier_on_reply(request: Request, raw: bytes, row: dict, inner, lane: dict | None = None):
        """Wrap ``inner`` (the local-shadow callback, or None) so that, once the Haiku reply
        is complete, the client's original bytes are replayed to the requested model in the
        background. Only schedules; the relay never waits on the replay. ``lane``: the lane A
        context of a step lane A served (PR3), else None (the arm's rules apply)."""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        headers["accept-encoding"] = "identity"
        url = upstream + request.url.path + (("?" + request.url.query) if request.url.query else "")

        async def replay(content: bytes):
            return await shadow_frontier.replay_http(http, url, headers, content)

        def _on_reply(status: int, buf: bytes, ctype: str) -> None:
            if inner is not None:
                try:
                    inner(status, buf, ctype)
                except Exception as exc:  # noqa: BLE001 - one shadow must not stop the other
                    failopen.record("LR-FO-PROXY-SHADOW-REPLY", exc)
            frontier.maybe_sample(raw, row.get("served_model"), row.get("requested_model"),
                                  shadow_frontier.DOOR_PROXY, row.get("msg_id"), replay=replay,
                                  cheap_status=status, cheap_reply=buf, cheap_ctype=ctype,
                                  cheap_usage=row.get("usage"), lane=lane)
        return _on_reply

    def request_fields(body: dict, raw: bytes, parent_main: bool | None = None) -> dict:
        """The M0.5 ledger fields, derived from the request's shape and a hash of
        its newest human text. Never the text itself. A failure leaves honest
        nulls (and a fail-open record): this path must never cost a call."""
        fields: dict = {"text_sha": None, "has_mid_system": None, "req_bytes": len(raw),
                        # TURNFIRST-1: which population a turn row belongs to (text-free).
                        "is_main_thread": None, "is_first_call": None, "turn_origin": None,
                        "tier_text_len": None, "thread": None}
        try:
            fields["text_sha"] = prompt_key.key(newest_human_text(body))
            fields["has_mid_system"] = has_mid_conversation_system_message(body)
            fields.update(turn_fields(body, parent_main))
        except Exception as exc:  # noqa: BLE001 - fail-safe: the ledger gets nulls, the call goes on
            failopen.record("LR-FO-PROXY-LEDGER-FIELDS", exc)
        return fields

    def _add_phase(row: dict, name: str, ms: float) -> None:
        """Add ``ms`` to ``row["tier_phases_ms"][name]`` (P0.9-e; names and
        milliseconds only, never request content)."""
        phases = row.setdefault("tier_phases_ms", {})
        phases[name] = round(phases.get(name, 0.0) + ms, 2)

    async def decide_tier(body: dict, row: dict, sticky_view=None):
        """The tier rewrite's decision, written onto ``row``. Any error forwards
        the call unchanged and says why: this path must never cost a call."""
        t0 = time.monotonic()
        unlabelled = bool(row.get("step_error"))
        try:
            if unlabelled:
                # The call could not be labelled: no classification, no arm; the
                # conversation's sticky tier (or the pin) holds, else it is forwarded as sent.
                decision = tier_policy.decide_unclassified(body, row.get("session_id"), sticky_view or sticky,
                                                           agent_thread=bool(row.get("agent_thread")))
            else:
                decision = await tier_policy.decide(body, row.get("session_id"), sticky_view or sticky,
                                                    agent_thread=bool(row.get("agent_thread")))
        except Exception as exc:  # noqa: BLE001 - fail-safe: forward unchanged
            row.update(served_model=body.get("model"), tier=None, tier_reason=REASON_DECISION_ERROR,
                       lane_a_reason=lane_a.R_ERROR, lane_a_conf=None,
                       tier_proposed=None,
                       tier_switch=False, tier_switch_cost_usd=None, tier_complexity_score=None,
                       tier_detail=ledger.scrub_detail(f"{type(exc).__name__}: {exc}"),
                       tier_decision_s=round(time.monotonic() - t0, 3))
            return None
        row.update(served_model=decision.served_model, tier=decision.tier, tier_reason=decision.reason,
                   tier_proposed=decision.proposed_tier,
                   tier_switch=decision.switched, tier_switch_cost_usd=decision.switch_cost_usd,
                   tier_task_type=decision.task_type, tier_complexity=decision.complexity,
                   tier_complexity_score=decision.complexity_score,
                   # W0-1: the layer / confidence / reason the engine fields carry (NULL = not decided
                   # by a classifier layer, or no confidence measured).
                   cls_layer=decision.cls_layer, cls_confidence=decision.cls_confidence,
                   cls_reason=decision.reason,
                   # decision.detail is always one of our own fixed reason
                   # strings (escalation.REASON_*), never free text off the
                   # request, so it needs no scrubbing — unlike the error
                   # path above, which logs an exception message.
                   tier_detail=decision.detail,
                   tier_quota_pressure=decision.quota_pressure, tier_quota_state=decision.quota_state,
                   tier_decision_s=round(time.monotonic() - t0, 3))
        if decision.lane_a_reason is not None:
            # Lane A (proxy/lane_a.py): closed reason code + engine confidence; no request text.
            row.update(lane_a_reason=decision.lane_a_reason, lane_a_conf=decision.lane_a_conf)
        if decision.arm is not None:
            # D-31 experiment arm: ids and enums only, never request text.
            row.update(tier_arm=decision.arm, tier_arm_assignment=decision.arm_assignment,
                       tier_arm_reason=decision.arm_reason, tier_arm_bucket=decision.arm_bucket,
                       tier_arm_turn=decision.arm_turn)
        for name, ms in (decision.phases_ms or {}).items():
            _add_phase(row, name, ms)
        t_sched = time.monotonic()
        status = llm_shadow.OFF if unlabelled else cls_shadow.maybe_schedule(body, row)
        if status != llm_shadow.OFF:
            # Scheduling the shadow call is part of the wall time a turn-first call pays, so
            # it stays inside tier_decision_s (unchanged semantics). The decision phases
            # exclude it, so it is also recorded on its own (milliseconds only, no request
            # content) for the kpi "shadow schedule" figure, and only when a shadow call
            # was actually scheduled (P09-13).
            t_end = time.monotonic()  # one read: the schedule time can never exceed the decision time
            row["tier_decision_s"] = round(t_end - t0, 3)
            if status == llm_shadow.SCHEDULED:
                row["tier_shadow_schedule_ms"] = round((t_end - t_sched) * 1000.0, 3)
        if decision.proposed_tier == "haiku" and decision.haiku_block is not None:
            # The decision already computed it (and timed it as haiku_checks):
            # reuse it rather than serializing the whole body a second time (P0.9-e).
            row["tier_haiku_block"] = decision.haiku_block
        elif decision.proposed_tier == "haiku":
            # Why Haiku could not serve this body (M0.5): the prevalence of
            # `system_message` is what tells whether the fold (M0.7) is needed.
            hb_t0 = time.perf_counter()
            try:
                row["tier_haiku_block"] = haiku_block_reason(body, fold_system=tier_policy.haiku_folds_system,
                                                         model=tier_policy.haiku_model)
            except Exception as exc:  # noqa: BLE001 - fail-safe: no field, the call goes on
                failopen.record("LR-FO-PROXY-HAIKU-BLOCK", exc)
            _add_phase(row, "haiku_checks", (time.perf_counter() - hb_t0) * 1000.0)
        return decision

    async def forward(request: Request, raw: bytes, body: dict | None, row: dict | None, *,
                      original: tuple[bytes, dict] | None = None, on_retry=None, on_usage=None,
                      on_reply=None, lane_feed=None, permcheck_key: str | None = None):
        """``permcheck_key`` (LLM_ROUTER_PERMCHECK_CAPTURE, D-532): the conversation key of a D-525 side call to
        capture after its reply was relayed; None (always, when the flag is off) captures nothing.

        ``original``: when ``raw`` is a tier-rewritten body, the client's own
        (bytes, body). A 4xx on the rewritten call (a parameter the target tier
        does not take, a model the account cannot use) is retried once with
        it, so a rewrite can never turn a working call into a failed one.

        ``lane_feed`` (lane A serves only, ``lane_a_breaker.ServedStep``): the step went to Haiku.
        A 5xx or a timeout is retried once on ``original`` like a 4xx (reason ``retried_original``),
        and every Haiku failure (also an empty, truncated or unparseable reply) is fed to the breaker."""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        headers["accept-encoding"] = "identity"
        url = upstream + request.url.path + (("?" + request.url.query) if request.url.query else "")
        t0 = time.monotonic()

        async def send(content: bytes, header_timeout_s: float | None = None):
            req = http.build_request(request.method, url, headers=headers, content=content)
            if header_timeout_s is None:
                return await http.send(req, stream=True)
            # Lane A (PR3, S1): bound the wait for the RESPONSE HEADERS only; the stream that follows keeps the
            # shared client's read timeout. A hung Haiku call then falls back to the pinned model in
            # ``lane_a.header_timeout_s`` (default 60 s), not after the client's 600 s.
            try:
                return await asyncio.wait_for(http.send(req, stream=True), header_timeout_s)
            except asyncio.TimeoutError as exc:
                raise httpx.ReadTimeout(f"lane A: no response headers in {header_timeout_s:g}s") from exc

        lf = lane_feed if original is not None else None
        # LLM_ROUTER_CACHE_ANCHOR: after local steps, re-mark the block where this conversation's last Claude call on
        # this model ended, so the cache lookup reads that entry (proxy/cache_anchor.py). Fail-open: any error sends
        # the body unchanged. ``anchor_undo`` is the unanchored (bytes, body) for the one retry after a 400.
        akey = row.get("_anchor_key") if row is not None and body is not None else None
        aplan = anchor_undo = None
        if akey is not None:
            try:
                aplan = await asyncio.to_thread(cache_anchor.decide, anchors.lookup(akey, body.get("model")), body)
                if aplan.fields is not None:
                    row[cache_anchor.ROW_KEY] = aplan.fields
                if aplan.body is not None:
                    anchor_undo = (raw, body)
                    raw, body = json.dumps(aplan.body).encode(), aplan.body
            except Exception as exc:  # noqa: BLE001 -- an anchor must never cost the call
                failopen.record("LR-FO-PROXY-CACHE-ANCHOR", exc)
                row[cache_anchor.ROW_KEY] = {"applied": False, "reason": cache_anchor.R_ERROR}
                aplan = anchor_undo = None
        planned = (body, anchor_undo[1] if anchor_undo is not None else body)

        def lane_retried(status, detail) -> None:
            """The Haiku call of a lane A step failed and the pinned model will answer."""
            nonlocal lf
            lf.failure(f"http_{status}" if status else "timeout")
            lf = None
            if row is not None:
                row["tier_retry"] = {"status": status, "detail": detail}
                row.update(served_model=row.get("requested_model"), tier_switch=False,
                           tier_switch_cost_usd=None)
                row.pop("tier_body_rewrite", None)
                if row.get("lane_a_reason") == lane_a.R_SERVED:
                    row["lane_a_reason"] = lane_a.R_RETRIED
            if on_retry is not None:
                on_retry()

        try:
            try:
                up = await send(raw, tier_policy.lane_a.header_timeout_s if lf is not None else None)
            except httpx.TimeoutException:
                if lf is None:
                    raise
                lane_retried(None, "timeout")
                raw, body = original
                anchor_undo = None
                up = await send(raw)
            if anchor_undo is not None and up.status_code == 400:
                # The anchored body was refused: send the client's body once, as it was, and say why.
                text = (await up.aread()).decode("utf-8", "replace")
                await up.aclose()
                row[cache_anchor.ROW_KEY].update(applied=False, reason=cache_anchor.R_UPSTREAM_400,
                                                 detail=ledger.scrub_detail(text))
                raw, body = anchor_undo
                anchor_undo = None
                up = await send(raw)
            if lf is not None and up.status_code >= 500:
                text = (await up.aread()).decode("utf-8", "replace")
                await up.aclose()
                lane_retried(up.status_code, ledger.scrub_detail(text))
                raw, body = original
                up = await send(raw)
            elif original is not None and 400 <= up.status_code < 500 and up.status_code not in (401, 413):
                text = (await up.aread()).decode("utf-8", "replace")
                await up.aclose()
                if lf is not None:
                    lf.failure(f"http_{up.status_code}")
                    lf = None
                if row is not None:
                    row["tier_retry"] = {"status": up.status_code, "detail": ledger.scrub_detail(text)}
                    # The rewrite never ran, so neither did its switch.
                    row.update(served_model=row.get("requested_model"), tier_switch=False,
                               tier_switch_cost_usd=None)
                    row.pop("tier_body_rewrite", None)
                    if row.get("tier_arm_assignment") == haiku_arm.ASSIGNED:
                        # The arm's Haiku call was refused; the pinned model answered.
                        row["tier_arm_assignment"] = haiku_arm.TREATMENT_RETRIED
                    if row.get("lane_a_reason") == lane_a.R_SERVED:
                        row["lane_a_reason"] = lane_a.R_RETRIED  # Haiku refused the body; the pinned model answered
                if on_retry is not None:
                    on_retry()
                raw, body = original
                up = await send(raw)
            if (row is not None and body is not None and up.status_code == 400
                    and row.get("mixed_history") and "thinking" in body):
                text = (await up.aread()).decode("utf-8", "replace")
                if is_thinking_rejection(up.status_code, text):
                    await up.aclose()
                    row["thinking_retry"] = True
                    raw = json.dumps(without_thinking(body)).encode()  # the bytes of the final send (capture reads raw)
                    up = await send(raw)
                else:
                    await up.aclose()
                    if on_reply is not None:
                        on_reply(up.status_code, b"", "")
                    return _finish_error(up.status_code, text.encode(), up.headers, row, t0)
        except httpx.HTTPError as exc:
            if lf is not None:
                lf.failure("timeout" if isinstance(exc, httpx.TimeoutException) else "upstream_error")
            if row is not None:
                row.update(upstream_status=502,
                           detail=row.get("detail") or ledger.scrub_detail(f"upstream: {type(exc).__name__}"))
                row["upstream_latency_s"] = round(time.monotonic() - t0, 3)
                write(row)
            if on_reply is not None:
                on_reply(502, b"", "")
            return Response(_error_json("llm-router proxy: Anthropic upstream unreachable"),
                            status_code=502, media_type="application/json")

        resp_headers = {k: v for k, v in up.headers.items()
                        if k.lower() not in _HOP | {"content-encoding", "content-length"}}
        if row is not None:
            row["upstream_status"] = up.status_code
        if up.status_code == 404:
            # Method, path and status only: never the body (D-281).
            sys.stderr.write(f"llm-router proxy: upstream 404 {request.method} {request.url.path}\n")
            sys.stderr.flush()

        async def _capture_then_write(row: dict, key: str, sent: bytes, reply: bytes) -> None:
            try:
                row[permcheck_capture.ROW_KEY] = await asyncio.to_thread(
                    permcheck_capture.capture, row, key=key, raw=sent, status=200, reply=reply,
                    latency_s=row.get("upstream_latency_s"))
            except BaseException as exc:  # noqa: BLE001 -- the row must still be written; capture never fails a request
                failopen.record("LR-FO-PROXY-PERMCHECK-CAPTURE", exc)
                row[permcheck_capture.ROW_KEY] = permcheck_capture.ERROR
            write(row)

        async def relay():
            buf = bytearray()
            finished = broke = False
            try:
                async for chunk in up.aiter_raw():
                    if row is not None or lf is not None:
                        buf.extend(chunk)
                    yield chunk
                finished = True
            except httpx.HTTPError:
                broke = True
                raise
            finally:
                await up.aclose()
                if row is not None:
                    if aplan is not None and up.status_code == 200 and finished:
                        # The prefix this call cached is the new boundary. A retry on another body (tier 4xx/5xx,
                        # lane A) was not hashed here: drop that model's mark rather than keep a stale one.
                        if row.get("thinking_retry"):
                            # The cache entry was written for the body without thinking: not the hashed one.
                            anchors.forget(akey, body.get("model"))
                        elif any(body is b for b in planned):
                            anchors.commit(akey, body.get("model"), aplan.mark)
                        else:
                            anchors.forget(akey, body.get("model"))
                    row["upstream_latency_s"] = round(time.monotonic() - t0, 3)
                    _record_usage(row, bytes(buf), up.headers.get("content-type", ""))
                    if up.status_code != 200:
                        row["upstream_error_type"] = _upstream_error_type(bytes(buf))
                    if on_usage is not None and up.status_code == 200:
                        on_usage(row.get("usage"))
                    if permcheck_key is not None and up.status_code == 200 and finished:
                        # Design (D-532 S1): the client stream never waits on capture disk I/O. The capture runs in a
                        # worker thread from a background task, and THAT task writes the ledger row once the enum
                        # (written/cap/error) is known, so the enum stays exact. Only a completed stream is captured:
                        # a client disconnect (finished False) neither captures nor logs an error. ``raw`` is the body
                        # of the final send (a thinking retry rebinds it), i.e. what was actually forwarded.
                        # Assumption (review S-C): write()'s side effects (remember_thread, prefixes, cost) land after
                        # the thread hop, and candidate rows can be out of request order. Side calls are permission
                        # checks, not thread parents, so no later request in the session reads that state in the window.
                        coro = _capture_then_write(row, permcheck_key, raw, bytes(buf))
                        try:
                            permcheck_capture.spawn(coro)
                        except Exception as exc:  # noqa: BLE001 -- review S-B: a closing loop must not drop the row
                            coro.close()
                            failopen.record("LR-FO-PROXY-PERMCHECK-CAPTURE", exc)
                            row[permcheck_capture.ROW_KEY] = permcheck_capture.ERROR
                            write(row)
                    else:
                        write(row)
                if lf is not None and (finished or broke):
                    # A client that went away mid-stream is neither (no verdict on Haiku).
                    try:
                        if broke:
                            lf.failure("stream_error")
                        else:
                            lf.reply(up.status_code, bytes(buf), up.headers.get("content-type", ""))
                    except Exception as exc:  # noqa: BLE001
                        failopen.record("LR-FO-LANE-A-FEED-REPLY", exc)
                if on_reply is not None:
                    # Last thing, after the final byte left: the shadow side learns
                    # Claude's reply is complete. Never raises into the relay.
                    try:
                        on_reply(up.status_code, bytes(buf), up.headers.get("content-type", ""))
                    except Exception as exc:  # noqa: BLE001
                        failopen.record("LR-FO-PROXY-SHADOW-REPLY", exc)

        return StreamingResponse(relay(), status_code=up.status_code, headers=resp_headers)

    def _finish_error(status: int, content: bytes, headers, row: dict, t0: float):
        row["upstream_status"] = status
        if status != 200:
            row["upstream_error_type"] = _upstream_error_type(content)
        row["upstream_latency_s"] = round(time.monotonic() - t0, 3)
        write(row)
        keep = {k: v for k, v in headers.items() if k.lower() not in _HOP | {"content-encoding", "content-length"}}
        return Response(content, status_code=status, headers=keep)

    def _record_usage(row: dict, buf: bytes, ctype: str) -> None:
        if "event-stream" in ctype:
            usage, stop, msg_id = parse_sse_usage(buf)
            response_model = sse_response_model(buf)
        else:
            try:
                data = json.loads(buf or b"{}")
            except ValueError:
                data = {}
            usage = data.get("usage") if isinstance(data, dict) else None
            stop = data.get("stop_reason") if isinstance(data, dict) else None
            msg_id = data.get("id") if isinstance(data, dict) else None
            response_model = data.get("model") if isinstance(data, dict) else None
        if isinstance(response_model, str):
            row["response_model"] = response_model
        row["stop_reason"] = stop
        status = row.get("upstream_status")
        if isinstance(status, int) and 200 <= status < 300 and (not usage or stop is None):
            # A 2xx reply whose usage never arrived (no usage in the body or
            # SSE) or whose stream ended before the terminal message_delta (cut,
            # aborted, upstream read error): Anthropic billed SOMETHING, and what
            # the proxy saw is a placeholder (message_start carries output_tokens=1).
            # Unknown is null, never zeros (normalize_usage(None) is all zeros),
            # so cost accounting cannot report it as a known $0.
            row["usage"] = None
            row["usage_unknown"] = "no_usage" if not usage else "truncated"
        else:
            row["usage"] = ledger.normalize_usage(usage)
        if msg_id and not row.get("msg_id"):
            row["msg_id"] = msg_id

    async def advise_forward(request: Request, raw: bytes, body: dict, row: dict):
        """Authority ``advise`` (P2.2-A, D-150): no local serving, no rewrite, no prefix
        strip. The tier policy still decides, on a READ-ONLY view of the stickiness (a
        proposal that is never applied must not pin later turns; the classifier shadow
        may still run), so the ledger keeps ``tier_proposed`` and the ``tier_*`` detail,
        and the would-be reason moves to ``tier_reason_proposed``. The client's own bytes
        go upstream; the row says the requested model was served."""
        if tier_policy is not None:
            await decide_tier(body, row, ReadOnlyStickiness(sticky))
            proposed = row.get("tier_reason")
            if proposed is not None:
                row["tier_reason_proposed"] = proposed
            row.update(served_model=body.get("model"), tier=None, tier_switch=False,
                       tier_switch_cost_usd=None)
            if row.get("lane_a_reason") == lane_a.R_SERVED:
                row["lane_a_reason"] = lane_a.R_ELIGIBLE  # advise never serves: the step would have been eligible
        row["tier_reason"] = authority.ADVISE
        return await forward(request, raw, body, row)

    async def handle(request: Request):
        from llm_router.route_server import is_forbidden_cross_origin

        if is_forbidden_cross_origin(request.headers):
            return Response(_error_json("forbidden: cross-origin request rejected"), status_code=403,
                            media_type="application/json")
        raw = await request.body()
        is_messages = request.method == "POST" and request.url.path == "/v1/messages"
        if not is_messages:
            return await forward(request, raw, None, None)
        unparsed_row = None
        try:
            body = json.loads(raw)
        except RecursionError:
            # ESTREC-1/2: nested past the parser's limit -> Claude, untouched. The body cannot be read, so the row
            # carries only what is known; without it the forwarded turn had no ledger row (ESTREC-2).
            body = None
            unparsed_row = {
                "ts": time.time(), "session_id": None, "msg_id": None, "stream": None, "requested_model": None,
                "auth": ledger.auth_kind(request.headers), "decision": ledger.DECISION_FORWARDED,
                "reason": local_mode.REASON_PROMPT_UNMEASURABLE, "detail": "payload nested too deeply to measure",
                "added_latency_s": 0.0,
            }
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return await forward(request, raw, None, unparsed_row)

        ov = None
        stripped_body = None
        try:
            if has_client_tools(body):
                ov = escalation.explicit_override(body)
                stripped_body = user_prefixes.strip_body(body) if ov is not None else None
        except Exception as exc:  # noqa: BLE001 -- prefixes must fail open
            failopen.record("LR-FO-PROXY-PREFIX", exc)
            ov = stripped_body = None
        turn_k = cls_decide.safe_turn_key(body, session_id_of(body))  # once per call (rv25)
        row: dict = {
            "ts": time.time(), "session_id": session_id_of(body), "msg_id": None,
            "stream": bool(body.get("stream")), "requested_model": body.get("model"),
            "auth": ledger.auth_kind(request.headers),
            "mixed_history": has_served_turn(body), "thinking_retry": False,
            **({"_blocks_in": incoming_blocks(body),
                "_blocks_key": conversation_key(body, session_id_of(body))} if local_max_blocks() else {}),
            # Message Threads bodies carry only a tail: no prefix to hash, so never a candidate (review finding 8).
            **({"_anchor_key": conversation_key(body, session_id_of(body))}
               if cache_anchor.enabled() and not body.get("thread") else {}),
            # GE1: the kind of call (continuation / turn_first / subagent_first /
            # subagent_turn / harness_turn / side_call), the class of the tools its results answer, and why a
            # continuation could not be served faithfully. Serving eligibility is
            # step_class(body, cfg.steps) below, not this label.
            # Fail-open (NFR-FAIL): a labelling error gives step_class "unknown" and
            # step_error true; decide_tier then does not classify the call.
            **step_fields(body, on_error=lambda exc: failopen.record("LR-FO-PROXY-STEP-KIND", exc),
                          parent_main=(parent_main := parent_main_of(body))),
            "decision": ledger.DECISION_FORWARDED, "added_latency_s": 0.0,
            "tier_mode": cfg.tiers,
            # KPI instrumentation (G3): these keys exist on EVERY forwarded/served
            # row, with an honest null when not computed, so "absent" never has to
            # be read as 0. tier_proposed is filled by decide_tier.
            "session_kind": session_kind.kind_of(session_id_of(body)),
            **identity_fields(session_id_of(body)),
            "tier_policy_version": tier_policy.policy_version if tier_policy is not None else None,
            "tier_proposed": None, "tier_retry": None,
            # Only with an ``agent_types`` rule: the client named a sub-agent id (never the id itself).
            **({"agent_thread": bool(request.headers.get("x-claude-code-agent-id"))}
               if tier_policy is not None and tier_policy.agent_types is not None else {}),
            # Only on prefixed turns: an unprefixed row stays byte-identical (golden tests).
            **({"prefix": ov.name, "prefix_outcome": None} if ov is not None else {}),
            # M0.5: request-shape and prompt-hash fields, never prompt text. The
            # classifier columns say the verdict still comes from the rules and
            # nothing is applied; M1 shadow and M2 canary fill them in.
            **request_fields(body, raw, parent_main),
            "cls_source": "rules", "cls_ms": None, "cls_arm": None, "cls_applied": False,  # NS-A2: true on a veto
            # NS-A1 (record only): supported-call label, human-turn key, and the per-turn
            # classifier decision (filled below, before local_step). Additive keys.
            **cls_decide.static_fields(body, session_id_of(body), turn_k),
        }
        offload_experiment.stamp(row, body)  # exp_* fields, only for an eligible organic session in-window
        if lm is not None:
            arm = local_mode.pinfix_arm(conversation_key(body, row.get("session_id")))
            if arm is not None:
                row["ab_arm"] = arm
        if history_layout.shadow_enabled() and not history_layout.enabled():
            try:  # P14 key-stability measurement: hashes and counts, the client's body before any rewrite
                row["layout_shadow"] = history_layout.shadow_fields(body)
            except Exception as exc:  # noqa: BLE001 - measurement only, never fails a request
                failopen.record("LR-FO-PROXY-LAYOUT-SHADOW", exc)
        example_written = False

        def prefix_outcome(outcome):
            nonlocal example_written
            row["prefix_outcome"] = outcome
            if ov is None or example_written:
                return
            try:
                if is_first_call(body) or row["step_class"] == "turn_first":
                    example_written = True
                    user_prefixes.record_example(
                        ov.stripped, forced=ov.name, decided=outcome, door="proxy", embed=True)
            except Exception as exc:  # noqa: BLE001 -- telemetry is fail-open
                failopen.record("LR-FO-PROXY-PREFIX", exc)

        # P2.2-A: per request, so `llm-router mode advise|route` needs no restart. Advise is
        # shadow under the P2.7 precedence (D-150): a prefix does not beat it, so even a
        # user's `opus:` forwards the ORIGINAL bytes, unstripped, on the requested model.
        if lane_gate is not None:
            lane_gate.observe(body, row.get("session_id"))
        if tier_policy is not None and tier_policy.lane_runtime is not None:
            tier_policy.lane_runtime.observe(body, row.get("session_id"))  # lane A redo feed (in memory)
        await stamp_flip()
        row["authority"] = authority.mode()
        if row["authority"] == authority.ADVISE:
            row.pop("_anchor_key", None)  # advise forwards the client's own bytes; it never serves locally
            if ov is not None:
                prefix_outcome("advise:not_applied")
            return await advise_forward(request, raw, body, row)
        # Decisions always see the original body. Only serving uses this copy.
        sent_body = stripped_body if ov is not None and ov.is_claude else None
        sent_raw = json.dumps(sent_body).encode() if sent_body is not None else raw
        original = (raw, body) if sent_body is not None else None
        unserved = ov is not None and (
            ov.name == "codex" or (ov.name == "local" and lm is None))
        if unserved:
            prefix_outcome(f"unserved:no_{ov.name}_backend")
        if ov is not None and ov.is_claude:
            prefix_outcome("forwarded_claude" if ov.name == "claude"
                           else f"tier:{row.get('tier') or body.get('model')}")
        force_local = (ov is not None and ov.name == "local" and lm is not None
                       and local_mode.is_agent_turn(body))
        bypass_local = ov is not None and ov.is_claude
        await cls_decide.decide_turn(
            body, row, turn_decisions, lm_on=lm is not None and not lm.disabled, parent_main=parent_main,
            override="claude" if bypass_local else "local" if force_local else None, key=turn_k)
        # P5 (LLM_ROUTER_PROXY_MASK, default off): ONE masked copy feeds every local-path consumer (cap
        # estimate, pin decision, Ollama payload, ledger). Claude still gets ``body``/``sent_raw``, unmasked.
        local_src = stripped_body or body if force_local else body
        local_body = None if bypass_local else mask_local_body(local_src, row)

        permcheck_key = None  # set only in the not_eligible branch below, only with the flag on (D-532)

        async def finish_forward():
            # Only treatment serves populate this guard. A Claude step anywhere
            # in the session (including a control sibling or explicit prefix) breaks its streak.
            session_guard.reset(row.get("session_id"))
            if (lm is not None and row.get("is_main_thread") is not True and local_mode.claude_sticky_on()
                    and local_mode.is_agent_turn(body)):
                # SAVEFIX-A3: Claude answers this step, so the conversation stays on Claude (decide_local, reason
                # claude_answered). Same key as the pins. A main thread is not marked: its rules are unchanged.
                lm.mark_claude_answered(conversation_key(body, row.get("session_id")))
            on_reply = start_shadow(body, row, len(raw)) if shadow is not None else None
            if tier_policy is None:
                return await forward(request, sent_raw, sent_body or body, row,
                                     original=original, on_reply=on_reply, permcheck_key=permcheck_key)
            decision = await decide_tier(body, row)
            if ov is not None and ov.name in user_prefixes.CLAUDE_TIER_PREFIXES:
                prefix_outcome(f"tier:{row.get('tier') or body.get('model')}")
            if decision is None:
                return await forward(request, sent_raw, sent_body or body, row,
                                     original=original, on_reply=on_reply, permcheck_key=permcheck_key)
            if (frontier is not None and row.get("tier_reason") == REASON_HAIKU_REWRITE
                    and decision.served_model != body.get("model")):
                if row.get("lane_a_reason") == lane_a.R_SERVED:
                    # prereg section 3: the sha of the bytes the Frontier replay must send; the pair is void if the two differ
                    row["lane_a_body_sha"] = shadow_frontier.body_sha(raw)
                on_reply = frontier_on_reply(request, raw, row, on_reply, lane_a_shadow.context_from_row(row, body, pair_identity_sha()))
            key = conversation_key(body, row.get("session_id"))

            def _on_usage(usage) -> None:
                sticky.record_usage(key, usage)

            if not decision.rewritten and decision.body_rewrite is None:
                return await forward(request, sent_raw, sent_body or body, row, original=original,
                                     on_usage=_on_usage, on_reply=on_reply, permcheck_key=permcheck_key)
            sent = dict(sent_body or body, model=decision.served_model)
            if decision.body_rewrite == REWRITE_HAIKU:
                # Haiku 4.5 400s on `thinking.type: adaptive` and has no effort
                # parameter: serve it a body it accepts (translate.for_haiku).
                fold_t0 = time.perf_counter()
                sent = for_haiku(sent, fold_system=tier_policy.haiku_folds_system, model=tier_policy.haiku_model)
                _add_phase(row, "fold", (time.perf_counter() - fold_t0) * 1000.0)
                row["tier_body_rewrite"] = REWRITE_HAIKU

            lane_feed = None
            if row.get("lane_a_reason") == lane_a.R_SERVED and tier_policy.lane_runtime is not None:
                from llm_router.proxy.lane_a_breaker import ServedStep

                lane_feed = ServedStep(tier_policy.lane_runtime, probe=decision.detail == lane_a.DETAIL_PROBE,
                                       session_id=row.get("session_id"), model=decision.served_model,
                                       session_kind=row.get("session_kind"), probe_id=decision.lane_a_probe_id)

            def _on_retry() -> None:
                sticky.record(key, body.get("model"), decision.complexity, "tier_rejected")
                if lane_feed is not None:
                    tier_policy.lane_a_unserved(body, row.get("session_id"))

            return await forward(request, json.dumps(sent).encode(), sent, row, original=(raw, body),
                                 on_retry=_on_retry, on_usage=_on_usage, on_reply=on_reply, lane_feed=lane_feed,
                                 permcheck_key=permcheck_key)

        def serve_message(message):
            if force_local:
                prefix_outcome(row["prefix_outcome"])
            if row.get("_anchor_key") is not None:
                anchors.note_local(row["_anchor_key"])
            write(row)
            if body.get("stream"):
                return Response(sse_from_message(message), media_type="text/event-stream")
            return Response(json.dumps(message), media_type="application/json")

        async def attempt_local(make):
            """Run the local attempt ``make()``. With LLM_ROUTER_PROXY_KEEPALIVE on and a streaming request that
            outlasts ``keepalive.after_s()``, returns the already-committed keepalive Response instead of the
            served message (the second value); the rest of the request then runs inside that stream."""
            if not (proxy_keepalive.enabled() and body.get("stream")):
                return await make(), None
            task = asyncio.ensure_future(make())
            await asyncio.wait({task}, timeout=proxy_keepalive.after_s())
            if task.done():
                return task.result(), None
            return None, keepalive_response(task)

        def keepalive_response(task):
            row["committed_early"] = True
            row["keepalive_pings"] = 0

            def write_once(status: int, exc: BaseException | None, detail: str | None = None) -> None:
                if row.get(KEEPALIVE_WRITTEN):
                    return
                row.update(upstream_status=status,
                           detail=detail or ledger.scrub_detail(f"keepalive: {type(exc).__name__}"))
                write(row)

            async def stream():
                fin = None
                finished = False
                try:
                    async for ping in proxy_keepalive.ping_until(task, row):
                        yield ping
                    try:
                        message = task.result()
                    except Exception as exc:  # noqa: BLE001 -- reported inside the open stream
                        failopen.record("LR-FO-PROXY-KEEPALIVE-LOCAL", exc)
                        write_once(500, exc)
                        yield proxy_keepalive.error_frame(500, b"")
                        return
                    if message is not None:
                        serve_message(message)
                        yield sse_from_message(message)
                        finished = True
                        return
                    fin = asyncio.ensure_future(finish_forward())
                    async for ping in proxy_keepalive.ping_until(fin, row):
                        yield ping
                    try:
                        resp = fin.result()
                    except Exception as exc:  # noqa: BLE001 -- reported inside the open stream
                        failopen.record("LR-FO-PROXY-KEEPALIVE-FALLBACK", exc)
                        write_once(502, exc)
                        yield proxy_keepalive.error_frame(502, b"")
                        return
                    async with contextlib.aclosing(proxy_keepalive.relay_fallback(resp)) as chunks:
                        async for chunk in chunks:
                            yield chunk
                    finished = True
                finally:
                    for t in (task, fin):
                        if t is not None and not t.done():
                            t.cancel()
                    # Client gone while pinging or waiting: nothing wrote the row yet.
                    if not finished:
                        try:
                            write_once(499, None, "client_disconnected")
                        except Exception as exc:  # noqa: BLE001 -- must not mask CancelledError
                            failopen.record("LR-FO-PROXY-KEEPALIVE-DISCONNECT-ROW", exc)

            return StreamingResponse(stream(), media_type="text/event-stream",
                                     headers={"cache-control": "no-cache"})

        async def observe_local_row(src_body, row, served):
            """Serve-on rows only: the observability fields (proxy/obs_fields.py) and the local-serving alarm
            (LLM_ROUTER_LOCAL_ALARM, off by default). Never fails the request."""
            try:
                key = conversation_key(src_body, row.get("session_id"))
                obs_fields.add_fields(row, key, lm, served, cfg.model)
                cause = (row.get("local_mode") or {}).get("pinfix_cause")
                if cause is not None:
                    lm.set_pin_obs(key, cause)
                    row["pin_cause"] = cause
            except Exception as exc:  # noqa: BLE001 - observability never costs a call
                failopen.record("LR-FO-PROXY-OBS-FIELDS", exc)
            if not local_alarm.enabled():
                return
            try:
                if alarm_box[0] is None:
                    alarm_box[0] = local_alarm.LocalAlarm()
                alarm = alarm_box[0]
                alarm.note_step(obs_fields.is_candidate(row), served is not None and row.get("reason") is None)
                alarm.note_local_state(bool(lm.disabled))
                if alarm.due():
                    quality_open = not (await lm_breaker.allows(None))[0]
                    alarm.maybe_evaluate(Path(lm.kill_path), health.open_for(cfg.model), quality_open)
            except Exception:  # noqa: BLE001 - counted, never raised
                if alarm_box[0] is not None:
                    alarm_box[0].errors += 1

        if lm is not None and not bypass_local:
            async def run_local_step():
                # P6: with masking applied, the cap is tested on the masked body only when the flag is on.
                reduced = cap_after_reduce_on()
                cw = compact_worker.get() if compact_worker.enabled() else None
                cw_key = None
                if cw is not None:  # P18: this turn ends any gap and preempts a background map the proxy started
                    cw_key = conversation_key(body, row.get("session_id"))
                    cw.note_request(cw_key)
                served = None
                try:
                    served = await local_step(local_body, row, force=force_local, key_body=body,
                                              cap_body=local_src if local_body is not local_src and not reduced else None)
                except (Unmeasurable, RecursionError):
                    # ESTREC-1: a payload nested past the recursion limit has no token count. Never local.
                    served = None
                    if force_local:
                        served = refuse_local(row, local_mode.REASON_PROMPT_UNMEASURABLE)
                    else:
                        row.update(decision=ledger.DECISION_FORWARDED, reason=local_mode.REASON_PROMPT_UNMEASURABLE,
                                   detail="payload nested too deeply to measure")
                finally:
                    if cw is not None:
                        paid = (row.get("mr_summary") or {}).get("map_calls", 0)
                        cw.note_done(cw_key, local_body, served, paid if isinstance(paid, int) else 0)
                        row["compact_bg"] = {"live_maps_paid": paid if isinstance(paid, int) else 0}
                if "history_mask" in row and isinstance(row.get("local_mode"), dict):
                    hm, lmr = row["history_mask"], row["local_mode"]
                    lmr["raw_est_prompt_tokens"] = hm["raw_est_prompt_tokens"]
                    if "est_prompt_tokens" in lmr:  # counts only: which estimate decided the cap, and both numbers
                        lmr["cap_estimate"] = "reduced" if reduced else "raw"
                        lmr["reduced_est_prompt_tokens"] = hm["est_prompt_tokens"]
                await observe_local_row(body, row, served)
                return served

            message, early = await attempt_local(run_local_step)
            if early is not None:
                return early
            if message is not None:
                return serve_message(message)
        elif bypass_local:
            row["reason"] = "explicit_prefix"
        elif not cfg.steps:
            row["reason"] = "routing_off"
        elif step_class(body, cfg.steps) is None:
            row["reason"] = "not_eligible"
            if permcheck_capture.limit() and permcheck_capture.is_candidate(body, row):  # D-532: one flag read when off
                permcheck_key = conversation_key(body, row.get("session_id"))
        else:
            async def run_try_serve():
                served = await try_serve(local_body, row)
                row.pop("_r1_reject", None)  # the private reject mark never reaches the ledger row
                return served

            message, early = await attempt_local(run_try_serve)
            if early is not None:
                return early
            if message is not None:
                return serve_message(message)
        return await finish_forward()

    async def local_recovery_loop() -> None:
        """R3: while the start-up preflight refused (combined mode), re-run it every ``local_recover_interval_s``
        on a worker thread (monotonic clock; one probe at a time, because this loop is the only caller). A pass
        clears the refusal under the state lock and logs one stderr line. Requests never wait on this: while
        ``lm.disabled`` is set they take the tier path."""
        probe = local_preflight or _local_agent_preflight
        started = local_recover_clock()
        while lm is not None and lm.disabled:
            await asyncio.sleep(local_recover_interval_s)
            try:
                refusals = await asyncio.to_thread(probe, cfg)
            except Exception as exc:  # noqa: BLE001 - a failed probe is a "no"; the next tick retries
                refusals = [f"preflight error: {type(exc).__name__}: {exc}"]
            with lm.lock:
                if not refusals and lm.kill_path.exists():
                    continue          # the kill switch is on: stay disabled, keep polling
                if refusals:
                    lm.disabled = cfg.local_disabled = "; ".join(refusals)
                    continue
                lm.disabled = None
                cfg.local_disabled = None
            sys.stderr.write(f"llm-router proxy: local-agent ENABLED after {int(local_recover_clock() - started)} s "
                             "(preflight passed)\n")
            sys.stderr.flush()
            return

    @contextlib.asynccontextmanager
    async def lifespan(app):
        recover_task = None
        if lm is not None and cfg.local_with_tiers and lm.disabled:
            recover_task = asyncio.create_task(local_recovery_loop())
        task = None
        if cfg.warm_up and cfg.steps:
            async def _run() -> None:
                result = await warm_up()
                print(f"llm-router proxy warm-up: {result}", flush=True)
            # In the background: the proxy serves (and hedges to Claude) while
            # the model loads.
            task = asyncio.create_task(_run())
        embed_task = None
        cls_embed_shadow.reopen()
        cls_embed_authority.reopen()
        if cls_embed.enabled():  # PR-3: flag off (default), nothing here runs
            embed_task = asyncio.create_task(asyncio.to_thread(cls_embed.warm_up))
        # The Haiku guard (P0.11, D-20): runs now and hourly while the rewrite is
        # on; a trip writes the override file and turns the live policy's
        # rewrite off. It never edits the YAML.
        shadow_frontier.prune_at_start()  # retention of the pair store, flag on or off
        guard_task = None
        # also when the breaker (not the YAML) turned the rewrite off: recovery runs on this loop
        if tier_policy is not None and (tier_policy.haiku_rewrite or getattr(tier_policy, "haiku_breaker", None) is not None):
            guard_task = asyncio.create_task(haiku_guard.guard_loop(tier_policy, run=haiku_guard_run))
        compact_task = None
        if compact_worker.enabled():  # P18: flag off, none of this runs
            try:
                cw = build_compact_worker()
                if cw is not None:
                    compact_task = asyncio.create_task(cw.run())
                else:
                    compact_worker.clear()
            except Exception as exc:  # noqa: BLE001 - an optimisation; the proxy serves without it
                from llm_router import failopen as _fo
                _fo.record("LR-FO-PROXY-COMPACT-BG", exc, detail="start")
        rescan_task = None
        try:  # D-205: periodic / on-change rediscovery without a restart
            from llm_router.discovery_rescan import rescan_loop
            rescan_task = asyncio.create_task(rescan_loop())
        except Exception as exc:  # noqa: BLE001 -- module-level failopen (a local import here unbinds it in the finally below)
            failopen.record("CHZ-FO-DISCOVERY-RESCAN-START", exc)
        try:
            yield
        finally:
            if recover_task is not None:
                recover_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await recover_task
            if recycler is not None:
                await recycler.aclose()
            try:  # review S-A: pending permission-check captures write their ledger rows before a graceful exit
                await asyncio.wait_for(permcheck_capture.drain(), 5)
            except Exception as exc:  # noqa: BLE001 -- shutdown goes on; a crash or SIGKILL can still lose rows (docs/proxy.md)
                failopen.record("LR-FO-PROXY-PERMCHECK-CAPTURE", exc, detail="drain")
        if rescan_task is not None:
            rescan_task.cancel()
        if compact_task is not None:
            compact_task.cancel()
        if compact_worker.enabled():
            compact_worker.clear()
        if task is not None and not task.done():
            task.cancel()
        if embed_task is not None and not embed_task.done():
            embed_task.cancel()
        await cls_embed_shadow.aclose()
        await cls_embed_authority.aclose()
        if guard_task is not None and not guard_task.done():
            guard_task.cancel()
        await cls_shadow.aclose()
        if frontier is not None:
            await frontier.aclose()

    methods = ["GET", "POST", "PUT", "DELETE", "HEAD", "PATCH", "OPTIONS"]
    app = Starlette(routes=[Route("/{path:path}", handle, methods=methods)], lifespan=lifespan)
    app.state.recycler = recycler
    app.state.http = http
    app.state.warm_up = warm_up
    app.state.shadow = shadow
    app.state.cls_shadow = cls_shadow
    app.state.frontier_shadow = frontier
    return app


# ── CLI ──────────────────────────────────────────────────────────────────────


def enable_hint(host: str, port: int | str) -> str:
    """The one-liner a session runs to use the proxy, WITH the Tool Search
    override. Without ``ENABLE_TOOL_SEARCH=true``, Claude Code sees a
    non-first-party ``ANTHROPIC_BASE_URL`` and inlines every deferred
    MCP/skill tool schema into every request instead of the few a step needs
    -- a measured 3.5x Anthropic-side cost on 2026-09-28 (docs/proxy.md "Cost
    parity"). This proxy forwards ``/v1/messages`` bodies unchanged, so the
    resulting ``tool_reference`` blocks reach Anthropic exactly as Claude Code
    made them and the override is safe."""
    return f"ANTHROPIC_BASE_URL=http://{host}:{port} ENABLE_TOOL_SEARCH=true claude"


USAGE = f"""\
llm-router proxy [--port N] [--steps continuation|off] [--step-budget-s S]
                 [--hedge-s S|off] [--model ollama/TAG] [--trim NAME[,NAME]]
                 [--num-ctx N] [--ollama-url URL] [--keep-alive -1|5m] [--no-warm-up]
                 [--loop-max-consecutive N] [--loop-repeat-window N]
                 [--tiers off|on|conversation] [--tier-policy FILE.yaml] [--local-agent]
                 [--backend-fail-n N] [--backend-cooldown-s S] [--serve off|local-agent]
                 [--local-with-tiers] [--local-gate off|on]
llm-router proxy stats [--days N] [--json]

Opt-in, per session. Nothing is enabled until you point a session at it:
    {enable_hint("127.0.0.1", DEFAULT_PORT)}
"""


def _local_agent_preflight(cfg: ProxyConfig) -> list[str]:
    """Why ``--serve local-agent`` must not start (empty = go). Old mode loads the model first if it is not
    resident (a refusal for "not loaded" would only send the operator to run the same call by hand). Combined
    mode (``local_with_tiers``) never loads inline: a non-resident model is a refusal, so the start is not
    delayed by up to 300 s on the path that carries all Claude traffic. Then checks everything on the list."""
    import httpx

    from llm_router.config import get_config, validate_ollama_url

    url = (validate_ollama_url(cfg.ollama_url) if cfg.ollama_url
           else (get_config().effective_ollama_base_url or "http://localhost:11434"))
    if not url:
        return [f"unusable Ollama URL {cfg.ollama_url!r}"]

    def get(u: str) -> dict:
        r = httpx.get(u, timeout=5.0)
        r.raise_for_status()
        return r.json()

    from llm_router import local_profile

    if local_profile.effective() is local_profile.CLOUD_ONLY:
        return ["cloud only on this machine: the local profile fits no model here (`llm-router doctor`)"]
    if cfg.model and cfg.model.startswith("ollama/"):
        ctx, _note = local_mode.resident_context(url, cfg.model, get)
        if ctx is None and not cfg.local_with_tiers:
            try:
                OllamaBackend = BACKENDS["ollama/"]
                backend = OllamaBackend(cfg.model, httpx.AsyncClient(), base_url=url, num_ctx=cfg.num_ctx,
                                        hedge_s=None, keep_alive=cfg.keep_alive)
                payload = {"model": backend.model, "messages": [{"role": "user", "content": "ok"}],
                           "stream": False, "think": False, "keep_alive": cfg.keep_alive,
                           "options": {"num_ctx": cfg.num_ctx, "num_predict": 1}}
                httpx.post(url.rstrip("/") + "/api/chat", json=payload, timeout=300.0).raise_for_status()
            except Exception as exc:  # noqa: BLE001 - the resident check below reports the refusal
                return [f"could not load {cfg.model} on {url}: {type(exc).__name__}: {exc}"]
    return local_mode.preflight(
        model=cfg.model, trim=cfg.trim, ollama_url=url, num_ctx=cfg.num_ctx,
        ledger_path=cfg.ledger_path or ledger.ledger_path(),
        kill_path=cfg.kill_switch or local_mode.kill_switch_path(),
        tiers_off=cfg.tiers == TIERS_OFF, compaction_off=cfg.local_agent is None, get=get,
        with_tiers=cfg.local_with_tiers,
        profile_window=_profile_window() if cfg.local_with_tiers else None)  # standalone mode is unchanged


def _profile_window() -> int | None:
    """The window of this machine's local profile (None off Apple silicon): the resident runner must match it."""
    from llm_router import local_profile

    eff = local_profile.effective()
    return eff[1] if eff else None


def cmd_proxy(argv: list[str]) -> int:
    from llm_router.env_loader import load_dotenv_files
    load_dotenv_files()  # LLM_ROUTER_PROXY_* etc. from .env; real env wins
    if argv and argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if argv and argv[0] == "stats":
        ap = argparse.ArgumentParser(prog="llm-router proxy stats")
        ap.add_argument("--days", type=float, default=None)
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(argv[1:])
        s = ledger.stats(ledger.read_rows(days=a.days))
        print(json.dumps(s, indent=2) if a.json else ledger.format_stats(s))
        return 0

    try:
        env = ProxyConfig.from_env()
    except ValueError as exc:
        sys.stderr.write(f"llm-router proxy: bad LLM_ROUTER_PROXY_* setting: {exc}\n")
        return 2
    ap = argparse.ArgumentParser(prog="llm-router proxy", usage=USAGE)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("LLM_ROUTER_PROXY_PORT", DEFAULT_PORT)))
    ap.add_argument("--steps", default=",".join(sorted(env.steps)) or "off")
    ap.add_argument("--step-budget-s", type=float, default=env.step_budget_s)
    ap.add_argument("--model", default=env.model)
    ap.add_argument("--trim", default=env.trim)
    ap.add_argument("--num-ctx", type=int, default=_env_num_ctx())
    ap.add_argument("--hedge-s", default=None, help="first-token deadline in seconds, or 'off'")
    ap.add_argument("--ollama-url", default=None, help="e.g. a dedicated tuned `ollama serve` (docs/proxy.md)")
    ap.add_argument("--keep-alive", default=str(DEFAULT_KEEP_ALIVE))
    ap.add_argument("--no-warm-up", action="store_true")
    ap.add_argument("--ledger", default=None, help="write rows here instead of the state dir")
    ap.add_argument("--loop-max-consecutive", type=int, default=env.loop_max_consecutive,
                     help="force a step to Anthropic after this many served-in-a-row for a session (0 disables)")
    ap.add_argument("--loop-repeat-window", type=int, default=env.loop_repeat_window,
                     help="reject a served tool call that repeats one of this many recent steps (0 disables)")
    ap.add_argument("--tiers", default=env.tiers,
                    help="Claude-tier rewrite (opt-in): off, on (per-turn, PR #215) or "
                         "conversation (classify once at the conversation's start, Phase 1.2b)")
    ap.add_argument("--tier-policy", default=env.tier_policy,
                    help="tier policy YAML (default: the bundled proxy/claude_tiers.yaml)")
    ap.add_argument("--local-agent", action="store_true",
                    help="capability gating + tool retrieval/compaction for local steps "
                         "(llm_router.local_agent; also LLM_ROUTER_LOCAL_AGENT=on). Off by default")
    ap.add_argument("--backend-fail-n", type=int, default=env.backend_fail_n,
                    help="stop sending steps to the local backend after this many consecutive empty "
                         "or sub-second invalid replies (a crash signature stops it at once; 0 disables)")
    ap.add_argument("--backend-cooldown-s", type=float, default=env.backend_cooldown_s,
                    help="seconds before a one-token probe checks whether the backend recovered")
    ap.add_argument("--serve", default=env.serve,
                    help="off (default; byte-identical to before) or local-agent (opt-in): Claude Code steps "
                         "answered by --model on this machine, conversations pinned local at their first call "
                         "(also LLM_ROUTER_PROXY_LOCAL_AGENT_MODE). Refuses to start unless its preflight passes")
    ap.add_argument("--local-with-tiers", action="store_true",
                    help="with --serve local-agent and --tiers on|conversation: a turn the local mode may serve "
                         "is served locally, every other turn follows the tier path exactly as under --tiers "
                         "alone. Without this flag --serve local-agent still requires --tiers off")
    ap.add_argument("--shadow", default=str(env.shadow and "on" or "off"),
                    help="off (default) or on: every step is served by Anthropic as usual while --model answers "
                         "a copy in parallel; only agreement, latency and reason codes are logged "
                         "(proxy_local_shadow.jsonl). Needs --model ollama/<tag> and --serve off "
                         "(also LLM_ROUTER_PROXY_LOCAL_SHADOW)")
    ap.add_argument("--local-gate", default=str(env.local_gate and "on" or "off"),
                    help="off (default; byte-identical to before) or on: a continuation is served by a local "
                         "model only when its lane (tech_op, qa, code) is eligible in local_eligibility.json "
                         "and the breaker, promote gate and capability checks pass; every step's reason is "
                         "in the ledger row's local_gate (also LLM_ROUTER_PROXY_LOCAL_GATE). "
                         "Needs --steps continuation; not with --serve local-agent")
    ap.add_argument("--shadow-budget-s", type=float, default=local_shadow.DEFAULT_BUDGET_S,
                    help="wall budget of one shadow job; it is dropped when Claude answers first")
    a = ap.parse_args(argv)

    from llm_router.net_bind import refuse_public_bind_or_exit

    refuse_public_bind_or_exit(a.host, component="proxy")
    try:
        serve = local_mode.parse_serve_mode(a.serve)
    except ValueError as exc:
        sys.stderr.write(f"llm-router proxy: {exc}\n")
        return 2
    try:
        gate_on = local_gate.parse_gate(a.local_gate)
    except ValueError as exc:
        sys.stderr.write(f"llm-router proxy: --local-gate: {exc}\n")
        return 2
    try:
        shadow_on = local_shadow.parse_on_off(a.shadow)
    except ValueError as exc:
        sys.stderr.write(f"llm-router proxy: --shadow: {exc}\n")
        return 2
    if shadow_on and (serve != local_mode.SERVE_OFF or not (a.model or "").startswith("ollama/")):
        sys.stderr.write("llm-router proxy: --shadow on needs --model ollama/<tag> and --serve off\n")
        return 2
    if a.local_with_tiers and serve != local_mode.SERVE_LOCAL_AGENT:
        sys.stderr.write("llm-router proxy: --local-with-tiers needs --serve local-agent\n")
        return 2
    if serve == local_mode.SERVE_LOCAL_AGENT:
        # This mode's defaults: no trim; no 8 s first-token hedge and a longer
        # budget (a conversation's first call pays 14-25 s of prompt evaluation).
        if a.trim is None:
            a.trim = "none"
        if a.hedge_s is None:
            # Old mode: off. Combined mode (rv40): bounded, because a stalled runner would otherwise hold
            # the one path that carries all Claude traffic for the whole step budget (69.5 s seen live).
            a.hedge_s = f"{local_mode.COMBINED_FIRST_TOKEN_S:g}" if a.local_with_tiers else "off"
        if a.step_budget_s == DEFAULT_STEP_BUDGET_S:
            a.step_budget_s = local_mode.DEFAULT_STEP_BUDGET_S
    try:
        cfg = ProxyConfig(steps=parse_steps(a.steps), step_budget_s=a.step_budget_s, model=a.model,
                          trim=a.trim, num_ctx=a.num_ctx, upstream=env.upstream,
                          ledger_path=Path(a.ledger) if a.ledger else None,
                          serve=serve, shadow=shadow_on, shadow_budget_s=a.shadow_budget_s, local_gate=gate_on,
                          hedge_s=parse_hedge(a.hedge_s) if a.hedge_s is not None else env.hedge_s,
                          keep_alive=parse_keep_alive(a.keep_alive), warm_up=not a.no_warm_up,
                          ollama_url=a.ollama_url, loop_max_consecutive=a.loop_max_consecutive,
                          loop_repeat_window=a.loop_repeat_window, tiers=parse_tiers_mode(a.tiers),
                          tier_policy=a.tier_policy, local_with_tiers=a.local_with_tiers,
                          local_agent=(LocalAgentConfig.from_env() if a.local_agent else env.local_agent),
                          backend_fail_n=a.backend_fail_n, backend_cooldown_s=a.backend_cooldown_s)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"llm-router proxy: {exc}\n")
        return 2
    if serve == local_mode.SERVE_LOCAL_AGENT:
        try:
            refusals = _local_agent_preflight(cfg)
        except Exception as exc:  # noqa: BLE001 - D-445: in combined mode no preflight error may stop the start
            if not cfg.local_with_tiers:
                raise
            refusals = [f"preflight error: {type(exc).__name__}: {exc}"]
        if refusals and cfg.local_with_tiers:
            # D-445: the live proxy carries ALL Claude traffic; a down model must not stop it starting.
            for r in refusals:
                sys.stderr.write(f"llm-router proxy: local-agent DISABLED (tier path only): {r}\n")
            cfg = dataclasses.replace(cfg, local_disabled="; ".join(refusals))
        elif refusals:
            sys.stderr.write("llm-router proxy: REFUSING to start --serve local-agent:\n")
            for r in refusals:
                sys.stderr.write(f"  - {r}\n")
            return 2
    try:
        app = build_app(cfg)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"llm-router proxy: {exc}\n")
        return 2

    import uvicorn

    from llm_router import state_files
    # W0-4b / S7: 0600/0700 repair on every proxy start, never raises. On a thread: the walk visits every
    # inode under the state dir (61k on the 2026-11-04 machine), and the port must not wait for it.
    state_files.harden_state_in_background()

    steps = ",".join(sorted(cfg.steps)) or "off (pass-through only)"
    print(f"llm-router proxy -> http://{a.host}:{a.port}  steps={steps}  "
          f"hedge={cfg.hedge_s}s  budget={cfg.step_budget_s}s  "
          f"trim={'compact (local agent)' if cfg.local_agent else (cfg.trim or 'fast')}  "
          f"loop_guard(max_consecutive={cfg.loop_max_consecutive}, repeat_window={cfg.loop_repeat_window})  "
          f"tiers={cfg.tiers + ' (' + (cfg.tier_policy or 'bundled policy') + ')' if cfg.tiers != TIERS_OFF else 'off'}  "
          f"local_agent={'on' if cfg.local_agent else 'off'}  "
          f"{'local_with_tiers=on  ' if cfg.local_with_tiers else ''}"
          f"backend_health(fail_n={cfg.backend_fail_n}, cooldown={cfg.backend_cooldown_s:g}s)")
    print(f"  enable per session: {enable_hint(a.host, a.port)}")
    if cfg.local_gate:
        note = "" if cfg.steps else "  (INACTIVE: --steps off never reaches it)"
        print(f"  LOCAL GATE on: a continuation is served locally only on a lane eligible in "
              f"{local_gate.eligibility_path()}{note}", flush=True)
    if cfg.shadow:
        print(f"  SHADOW on: Claude serves every step; {cfg.model} answers a copy in parallel "
              f"(1 job at a time, {cfg.shadow_budget_s:g}s budget, dropped when Claude answers first); "
              f"reason-code records -> {local_shadow.shadow_path()}", flush=True)
    if serve == local_mode.SERVE_LOCAL_AGENT:
        kill = cfg.kill_switch or local_mode.kill_switch_path()
        for line in local_mode.banner_lines(model=cfg.model, num_ctx=cfg.num_ctx, kill_path=kill,
                                            killed=kill.exists(), with_tiers=cfg.local_with_tiers):
            print(line, flush=True)
    try:
        from llm_router.map_rediscovery import maybe_start_poller
        maybe_start_poller(entry="proxy")
    except Exception:
        pass
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning", access_log=False)
    return 0
