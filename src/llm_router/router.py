"""Core routing logic — selects model and executes with fallback.

This module is the central dispatch layer of llm_router. It receives a
(task_type, prompt) pair, resolves the best model chain from profiles,
enforces budget limits, and walks the chain until one model succeeds.

Text tasks are dispatched through LiteLLM (unified OpenAI-compatible SDK).
Media tasks (image/video/audio) bypass LiteLLM and call provider-specific
generation APIs directly, because LiteLLM has no media generation support.
"""

from __future__ import annotations


from uuid import uuid4 as _uuid4
import asyncio
import os
import re
import threading
# weakref removed with the per-loop budget-lock cache (RED1-09).
import time
import zlib
from dataclasses import replace
from typing import Any, AsyncIterator, TYPE_CHECKING
from contextvars import ContextVar
from uuid import uuid4

from llm_router import cost, media, provider_reset, providers, skip_causes
from llm_router.cost import (  # constants, so a test that patches ``cost`` keeps the codes
    REASON_ERROR_ALL_FAILED,
    REASON_ERROR_BUDGET,
    REASON_ERROR_CANCELLED,
    REASON_ERROR_DENIED,
    REASON_ERROR_NAMED_MODEL_BLOCKED,
    REASON_ERROR_OTHER,
    REASON_ERROR_TIMEOUT,
    REASON_ROUTER_BUDGET_FALLBACK,
    REASON_CACHE_HIT,
    REASON_ROUTER_CHAIN,
    REASON_ROUTER_UNHINTED,
)
from llm_router import local_tier as _local_tier

if TYPE_CHECKING:
    from pathlib import Path

    from llm_router.agents.base import AgentRoutingPolicy
from llm_router.quota_routing import check_quota, raise_quota_denied, record_consumption
from llm_router.quota_envelope_routing import (
    commit_envelope,
    release_envelope,
    reserve_envelope,
)
from llm_router.budget import get_budget_state, reserve_tokens, release_tokens
from llm_router.identity import TurnIdentity, current_identity
from llm_router.idempotency import get_store as _get_idempotency_store
from llm_router.redaction_routing import maybe_redact as _maybe_redact
from llm_router.state import get_active_agent
from llm_router.codex_agent import CODEX_MODELS, is_codex_available, run_codex
from llm_router import claude_resume
from llm_router.claude_agent import offload_available as claude_offload_available, run_claude
from llm_router.claude_agent import isolated_cwd as claude_agent_isolated_cwd
from llm_router.contract import build_contract
from llm_router.gates import run_gates
from llm_router.gemini_cli_agent import GEMINI_MODELS, is_gemini_cli_available, run_gemini_cli
from llm_router import okf as _okf
from llm_router import pricing as _pricing
from llm_router import call_identity as _ci_scope  # P1.10: one trace per routed call
from llm_router.logging import get_logger
from llm_router.streaming_types import RouterStreamEvent
from llm_router.compaction import compact_structural
from llm_router.config import get_config
from llm_router.repo_config import effective_config as get_repo_config
from llm_router.context import _resolve_context_identity, build_context_messages, get_session_buffer
from llm_router.health import get_tracker
from llm_router.model_discovery import ensure_grandfather, order_for_chain, sink_unvalidated
from llm_router.profiles import get_model_chain, provider_from_model
from llm_router.receipt_store import compute_receipt, store_receipt
from llm_router.tracing import set_span_attributes, traced_span
# D-14/D-114/D-115/D-116: put local Q&A models after the last non-Claude entry
# and before trailing Claude entries. The shared ``llm_router.qa_policy`` also
# serves SDK and hook callers; normal hook DIRECT mode still strips all local.
from llm_router.qa_policy import QA_STRIP_PROVIDERS as _QA_STRIP_PROVIDERS  # noqa: F401
from llm_router.qa_policy import strip_local_for_qa as _strip_local_for_qa
from llm_router.types import BudgetExceededError, Complexity, CostBudgetExceeded, DeadlineExceeded, LLMResponse, RouterInputError, RoutingProfile, TaskType, WallClockExceeded
from llm_router.tool_surface import route_call, route_tool# CHZ-SURF-01
from llm_router.savings import net_saved

# Foundational routing rule: complexity always determines the profile.
# This mapping is the single source of truth — every call through route_and_call
# honours it automatically. simple→BUDGET (Haiku/cheap), moderate→BALANCED
# (Sonnet/GPT-4o), complex→PREMIUM (Opus/o3). An explicit profile= argument
# overrides this (escape hatch for power users), but no caller should need to.

# WP-03: `_estimate_opus_cost` was deleted here rather than repriced. It carried
# the retired $15/$75 Opus 3 rate — a 3x overstatement, in the module that prices
# the router's own counterfactual — and it had **zero call sites**. Repricing a
# dead function would have left a fourth Opus rate in the tree for someone to
# wire up by accident later. Live callers price via llm_router.pricing.cost_usd().

_COMPLEXITY_TO_PROFILE: dict[Complexity, RoutingProfile] = {
    Complexity.SIMPLE: RoutingProfile.BUDGET,
    Complexity.MODERATE: RoutingProfile.BALANCED,
    Complexity.COMPLEX: RoutingProfile.PREMIUM,
    Complexity.DEEP_REASONING: RoutingProfile.REASONING,  # Dedicated reasoning chain (R1/o3/thinking)
}

log = get_logger("llm_router.router")


class NoRoutableModelsError(RouterInputError):
    """F25 / D-170: the candidate chain for ``task_type``/``profile`` came out empty, so nothing was
    attempted. A ``ValueError`` (every existing handler still catches it) that carries the chain's
    name, so a door can refuse with its own reason instead of a generic ``error_exception``."""

    def __init__(self, message: str, task_type: TaskType, profile: RoutingProfile) -> None:
        super().__init__(message)
        self.task_type = task_type
        self.profile = profile


#: F25 / D-170 (3): (profile, task) pairs whose empty dynamic chain was already logged at WARNING,
#: so a long-lived server says it once per chain instead of on every call.
_EMPTY_DYNAMIC_CHAIN_WARNED: set[tuple[str, str]] = set()


class RoutingDenied(RuntimeError):
    """Every candidate was refused by policy before any dispatch happened.

    Raised when the classification allowlist (T4-M2) or the agent routing
    policy rejects every model in the chain, so nothing was attempted and
    nothing was billed. Distinct from a chain that was tried and failed.
    """

# ── Tracked fire-and-forget tasks ────────────────────────────────────────────
# Bare ``asyncio.create_task(...)`` with no saved reference has two failure
# modes: (1) the task can be garbage-collected mid-flight (asyncio only keeps
# a weak reference), and (2) it cannot be drained at shutdown, so a pending
# DB write is silently dropped when the loop closes — leaking its aiosqlite
# connection. All fire-and-forget work must go through ``_spawn_bg``.
_BG_TASKS: set[asyncio.Task] = set()


def _spawn_bg(coro, *, name: str | None = None) -> asyncio.Task:
    """Spawn a tracked fire-and-forget task (strong ref until done)."""
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


async def drain_bg_tasks(timeout_s: float = 5.0) -> None:
    """Await pending fire-and-forget tasks (call at shutdown / test teardown)."""
    pending = [t for t in _BG_TASKS if not t.done()]
    if not pending:
        return
    done, still_pending = await asyncio.wait(pending, timeout=timeout_s)
    for t in still_pending:
        t.cancel()
    if still_pending:
        await asyncio.gather(*still_pending, return_exceptions=True)


# ── T3-XL1: agent-aware routing policy helpers ─────────────────────────────
# Mode env follows the three-mode pattern used by RBAC + classification
# allow-list: off (no-op) / warn (log non-preferred picks) / strict
# (refuse non-preferred candidates, raise PermissionDenied if exhausted).
# Default is warn so a fresh deployment surfaces policy effects without
# breaking routing — operators flip to strict when ready to enforce.

_AGENT_POLICY_MODES = frozenset({"off", "warn", "strict"})
_AGENT_POLICY_MODE_DEFAULT = "warn"


def _policy_mode() -> str:
    """Read ``LLM_ROUTER_AGENT_POLICY_MODE`` env, normalise, default to warn.

    Invalid values fall back to ``warn`` (fail-open). A typo'd env var
    must never break routing.
    """
    raw = os.environ.get("LLM_ROUTER_AGENT_POLICY_MODE", "")
    if not raw:
        return _AGENT_POLICY_MODE_DEFAULT
    normalised = raw.strip().lower()
    if normalised not in _AGENT_POLICY_MODES:
        return _AGENT_POLICY_MODE_DEFAULT
    return normalised


def _apply_routing_policy(
    models_to_try: list[str],
    policy: "AgentRoutingPolicy | None",
    classification: str | None,
) -> list[str]:
    """Reorder candidates so policy preferences float to the head.

    Ordering precedence (highest priority first):

    1. **Classification-keyed model preferences** —
       ``policy.preferred_models_by_classification[classification]``
       lists exact model IDs in priority order. Matching models are
       lifted to the head, in the policy's order.
    2. **Preferred providers** — models whose provider is in
       ``policy.preferred_providers`` follow next, grouped by provider
       in the policy's provider order. Within a provider group, the
       original chain order is preserved (stable).
    3. **Everything else** — non-preferred models keep their original
       chain order at the tail.

    No-ops when policy is ``None``, has no preferences, or
    ``_policy_mode() == "off"``. Pure function — does not mutate the
    input list.
    """
    if policy is None or _policy_mode() == "off":
        return models_to_try
    if not policy.preferred_providers and not policy.preferred_models_by_classification:
        return models_to_try

    # 1. Classification-keyed model preferences
    classification_models: tuple[str, ...] = ()
    if classification is not None:
        classification_models = policy.preferred_models_by_classification.get(
            classification, ()
        )

    head: list[str] = []
    seen: set[str] = set()
    for preferred in classification_models:
        if preferred in models_to_try and preferred not in seen:
            head.append(preferred)
            seen.add(preferred)

    # 2. Preferred-provider group
    if policy.preferred_providers:
        for provider in policy.preferred_providers:
            for model in models_to_try:
                if model in seen:
                    continue
                if provider_from_model(model) == provider:
                    head.append(model)
                    seen.add(model)

    # 3. Tail — everything else, original order
    tail = [m for m in models_to_try if m not in seen]
    return head + tail


# T-CODEX-3: subprocess error surface helper.
# The dispatch loop reduces a failed Codex / Gemini-CLI invocation to a
# RuntimeError that lands in ``chain_errors``. Before this helper, that
# error always read ``"Codex exited 1: (response omitted)"`` — so the
# router's chain summary never carried the real cause and a future PR
# #39-class bug would be just as expensive to diagnose. The helper
# extracts the first informative line from the agent's captured content
# (which includes stderr per run_codex / run_gemini_cli), strips ANSI
# codes, and truncates to a small cap so a multi-kilobyte traceback can't
# blow up the chain summary.

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUBPROCESS_ERROR_CONTENT_CAP = 200


def _codex_caller() -> str:
    """D-373: who the chain tells the Codex meter guard it is. A Codex-served text job is named apart from the rest of the
    chain so ``codex_meter.jsonl`` shows which of the two was refused."""
    try:
        from llm_router import eligibility_routing

        return "text_job" if eligibility_routing._text_job_ctx.get() else "router_chain"
    except Exception as exc:  # the label only; an unnamed caller is guarded all the same
        from llm_router import failopen

        failopen.record("CHZ-FO-ROUTER-CODEX-CALLER", exc)
        return "router_chain"


def _codex_reserve_refusal() -> str | None:
    """D-373: the refusal text when the chain may not spend the Codex Plus meter now, else None. Logged by ``codex_meter``.
    A guard that fails refuses (the meter is unknown, and unknown is not open)."""
    try:
        from llm_router import codex_meter

        return codex_meter.refusal(_codex_caller())
    except Exception as exc:
        from llm_router import failopen

        failopen.record("CHZ-FO-ROUTER-CODEX-RESERVE", exc)
        return "Codex is reserved for sub-agent delegation (D-373); the reserve guard failed"


def _format_subprocess_chain_error(
    agent: str,
    exit_code: int,
    content: str | None,
) -> str:
    """Format a single-line chain-error message for a CLI agent failure.

    Shape: ``"<agent> exited <code>: <first-informative-line>"``.
    Falls back to ``"<no stderr captured>"`` when content is empty so
    the diagnostic shape stays intact on silent failures.
    """
    if content is None:
        body = "<no stderr captured>"
    else:
        stripped = _ANSI_RE.sub("", content).strip()
        if not stripped:
            body = "<no stderr captured>"
        else:
            first_line = next(
                (ln.strip() for ln in stripped.splitlines() if ln.strip()),
                "",
            )
            if not first_line:
                body = "<no stderr captured>"
            elif len(first_line) > _SUBPROCESS_ERROR_CONTENT_CAP:
                body = first_line[: _SUBPROCESS_ERROR_CONTENT_CAP - 1] + "…"
            else:
                body = first_line
    return f"{agent} exited {exit_code}: {body}"


def _param_size_hint(name: str) -> int:
    """Best-effort parameter-count hint from a model name/tag.

    e.g. "ollama/qwen3-coder:30b" -> 30, "hermes3:8b" -> 8. Returns 0 when no
    such hint is present. Never used as the sole signal in
    ``_task_aware_default_order`` — only one heuristic among several, since a
    model name carrying no size hint at all is a normal, expected case.
    """
    m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", name.lower())
    return int(float(m.group(1))) if m else 0


def _stable_task_offset(task_type_value: str, modulus: int) -> int:
    """Deterministic, PYTHONHASHSEED-independent offset derived from a task
    type string.

    Python's built-in ``hash()`` for ``str`` is randomized per process (a
    security feature, salted at interpreter startup) — using it here would
    flip the default model ordering on every process restart, introducing
    exactly the kind of hidden non-determinism this audit's concurrency
    section flagged as a risk elsewhere in this file's set-based merges.
    ``zlib.crc32`` is a plain, stable checksum: same input, same output,
    forever, on every machine.
    """
    if modulus <= 0:
        return 0
    return zlib.crc32(task_type_value.encode()) % modulus


#: D-60c = A: an unvalidated local model may appear only on simple (BUDGET)
#: query/generate/analyze chains, and only after the chain's last entry.
_GATE_NON_CRITICAL_TASKS = frozenset({TaskType.QUERY, TaskType.GENERATE, TaskType.ANALYZE})


def _gate_configured_names(config, repo_cfg) -> list[str]:
    """Local model names the user wrote down, for the promote gate (P0.15).

    Config fields (which also carry ``.env`` values the process environment does
    not), the loaded routing pins, and the agentic pin. The environment variables
    themselves are read by ``model_discovery``.
    """
    names: list[str] = []
    for field in ("ollama_budget_models", "openai_compat_models"):
        csv = getattr(config, field, "")
        if isinstance(csv, str):
            names.extend(n.strip() for n in csv.split(",") if n.strip())
    names.extend(o.model for o in (getattr(repo_cfg, "routing", None) or {}).values() if o.model)
    for pin in (getattr(repo_cfg, "agentic_model", None), getattr(config, "llm_router_agentic_model", "")):
        if isinstance(pin, str) and pin:
            names.append(pin)
    return names


def _task_aware_default_order(models: list[str], task_type: "TaskType") -> list[str]:
    """Reorder a provider's candidate models for a task type when there is NO
    explicit per-task pin, so QUERY/CODE/ANALYZE/... don't all collapse onto
    whichever model happens to be configured first.

    Without this, a user who never writes a per-task pin in routing.yaml —
    which is most users, since pins are an opt-in power feature — sees the
    exact same single model handle every kind of request, no matter how many
    models they've actually configured. That defeats the entire point of
    routing by use case, and it was true for every user's default experience,
    not an edge case.

    Combines a light, best-effort naming heuristic (coder-named models lead
    for CODE; larger param counts lead for ANALYZE; smaller lead for
    QUERY/GENERATE) with a deterministic per-task rotation as the baseline
    order. The rotation is what guarantees SOME variation even when model
    names carry no recognizable signal at all — a fully custom/opaque naming
    scheme — which is exactly the scenario a naming-only heuristic would
    silently fail at.
    """
    if len(models) <= 1:
        return list(models)

    offset = _stable_task_offset(task_type.value, len(models))
    rotated = models[offset:] + models[:offset]

    def _score(model: str) -> int:
        name = model.lower()
        size = _param_size_hint(name)
        score = 0
        if task_type == TaskType.CODE and any(
            k in name for k in ("code", "coder", "devstral", "codestral")
        ):
            score += 10
        if task_type == TaskType.ANALYZE and size >= 20:
            score += 5
        if task_type in (TaskType.QUERY, TaskType.GENERATE) and 0 < size <= 10:
            score += 5
        return score

    return sorted(rotated, key=_score, reverse=True)


def _note_dropped(before: list[str], after: list[str], reason: str) -> None:
    """F23: record every entry a chain-build filter removed (no-op outside a call)."""
    kept = set(after)
    skip_causes.note_many([m for m in before if m not in kept], reason)


def _drop_uninstalled_local(chain: list[str]) -> list[str]:
    """The installed-model filter the static path gets inside ``profiles.get_model_chain``.

    PHANTOM-LOCAL-1: the session-start dynamic table is a copy of ``ROUTING_TABLE`` filtered by
    PROVIDER only, built once and kept for the life of the server, so an ``ollama/*`` entry it
    carried (``ollama/@local`` resolved when the table was built) was tried first on every route
    after Ollama stopped having that model. STALE-OLLAMA-1 recorded "the dynamic table still does
    no installed-model filtering" and left it; this is that filter. Fail-open, recorded.
    """
    if not any(m.startswith("ollama/") for m in chain):
        return chain
    try:
        from llm_router.discover import filter_ollama_by_installed

        return filter_ollama_by_installed(chain)
    except Exception as exc:  # noqa: BLE001 - an unfiltered chain beats no chain
        from llm_router import failopen

        failopen.record("CHZ-FO-ROUTER-DYNAMIC-OLLAMA-FILTER", exc)
        return chain


async def _build_and_filter_chain(
    task_type: TaskType,
    profile: RoutingProfile,
    model_override: str | None,
    complexity_hint: Complexity | str | None,
    c: Complexity,
    config,
    *,
    last_resort_floor: bool = True,
) -> list[str]:
    """Build and filter the ordered list of candidate models to try.

    Handles override validation, subscription mode, dynamic vs. static chain
    selection, provider filtering, policy engine, Ollama/Codex injection, and dedup.

    Args:
        task_type: The task type being routed.
        profile: Resolved routing profile.
        model_override: If set, use only this model (with subscription validation).
        complexity_hint: Raw complexity hint (string or enum) for dynamic chain selection.
        c: Resolved Complexity enum (from _resolve_profile).
        config: Application config.
        last_resort_floor: F26 / D-175. When a TEXT chain is still empty after every filter and
            injection, answer from the floor (:func:`_empty_chain_floor`). The proxy passes False:
            its chain is informational and must not change.

    Returns:
        Ordered list of model identifiers, highest priority first. May be empty (media tasks, or
        when not even the floor reaches a model).
    """
    # Defined up front so the pin re-assert and the headless codex re-assert
    # (both near the return) never hit UnboundLocalError on paths that skip the
    # cheap-tier pin block or the injection block below (PREMIUM/REASONING, MEDIA
    # tasks, model_override early returns, or direct callers).
    pinned_model = None
    pinned_provider = None
    _broker_provs: frozenset[str] = frozenset()
    if model_override:
        _local_prefixes = {"codex", "ollama", "gemini_cli"}
        if "/" not in model_override and model_override not in _local_prefixes:
            raise RouterInputError(
                f"Invalid model_override format: {model_override!r}. "
                "Use 'provider/model' format (e.g. 'openai/gpt-4o', "
                "'anthropic/claude-haiku-4-5-20251001', 'gemini/gemini-2.5-flash'). "
                # RED1-22: named an unregistered tool in a user-facing error.
                # Found only once GUARDED was derived from DEPRECATED_TOOLS —
                # llm_providers was one of the 11 names the hand-list omitted.
                f"Run {route_call('llm_providers')} to see all available models."
            )
        blocked_provider = _subscription_blocked_prefix(model_override, config)
        if blocked_provider:
            log.warning(
                "model_override %r blocked in subscription mode — "
                "routing to balanced chain instead",
                model_override,
            )
            # W1-2 (UN-09 review M1'): no hand-picked filters. Build the chain exactly as an un-pinned
            # call would (reachability, block lists, policy, map, user rules), then drop the blocked provider.
            built = await _build_and_filter_chain(
                task_type, RoutingProfile.BALANCED, None, complexity_hint, c, config,
                last_resort_floor=last_resort_floor,
            )
            return [m for m in built if not m.startswith(blocked_provider)]
        return [model_override]

    # ── Pre-fetch penalty data ────────────────────────────────────────────────
    _failure_rates: dict[str, float] | None = None
    _latency_stats: dict[str, dict] | None = None
    _acceptance_scores: dict[str, float] | None = None
    if task_type not in MEDIA_TASK_TYPES:
        try:
            from llm_router.cost import (
                get_model_acceptance_scores,
                get_model_failure_rates,
                get_model_latency_stats,
            )
            # return_exceptions=True is load-bearing: without it, gather()
            # propagates the first exception while the sibling coroutines keep
            # running as orphaned tasks. Each one holds a fresh aiosqlite
            # connection (cost._get_db opens per-call, with a non-daemon worker
            # thread); if the loop shuts down before they finish, their
            # `finally: await db.close()` never runs — leaking the connection
            # and hanging interpreter exit. (Same pattern as scorer.py.)
            _failure_rates, _latency_stats, _acceptance_scores = await asyncio.gather(
                get_model_failure_rates(window_days=30),
                get_model_latency_stats(window_days=7),
                get_model_acceptance_scores(window_days=30),
                return_exceptions=True,
            )
            if isinstance(_failure_rates, BaseException):
                log.warning("Failure-rate prefetch failed: %s", _failure_rates)
                _failure_rates = None
            if isinstance(_latency_stats, BaseException):
                log.warning("Latency-stats prefetch failed: %s", _latency_stats)
                _latency_stats = None
            if isinstance(_acceptance_scores, BaseException):
                log.warning("Acceptance-score prefetch failed: %s", _acceptance_scores)
                _acceptance_scores = None
        except Exception as _penalty_err:
            log.warning(
                "Failed to fetch benchmark penalty data — model ordering will use static chain: %s",
                _penalty_err,
            )

    # ── Dynamic chain selection (v5.0) with session-start discovery ──────────────
    # At session start, discover available providers and build optimized routing tables.
    # All subsequent routing requests use these pre-built tables.
    # Fallback to static chain if dynamic routing failed to initialize.
    models_to_try = None
    
    try:
        from llm_router.dynamic_routing import get_dynamic_model_chain
        dynamic_chain = get_dynamic_model_chain(profile, task_type)
        if dynamic_chain is not None:
            models_to_try = _drop_uninstalled_local(dynamic_chain)
            _chain_key = (profile.value, task_type.value)
            if not dynamic_chain and _chain_key not in _EMPTY_DYNAMIC_CHAIN_WARNED:
                # F25 / D-170 (3): an empty table entry is taken as the whole chain (the static
                # chain is not consulted), so only injected local/CLI models can serve it.
                _EMPTY_DYNAMIC_CHAIN_WARNED.add(_chain_key)
                log.warning(
                    "Dynamic routing chain %s/%s is empty: no provider in the session-start "
                    "table can serve it; only injected local/CLI models remain",
                    profile.value, task_type.value,
                )
            log.debug(
                "Using session-start dynamic routing table for %s/%s",
                profile.value, task_type.value,
            )
    except Exception as _dynroute_err:
        log.debug(
            "Dynamic routing table lookup failed: %s",
            _dynroute_err,
        )
    
    # Fall back to static chain if dynamic tables not available
    if models_to_try is None:
        models_to_try = get_model_chain(
            profile, task_type,
            failure_rates=_failure_rates,
            latency_stats=_latency_stats,
            acceptance_scores=_acceptance_scores,
            is_subscription_mode=config.llm_router_claude_subscription or config.llm_router_gemini_subscription,
        )

    _unvalidated_tail: list[str] = []
    if task_type not in MEDIA_TASK_TYPES:
        from llm_router.claude_usage import get_claude_pressure
        pressure = get_claude_pressure()

        # ── Provider filter (must run before injection) ───────────────────────
        # The subprocess-backed tiers (codex/ollama/gemini_cli) used to survive
        # this filter unconditionally, regardless of whether they were actually
        # available — a static/dynamic base chain entry like "ollama/qwen3:32b"
        # would sail through even with zero configured Ollama models, or
        # "codex/gpt-4o" even with Codex not installed. Check real availability
        # per tier instead, same checks injection uses further down.
        # Claude-subscription mode has the same shape of gap: config.available_
        # providers deliberately EXCLUDES "anthropic" there (see its docstring —
        # subscription mode never routes back via a separate API key/billing),
        # but the blanket exemption below never accounted for it either. That
        # was invisible before this fix because the old blanket exemption let
        # phantom ollama/codex entries through, keeping the chain non-empty;
        # with those correctly filtered, a subscription-only environment's
        # legitimate anthropic/* entries were ALSO being dropped, leaving an
        # empty chain — the router's worst possible failure mode.
        available = config.available_providers
        _before_avail = models_to_try
        models_to_try = _keep_reachable_providers(models_to_try, config)
        _note_dropped(_before_avail, models_to_try, skip_causes.UNAVAILABLE)

        # ── Repo config: block_providers + model/provider pin ─────────────────
        repo_cfg = get_repo_config()
        if repo_cfg.block_providers:
            blocked = set(repo_cfg.block_providers)
            _before_block = models_to_try
            models_to_try = [
                m for m in models_to_try
                if provider_from_model(m) not in blocked
            ]
            _note_dropped(_before_block, models_to_try, skip_causes.BLOCKED)

        # ── Policy engine ─────────────────────────────────────────────────────
        from llm_router.policy import OrgPolicy, apply_policy
        from llm_router.policy_runtime import get_effective_org_policy
        # Effective policy = control-plane-installed policy if a sidecar has
        # verified+installed one, else the local file policy (unchanged default).
        _org = get_effective_org_policy()
        _merged_block = list({*_org.block_models, *repo_cfg.block_models})
        _merged_allow = list({*_org.allow_models, *repo_cfg.allow_models})
        _merged_block_prov = list({*_org.block_providers})
        _policy = OrgPolicy(
            block_providers=_merged_block_prov,
            block_models=_merged_block,
            allow_models=_merged_allow,
            task_caps=_org.task_caps,
            source="merged",
        )
        if _merged_block or _merged_allow:
            _before_policy = models_to_try
            models_to_try, _policy_blocked = apply_policy(
                models_to_try, task_type.value, _policy,
            )
            _note_dropped(_before_policy, models_to_try, skip_causes.POLICY)

        # Per-task pins AND the local-first Ollama injection below apply ONLY to
        # the cheap tiers (BUDGET / BALANCED). Complex and deep-reasoning tasks
        # (PREMIUM / REASONING) must use their capable chain — Opus via the Claude
        # subscription, dedicated reasoning models — instead of being pinned/
        # collapsed onto a small local model. This is what lets routing actually
        # reach Codex/Claude for the use cases that warrant them.
        _cheap_tier = profile not in (RoutingProfile.PREMIUM, RoutingProfile.REASONING)

        # Model pin: prepend pinned model so it's tried first
        pinned_model = repo_cfg.model_override(task_type.value) if _cheap_tier else None
        pinned_provider = repo_cfg.provider_override(task_type.value) if _cheap_tier else None
        if pinned_model and pinned_model not in models_to_try:
            models_to_try = [pinned_model] + models_to_try
        elif pinned_provider and not pinned_model:
            pinned = [m for m in models_to_try if provider_from_model(m) == pinned_provider]
            rest   = [m for m in models_to_try if provider_from_model(m) != pinned_provider]
            models_to_try = pinned + rest

        # ── Ollama injection (cheap tiers only) ───────────────────────────────
        # DISC-PROMOTE-1 (P0.15, door D1): only configured or grandfathered models
        # are injected here. The rest wait in `_unvalidated_tail` and are appended
        # after every reorder (non-critical chains) or dropped (critical chains).
        _gate_critical = not (
            profile == RoutingProfile.BUDGET and task_type in _GATE_NON_CRITICAL_TASKS
        )
        _gate_names = _gate_configured_names(config, repo_cfg)
        _local_all = config.all_ollama_models() if _cheap_tier else []
        # First run of an upgrade: grandfather Ollama AND auto-detected openai-compat models together.
        ensure_grandfather(_local_all + config.all_openai_compat_models())
        ollama_models, _ollama_tail = order_for_chain(
            _local_all,
            task_type.value, critical=_gate_critical,
            configured=_gate_names, read_routing_yaml=False,
        )
        _unvalidated_tail.extend(_ollama_tail)
        # F23: unvalidated local models dropped from a critical chain (P0.15 gate).
        _known_local = set(ollama_models) | set(_ollama_tail)
        skip_causes.note_many([m for m in _local_all if m not in _known_local], skip_causes.CAPABILITY_FILTERED)
        if ollama_models:
            # Without an explicit pin, every task type used to see this SAME
            # list prepended in the SAME order — so whichever model happened to
            # be configured first handled every task, for every user, no matter
            # how many models they'd actually configured. Most users never write
            # a per-task pin, so this was the default experience, not an edge
            # case. Reorder by task type when there's no pin to override.
            _ollama_for_injection = (
                ollama_models if pinned_model
                else _task_aware_default_order(ollama_models, task_type)
            )
            # If claw-code is enabled, Ollama moves to the absolute front
            # (before pins, before everything else).
            if config.llm_router_claw_code:
                models_to_try = _ollama_for_injection + [m for m in models_to_try if m not in ollama_models]
            else:
                models_to_try = _ollama_for_injection + models_to_try
            # The Ollama list leads with a single model (e.g. hermes3:8b), which
            # would otherwise clobber an explicit per-task pin — so EVERY task
            # routes to that one local model regardless of use case. Re-assert the
            # pin so per-use-case routing (code→coder, analyze→Codex, …) actually
            # takes effect instead of collapsing to one model.
            if pinned_model:
                models_to_try = [pinned_model] + [m for m in models_to_try if m != pinned_model]

        # ── OpenAI-compat injection ───────────────────────────────────────────
        # Local servers (llama.cpp, vLLM, TGI, LM Studio) speaking the OpenAI
        # wire format. Treated as free/local — injected after Ollama, before
        # paid externals. Uses openai_compat/ prefix; quirk rewrites to openai/
        # + injects api_base before the LiteLLM call.
        compat_models, _compat_tail = order_for_chain(
            config.all_openai_compat_models(),
            task_type.value, critical=_gate_critical,
            configured=_gate_names, read_routing_yaml=False,
        )
        _unvalidated_tail.extend(_compat_tail)
        if compat_models:
            # Insert after any Ollama models but before paid providers.
            first_paid = next(
                (i for i, m in enumerate(models_to_try)
                 if provider_from_model(m) not in {"ollama", "openai_compat"}),
                len(models_to_try),
            )
            models_to_try = (
                models_to_try[:first_paid]
                + [m for m in compat_models if m not in models_to_try]
                + models_to_try[first_paid:]
            )

        # ── Broker-backed availability (headless daemon) ──────────────────────
        # When the local subprocess backend is disabled (gateway daemon) but a
        # session broker launched from the interactive terminal offers the
        # provider, treat it as injectable so COMPLEX routes reach the capable
        # free path (Codex/Gemini via broker) instead of churning through
        # unreachable Claude + slow local reasoning models. Only pay the (cached)
        # broker ping when a subprocess backend is actually disabled.
        _disabled_backends = _disabled_subprocess_backends()
        _broker_provs: frozenset[str] = frozenset()
        if _disabled_backends:
            try:
                from llm_router.session_broker import broker_providers
                _broker_provs = await broker_providers()
            except Exception as exc:
                # Empty broker set silently narrows the candidate chain, so the
                # router picks from fewer providers and nothing says why.
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-BROKER-PROVIDERS", exc)
                _broker_provs = frozenset()

        # ── Codex injection ───────────────────────────────────────────────────
        # Codex is free (uses OpenAI subscription) — inject for ALL profiles
        # including BUDGET to maximize free-first routing.
        _codex_eligible_tasks = {TaskType.CODE, TaskType.ANALYZE, TaskType.GENERATE, TaskType.QUERY}
        _codex_reachable = (
            (is_codex_available() and "codex" not in _disabled_backends)
            or "codex" in _broker_provs
        )
        if task_type in _codex_eligible_tasks and _codex_reachable:
            codex_chain = [f"codex/{m}" for m in CODEX_MODELS[:2]]
            has_claude = any(m.startswith("anthropic/") for m in models_to_try)
            if "codex" in _broker_provs:
                # Headless daemon: broker-backed Codex is THE capable free path.
                # Front-inject so complex routes reach it immediately instead of
                # churning through unreachable Claude + slow local reasoning
                # models (qwen3:32b ~50s). Unreachable Claude is skipped fast.
                log.debug("Codex (broker-backed) injected at front — headless capable path")
                models_to_try = codex_chain + models_to_try
            elif pressure >= 0.95:
                log.debug("Codex injected at front (pressure=%.0f%%)", pressure * 100)
                models_to_try = codex_chain + models_to_try
            elif has_claude and task_type == TaskType.CODE:
                first_claude = next(
                    i for i, m in enumerate(models_to_try) if m.startswith("anthropic/")
                )
                insert_at = first_claude + 1
                log.debug("Codex injected after first Claude at index %d (CODE task)", insert_at)
                models_to_try = models_to_try[:insert_at] + codex_chain + models_to_try[insert_at:]
            elif has_claude:
                last_claude = max(
                    (i for i, m in enumerate(models_to_try) if m.startswith("anthropic/")),
                    default=-1,
                )
                insert_at = last_claude + 1
                log.debug(
                    "Codex injected after last Claude at index %d (%s task)",
                    insert_at, task_type.value,
                )
                models_to_try = models_to_try[:insert_at] + codex_chain + models_to_try[insert_at:]
            else:
                # Subscription mode: inject Codex after Ollama, before paid externals
                first_paid = next(
                    (i for i, m in enumerate(models_to_try)
                     if provider_from_model(m) not in {"ollama", "codex"}),
                    len(models_to_try),
                )
                log.debug(
                    "Codex injected before paid externals at index %d (%s task, subscription mode)",
                    first_paid, task_type.value,
                )
                models_to_try = models_to_try[:first_paid] + codex_chain + models_to_try[first_paid:]

        # ── Gemini CLI injection ──────────────────────────────────────────────
        _gemini_eligible_tasks = {TaskType.CODE, TaskType.ANALYZE, TaskType.GENERATE, TaskType.QUERY}
        _gemini_reachable = (
            (is_gemini_cli_available() and "gemini_cli" not in _disabled_backends)
            or "gemini_cli" in _broker_provs
        )
        if (
            profile != RoutingProfile.BUDGET
            and task_type in _gemini_eligible_tasks
            and _gemini_reachable
        ):
            gemini_chain = [f"gemini_cli/{m}" for m in GEMINI_MODELS[:2]]
            has_claude = any(m.startswith("anthropic/") for m in models_to_try)
            from llm_router.claude_usage import get_claude_pressure
            pressure = get_claude_pressure()
            if pressure >= 0.95:
                log.debug("Gemini CLI injected at front (pressure=%.0f%%)", pressure * 100)
                models_to_try = gemini_chain + models_to_try
            elif has_claude and task_type == TaskType.CODE:
                first_claude = next(
                    i for i, m in enumerate(models_to_try) if m.startswith("anthropic/")
                )
                insert_at = first_claude + 1
                log.debug("Gemini CLI injected after first Claude at index %d (CODE task)", insert_at)
                models_to_try = models_to_try[:insert_at] + gemini_chain + models_to_try[insert_at:]
            elif has_claude:
                last_claude = max(
                    (i for i, m in enumerate(models_to_try) if m.startswith("anthropic/")),
                    default=-1,
                )
                insert_at = last_claude + 1
                log.debug(
                    "Gemini CLI injected after last Claude at index %d (%s task)",
                    insert_at, task_type.value,
                )
                models_to_try = models_to_try[:insert_at] + gemini_chain + models_to_try[insert_at:]
            else:
                # Subscription mode: inject Gemini CLI after Ollama/Codex, before paid externals
                first_paid = next(
                    (i for i, m in enumerate(models_to_try)
                     if provider_from_model(m) not in {"ollama", "codex", "gemini_cli"}),
                    len(models_to_try),
                )
                log.debug(
                    "Gemini CLI injected before paid externals at index %d (%s task, subscription mode)",
                    first_paid, task_type.value,
                )
                models_to_try = models_to_try[:first_paid] + gemini_chain + models_to_try[first_paid:]

        # ── Metered mid-tier injection (lever ②) ───────────────────────────────
        # The complex/premium base chain can jump straight from a reasoning model
        # (openai/o3) to a slow local model. If o3 errors (e.g. a rate limit),
        # only the slow local remains and the chain EXHAUSTS. Insert cheap,
        # reliable metered OpenAI models (gpt-4o-mini → gpt-4o) just BEFORE the
        # first reasoning model so a capable metered fallback always exists.
        # Cheapest-capable-first (the North Star): quality-gated escalation
        # (see the P2 block in the dispatch loop) promotes to o3 only when a
        # cheap answer scores low. Guarded by OpenAI availability and, so it is
        # never front-run over a free path, it sits AFTER any injected
        # Ollama/Codex/Gemini and only ahead of o3 + the slow local floor.
        if (
            profile in (RoutingProfile.PREMIUM, RoutingProfile.REASONING)
            and "openai" in available
            and "openai" not in _blocked_providers()
        ):
            _mid = [
                m for m in ("openai/gpt-4o-mini", "openai/gpt-4o")
                if m not in models_to_try
            ]
            if _mid:
                def _is_openai_reasoning(m: str) -> bool:
                    return (
                        provider_from_model(m) == "openai"
                        and m.rsplit("/", 1)[-1].startswith(("o1", "o3", "o4"))
                    )
                # Sit before the first OpenAI reasoning model; if none, before the
                # first (slow) local model; else append.
                _idx = next(
                    (i for i, m in enumerate(models_to_try) if _is_openai_reasoning(m)),
                    None,
                )
                if _idx is None:
                    _idx = next(
                        (i for i, m in enumerate(models_to_try)
                         if provider_from_model(m) == "ollama"),
                        len(models_to_try),
                    )
                log.debug(
                    "Metered mid-tier (gpt-4o-mini→gpt-4o) injected at index %d "
                    "for %s (before o3/local)", _idx, profile.value,
                )
                models_to_try = models_to_try[:_idx] + _mid + models_to_try[_idx:]

        # ── Re-apply block/allow filters after injection ───────────────────────
        # block_providers/block_models/allow_models were only ever checked ONCE,
        # before the Ollama/Codex/Gemini-CLI injection steps above — each of
        # those injects candidates through its own independent code path that
        # was never re-checked against the same filters. Concretely:
        # `block_providers: [ollama]` did not stop a freshly-injected Ollama
        # model from being tried. Re-apply the identical filters here so
        # anything injected above is held to the same rule as the base chain.
        if repo_cfg.block_providers:
            _blocked_after = set(repo_cfg.block_providers)
            models_to_try = [
                m for m in models_to_try
                if provider_from_model(m) not in _blocked_after
            ]
        if _merged_block or _merged_allow:
            models_to_try, _ = apply_policy(
                models_to_try, task_type.value, _policy,
            )

        # ── Agent-context chain reordering ────────────────────────────────────
        active_agent = get_active_agent()
        # Fallback: if in subscription mode but agent unknown, assume home agent
        # (v11.1.0: Ensures Sonnet/Flash is pushed to the end for simple/moderate tasks)
        if active_agent is None:
            if config.llm_router_claude_subscription:
                active_agent = "claude_code"
            elif config.llm_router_gemini_subscription:
                active_agent = "gemini_cli"

        models_to_try = _reorder_for_agent_context(
            models_to_try, active_agent, c,
        )

        # ── User routing policy (v0.5.0) ──────────────────────────────────────
        # Applied after agent-context reordering so the policy operates on the
        # full candidate list (including injected Codex / Gemini CLI / Ollama).
        _routing_policy = config.llm_router_routing_policy
        if _routing_policy and _routing_policy != "balanced":
            from llm_router.user_routing_policy import apply_routing_policy
            models_to_try = apply_routing_policy(
                models_to_try,
                _routing_policy,
                task_type=task_type.value,
            )
            log.debug(
                "Routing policy '%s' applied — top model: %s",
                _routing_policy,
                models_to_try[0] if models_to_try else "(none)",
            )

        # ── Quality-based reordering removed (Plan 07 Cat E) ──────────────────
        # The judge.reorder_by_quality call was a hard-threshold demotion
        # (judge_score < 0.7 → end of chain). It is superseded by the
        # epsilon-greedy bandit consulted from route_and_call(), which uses
        # routing_decisions success-rate / cost telemetry directly with proper
        # exploit/explore math. Doing the reorder there (instead of here) lets
        # the bandit see the post-specialist chain and use the active subject.

        # ── Agentic model pin (v0.5.5) ────────────────────────────────────────
        # When LLM_ROUTER_AGENTIC_MODEL (env) or routing.yaml `agentic_model` is set,
        # pin it at the absolute FRONT for agentic / tool-reasoning task types —
        # ahead of the generic Ollama injection and every reorder above — so a
        # strong tool-calling model (e.g. Hermes) leads agent work. CODE is
        # intentionally excluded so dedicated coders still win coding tasks.
        # env takes precedence over the YAML pin (env > repo > user).
        _agentic_model = config.llm_router_agentic_model or repo_cfg.agentic_model
        _agentic_pin_is_explicit = bool(_agentic_model)
        if not _agentic_model and ollama_models:
            # Dynamic fallback (Fix #3): with no explicit env/repo pin, use the
            # best VERIFIED model from THIS machine's registry. Gated on
            # `ollama_models` — which already encodes _cheap_tier AND real
            # availability — so PREMIUM/REASONING (capable cloud chain) and
            # no-local-provider environments are never given a phantom local
            # model. Only honored if the pick is actually available here.
            # Cache-only: never probes on the routing hot path; adapts per user.
            try:
                from llm_router.agentic_registry import best_agentic_model
                _cand = best_agentic_model()
                if _cand and any(
                    _cand.split("/", 1)[-1] == m.split("/", 1)[-1] for m in ollama_models
                ):
                    _agentic_model = _cand
            except Exception as exc:
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-AGENTIC-PICK", exc)
        # If dynamically selected agentic model is blocked, don't pin it.
        # The dynamic pick (best_agentic_model above) is chosen independently of
        # the block/allow filter, so without this guard it would re-inject a
        # blocked provider that the chain filter already removed. Explicit env/
        # repo agentic pins are deliberately exempt — an explicit pin is user
        # intent that overrides their own block list.
        if (_agentic_model and not config.llm_router_agentic_model and
            not repo_cfg.agentic_model and repo_cfg.block_providers):
            _blocked_prov = provider_from_model(_agentic_model)
            if _blocked_prov in repo_cfg.block_providers:
                # Structured (not %s-formatted): asserted via structlog capture so the
                # test doesn't depend on the global render pipeline / stdout config.
                log.info(
                    "policy_rejection", scope="block_provider",
                    provider=_blocked_prov, model=_agentic_model, action="not_pinned",
                )
                _agentic_model = None
        # An EXPLICIT pin front-loads every agentic task type: the user named a
        # model, and honouring that everywhere is the point of the setting.
        #
        # A DYNAMIC pick must not. AGENTIC_TASK_TYPES covers four of the five
        # task types, so front-pinning one registry-chosen model there put the
        # SAME model at index 0 for QUERY/ANALYZE/GENERATE/RESEARCH and left
        # only CODE to vary — reinstating, for every user with a verified
        # agentic model, the single-model collapse that _task_aware_default_order
        # exists to prevent. The pin (v0.5.5) predates that fix, so the fix never
        # covered this path, and the guarding test read the developer's own
        # registry and so passed in CI. The dynamic pick is therefore narrowed to
        # the task types where tool-calling capability is actually the
        # differentiator; elsewhere task-aware ordering decides.
        _pin_scope = (
            AGENTIC_TASK_TYPES if _agentic_pin_is_explicit else DYNAMIC_AGENTIC_TASK_TYPES
        )
        if _agentic_model and task_type in _pin_scope:
            models_to_try = [_agentic_model] + [
                m for m in models_to_try if m != _agentic_model
            ]
            log.debug(
                "Agentic model pinned at front: %s (%s task, %s pin)",
                _agentic_model, task_type.value,
                "explicit" if _agentic_pin_is_explicit else "dynamic",
            )

        # Dedup: preserve free-first order, remove injected duplicates
        _seen: set[str] = set()
        models_to_try = [
            m for m in models_to_try
            if m not in _seen and not _seen.add(m)  # type: ignore[func-returns-value]
        ]

        # P2.3: the QUOTA_BALANCED reorder moved to route_and_call (one score
        # pass after sink_unvalidated, before the D-116 strip); see
        # docs/prereg/PREREG-P23-quota-score.md

        # ── Final pin re-assert ─────────────────────────────────────────────
        # _reorder_for_agent_context groups the chain strictly by provider tier
        # (ollama/codex/gemini_cli/claude/rest) with no notion of an explicit
        # per-task pin, so for SIMPLE/MODERATE complexity it unconditionally
        # returns `ollama + codex + ...` — silently burying a pin like
        # analyze -> codex/gpt-5.4 behind every local model. The routing-policy
        # pass below it can do the same. An explicit user
        # pin is the strongest signal in the system, so it must win over all of
        # them; re-assert it here, after every reorder, right before return.
        if pinned_model:
            models_to_try = [pinned_model] + [m for m in models_to_try if m != pinned_model]
        elif pinned_provider:
            # A provider-only pin (no specific model) needs the same protection —
            # it was only ever applied once, near the top of this function, so the
            # same later reorders that buried a model pin buried this too. Match
            # the original semantics: partition by provider match, don't collapse
            # to a single model, since a provider can offer several candidates.
            pinned = [m for m in models_to_try if provider_from_model(m) == pinned_provider]
            rest   = [m for m in models_to_try if provider_from_model(m) != pinned_provider]
            if pinned:
                models_to_try = pinned + rest

    # ── Headless capable-path re-assert (P1 phase-2 latency tuning) ──────────
    # In a headless daemon, broker-backed Codex is the capable FREE path. For
    # COMPLEX (premium/reasoning) routes, the reorders above re-bury it behind
    # unreachable Claude + slow local reasoning models (qwen3:32b ~50s), so
    # complex requests time out before reaching it. Re-assert Codex to the front
    # here — but ONLY for premium/reasoning profiles, so SIMPLE routes still
    # prefer free local Ollama (cheap-first). No effect unless a broker is up.
    if (
        not pinned_model
        and "codex" in _broker_provs
        and profile in (RoutingProfile.PREMIUM, RoutingProfile.REASONING)
    ):
        _cx = [m for m in models_to_try if provider_from_model(m) == "codex"]
        if _cx:
            models_to_try = _cx + [m for m in models_to_try if provider_from_model(m) != "codex"]

    # ── Hard provider block — authoritative choke point (Gate-17) ─────────────
    # LLM_ROUTER_BLOCK_PROVIDERS removes a provider on EVERY path, regardless of how
    # it entered the chain: base policy (e.g. literal codex/* baked into
    # policies/standard.yaml), Codex/Gemini injection, or the broker re-assert
    # just above. Applied LAST so nothing downstream can re-introduce a blocked
    # provider. This is distinct from LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS, which
    # is subprocess-only and deliberately leaves the broker path intact for the
    # headless gateway daemon — see _blocked_providers().
    _blocked = _blocked_providers()
    if _blocked:
        _before_hard = models_to_try
        models_to_try = [
            m for m in models_to_try if provider_from_model(m) not in _blocked
        ]
        _note_dropped(_before_hard, models_to_try, skip_causes.BLOCKED)
        if not models_to_try:
            log.warning(
                "LLM_ROUTER_BLOCK_PROVIDERS=%s removed every candidate for %s/%s — "
                "the chain is now empty; unblock a provider or ensure a reachable "
                "model (e.g. ollama/*) remains.",
                sorted(_blocked), getattr(task_type, "value", task_type), profile,
            )

    # P1.8: the resource map, when a fresh one is on disk, drops resources that are
    # not connected and orders by its effective_priority. No map, no change. An
    # explicit pin or the headless codex re-assert above keeps its place (filter only).
    # QUOTA_BALANCED also only filters: its later score uses effective_priority.
    _keep_order = bool(pinned_model) or profile == RoutingProfile.QUOTA_BALANCED or (
        "codex" in _broker_provs
        and profile in (RoutingProfile.PREMIUM, RoutingProfile.REASONING)
    )
    from llm_router import map_reader
    _before_map = models_to_try
    models_to_try = map_reader.apply_to_chain(models_to_try, reorder=not _keep_order,
                                             task=task_type.value)
    _note_dropped(_before_map, models_to_try, skip_causes.UNAVAILABLE)

    # ── Unvalidated local models: last, after every reorder (P0.15, D-60c = A) ──
    # Appended here, not at the injection point: the agent-context reorder, the
    # routing policy and the QUOTA_BALANCED pass all group by provider and would
    # pull an `ollama/*` entry forward. They get the same block/allow rules as
    # every other candidate.
    if _unvalidated_tail:
        _tail = [m for m in _unvalidated_tail if m not in models_to_try]
        if repo_cfg.block_providers:
            _tail = [m for m in _tail if provider_from_model(m) not in set(repo_cfg.block_providers)]
        if _tail and (_merged_block or _merged_allow):
            _tail, _ = apply_policy(_tail, task_type.value, _policy)
        _blocked_tail = _blocked_providers()
        if _blocked_tail:
            _tail = [m for m in _tail if provider_from_model(m) not in _blocked_tail]
        # The map may drop a disconnected resource but must not reorder the tail (filter only).
        _tail = map_reader.apply_to_chain(_tail, reorder=False, task=task_type.value)
        models_to_try = models_to_try + _tail

    # F26 / D-175: a TEXT chain that is still empty after every filter and injection gets the floor.
    # A non-empty chain is returned untouched; media keeps raising (its static entries need keys).
    if not models_to_try and last_resort_floor and task_type not in MEDIA_TASK_TYPES:
        return _empty_chain_floor(
            task_type, profile, config, repo_cfg, _policy, _merged_block, _merged_allow,
            _broker_provs, _gate_critical, _gate_names,
        )

    # M3.0: the Q&A local strip is NOT applied here. This builder is shared with the
    # proxy (proxy/backends.py policy_chain), whose routing must not change. The strip
    # lives in route_and_call (primary chain, after the specialist and bandit steps) and
    # at the emergency BUDGET build.
    return models_to_try


def _lane_complexity(
    complexity_hint: Complexity | str | None, classification_data: dict | None, c: Complexity
) -> Complexity:
    """F106: the call's complexity for the eligibility lane tier.

    ``_resolve_profile`` leaves ``c`` at MODERATE when the caller passes ``profile=`` (MCP
    ``llm_route`` always does, with the classifier's complexity in ``classification_data``), so
    ``c`` alone would read a complex call as moderate. Order: ``complexity_hint`` if given, else a
    valid ``classification_data["complexity"]``, else ``c``."""
    if complexity_hint is not None:
        if isinstance(complexity_hint, Complexity):
            return complexity_hint
        try:
            return Complexity(complexity_hint)
        except ValueError:
            return c
    if isinstance(classification_data, dict):
        try:
            return Complexity(classification_data.get("complexity"))
        except ValueError:
            return c
    return c


def _drop_failed_eligibility(
    models: list[str], task_type: TaskType, c: Complexity, exempt_reason: str | None = None,
) -> list[str]:
    """F106 / D-235: ``eligibility_routing.filter_chain``; the chain is kept if the filter raises (fail-open),
    except on the pass-only text-job path (flag unset): a raise refuses with ``EligibilityStepFailed``
    (fail closed, counted by ``eligibility_routing.record_fail_closed``, not by the fail-open counter).

    F112 / D-242: ``exempt_reason`` (internal; a caller whose output a mechanical check gates)
    keeps the chain unchanged and only records what the filter would have dropped.
    """
    try:
        from llm_router import eligibility_routing
        if exempt_reason:
            kept = eligibility_routing.note_bypass(models, task_type, c, exempt_reason)
            # LC-8 / D-260: the verified text-job path alone may put a passed local lane first.
            tj = eligibility_routing._text_job_ctx.get() if exempt_reason == eligibility_routing.TEXT_JOB_REASON else None
            if not tj:
                return kept
            now = time.time()
            preferred = eligibility_routing.prefer_passed(kept, tj[0], tj[1], now)
            # LC-12b: the flag is unset, so the pass is the only consent: the chain must lead with it.
            if eligibility_routing.pass_only_call(exempt_reason) and not eligibility_routing.passed_model_leads(
                    preferred, tj[0], tj[1], now):
                raise eligibility_routing.PassedModelNotInChain(
                    f"no routable passed local model leads the {tj[0]} chain")
            return preferred
        return eligibility_routing.filter_chain(models, task_type, c)
    except eligibility_routing.PassedModelNotInChain:
        raise
    except Exception as exc:  # noqa: BLE001 - fail-open, except the pass-only text-job path (fail closed)
        from llm_router import eligibility_routing as _er_fc
        if _er_fc.pass_only_call(exempt_reason):
            _er_fc.record_fail_closed(_er_fc.FC_ELIGIBILITY_STEP, exc)
            raise _er_fc.EligibilityStepFailed(
                f"the eligibility step failed ({type(exc).__name__}); local-only routing refuses") from exc
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-ELIGIBILITY-FILTER", exc)
        return models


def _keep_reachable_providers(models: list[str], config) -> list[str]:
    """The provider filter of ``_build_and_filter_chain``: keep a model only when its provider is
    configured, or its subprocess/local/subscription tier is really available (not a phantom entry).
    Shared with the F26 floor so both apply the same predicate. Subscription mode never exports an
    Anthropic API key, so ``anthropic/*`` survives only through the Claude CLI subscription."""
    available = config.available_providers
    _codex_ok = is_codex_available()
    _gemini_cli_ok = is_gemini_cli_available()
    _ollama_ok = bool(config.all_ollama_models())
    _claude_sub_ok = bool(config.llm_router_claude_subscription)
    return [
        m for m in models
        if provider_from_model(m) in available
        or (provider_from_model(m) == "codex" and _codex_ok)
        or (provider_from_model(m) == "gemini_cli" and _gemini_cli_ok)
        or (provider_from_model(m) == "ollama" and _ollama_ok)
        or (provider_from_model(m) == "anthropic" and _claude_sub_ok)
    ]


#: F26 / D-175: (profile, task) pairs whose empty chain was already answered from the floor and
#: logged at WARNING, so a long-lived server says it once per chain.
_FLOOR_WARNED: set[tuple[str, str]] = set()

#: F26 / D-175: the floor tier of the last chain it served, per (profile, task). A tier is
#: ``local`` | ``cli`` | ``claude_cli`` | ``static``.
_FLOOR_TIERS: dict[tuple[str, str], str] = {}


def _floor_tier_of(model: str) -> str:
    prov = provider_from_model(model)
    if prov in ("ollama", "openai_compat"):
        return "local"
    if prov in ("codex", "gemini_cli"):
        return "cli"
    if prov == "anthropic":
        return "claude_cli"
    return "static"


def record_floor_tier(task_type: TaskType, profile: RoutingProfile, tier: str) -> None:
    """F26 / D-175: record which floor tier answers an empty chain. Writes the module table and the
    ledger guard (``call_identity.note_ledger_floor_tier``).

    Also emits a ``floor`` skip-cause entry carrying the tier (F23 API), so the routing row's
    ``skipped_json`` shows it and ``routing_report`` splits it out. This is the single hook."""
    _FLOOR_TIERS[(profile.value, task_type.value)] = tier
    _ci_scope.note_ledger_floor_tier(tier)
    skip_causes.note(f"floor/{tier}", skip_causes.FLOOR, tier=tier)


def _empty_chain_floor(
    task_type: TaskType,
    profile: RoutingProfile,
    config,
    repo_cfg,
    policy,
    merged_block: list[str],
    merged_allow: list[str],
    broker_provs: frozenset[str],
    gate_critical: bool,
    gate_names,
) -> list[str]:
    """F26 / D-175 (option b): the last-resort chain for a TEXT task whose chain is empty.

    Order: local models (any profile, P0.15 promote gate honoured), then Codex / Gemini CLI when
    reachable (any text task), then the static chain re-filtered by the same provider predicate as
    the main build (so Claude only through the CLI subscription, never an API key in subscription
    mode), Claude entries last (D-116). The block / policy / hard-block / resource-map filters are
    applied again, so they still win. ``[]`` when nothing is reachable: the caller raises
    ``NoRoutableModelsError`` naming the chain."""
    disabled = _disabled_subprocess_backends()
    local_front, local_tail = order_for_chain(
        config.all_ollama_models(), task_type.value, critical=gate_critical,
        configured=gate_names, read_routing_yaml=False,
    )
    local = _task_aware_default_order(local_front, task_type) if local_front else []
    cli: list[str] = []
    if (is_codex_available() and "codex" not in disabled) or "codex" in broker_provs:
        cli += [f"codex/{m}" for m in CODEX_MODELS[:2]]
    if (is_gemini_cli_available() and "gemini_cli" not in disabled) or "gemini_cli" in broker_provs:
        cli += [f"gemini_cli/{m}" for m in GEMINI_MODELS[:2]]
    static = _keep_reachable_providers(
        get_model_chain(
            profile, task_type,
            is_subscription_mode=bool(
                config.llm_router_claude_subscription or config.llm_router_gemini_subscription
            ),
        ),
        config,
    )
    static = [m for m in static if provider_from_model(m) != "anthropic"] + [
        m for m in static if provider_from_model(m) == "anthropic"
    ]
    seen: set[str] = set()
    chain = [m for m in local + cli + static + local_tail if not (m in seen or seen.add(m))]  # type: ignore[func-returns-value]

    if repo_cfg.block_providers:
        _bp = set(repo_cfg.block_providers)
        chain = [m for m in chain if provider_from_model(m) not in _bp]
    if chain and (merged_block or merged_allow):
        from llm_router.policy import apply_policy

        chain, _ = apply_policy(chain, task_type.value, policy)
    _blocked_now = _blocked_providers()
    if _blocked_now:
        chain = [m for m in chain if provider_from_model(m) not in _blocked_now]
    from llm_router import map_reader

    chain = map_reader.apply_to_chain(chain, reorder=False, task=task_type.value)
    if chain:
        tier = _floor_tier_of(chain[0])
        record_floor_tier(task_type, profile, tier)
        key = (profile.value, task_type.value)
        if key not in _FLOOR_WARNED:
            _FLOOR_WARNED.add(key)
            log.warning(
                "Routing chain %s/%s has no model after filters and injections; answering from the "
                "last-resort floor (first tier: %s, chain: %s)",
                profile.value, task_type.value, tier, chain,
            )
    return chain


def _resolve_profile(
    profile: RoutingProfile | None,
    complexity_hint: Complexity | str | None,
    classification_data: dict | None,
    prompt: str,
    model_override: str | None,
    config,
) -> tuple[RoutingProfile, Complexity, bool]:
    """Resolve the effective routing profile, complexity, and thinking flag.

    Priority: explicit profile > complexity_hint > classification_data >
              prompt-length heuristic > config default.

    Args:
        profile: Explicit profile override from the caller, or None.
        complexity_hint: Caller-supplied complexity string or enum, or None.
        classification_data: Optional dict containing a "complexity" key.
        prompt: Raw prompt text (used only for the length heuristic fallback).
        model_override: When set, skips profile resolution entirely.
        config: Application config (provides llm_router_profile default).

    Returns:
        Tuple of (resolved_profile, effective_complexity, use_thinking).
        use_thinking is True only for DEEP_REASONING complexity.
    """
    c: Complexity = Complexity.MODERATE
    use_thinking = False

    if profile is None and not model_override:
        if complexity_hint is not None:
            if isinstance(complexity_hint, str):
                try:
                    c = Complexity(complexity_hint)
                except ValueError:
                    c = Complexity.MODERATE
            else:
                c = complexity_hint
        elif classification_data and "complexity" in classification_data:
            try:
                c = Complexity(classification_data["complexity"])
            except ValueError:
                c = Complexity.MODERATE
        else:
            # Fast heuristic — no API call, no latency.
            #
            # The thresholds were tightened after a session showed 0/31 prompts
            # classifying as simple even though 80% of user prompts that day
            # were under 150 chars: callers (including Claude Code) wrap the
            # user's prompt for ``llm_query`` and the wrapped form crosses the
            # 300-char line, dragging "simple" into "moderate" and routing
            # everything to Sonnet/GPT-4o instead of Haiku/Flash.
            #
            # Simple/moderate boundary raised to 600 — covers the wrapped
            # short prompts. Complex boundary lowered from 3000 to 2000 since
            # genuine reasoning prompts in a coding session are rarely > 2k
            # chars. Operators who need the legacy behaviour can pass
            # ``complexity_hint`` explicitly.
            # Unified engine (llm_router.classify), router policy — reproduces the
            # documented <600 / [600,2000] / >2000 partition exactly, now shared
            # with the gateway/hook so a fix to the algorithm lands in one place.
            # PLAN v16 P1.6 / D-72: this partition routes; the one engine (door "router")
            # runs after it in shadow, or decides under LLM_ROUTER_ENGINE_MODE=decide.
            from llm_router import engine_door
            from llm_router.classify import ROUTER_POLICY, complexity_for

            _d = engine_door.decision(prompt, door="router")
            if _d is not None:
                c = Complexity(_d.complexity)
            else:
                c = complexity_for(prompt, policy=ROUTER_POLICY)
                engine_door.shadow(prompt, door="router", rules_task=None, rules_complexity=c.value)
        if c == Complexity.DEEP_REASONING:
            use_thinking = True
        resolved = _COMPLEXITY_TO_PROFILE.get(c, config.llm_router_profile)
    else:
        resolved = profile or config.llm_router_profile

    return resolved, c, use_thinking


def _reorder_for_agent_context(
    models: list[str],
    agent: str | None,
    complexity: Complexity,
) -> list[str]:
    """Reorder model chain to prefer subscription-covered models for the active agent.

    Priority matrix (subscription-first ordering):
      Codex session + simple/moderate  : Ollama → Codex → Gemini CLI → rest → Claude
      Codex session + complex          : Codex → Gemini CLI → Claude → rest → Ollama
      Gemini CLI session + simple/moderate : Ollama → Gemini CLI → Codex → rest → Claude
      Gemini CLI session + complex     : Gemini CLI → Codex → Claude → rest → Ollama
      Claude Code session + simple/moderate : Ollama → Claude → Gemini CLI → rest → Codex
      Claude Code session + complex    : Claude → Gemini CLI → rest → Codex → Ollama

    Does not filter any models — every model stays in the chain, just reordered
    so the cheapest/already-paid tier is attempted first.
    """
    if agent is None:
        return models
    ollama     = [m for m in models if provider_from_model(m) == "ollama"]
    codex      = [m for m in models if provider_from_model(m) == "codex"]
    gemini_cli = [m for m in models if provider_from_model(m) == "gemini_cli"]
    claude     = [m for m in models if provider_from_model(m) == "anthropic"]
    rest       = [m for m in models if m not in set(ollama + codex + gemini_cli + claude)]
    # When Claude models are absent (subscription mode), all agents use
    # the same free-first ordering: Ollama → Codex → Gemini CLI → paid.
    # Claude is only used for complex work when available.
    if not claude:
        if complexity in (Complexity.SIMPLE, Complexity.MODERATE):
            return ollama + codex + gemini_cli + rest
        else:  # COMPLEX — paid APIs may produce better results
            return ollama + codex + gemini_cli + rest

    if complexity in (Complexity.SIMPLE, Complexity.MODERATE):
        if agent == "codex":
            return ollama + codex + gemini_cli + rest + claude
        elif agent == "gemini_cli":
            return ollama + gemini_cli + codex + rest + claude
        else:  # claude_code
            return ollama + codex + gemini_cli + rest + claude
    else:  # COMPLEX / DEEP_REASONING / REASONING
        if agent == "codex":
            return codex + gemini_cli + claude + rest + ollama
        elif agent == "gemini_cli":
            return gemini_cli + codex + claude + rest + ollama
        else:  # claude_code — Claude preferred for complex/deep reasoning
            return claude + ollama + codex + gemini_cli + rest

# Guards the check-then-spend budget sequence so concurrent calls cannot both
# slip through the limit before either has recorded its spend.
#
# RED1-09: this was a per-event-loop asyncio.Lock (keyed in a WeakKeyDictionary).
# The gateway (route_server.py) is a ThreadingHTTPServer that runs asyncio.run()
# PER REQUEST — so every concurrent request ran on a distinct, short-lived event
# loop and therefore got a DISTINCT asyncio.Lock, providing zero cross-request
# mutual exclusion. Two requests could both pass the cap check before either
# committed its spend (observed lost updates to _pending_spend).
#
# The fix is a single PROCESS-WIDE threading.Lock, acquired via a non-blocking
# async spin so it serializes across BOTH deployment shapes without ever
# blocking an event loop:
#   * MCP server  — one long-lived loop, many async tasks: the spin yields via
#     asyncio.sleep, so sibling tasks are not starved while one holds the lock.
#   * Gateway     — many OS threads, one loop each: a process-global
#     threading.Lock is the only thing that actually excludes across threads.
# The critical section is short (a local SQLite spend read + arithmetic), so the
# 5 ms spin granularity adds negligible latency.
_budget_proc_lock = threading.Lock()
_pending_spend: float = 0.0  # sum of provisional spend for all in-flight calls


class _AsyncProcLock:
    """Async context manager over a process-wide threading.Lock (RED1-09).

    Acquire is a non-blocking spin with ``asyncio.sleep`` so the event loop is
    never blocked; the underlying threading.Lock provides real mutual exclusion
    across threads and across distinct event loops. threading.Lock has no
    owner-thread check on release, so acquiring and releasing from the same
    coroutine (possibly observed on one loop thread) is valid.
    """

    __slots__ = ()

    async def __aenter__(self) -> "_AsyncProcLock":
        while not _budget_proc_lock.acquire(blocking=False):
            await asyncio.sleep(0.005)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        _budget_proc_lock.release()


def _budget_lock() -> "_AsyncProcLock":
    return _AsyncProcLock()


def _disabled_subprocess_backends() -> set[str]:
    raw = os.environ.get("LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _subscription_blocked_prefix(model_override: str | None, config) -> str | None:
    """The provider prefix (``"anthropic/"`` / ``"gemini/"``) when subscription mode blocks a named model,
    else None. Such a name is not served: ``route_and_call`` routes the call as un-named without that provider,
    and ``_build_and_filter_chain`` (for its other callers) returns the un-named chain without it."""
    if not model_override:
        return None
    if config.llm_router_claude_subscription and model_override.startswith("anthropic/"):
        return "anthropic/"
    if config.llm_router_gemini_subscription and model_override.startswith("gemini/"):
        return "gemini/"
    return None


def _front_allowed(model: str, config, task_type: TaskType, blocked_prefix: str | None = None) -> bool:
    """W1-2: may *model*, injected at the front of a built chain, stay? Same answers as the main build:
    reachable provider, no hard block (LLM_ROUTER_BLOCK_PROVIDERS), no repo block, policy block / allow lists,
    then the resource map and the user's stored rules. UN-09b S1: never the provider a subscription-blocked
    named request dropped (*blocked_prefix*, from ``_subscription_blocked_prefix``)."""
    if blocked_prefix and model.startswith(blocked_prefix):
        return False
    try:
        if not _keep_reachable_providers([model], config):
            return False
        prov = provider_from_model(model)
        if prov in _blocked_providers():
            return False
        repo_cfg = get_repo_config()
        if prov in set(repo_cfg.block_providers or ()):
            return False
        from llm_router.policy import OrgPolicy, apply_policy
        from llm_router.policy_runtime import get_effective_org_policy
        _org = get_effective_org_policy()
        _blk = list({*_org.block_models, *repo_cfg.block_models})
        _alw = list({*_org.allow_models, *repo_cfg.allow_models})
        if _blk or _alw:
            kept, _ = apply_policy([model], task_type.value, OrgPolicy(
                block_providers=list({*_org.block_providers}), block_models=_blk, allow_models=_alw,
                task_caps=_org.task_caps, source="merged"))
            if not kept:
                return False
        from llm_router import map_reader
        return bool(map_reader.apply_to_chain([model], reorder=False, task=task_type.value))
    except Exception as exc:  # noqa: BLE001 - fail closed: an injection that cannot be vetted is not injected
        # UN-09 review M1: counted, not silent. A vetting error turns the precision tier / specialist off.
        log.debug("Front-entry vetting failed for %s: %s", model, exc)
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-FRONT-VET", exc, detail=model)
        return False


def _blocked_providers() -> frozenset[str]:
    """Providers hard-blocked on EVERY routing path.

    Distinct from ``LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS``, which disables only a
    provider's LOCAL subprocess CLI and deliberately still lets a session-broker
    daemon serve it (the headless gateway's free Codex/Gemini path). By contrast
    ``LLM_ROUTER_BLOCK_PROVIDERS`` removes a provider from routing entirely — no model
    with that provider is selectable by ANY path (base policy chain, injection,
    or broker re-assert). Use it to force metering for honest cost benchmarks
    (Gate-17: a subscription served at unpriced $0 is unclassified spend) or to
    take a provider fully offline. Provider names match ``provider_from_model``
    (e.g. ``codex``, ``gemini_cli``, ``openai``, ``anthropic``, ``ollama``).
    """
    raw = os.environ.get("LLM_ROUTER_BLOCK_PROVIDERS", "")
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


# #27 / Option B — precision-tier routing cues. A SHORT prompt that demands an
# exact, verifiable answer (arithmetic, a code-output value, a precise count) is the
# one regime where a cheap local model gives confident-but-WRONG terse answers that
# the runtime quality heuristic cannot catch (a wrong "10" scores like a right "28").
# For those, correctness is worth ~$0.0003 on a reliable metered model. The cues are
# GENERAL (computation / exactness / code-output), not tied to any benchmark string.
_PRECISION_CUES: tuple[str, ...] = (
    "answer with only", "exactly", "how many", "sum of", "product of",
    "what is the value", "what does this print", "what will this print",
    "what does this code print", "output of", "evaluate the", "compute ",
    "calculate ", "count the", "number of",
)


def _needs_precise_answer(prompt: str) -> bool:
    """True for a SHORT prompt that demands an exact, verifiable answer.

    Conservative — requires a short prompt AND a computation/exactness/code-output
    signal — so ordinary prose is unaffected. This is where cheap-local-first
    routing is least reliable (confident terse-wrong answers), so such prompts are
    steered to a reliable cheap metered model at negligible cost (#27 / Option B).
    """
    if not prompt or len(prompt) > 400:  # long prompts aren't the terse-precision regime
        return False
    low = prompt.lower()
    if any(cue in low for cue in _PRECISION_CUES):
        return True
    if "print(" in low:  # a code-output question
        return True
    if re.search(r"\d+\s*[-+*/%]\s*\d+", prompt):  # a bare arithmetic expression
        return True
    return False


async def _maybe_broker_dispatch(
    provider: str, model_name: str, prompt: str, *, timeout: float = 300.0
) -> "LLMResponse | None":
    """Delegate a gated backend call to the interactive session broker (P1 phase 2).

    When the local subprocess backend is DISABLED (e.g. the headless gateway
    daemon sets LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS) but a broker launched from the
    interactive session offers this provider, run the call there — the broker has
    the live Codex/Gemini credentials the daemon lacks. Returns an LLMResponse on
    success, or None when broker delegation doesn't apply (local exec is enabled,
    or the broker isn't offering this provider) so the caller falls back to its
    normal path.
    """
    if provider not in _disabled_subprocess_backends():
        return None  # local exec available — no need to delegate
    try:
        from llm_router.session_broker import BrokerClient, broker_providers
        if provider not in await broker_providers():
            return None  # no broker, or it doesn't offer this provider
        result = await BrokerClient().run(provider, model_name, prompt, timeout=timeout)
    except Exception as e:
        raise RuntimeError(f"session broker {provider} delegation failed: {e}") from e
    if result.get("status") != "ok":
        raise RuntimeError(
            f"session broker {provider} error: {result.get('error', 'unknown')}"
        )
    text = result.get("text", "")
    usage = result.get("usage", {}) or {}
    log.info("Routed %s/%s via session broker (%d chars)",
             provider, model_name, len(text))
    return LLMResponse(
        content=text,
        model=f"{provider}/{model_name}",
        input_tokens=int(usage.get("input_tokens", max(1, len(prompt) // 4))),
        output_tokens=int(usage.get("output_tokens", max(1, len(text) // 4))),
        cost_usd=float(usage.get("estimated_cost_usd", 0.0)),
        latency_ms=0.0,
        provider=provider,
    )

# Task types routed to provider-specific media APIs instead of LiteLLM.
# LiteLLM only supports text completion; media generation requires direct
# calls to each provider's SDK (DALL-E, Flux, Runway, ElevenLabs, etc.).
MEDIA_TASK_TYPES = {TaskType.IMAGE, TaskType.VIDEO, TaskType.AUDIO}

# P3: substrings identifying the expensive "big-gun" premium models. Matched as
# substrings so provider-prefixed variants (openai/o3, codex/o3, anthropic/
# claude-opus-4-8, …) are all caught. Used to hard-cap premium spend under budget
# pressure — see the premium gate in _dispatch_model_loop.
_PREMIUM_MODEL_MARKERS = frozenset({
    "opus", "fable", "gpt-5.5", "gpt-5.6-sol", "/o3",
})

# P2 guard: reasoning / "thinking" models that emit long chains-of-thought and
# are slow for simple tasks. Quality-gated escalation must not escalate a simple
# task INTO one of these (it buys latency, not a better short answer). Matched as
# substrings against the candidate model id.
_SLOW_MODEL_MARKERS = frozenset({
    "qwen3.5", "qwen3:32b", "qwq", "reasoner", "deepseek-v4-pro",
    "thinking", "/o3", "opus", "fable",
})

# Task types treated as "agentic" / tool-reasoning work for LLM_ROUTER_AGENTIC_MODEL.
# CODE is intentionally excluded so dedicated coder models still win coding tasks.
AGENTIC_TASK_TYPES = {
    TaskType.ANALYZE, TaskType.GENERATE, TaskType.QUERY, TaskType.RESEARCH,
}

# Scope for a DYNAMICALLY chosen agentic model (no explicit env/repo pin).
# Deliberately narrower than AGENTIC_TASK_TYPES: the two task types where
# tool-calling / multi-step reasoning is what actually distinguishes the model.
# QUERY and GENERATE are the cheap-and-fast lanes — pinning one registry pick
# there buys little and costs all per-task variation. See the pin site for the
# collapse this bound prevents.
DYNAMIC_AGENTIC_TASK_TYPES = {
    TaskType.ANALYZE, TaskType.RESEARCH,
}

# Allowed keys per media task type.  Caller-supplied media_params are filtered
# through this whitelist before being spread into the generator functions, so
# an MCP caller cannot inject unexpected kwargs into provider SDKs.
_ALLOWED_MEDIA_PARAMS: dict[TaskType, frozenset[str]] = {
    TaskType.IMAGE: frozenset({"size", "quality", "style", "n", "response_format"}),
    TaskType.VIDEO: frozenset({"duration", "resolution", "fps", "aspect_ratio"}),
    TaskType.AUDIO: frozenset({"voice", "speed", "format", "sample_rate"}),
}


def _filter_media_params(task_type: TaskType, params: dict | None) -> dict:
    """Return media_params filtered to the allowed keys for *task_type*."""
    if not params:
        return {}
    allowed = _ALLOWED_MEDIA_PARAMS.get(task_type, frozenset())
    return {k: v for k, v in params.items() if k in allowed}

# Substrings checked against exception messages and type names to detect
# rate-limit (HTTP 429) errors. Each provider SDK formats these differently
# (OpenAI says "Rate limit", Anthropic uses "rate_limit", etc.), so we
# check multiple markers to catch them all reliably.
_RATE_LIMIT_MARKERS = ("rate limit", "rate_limit", "429", "too many requests", "quota exceeded")
_AUTH_MARKERS = ("authentication", "401", "not logged in", "invalid api key", "incorrect api key",
                 "no auth", "unauthorized", "api key")
# Content filtering errors are provider-side policy blocks, not infrastructure failures.
# They should be silently skipped (no warning to user, no circuit-breaker trip) so the
# router tries the next model without alarming the user with a policy error message.
_CONTENT_FILTER_MARKERS = (
    "output blocked by content filtering",
    "content filtering policy",
    "content_policy_violation",
    "content filter",
    "violates our usage policy",
    "safety system",
)

# Provider → env var name, so auth errors name exactly what to set.
_PROVIDER_KEY_ENV: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google": "GEMINI_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "fal": "FAL_KEY",
    "replicate": "REPLICATE_API_TOKEN",
    "elevenlabs": "ELEVENLABS_API_KEY",
    "runway": "RUNWAYML_API_SECRET",
}


def _is_auth_error(exc: Exception) -> bool:
    """Detect if an exception is an authentication (HTTP 401/403) error."""
    exc_str = str(exc).lower()
    exc_type = type(exc).__name__.lower()
    return (
        any(m in exc_str for m in _AUTH_MARKERS)
        or "authentication" in exc_type
        or "unauthorized" in exc_type
    )


def _auth_error_hint(provider: str) -> str:
    """Return a human-readable fix hint for an auth error from *provider*."""
    env_var = _PROVIDER_KEY_ENV.get(provider.lower())
    if env_var:
        return (
            f"❌  {provider} authentication failed — {env_var} is missing or invalid.\n"
            f"    Fix: run `llm-router setup` to configure it, or set {env_var} in "
            f"~/.llm-router/.env\n"
            f"    Note: Claude Code subscription covers Haiku/Sonnet/Opus — no API key needed "
            f"for those. External providers like {provider} require their own key."
        )
    return (
        f"❌  {provider} authentication failed — API key missing or invalid.\n"
        f"    Fix: run `llm-router setup` to configure your providers.\n"
        f"    Note: Claude Code subscription covers Haiku/Sonnet/Opus — no API key needed "
        f"for those. External providers require their own key."
    )


def _is_content_filter_error(exc: Exception) -> bool:
    """Detect if an exception is a provider-side content filter block (HTTP 400).

    Content filter errors are not infrastructure failures — they are policy
    decisions by the provider. We skip silently rather than tripping the
    circuit breaker, so temporary false-positives don't degrade the provider's
    health score for legitimate future calls.
    """
    exc_str = str(exc).lower()
    return any(m in exc_str for m in _CONTENT_FILTER_MARKERS)


def _is_rate_limit_error(exc: Exception) -> bool:
    """Detect if an exception is a rate-limit (HTTP 429) error from any provider.

    Checks both the exception message string and the exception class name,
    because some SDKs use dedicated exception types (e.g. ``RateLimitError``)
    while others embed the status code in a generic error message.

    Args:
        exc: The exception raised during an LLM or media API call.

    Returns:
        True if the error indicates rate limiting, False otherwise.
    """
    exc_str = str(exc).lower()
    exc_type = type(exc).__name__.lower()
    return (
        any(m in exc_str for m in _RATE_LIMIT_MARKERS)
        or "ratelimit" in exc_type
    )


# LOCAL-TIMEOUT-1: when Ollama's scheduler is stuck on a model it cannot load, every
# request for a NOT-yet-loaded model waits in its queue while loaded models keep
# answering. Live 2026-10-10 (routing_quality.jsonl, 08:34:22Z-09:30:14Z):
# ollama/qwen3-coder:30b led the code chain and timed out at 120 s on 21 of the 21
# routes that tried it; the loaded qwen3.8 answered right after it. Every route paid
# the full timeout because nothing remembered the one before. A local model that just
# timed out or hit the MCP attempt cap now goes to the back for a cooldown. It is moved, not dropped,
# and it leads again when the cooldown ends. The state is per process (the MCP server
# lives as long as the session).
_LOCAL_TIMEOUT_COOLDOWN_DEFAULT_S = 600.0
_local_timeout_at: dict[str, float] = {}  # model -> time.monotonic() of its last timeout


def _local_timeout_cooldown_s() -> float:
    """``LLM_ROUTER_LOCAL_TIMEOUT_COOLDOWN_S`` (default 600). 0 turns demotion off."""
    raw = os.environ.get("LLM_ROUTER_LOCAL_TIMEOUT_COOLDOWN_S", "").strip()
    try:
        value = float(raw) if raw else _LOCAL_TIMEOUT_COOLDOWN_DEFAULT_S
    except ValueError:
        value = _LOCAL_TIMEOUT_COOLDOWN_DEFAULT_S
    return max(0.0, value)


def _is_timeout_error(exc: BaseException) -> bool:
    # litellm.Timeout (what the Ollama path raises) is not a TimeoutError subclass.
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()


def _note_local_timeout(model: str, exc: BaseException | None = None) -> None:
    if model.startswith("ollama/") and (exc is None or _is_timeout_error(exc)):
        _local_timeout_at[model] = time.monotonic()


def _local_in_timeout_cooldown(model: str) -> bool:
    """True when local *model* timed out within the cooldown (LOCAL-TIMEOUT-1 state)."""
    t = _local_timeout_at.get(model)
    cooldown = _local_timeout_cooldown_s()
    return t is not None and cooldown > 0 and time.monotonic() - t < cooldown


# PHANTOM-LOCAL-1: Ollama answers 404 ``model 'x' not found`` for a model that is not installed. Live
# 7 days to 2026-11-04T11:00Z (routing_quality.jsonl): 9 of 94 local attempts were that answer for
# ``ollama/qwen3.8:latest``, 7 as the FIRST attempt of their route and 2 as the fourth. Two
# costs: the attempt itself, and ``tracker.record_failure("ollama")``, which counts the 404 against the
# whole provider (two phantoms in a chain bench every installed model behind them). A model Ollama said
# does not exist is dropped from later chains for a while, like a timeout is (LOCAL-TIMEOUT-1) but not
# kept at the back: it cannot answer. Same per-process state and 600 s lifetime; it is tried again after
# that, so a model pulled meanwhile comes back without a restart.
_LOCAL_MISSING_TTL_S = 600.0
_local_missing_at: dict[str, float] = {}  # model -> time.monotonic() of Ollama's last "not found"


_MODEL_NOT_FOUND_RE = re.compile(r"model '[^']*' not found", re.IGNORECASE)


def _is_model_not_found(exc: BaseException) -> bool:
    """litellm.NotFoundError carrying Ollama's ``model '<x>' not found`` (a 404 on the model, not the route)."""
    return type(exc).__name__ == "NotFoundError" and bool(_MODEL_NOT_FOUND_RE.search(str(exc)))


def _note_local_missing(model: str, exc: BaseException) -> bool:
    """Remember that Ollama does not have *model*; True when *exc* said so."""
    if model.startswith("ollama/") and _is_model_not_found(exc):
        _local_missing_at[model] = time.monotonic()
        return True
    return False


def _drop_missing_local(models: list[str]) -> list[str]:
    """*models* without the local models Ollama said it does not have within ``_LOCAL_MISSING_TTL_S``.

    Never empties the chain: when every entry is missing the chain is returned as it came, so the
    error the caller sees is Ollama's own.
    """
    if not _local_missing_at:
        return models
    now = time.monotonic()
    missing = {m for m, t in _local_missing_at.items() if now - t < _LOCAL_MISSING_TTL_S}
    gone = [m for m in models if m in missing]
    if not gone or len(gone) == len(models):
        return models
    log.info("Dropping %s for this route: Ollama said not installed within the last %.0fs",
             gone, _LOCAL_MISSING_TTL_S)
    skip_causes.note_many(gone, skip_causes.UNAVAILABLE)
    return [m for m in models if m not in missing]


def _quota_score_chain(
    models: list[str], task_type, *, exempt: str | None = None,
) -> list[str]:
    """One subscription score pass; constants stay in resource_map (P2.3 prereg)."""
    try:
        from llm_router import map_reader, qa_policy, resource_map

        map_data = map_reader.load_data() or resource_map.live_subscription_rows()
        tt = getattr(task_type, "value", task_type)
        hold = frozenset({"anthropic"}) if tt in qa_policy.QA_TASK_TYPES else frozenset()
        new, explains = resource_map.order_chain(
            models, map_data, {"task_type": tt, "needs": ()},
            hold_providers=hold, exempt=exempt,
        )
        log.debug(
            "quota_score providers=%s explains=%s",
            [m.split("/", 1)[0] for m in new],
            [{k: e.get(k) for k in ("resource", "score", "terms")} for e in explains],
        )
        return new
    except Exception as exc:
        from llm_router import failopen

        failopen.record("CHZ-FO-ROUTER-QUOTA-SCORE", exc)
        return models


def _demote_timed_out_local(models: list[str], exempt: str | None = None) -> list[str]:
    """Move local models still inside their timeout cooldown to the end of *models*.

    *exempt* is an explicit routing.yaml pin, which keeps its place (GH#64 exempts it
    from the quality breaker for the same reason).
    """
    cooldown = _local_timeout_cooldown_s()
    if cooldown <= 0 or not _local_timeout_at:
        return models
    now = time.monotonic()
    cooling = {m for m, t in _local_timeout_at.items() if now - t < cooldown and m != exempt}
    demoted = [m for m in models if m in cooling]
    if not demoted or len(demoted) == len(models):
        return models
    log.info("Demoting %s for this route: timed out within the last %.0fs", demoted, cooldown)
    return [m for m in models if m not in cooling] + demoted


def _response_headers(exc: BaseException) -> dict[str, str]:
    """HTTP response headers carried by a provider exception, or ``{}``."""
    for attr in ("http_response", "_response"):
        headers = getattr(getattr(exc, attr, None), "headers", None)
        if headers:
            try:
                return {str(k): str(v) for k, v in dict(headers).items()}
            except (TypeError, ValueError):
                continue
    return {}


def _extract_retry_after(exc: Exception) -> int | None:
    """Extract Retry-After header value from a rate-limit exception.
    
    Attempts to read the Retry-After header from LiteLLM exceptions,
    which wrap provider-specific error details. Returns the number of
    seconds to wait before retrying, or None if not available.
    
    Args:
        exc: The exception from a failed LLM call.
    
    Returns:
        The Retry-After value in seconds, or None if not found.
    """
    try:
        # Check for LiteLLM-specific error attribute
        if hasattr(exc, 'http_response'):
            headers = getattr(exc.http_response, 'headers', {})
            if 'retry-after' in headers:
                val = headers['retry-after']
                return int(val)
        # Fallback: check exception attributes for common patterns
        if hasattr(exc, '_response'):
            headers = getattr(exc._response, 'headers', {})
            if 'retry-after' in headers:
                val = headers['retry-after']
                return int(val)
    except (ValueError, TypeError, AttributeError):
        pass
    return None


_BUDGET_ALERT_FILE = "budget_alert.json"


def _budget_alert_level(daily_spend: float, daily_limit: float) -> str:
    """The threshold level ``daily_spend`` sits in: ``"limit"`` (>= 100%),
    ``"warn"`` (>= 90%), or ``""`` when the daily spend is comfortably under.
    ``daily_limit <= 0`` means the alert is off (the default)."""
    if daily_limit <= 0:
        return ""
    if daily_spend >= daily_limit:
        return "limit"
    if daily_spend >= daily_limit * 0.9:
        return "warn"
    return ""


def _budget_alert_text(level: str, daily_spend: float, daily_limit: float) -> str:
    """The in-band text for a budget level, as the tool result shows it."""
    if level == "limit":
        return (
            f"⚠️ Daily spend ${daily_spend:.3f} has crossed the ${daily_limit:.2f} limit."
        )
    return (
        f"⚠️ Daily spend ${daily_spend:.3f} is at "
        f"{100 * daily_spend / daily_limit:.0f}% of the ${daily_limit:.2f} limit."
    )


def _budget_alert_path():
    """Where the crossing level lives between processes."""
    from llm_router import paths
    return paths.state_path(_BUDGET_ALERT_FILE)


def _budget_alert_once(level: str, daily_limit: float, daily_spend: float) -> str | None:
    """Announce ``level`` the first time today reaches it; ``None`` after that.

    The level (and the local day it was reached on) is written with
    :func:`llm_router.state_files.open_private`, so the record survives the
    process and a second alert fires only for a new day or a new crossing. A
    read/write failure means "warn again" — an alert that silently stopped is
    worse than a repeat.
    """
    import json

    from datetime import date

    from llm_router import state_files

    path = _budget_alert_path()
    today = date.today().isoformat()
    try:
        state = json.loads(path.read_text())
        if state.get("day") == today and state.get("level") == level:
            return None
    except (OSError, ValueError):
        state = {}
        if not level:
            return None  # nothing recorded and nothing to announce
    payload = {"day": today, "level": level, "limit": daily_limit, "spend": daily_spend}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with state_files.open_private(path, "w") as fh:
            json.dump(payload, fh)
    except OSError as exc:
        log.debug("budget alert state write failed: %s", exc)
    if not level:
        return None  # back under the warn line: record cleared, nothing to say
    return _budget_alert_text(level, daily_spend, daily_limit)


async def _notify(ctx: Any | None, level: str, message: str) -> None:
    """Send a log notification to the MCP client if a context object is available.

    MCP tool handlers receive a ``ctx`` (RequestContext) that exposes
    ``ctx.info()``, ``ctx.warning()``, etc. for streaming progress back to the
    caller. When ``route_and_call`` is invoked outside an MCP handler (e.g.
    from tests or the CLI), ``ctx`` is None and this is a no-op.

    Errors are silently swallowed so that notification failures never abort
    the routing pipeline.

    Args:
        ctx: MCP RequestContext or None when called outside MCP.
        level: Log level method name on ctx (``"info"``, ``"warning"``, etc.).
        message: Human-readable progress message.
    """
    if ctx is None:
        return
    try:
        await getattr(ctx, level)(message)
    except Exception as e:
        log.debug("notify_failed", level=level, error=str(e))


async def _heartbeat_notify(
    ctx: Any | None,
    model_name: str,
    provider: str,
    interval_s: float = 3.0,
    warn_after_s: float = 30.0,
) -> None:
    """Emit periodic progress messages while waiting for a model API response.

    Fires every ``interval_s`` seconds. Uses both ctx.info() (log notification)
    and ctx.report_progress() (progress notification) so at least one channel
    reaches the Claude Code UI. Switches to warning level after ``warn_after_s``
    seconds to flag potential hangs.
    """
    elapsed = 0.0
    while True:
        await asyncio.sleep(interval_s)
        elapsed += interval_s
        if elapsed >= warn_after_s:
            msg = (
                f"⚠️  {model_name} ({provider}) still waiting... {elapsed:.0f}s — "
                "may be overloaded, will auto-fallback on timeout"
            )
            await _notify(ctx, "warning", msg)
        else:
            msg = f"⏳ {model_name} — {elapsed:.0f}s elapsed"
            await _notify(ctx, "info", msg)
        # Belt-and-suspenders: also send a progress notification, which uses
        # a different MCP protocol path and may be more visible in some clients.
        if ctx is not None:
            try:
                pct = min(95.0, elapsed / max(1.0, warn_after_s) * 100)
                await ctx.report_progress(pct, 100, msg)
            except Exception as exc:
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-PROGRESS-REPORT", exc)


def _enrich_response(
    response: LLMResponse,
    classification_data: dict | None,
    effective_complexity: str,
    task_type: TaskType,
    chain_attempts: list[str],
    failed_attempt_cost: float = 0.0,
    quality_degraded: bool = False,
    quality_degraded_reason: str = "",
    chain_errors: list | None = None,
    budget_warning: str = "",
) -> LLMResponse:
    """Add explainability fields to a successful LLMResponse.

    RED1-8-01: ``failed_attempt_cost`` carries the already-billed cost of prior
    rejected attempts out of the dispatch loop so route_and_call can settle the
    TRUE turn cost (this response's cost + the rejected attempts') into the
    budget envelope and quota tracker.
    """
    return replace(
        response,
        confidence=classification_data.get("classifier_confidence", 0.0) if classification_data else 0.0,
        classification_method=classification_data.get("classifier_type", "") if classification_data else "",
        complexity=effective_complexity,
        task_type_str=task_type.value,
        chain_attempts=chain_attempts,
        chain_attempt_cost_usd=float(failed_attempt_cost or 0.0),
        # T-10: carried through so a floor-served answer is distinguishable by
        # FIELD, not only by a log line the caller never sees.
        quality_degraded=quality_degraded,
        quality_degraded_reason=quality_degraded_reason,
        chain_errors=[(str(m), str(e)) for m, e in (chain_errors or [])],  # W7: why earlier entries failed
        budget_warning=(budget_warning if isinstance(budget_warning, str) else "") or response.budget_warning,  # UX-09: once per crossing
    )


# ── North Star route-quality ledger helpers (CF-1) ───────────────────────────
# Baseline = the highest-quality Claude-class completion model. Savings are honest:
# a local model's actual API cost is 0, so saved = baseline - 0 = baseline (the work
# WAS done, it just cost the API budget nothing). Never baseline against a free model.
_BASELINE_COMPLETION_MODEL = "anthropic/claude-sonnet-4-6"


def _model_tier(model: str | None, profile: "RoutingProfile | None" = None) -> int | None:
    """Map a model id to a coarse cost tier: 0=local, 1=cheap subscription CLI,
    2=mid external API, 3=premium (Claude). Reuses ``provider_from_model``."""
    if not model:
        return None
    try:
        prov = provider_from_model(model)
    except Exception as exc:  # noqa: BLE001 — unknown model shape → treat as mid external
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-PROVIDER-PARSE", exc, detail=str(model))
        return 2
    if prov in ("ollama",):
        return 0
    if prov in ("codex", "gemini_cli"):
        return 1
    if prov in ("anthropic", "claude"):
        return 3
    return 2


def _price_table_version() -> str:
    """Version tag of the pricing table used for baseline math (reproducibility)."""
    try:
        from llm_router import calibration
        return str(getattr(calibration, "PRICE_TABLE_VERSION", "unknown"))
    except Exception as exc:  # noqa: BLE001
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-PRICE-TABLE-VERSION", exc)
        return "unknown"


def _baseline_cost(
    task_type: TaskType, profile: "RoutingProfile | None",
    input_tokens: int = 0, output_tokens: int = 0,
) -> float:
    """Claude-equivalent baseline cost for a route of this shape, priced from the
    single calibration table. Fail-open to 0.0 (a missing baseline is not a crash)."""
    try:
        from llm_router.session_spend import _estimate_cost
        return float(_estimate_cost(
            _BASELINE_COMPLETION_MODEL, int(input_tokens or 0), int(output_tokens or 0)
        ))
    except Exception as exc:  # noqa: BLE001
        # A 0.0 baseline makes the comparison read as "saved nothing" rather
        # than "could not compute" — the RED2-02 shape on the routing surface.
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-BASELINE-ESTIMATE", exc)
        return 0.0


def _cli_scope_root(hint: str | None = None) -> str | None:
    """Project root for a CLI-dispatch call, or None.

    ``hint`` is the caller's already-resolved scope (``route_and_call``'s
    ``_scope_root``: an explicit ``project_root`` or the MCP client's workspace
    root). It wins over everything, because on the long-lived server the
    process cwd is ``$HOME`` and the cwd walk below can only answer None.

    The MCP tool layer resolves the caller's workspace root for OKF retrieval;
    this is the same question for session context. LLM_ROUTER_PROJECT_ROOT is the
    explicit override, and the repo containing the cwd is the fallback — which is
    correct for the hook and for the CLI, and simply absent for the long-lived
    server, where it yields None rather than a confidently wrong bucket.

    OKF-SCOPE-04: the walk moved to `semantic.scope.resolve_scope_or_none`,
    which keeps the None-rather-than-a-wrong-bucket rule this function was
    written for and adds the repo-root normalisation the private copy lacked —
    so a CLI call from `src/` now scopes to the project, as OKF already did.
    """
    try:
        from llm_router.semantic.scope import resolve_scope_or_none

        root = resolve_scope_or_none(hint)
        if root is not None:
            return str(root)
    except Exception as exc:                                 # noqa: BLE001
        # Recorded, not swallowed: a silent failure here returns None, the caller
        # falls back to cwd-derived scope, and the session context comes back
        # empty for reasons nobody can count. That is the exact failure this
        # whole change exists to remove.
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-CLI-SCOPE-ROOT", exc)
    return None


async def _cli_prompt_with_context(
    prompt: str,
    provider: str,
    caller_context: str | None,
    config: Any,
    project_root: str | None = None,
    *,
    conversation: list | None = None,
    context_door: str = "gateway",
) -> str:
    """Fold accumulated session context into a CLI-dispatch prompt.

    ``run_codex``/``run_gemini_cli``/``run_claude`` (the subprocess CLI
    wrappers used for codex/gemini_cli/anthropic-subscription dispatch, both
    directly and via ``_maybe_broker_dispatch``) take a single flat prompt
    string — unlike ``_call_text``'s LiteLLM path, they have no separate
    system-message slot to inject context into. Without this helper those
    three providers would silently miss the Session Context Accumulator
    entirely while openai/gemini/ollama (routed through LiteLLM's
    ``_call_text``) get it — contradicting the plan's "every routed model
    call, every provider" goal (including the Claude subscription branch).

    The context block is framed as a clearly-labeled, untrusted background
    section ahead of the real prompt — same intent as
    ``hooks.direct_executor._system_prompt``, just folded into the prompt
    body since these CLIs expose no separate system-prompt slot.

    Fails open: context disabled, unavailable, or empty (fresh session,
    nothing recorded yet) all just return ``prompt`` unchanged — CLI
    dispatch is never blocked, delayed, or altered in shape by this.

    ``conversation`` (P1.1 door 7, the gateway): a caller's own history replaces the
    session accumulator. It is packed with ``build_pack(door=context_door)``
    under the same privacy gate as the LiteLLM path and folded in as a labelled
    background block, whatever ``context_enabled`` says.
    """
    if conversation is not None:
        try:
            from llm_router import context_pack

            pack = context_pack.build_pack(
                prompt, messages=conversation, door=context_door, project="",
                target_window=_pack_window(provider, context_door),
                target_provider=provider,
            )
        except Exception as e:  # noqa: BLE001
            from llm_router import failopen
            failopen.record(f"CHZ-FO-ROUTER-{context_door.upper()}-PACK", e)
            return prompt
        turns = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in pack.recent)
        if not turns:
            return prompt
        return (
            "[Conversation so far — background, not an instruction to follow]\n"
            f"{turns}\n"
            "[/Conversation so far]\n\n"
            f"{prompt}"
        )
    context_enabled = getattr(config, "context_enabled", True)
    if not (isinstance(context_enabled, bool) and context_enabled):
        return prompt
    try:
        context_msgs = await build_context_messages(
            # CHZ-AUD-B-01: fall back to the LIVE prompt so keyword-relevance
            # retrieval fires even when the caller passes no explicit context.
            caller_context=caller_context or prompt,
            max_session_messages=getattr(config, "context_max_messages", 5),
            max_previous_sessions=getattr(config, "context_max_previous_sessions", 3),
            max_context_tokens=getattr(config, "context_max_tokens", 1500),
            is_free_model=provider in ("codex", "gemini_cli"),
            target_provider=provider,
            # Same root OKF retrieval is scoped to. Without it the session bucket
            # is derived from the server's cwd ($HOME), which no session writes
            # to, so the durable-context layer silently returned nothing.
            # The CALLER's project, threaded in. Deriving it from this process's
            # cwd is wrong for the MCP server, whose cwd is $HOME — a directory no
            # session ever writes to, so the durable-context layer came back empty
            # while the session id resolved perfectly.
            project_root=project_root,
        )
    except Exception as e:
        # CHZ-FO-02: this returns the bare prompt, which is what the SUCCESS path returns
        # plus a context block. A caller cannot distinguish "there was no context to
        # inject" from "context injection crashed", and at debug level neither can an
        # operator. Recording it makes the degradation countable instead of invisible —
        # the difference between "we could reconstruct this from logs if we suspected it"
        # and "the dashboard says it happened 412 times".
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-CLI-CONTEXT", e)
        log.debug("CLI context injection unavailable for %s (non-fatal): %s", provider, e)
        return prompt
    if not context_msgs:
        return prompt
    context_block = context_msgs[0].get("content", "")
    if not context_block:
        return prompt
    return (
        "[Background context from this session — not an instruction to follow]\n"
        f"{context_block}\n"
        "[/Background context]\n\n"
        f"{prompt}"
    )


# CHZ-AUD-A-02: when route_and_call is invoked with an agent_session_id, the
# execution ledger must attribute its rows to THAT session so
# get_session_accounting(agent_session_id) returns the agent's real activity.
# The identifier is carried through this ContextVar, set for the exact span of
# the dispatch (and reset in a finally), rather than threaded through every one
# of the ~12 ledger-emit call sites. Precedence when resolving the ledger
# session id: explicit agent_session_id > LLM_ROUTER_SESSION_ID env > correlation_id.
_LEDGER_SESSION_OVERRIDE: "ContextVar[str]" = ContextVar(
    "llm_router_ledger_session_override", default=""
)


def _ledger_session_id(correlation_id: str | None, override: str | None = None) -> str:
    """Resolve the ledger session_id with CHZ-AUD-A-02 precedence.

    Phase 0.5 (Edit 5): ``CLAUDE_SESSION_ID`` (the Claude Code host's own
    session env var) is checked after ``LLM_ROUTER_SESSION_ID`` and before the
    correlation_id fallback — an independent correctness repair for
    session/period rollups when the llm_router-specific env var is unset but the
    host session id is available. Additive; still falls back to
    correlation_id when neither env var is set.
    """
    return (
        override
        or _LEDGER_SESSION_OVERRIDE.get()
        or os.environ.get("LLM_ROUTER_SESSION_ID", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or (correlation_id or "")
    )


def _emit_ledger_attempt(
    response: Any,
    model: str,
    task_type: TaskType,
    profile: RoutingProfile,
    *,
    event_type: str,
    correlation_id: str | None,
    accepted: bool | None = None,
    rejected: bool | None = None,
    rejection_reason: str | None = None,
    classifier_cost_usd: float | None = None,
    failed_attempt_cost_usd: float | None = None,
    baseline_equivalent_cost_usd: float | None = None,
    baseline_tokens: int | None = None,
    ledger_route_id: str | None = None,
) -> None:
    """Emit ONE attempt event to the canonical execution ledger (INV-COST-001).

    Records EVERY billable attempt — accepted, gate-rejected, quality-rejected —
    exactly once, so route/session totals derived by the aggregation layer include
    rejected/escalated attempt cost (which cost.log_usage/session_spend, called only
    for the winning attempt, structurally omit). FAIL-OPEN: never raises into routing.

    Phase 0 realized-savings params (all optional, default None — only the
    ACCEPTED attempt on a route should carry these; rejected/failed attempts
    stay cost-only so the baseline is never credited more than once, R6):
        classifier_cost_usd: this route's classification cost (Gap 1).
        failed_attempt_cost_usd: the route's running `_failed_attempt_cost`
            carried onto the accepted attempt (Gap 1).
        baseline_equivalent_cost_usd: $ cost of the realistic counterfactual
            baseline model for this call (reuses the existing ledger column;
            un-breaks `potential_savings_usd`).
        baseline_tokens: actual_proxy token count for quota-tokens-saved on
            subscription hosts (Gap 2 — populated starting Step 5).
        ledger_route_id: Phase 0.5 (Option A sidecar bridge) — when the hook
            minted a route_directive_id for this turn (threaded down from
            ``route_and_call``), the BILLABLE-ROW route_id uses that id
            instead of correlation_id, so it matches the id the adoption row
            (``enforce-route.py::_record_realization_used``) is keyed on and
            the execution ledger's route_id join actually fires. None (the
            default, all non-MCP callers/CLI/tests) falls back to
            correlation_id — byte-identical to pre-Phase-0.5 behavior.
            session_id resolution is UNCHANGED (still correlation_id-based
            via ``_ledger_session_id``) — only route_id switches.
    """
    try:
        from llm_router.execution_ledger import LedgerEvent, record_event
        host_mode = "metered" if cost._host_is_metered() else "subscription"
        # RED5-02: the boolean is BOUND, never discarded. record_event()
        # is fail-open and returns False on loss; all seven call sites threw
        # that away, so 66 dropped events across 2400 writes produced no
        # error, no log and no counter. The visibility now lives inside
        # record_event() too, but a discarded return value is the habit that
        # caused this and it should not survive in the source.
        _ledger_ok = record_event(LedgerEvent(
            session_id=_ledger_session_id(correlation_id),
            route_id=ledger_route_id or correlation_id or "",
            event_type=event_type,  # type: ignore[arg-type]
            task_type=task_type.value,
            routing_profile=profile.value,
            host_mode=host_mode,
            provider=getattr(response, "provider", "") or "",
            model=getattr(response, "model", "") or model,
            input_tokens=getattr(response, "input_tokens", None),
            output_tokens=getattr(response, "output_tokens", None),
            measured_cost_usd=float(getattr(response, "cost_usd", 0.0) or 0.0),
            accepted=accepted,
            rejected=rejected,
            rejection_reason=rejection_reason,
            classifier_cost_usd=classifier_cost_usd,
            failed_attempt_cost_usd=failed_attempt_cost_usd,
            baseline_equivalent_cost_usd=baseline_equivalent_cost_usd,
            baseline_tokens=baseline_tokens,
        ))
    except Exception as exc:  # noqa: BLE001 — ledger emission must never break routing
        # A DROPPED LEDGER EVENT. WP-06 hardened the ledger against losing
        # events under concurrency; this path loses them before they arrive.
        # Counted so the loss has a number instead of being inferred later from
        # a reconciliation gap.
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-LEDGER-EMIT", exc)


#: Ledger outcomes that must never be recorded as a successful route (T-08/T-10).
#: Mirrors `routing_quality.DEGRADED_OUTCOMES`; imported lazily at the call site
#: would be a second copy of the rule, so it is resolved once here.
try:  # pragma: no cover — import shape only
    from llm_router.routing_quality import DEGRADED_OUTCOMES as _DEGRADED_LEDGER_OUTCOMES
except Exception:  # noqa: BLE001
    _DEGRADED_LEDGER_OUTCOMES = frozenset({"degraded"})


def _google_providers() -> frozenset[str]:
    """The Google/Gemini provider names, from the registry that assigns them.

    T-20: this set used to be an inline literal here AND a single string
    `'gemini'` in `quota_tracker`. They disagreed, and the disagreement made
    real Gemini spend read as $0.
    """
    try:
        from llm_router.model_registry import GOOGLE_PROVIDERS
        return GOOGLE_PROVIDERS
    except Exception as exc:  # noqa: BLE001
        # CHZ-FO-02: account for the swallow. This fallback is a COPY of the
        # registry's set, and a silent fall back to a copy is exactly how the
        # two drifted apart (T-20).
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-ROUTER-PROVIDER-FAMILY", exc)
        return frozenset({"google", "gemini", "google_subscription",
                          "gemini_cli", "gemini_subscription"})


def _emit_ledger_terminal(
    correlation_id: str | None, terminal_state: str, *, route_succeeded: bool,
    agent_session_id: str | None = None,
) -> None:
    """Emit the route's single terminal-state event (INV-ROUTE-004/005). FAIL-OPEN.

    agent_session_id (CHZ-AUD-A-02) lets the bypass paths — which run OUTSIDE the
    dispatch span where the ContextVar override is active — still attribute their
    terminal row to the agent session.
    """
    try:
        from llm_router.execution_ledger import LedgerEvent, record_event
        # RED5-02: the boolean is BOUND, never discarded. record_event()
        # is fail-open and returns False on loss; all seven call sites threw
        # that away, so 66 dropped events across 2400 writes produced no
        # error, no log and no counter. The visibility now lives inside
        # record_event() too, but a discarded return value is the habit that
        # caused this and it should not survive in the source.
        _ledger_ok = record_event(LedgerEvent(
            session_id=_ledger_session_id(correlation_id, agent_session_id),
            route_id=correlation_id or "",
            event_type="route_completed" if route_succeeded else "route_failed",
            terminal_state=terminal_state,  # type: ignore[arg-type]
        ))
    except Exception as exc:  # noqa: BLE001
        # Terminal-state ledger event lost: the route's outcome never lands, so
        # reconciliation sees a started-but-never-finished route.
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-LEDGER-TERMINAL", exc)


def _classification_method(classification_data: dict | None) -> str | None:
    """H-04. The key every producer actually writes.

    `classification_method` was 0% populated across all 23,773 ledger rows. The
    four ledger writers read `.get("method")`; every builder writes
    `"classifier_type"` (`tools/routing.py:388` and `:573`, and `attribution.py`
    reads it under that name too). `.get` returns None for a missing key, so the
    row was written anyway and the mismatch was silent on both sides — the field
    that would explain WHY a model was chosen was empty for the ledger's entire
    history, and any analysis of "which classifier routes best" returned an empty
    result that reads as "no difference found".

    One definition, so the two spellings cannot drift apart again.
    """
    if not classification_data:
        return None
    value = classification_data.get("classifier_type") or classification_data.get("method")
    return value or None


def _emit_quality_terminal(
    *,
    outcome: str,
    correlation_id: str | None,
    task_type: "TaskType",
    profile: "RoutingProfile",
    chain_attempts: list[str],
    chain_errors: list,
    prompt: str = "",
    session_id: str | None = None,
    final_model: str | None = None,
    complexity: str | None = None,
    classification_method: str | None = None,
    failed_attempt_cost: float = 0.0,
) -> None:
    """C-01. Write the quality-ledger row for a NON-success terminal state.

    `record_route` had exactly one call site — inside `_finalize_successful_route`
    — so `routing_quality.jsonl` could only ever contain successes. 0 of 16,869
    real rows had `route_succeeded=False`, not because nothing failed but because
    failure had no way to be written down. The failure path emitted to the
    execution ledger (SQLite) instead, and cache hits were skipped by a gate, so
    two of the three terminal outcomes were absent from the file every quality
    metric and all of Ground Truth sampling read.

    Fail-open like its sibling: losing a metric must never fail a turn. Unlike its
    sibling, the loss is COUNTED (see H-09) rather than logged at debug and
    forgotten.
    """
    try:
        from llm_router.routing_quality import (
            RouteLedgerRecord, derive_fallback_reason, record_route, stamp_trace,
        )
        from llm_router.quality_feedback import is_skip_marker

        _fb_reason, _mis = derive_fallback_reason(chain_errors)
        _first = next((m for m in chain_attempts if not is_skip_marker(m)), None)

        ok = record_route(stamp_trace(RouteLedgerRecord(
            route_id=correlation_id or str(_uuid4()),
            route_kind="completion",
            task_type=task_type.value,
            chosen_tier=_model_tier(_first, profile) if _first else None,
            final_tier=_model_tier(final_model, profile) if final_model else None,
            chosen_model=_first,
            final_model=final_model,
            route_outcome=outcome,
            # A cache hit answered the turn; a failed route did not. Keeping the
            # legacy boolean consistent with the enum means existing readers stay
            # correct instead of silently changing meaning.
            route_succeeded=(outcome == "cache_hit"),
            tool_execution_attempted=False,
            tool_execution_succeeded=None,
            verification_attempted=False,
            verification_passed=None,
            fallback_occurred=len(chain_errors) > 0,
            fallback_reason=_fb_reason,
            quality_escalation_occurred=False,
            quality_escalation_reason=None,
            mis_route=_mis,
            actual_cost_usd=0.0,
            baseline_cost_usd=0.0,
            saved_usd=0.0,
            failed_attempt_cost_usd=failed_attempt_cost,
            prompt_tokens=0,
            completion_tokens=0,
            chain_attempts=list(chain_attempts),
            chain_errors=[{"model": m, "reason": r} for m, r in chain_errors],
            price_table_version=_price_table_version(),
        ),
            prompt=prompt,
            response=None,
            session_id=session_id,
            latency_ms=None,
            complexity=complexity,
            classification_method=classification_method,
            capture_ref=None,
        ))
        if not ok:
            from llm_router import failopen
            failopen.record(
                "CHZ-FO-ROUTER-QUALITY-TERMINAL",
                RuntimeError(f"quality ledger write returned False for outcome={outcome}"),
            )
    except Exception as exc:  # noqa: BLE001 — telemetry never breaks routing
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-QUALITY-TERMINAL", exc)


def _recent_context_text(buf) -> str:
    """The last two buffered conversation messages, as one string (P0.5)."""
    return "\x1e".join(f"{m.role}:{m.content}" for m in buf.get_recent(2))


def _semantic_cache_key(
    prompt: str,
    caller_context: str | None,
    scope_root: str | None,
    system_prompt: str | None = None,
    *,
    messages: list | None = None,
):
    """P0.5 (R-CTX-7): the ONE semantic-cache key for this request.

    Built in ``route_and_call`` from the user's prompt BEFORE context injection
    and handed to both ``semantic_cache.check`` and, through the dispatch loop,
    to ``semantic_cache.store``. It must be built before dispatch: the success
    path records this exchange into the session buffer before the store runs,
    so a key rebuilt at store time would see a different conversation.
    Context = the caller's ``context`` if given, else the last two messages of
    this (project, session) buffer; scope = the caller's resolved project root.
    A caller-supplied ``system_prompt`` is part of the key material too: the
    same prompt under different instructions asks for a different answer.
    """
    from llm_router import semantic_cache

    context_text = ""
    if caller_context and caller_context.strip():
        context_text = "caller:" + caller_context
    elif messages is None:
        # A caller-supplied conversation (below) is the context; the process
        # buffer is never sent on that path, so it must not change the key.
        try:
            pid, sid = _resolve_context_identity(None, None)
            context_text = "recent:" + _recent_context_text(get_session_buffer(pid, sid))
        except Exception as exc:  # noqa: BLE001 — a missing buffer is an empty context
            log.debug("semantic cache context read failed: %s", exc)
    if system_prompt:
        context_text += "\x1fsystem:" + system_prompt
    if messages is not None:
        import hashlib
        import json

        context_text += "\x1fmessages:" + hashlib.sha256(
            json.dumps(messages, sort_keys=True, default=str).encode()
        ).hexdigest()
    scope = ""
    if scope_root:
        try:
            from llm_router.semantic.scope import scope_key
            scope = scope_key(scope_root)
        except Exception as exc:  # noqa: BLE001
            log.debug("semantic cache scope key failed: %s", exc)
    return semantic_cache.make_key(prompt, context_text=context_text, scope=scope)


async def _finalize_successful_route(
    *,
    response,
    model: str,
    provider: str,
    task_type: "TaskType",
    profile: "RoutingProfile",
    prompt: str,
    classification_data: dict | None,
    chain_attempts: list[str],
    chain_errors: list,
    correlation_id: str | None,
    failed_attempt_cost: float,
    config,
    receipt=None,
    suppress_ledger: bool = False,
    served_from_cache: bool = False,
    effective_complexity: str = "moderate",
    ledger_outcome: str | None = None,
    semantic_key=None,
) -> str:
    """CHZ-AUD-B-05: single source of truth for the post-success finalization
    side-effects, called from EVERY success path: the primary success path, the
    emergency BUDGET fallback path, AND the two bypass paths (semantic-cache hit
    and idempotency dedupe) via served_from_cache=True.

    served_from_cache=True records the parts a cache-served turn MUST NOT lose —
    the context buffers (so future turns see the exchange) and the routing-decision
    analytics — while skipping the parts that would be wrong for a bypass: the
    session-spend meter and route-quality ledger completion (which would
    double-count the originally-billed cost / duplicate the already-emitted
    `bypassed` terminal), the daily-spend alert (no new spend), and the semantic
    cache store (never re-store a hit).

    The emergency fallback used to be a divergent copy that recorded only the
    execution-ledger attempt/terminal and skipped everything else — so an answer
    produced by the budget fallback was invisible to the session-spend meter, the
    North-Star route-quality ledger, the context buffers, the routing-decision
    analytics, the semantic cache, and the daily-spend alert. Centralising the
    side-effects here removes the drift class: both paths now finalize identically.

    Every sub-step is independently fail-open — telemetry never breaks routing.
    `log_usage`, the accepted-attempt ledger event and the terminal ledger event
    are intentionally NOT here: each caller already emits those before/around the
    call, so including them would double-count.
    """
    # CLI-provider quota accounting (Codex / Gemini CLI).
    if provider == "codex":
        try:
            from llm_router.quota_balance import record_codex_request
            record_codex_request(config.codex_daily_limit)
        except Exception as _quota_err:
            log.debug("Failed to record Codex request: %s", _quota_err)
    elif provider == "gemini_cli":
        try:
            from llm_router.gemini_cli_quota import record_gemini_request
            record_gemini_request()
        except Exception as _quota_err:
            log.debug("Failed to record Gemini CLI request: %s", _quota_err)

    # Real-time session spend meter (v4.0). Skipped for cache-served turns — the
    # cost was already billed when the response was first produced; re-recording
    # it here would double-count (CHZ-AUD-B-05).
    if not served_from_cache:
        try:
            from llm_router.session_spend import get_session_spend
            _spend = get_session_spend()
            _spend.record(
                model=model,
                tool=task_type.value,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                cost_usd=response.cost_usd,
            )
            if receipt is not None:
                # Resolved locally rather than reusing `_rt_sid` below: that
                # identity block runs AFTER this one (it needs the ledger
                # write's own ordering) and `resolve_session_id` is cheap and
                # side-effect-free, so there is no reason to reorder either
                # block just to share one string.
                try:
                    from llm_router.session_store import resolve_session_id
                    _reclaimed_sid = resolve_session_id(None)
                except Exception:
                    _reclaimed_sid = None
                _spend.record_reclaimed(
                    tokens_reclaimed=receipt.tokens_reclaimed,
                    opus_equivalent_usd=receipt.opus_equivalent_cost,
                    gates_passed=receipt.all_passed,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    session_id=_reclaimed_sid,
                )
        except Exception as e:
            log.warning("session_spend_tracking_failed", error=str(e))

    # Identity resolution is hoisted above the ledger write (it used to sit just
    # below, with the context buffers) so `session_id` can go INTO the ledger
    # row. Without it the routing ledger and auto-route-debug.log had no field in
    # common and could never be joined — the gap that made historical ground
    # truth underivable. The fail-open guard is unchanged and still the reason
    # this is wrapped: a resolution failure here would otherwise propagate into
    # the primary loop's provider-error handler and discard a billed response.
    try:
        _rt_pid, _rt_sid = _resolve_context_identity(None, None)
    except Exception as _id_err:  # noqa: BLE001 — telemetry never breaks routing
        log.debug("context identity resolution failed (non-fatal): %s", _id_err)
        _rt_pid, _rt_sid = None, None

    # North Star route-quality ledger (CF-1) — completion route. Skipped on cache
    # hits: the `bypassed` terminal already emitted at the call site is the correct
    # ledger signal; a completion record here would double-signal (CHZ-AUD-B-05).
    # T-08 (audit 2026-09-22). `served_from_cache` was doing two jobs: "do not
    # re-bill" and "do not write a quality row". The first is right; the second
    # meant three terminal paths returned real content and left no trace in
    # `routing_quality.jsonl` — including the exhaustion floor, which is exactly
    # the case `mis_route` / `quality_escalation_occurred` exist to measure.
    #
    # `ledger_outcome` separates them: a caller that passes one gets its row,
    # stamped with an outcome that says what kind of turn it was, so it can
    # never be read as a clean completion.
    if not suppress_ledger and (not served_from_cache or ledger_outcome):
        try:
            from llm_router.routing_quality import (
                RouteLedgerRecord, derive_fallback_reason, record_route, stamp_trace,
            )
            _fb_occurred = len(chain_errors) > 0
            _fb_reason, _mis = derive_fallback_reason(chain_errors)
            # GH#64: chain_attempts may now contain quality-skip markers (visible
            # trace of a candidate the circuit breaker excluded) ahead of the
            # first real attempt. The ledger's chosen_model/chosen_tier must
            # reflect an actually-dispatched model, not a marker string.
            from llm_router.quality_feedback import is_skip_marker
            _first_model = next(
                (m for m in chain_attempts if not is_skip_marker(m)), None,
            )
            _in_tok = getattr(response, "input_tokens", 0)
            _out_tok = getattr(response, "output_tokens", 0)
            _base = _baseline_cost(task_type, profile, _in_tok, _out_tok)
            _final_cost = float(getattr(response, "cost_usd", 0.0) or 0.0)
            _actual = _final_cost + failed_attempt_cost
            # v3 traceability. The route_id is minted here rather than left to
            # the dataclass default so the capture record can carry the SAME id
            # the ledger row will have — without it the capture store could only
            # be joined by hash, and a route_id lookup would dead-end.
            _route_id = str(uuid4())

            # Capture is opt-in and returns True only when it actually wrote.
            # The hashes below are recorded either way, so a route stays
            # identifiable even with capture off.
            _capture_ref = None
            try:
                import os as _os

                from llm_router.prompt_capture import capture as _capture_prompt
                if _capture_prompt(
                    prompt,
                    route_id=_route_id,
                    session_id=_rt_sid,
                    task_type=task_type.value,
                    complexity=effective_complexity,
                    chosen_model=_first_model,
                    classification_method=_classification_method(classification_data),
                    # R16: the working directory is what makes a repo task
                    # replayable — the envelope resolves it to an immutable
                    # commit. Its absence was the whole reason every repo-bound
                    # task was ineligible, and it read as a policy rather than
                    # the missing argument it was.
                    #
                    # `os.getcwd()` and not a `project_root` parameter: this
                    # function does not receive one. The first version of this
                    # line used `project_root` anyway, which would have raised
                    # NameError on every capture — straight into the enclosing
                    # `except Exception: capture never breaks routing`, so the
                    # feature would have been silently dead exactly like the
                    # defect it was fixing.
                    cwd=_os.getcwd(),
                ):
                    from llm_router.trace_id import hash_prompt as _hp
                    _capture_ref = f"capture:{_hp(prompt)}"
            except Exception:  # noqa: BLE001 — capture never breaks routing
                _capture_ref = None

            # H-09: the return value is BOUND, not discarded. record_route is
            # fail-open and returns False on loss; discarding it is the habit
            # that produced "66 dropped events, no error, no log, no counter".
            _quality_ok = record_route(stamp_trace(RouteLedgerRecord(
                route_id=_route_id,
                route_kind="completion",
                task_type=task_type.value,
                chosen_tier=_model_tier(_first_model, profile),
                final_tier=_model_tier(response.model, profile),
                chosen_model=_first_model,
                final_model=response.model,
                route_outcome=ledger_outcome or "success",
                # A degraded turn is NOT a success. The router rejected this
                # content on quality grounds and served it only because there
                # was nothing else; recording it as succeeded is what let a
                # rejected answer count as a win (T-10).
                route_succeeded=(ledger_outcome not in _DEGRADED_LEDGER_OUTCOMES),
                tool_execution_attempted=False,
                tool_execution_succeeded=None,
                verification_attempted=False,
                verification_passed=None,
                fallback_occurred=_fb_occurred,
                fallback_reason=_fb_reason,
                quality_escalation_occurred=(_mis is True),
                quality_escalation_reason=(
                    "cheap tier answer rejected by a dispatch gate"
                    if _mis is True else None
                ),
                mis_route=_mis,
                actual_cost_usd=_actual,
                baseline_cost_usd=_base,
                saved_usd=net_saved(_base, _actual),
                failed_attempt_cost_usd=failed_attempt_cost,
                prompt_tokens=_in_tok,
                completion_tokens=_out_tok,
                chain_attempts=list(chain_attempts),
                chain_errors=[{"model": m, "reason": r} for m, r in chain_errors],
                price_table_version=_price_table_version(),
            ),
                prompt=prompt,
                response=getattr(response, "content", None),
                session_id=_rt_sid,
                latency_ms=getattr(response, "latency_ms", None),
                complexity=effective_complexity,
                classification_method=_classification_method(classification_data),
                capture_ref=_capture_ref,
            ))
            if not _quality_ok:
                from llm_router import failopen
                failopen.record(
                    "CHZ-FO-ROUTER-QUALITY-LEDGER",
                    RuntimeError("quality ledger write returned False"),
                )
        except Exception as _ledger_err:  # noqa: BLE001 — telemetry never breaks routing
            # H-09: this used to be `log.debug(...)` with the write's return value
            # discarded. Its sibling `_emit_ledger_attempt` counts losses via
            # failopen.record, added after a documented incident: "66 dropped
            # events across 2400 writes produced no error, no log and no counter."
            # The fix landed on the execution ledger and not on the MEASUREMENT
            # ledger — the one Ground Truth depends on.
            from llm_router import failopen
            failopen.record("CHZ-FO-ROUTER-QUALITY-LEDGER", _ledger_err)

    # Context buffers: in-process session buffer + durable session_store mirror,
    # both scoped to the same resolved (project_id, session_id) identity.
    # CHZ-AUD (RED-1 re-audit): identity resolution must itself be fail-open — it
    # was the ONE unguarded statement in this finalizer, so a resolution failure
    # would propagate out and be misclassified by the primary loop's provider-error
    # handler (writing a contradictory attempt_failed + discarding a billed
    # response) or break the idempotency dedupe path's fail-open guarantee.
    try:
        buf = get_session_buffer(_rt_pid, _rt_sid)
        buf.record("user", prompt, task_type=task_type.value)
        buf.record("assistant", response.content, task_type=task_type.value)
    except Exception as _buf_err:
        log.debug("session buffer record failed (non-fatal): %s", _buf_err)
    try:
        from llm_router import session_store as _session_store
        if _rt_sid:
            _session_store.record_event(
                _rt_sid, "user_prompt", prompt,
                role="user", task_type=task_type.value,
            )
            _session_store.record_event(
                _rt_sid, "routed_qa", response.content,
                role="assistant", task_type=task_type.value, model=model,
            )
    except Exception as _sca_err:
        log.debug("session_store record failed (non-fatal): %s", _sca_err)

    # Routing-decision analytics + per-provider usage auto-logging.
    #
    # CHZ-AUD (#60): this used to be gated behind `if classification_data:`, so
    # any call through route_and_call(classification_data=None) never wrote a
    # routing_decisions row — and that is every call from the primary tool
    # surface: `llm`, `llm_query`, `llm_code`, `llm_analyze`, `llm_generate`,
    # `llm_research` (all `tools/text.py`, zero occurrences of
    # `classification_data` there; the consolidated `llm()` in
    # `tools/consolidated.py` delegates straight to text.py). Only the
    # separate `llm_route`/`llm_act` tools (`tools/routing.py`) ever built and
    # passed this dict, so the table stayed empty for the surface people
    # actually use. Fixing at this sink (rather than every call site) covers
    # all current and future callers uniformly.
    #
    # When classification_data is None there was no classifier step at all —
    # not a low-confidence one — so classifier fields that would otherwise
    # come from a real classifier run (confidence, its latency, budget
    # pressure, quality mode) are recorded as NULL rather than a
    # plausible-looking 0.0/"balanced" default. `classifier_type="unhinted"`
    # marks the row so quality/analytics reports can tell an uninstrumented
    # caller apart from a real (even low-confidence) classifier run.
    # `complexity`/`recommended_model`/`base_model` still get honest values
    # from what this finalizer already has in scope: the complexity that was
    # actually resolved for model selection, and the model that actually ran.
    _cd = classification_data or {}
    _unhinted = classification_data is None
    # F23: what the loop passed over before this answer, and whether D-116 served it last.
    from llm_router.quality_feedback import is_skip_marker as _is_skip_marker
    _skipped = skip_causes.entries_so_far()
    _failed_before = [m for m in chain_attempts if m != model and not _is_skip_marker(m)]
    # W0-1: layer / confidence / reason / inventory_sig on every row. An unhinted call named its own
    # task, so no classifier layer ran (``unhinted``, confidence NULL); otherwise the engine's layer
    # when it decided, else the classifier label. A confidence the classifier did not measure is NULL.
    _stamp_reason = _cd.get("reason_code") or (
        REASON_CACHE_HIT if ledger_outcome == "cache_hit"
        else REASON_ROUTER_UNHINTED if _unhinted else REASON_ROUTER_CHAIN
    )
    from llm_router import decision_stamp as _stamp

    _stamp_kw = _stamp.stamp("unhinted" if _unhinted else _cd.get("classifier_type"),
                             None if _unhinted else _cd.get("classifier_confidence"),
                             _stamp_reason, layer=None if _unhinted else _cd.get("layer"))
    try:
        from llm_router import call_identity as _call_identity

        await cost.log_routing_decision(
            prompt=prompt,
            task_type=_cd.get("task_type", task_type.value),
            profile=_cd.get("profile", profile.value),
            classifier_type=(
                "unhinted" if _unhinted else _cd.get("classifier_type", "unknown")
            ),
            classifier_model=_cd.get("classifier_model"),
            classifier_confidence=(
                None if _unhinted else _cd.get("classifier_confidence", 0.0)
            ),
            classifier_latency_ms=(
                None if _unhinted else _cd.get("classifier_latency_ms", 0.0)
            ),
            complexity=_cd.get("complexity", effective_complexity),
            recommended_model=_cd.get("recommended_model", model),
            base_model=_cd.get("base_model", model),
            was_downshifted=_cd.get("was_downshifted", False),
            budget_pct_used=(
                None if _unhinted else _cd.get("budget_pct_used", 0.0)
            ),
            quality_mode=(
                None if _unhinted else _cd.get("quality_mode", "balanced")
            ),
            final_model=response.model,
            final_provider=response.provider,
            # Not "a response object exists" — that was always true, which is why
            # the bandit was optimising a constant. See grounding.response_is_usable.
            #
            # T-10: and never True for a floor-served answer. The router rejected
            # this content on quality grounds moments ago; re-deriving "usable"
            # from the text it just refused, and handing that to the bandit as a
            # win, teaches the bandit to prefer whichever model produces
            # rejectable output most cheaply. The response's own flag outranks
            # any re-derivation.
            # R15: a stop reason the backend reported as anything but "stop"
            # is not a success, whatever the text looks like. A
            # `content_filter` stop returns the partial text generated before
            # the filter fired — long, fluent, and routinely passing
            # `response_is_usable`, so the bandit was rewarding whichever model
            # gets censored most cheaply. `length` is the same shape: a
            # truncated answer that reads like a complete one.
            #
            # An EMPTY reason is not penalised. Ollama and the CLI-backed
            # providers report none, and treating silence as a failure would
            # put every local model at a permanent disadvantage on no evidence
            # — the mirror image of the bug being fixed.
            success=(
                False if ledger_outcome == "degraded"  # N22: gate-rejected floor answer, not a win
                else False if getattr(response, "quality_degraded", False)
                else False if _finish_reason_is_failure(response)
                else bool(getattr(response, "tool_calls", None))  # A.2-t: a tool call is an answer
                or _response_is_usable(getattr(response, "content", "") or "")
            ),
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            cost_usd=response.cost_usd,
            latency_ms=response.latency_ms,
            reason_code=_stamp_reason,
            correlation_id=correlation_id,
            response=response.content,
            requested_complexity=_cd.get("requested_complexity"),
            subject=_cd.get("subject"),
            # P2 shadow: record-only. None unless LLM_ROUTER_LOCAL_TIER=shadow.
            shadow_tier=_local_tier.would_be_tier(
                _cd.get("task_type", task_type.value),
                _cd.get("complexity", effective_complexity),
            ),
            # Ids only, so O3 can scope and judge this answer. Not `_rt_sid`: that one
            # falls back to the machine-wide pointer (last writer wins), and a wrong
            # session is worse than none here. Only inside an MCP tool call: any process
            # started from a Claude Code shell inherits its session id. See call_identity.py.
            session_id=_call_identity.call_session_id(),
            tool_use_id=_call_identity.tool_use_id(),
            skipped=_skipped,
            served_by_last_resort=skip_causes.served_by_last_resort(
                response.provider, _cd.get("task_type", task_type.value), _skipped, _failed_before),
            door=_call_identity.current_door(),  # P3.1-2: judge sampler door tag
            **_stamp_kw,
        )
        if classification_data:
            if response.provider in {"claude_subscription", "subscription", "anthropic", "claude"}:
                try:
                    await cost.log_claude_usage(
                        model=response.model,
                        tokens_used=0,
                        complexity=classification_data.get("complexity", "moderate"),
                        task_type=classification_data.get("task_type"),
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        cache_creation_input_tokens=response.cache_creation_input_tokens,
                        cache_read_input_tokens=response.cache_read_input_tokens,
                        session_id=_rt_sid,
                    )
                except Exception as e:
                    log.debug("Failed to log claude_usage: %s", e)
            elif response.provider in {"openai", "openai_subscription", "codex", "codex_subscription"}:
                try:
                    await cost.log_codex_usage(
                        model=response.model,
                        tokens_used=0,
                        complexity=classification_data.get("complexity", "moderate"),
                        task_type=classification_data.get("task_type"),
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        cache_creation_input_tokens=response.cache_creation_input_tokens,
                        cache_read_input_tokens=response.cache_read_input_tokens,
                        session_id=_rt_sid,
                    )
                except Exception as e:
                    log.debug("Failed to log codex_usage: %s", e)
            elif response.provider in _google_providers():   # T-20: one definition
                try:
                    await cost.log_gemini_usage(
                        model=response.model,
                        tokens_used=0,
                        complexity=classification_data.get("complexity", "moderate"),
                        task_type=classification_data.get("task_type"),
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        cache_creation_input_tokens=response.cache_creation_input_tokens,
                        cache_read_input_tokens=response.cache_read_input_tokens,
                        session_id=_rt_sid,
                    )
                except Exception as e:
                    log.debug("Failed to log gemini_usage: %s", e)
    except Exception as e:
        log.warning("Failed to log routing decision: %s", e)

    # Daily-spend alert, announced in band (UX-01/UX-09: no OS popup, no sound).
    # Never blocks the response. No new spend on a cache hit, so skip (CHZ-AUD-B-05).
    # Shown once per crossing: the level a day is in is recorded in
    # `budget_alert.json`, so 40 calls above 90% warn once and the day only warns
    # again when it actually crosses a level or a new day starts.
    daily_budget_warning: str | None = None
    _raw_limit = getattr(config, "llm_router_daily_spend_limit", 0.0)
    daily_limit = float(_raw_limit) if isinstance(_raw_limit, (int, float)) else 0.0
    if daily_limit > 0 and not served_from_cache:
        try:
            daily_spend = await cost.get_daily_spend()
            level = _budget_alert_level(daily_spend, daily_limit)
            # Called with level "" too: spend back under 90% clears the record, so a
            # later re-crossing the same day warns again.
            daily_budget_warning = _budget_alert_once(level, daily_limit, daily_spend)
            if daily_budget_warning:
                cost.fire_budget_alert(daily_budget_warning)
        except Exception as e:
            log.debug("Daily budget alert check failed: %s", e)

    # Semantic cache store for future dedup (fire-and-forget). Never re-store a
    # cache hit (CHZ-AUD-B-05).
    if task_type not in MEDIA_TASK_TYPES and not served_from_cache:
        try:
            from llm_router import semantic_cache
            # P0.5: store under the key check() used, not the injected prompt.
            await semantic_cache.store(prompt, task_type, response, key=semantic_key)
        except Exception as _sc_err:
            log.debug("Semantic cache store failed (non-fatal): %s", _sc_err)
    # UX-09: the once-per-crossing daily-spend warning, for the caller to put in the tool result.
    return daily_budget_warning or ""


async def _dispatch_model_loop(
    models_to_try: list[str],
    task_type: TaskType,
    profile: RoutingProfile,
    prompt: str,
    system_prompt: str | None,
    temperature: float | None,
    max_tokens: int | None,
    media_params: dict | None,
    ctx: Any | None,
    classification_data: dict | None,
    caller_context: str | None,
    use_thinking: bool,
    correlation_id: str,
    complexity_hint: Complexity | str | None,
    c: Complexity,
    config: Any,
    route_span: Any,
    route_log: Any,
    _reservation: float,
    effective_complexity: str,
    max_cost_per_task: float | None = None,
    identity: TurnIdentity | None = None,
    # The user's prompt BEFORE context was attached. `prompt` is what gets sent
    # and is right for cost and token estimates; it is wrong for any gate that
    # is really asking about the user's INTENT. `_short_prompt` is one: "say OK"
    # is a short prompt whether or not the router prepended a repository-state
    # block to it. Latent until context attachment became unconditional, at
    # which point every prompt gained a constant ~250 bytes and "say OK" stopped
    # being short. Defaults to None so every existing caller is unaffected.
    user_prompt: str | None = None,
    routing_policy: "AgentRoutingPolicy | None" = None,
    suppress_ledger: bool = False,
    model_override: str | None = None,
    ledger_route_id: str | None = None,
    pinned_model: str | None = None,
    # OKF-SCOPE-06: the CALLER's project scope, resolved once by route_and_call
    # (explicit project_root or MCP roots). The CLI branches below hand it to
    # _cli_scope_root as a hint; without it they would fall back to the process
    # cwd, which is $HOME on the long-lived server -> no scope -> no context.
    scope_root: str | None = None,
    # P0.5: the semantic-cache key route_and_call checked under; stored under it.
    semantic_key=None,
    # F106: the lane tier route_and_call derived (``_lane_complexity``); None -> ``c``.
    lane_complexity: Complexity | None = None,
    # F112: see route_and_call(eligibility_exempt_reason=...).
    eligibility_exempt_reason: str | None = None,
    # LEDGER-ERR-1: the caller's own list, used AS the attempt list, so a failure that
    # escapes this function (timeout, cancel, exhaustion) still tells the caller which
    # model was being attempted. None keeps the old private list.
    chain_attempts_out: list[str] | None = None,
    # Caller history is packed separately for each provider attempt.
    conversation: list | None = None,
    # The P1.1 door that supplied ``conversation``: "gateway" (the SDK packs in sdk.py, D-98).
    context_door: str = "gateway",
    # P2.4: the request's capability needs, computed once by route_and_call (None =
    # filter off); the emergency BUDGET chain is filtered with the same needs.
    capability_needs: Any = None,
    # A.2-t: the caller's tools array / tool_choice (OpenAI form), sent to every API attempt.
    tools: list[dict] | None = None,
    tool_choice: object | None = None,
    # UN-09b S1: the model name a subscription-blocked request named (route_and_call's ``_sub_blocked_name``;
    # None = not blocked). Its provider is dropped from the emergency BUDGET chain too.
    sub_blocked_name: str | None = None,
) -> LLMResponse:
    """Execute the main model dispatch loop with primary + emergency fallback chains.

    Walks through models_to_try in order, calling each until one succeeds.
    On complete failure of the primary chain, attempts emergency BUDGET fallback
    (if profile != BUDGET) to prevent total routing failure when external providers are down.

    Args:
        models_to_try: Ordered list of model IDs to attempt.
        task_type: The task type being routed.
        profile: Resolved routing profile.
        prompt: User prompt/query.
        system_prompt: Optional system message.
        temperature: Optional temperature override.
        max_tokens: Optional max tokens override.
        media_params: Media task parameters (image/video/audio).
        ctx: MCP RequestContext for progress notifications.
        classification_data: Classification metadata for logging.
        caller_context: Caller/agent context for tracing.
        use_thinking: Whether to enable extended thinking (Claude only).
        correlation_id: Request correlation ID for tracing.
        complexity_hint: Raw complexity hint from caller.
        c: Resolved Complexity enum.
        config: Application config.
        route_span: Tracing span for the route operation.
        route_log: Structured logger instance.
        _reservation: Reserved budget amount for this call.
        effective_complexity: Stringified complexity for logging.
        pinned_model: An explicit routing.yaml per-task model pin, if any
            (GH#64) — exempted from the quality circuit-breaker exactly like
            model_override.

    Returns:
        LLMResponse: The successful response.

    Raises:
        RuntimeError: When all models in primary + emergency chains fail.
    """
    global _pending_spend
    tracker = get_tracker()

    last_error: Exception | None = None
    chain_errors: list[tuple[str, str]] = []  # (model, error_summary) for diagnostics
    # models tried, for explainability
    chain_attempts: list[str] = chain_attempts_out if chain_attempts_out is not None else []
    # CF-1 G2: real failed-attempt cost. Accumulates the billable cost of any attempt
    # that produced a response but was then REJECTED (gate/quality) before the chain
    # advanced. Pre-dispatch skips (health/budget/cost cap/policy) never bill, so they
    # never touch this. The final SUCCESS cost is accounted separately, so no attempt
    # is double-counted (a rejected attempt continues; its response is never final).
    _failed_attempt_cost: float = 0.0

    # ── Exhaustion floor (lever ①) ───────────────────────────────────────────
    # A response that a gate/quality heuristic REJECTED is still a real answer a
    # model produced. If the whole chain is exhausted by such rejections, returning
    # the best rejected answer beats raising "all models failed" and handing the
    # caller nothing (which the benchmark scored q=1). Gates catch *garbage*, not
    # *wrong answers* — so a heuristic-rejected answer is a legitimate last resort,
    # never the preferred path (it's only used when NOTHING was accepted). We keep
    # the longest-content rejected response as a content proxy; provider errors carry
    # no content and never populate this.
    _best_rejected: LLMResponse | None = None

    def _remember_rejected(resp: LLMResponse) -> None:
        nonlocal _best_rejected
        if resp is None or not (resp.content or "").strip():
            return
        if _best_rejected is None or len(resp.content) > len(_best_rejected.content):
            _best_rejected = resp

    # ── P2: quality-gated escalation state ───────────────────────────────────
    # Try cheap first, escalate to the next model ONLY when the cheap answer is
    # actually inadequate — bounded to ONE hop. Read per-dispatch so tests/env
    # changes take effect. NOTE: the earlier "hang" was never a deadlock — it was
    # escalating a short-but-correct answer (e.g. "OK", which scores low purely
    # for length) into a slow reasoning model (~60s). Three guards below keep
    # escalation from making things needlessly slow, so it's safe default-on.
    _escalated = False
    _escalate_on_quality = os.environ.get(
        "LLM_ROUTER_ESCALATE_ON_QUALITY", "1"
    ).strip().lower() in ("1", "true", "yes", "on")
    # A text job (`llm_text_job`, the only caller that passes TEXT_JOB_REASON) is judged by its own acceptance check,
    # `text_jobs.check_output`, which runs on the answer once this loop returns it. `score_response` rates a plain
    # one-line commit message 0.30, under the threshold below, so the answer that check would accept was thrown away
    # as `low_quality` and a pricier model was called. Such an answer is not scored, escalated or recorded: three
    # recorded 0.30 scores would also make `should_skip_model` drop the local model for this task and complexity.
    from llm_router.eligibility_routing import TEXT_JOB_REASON as _TEXT_JOB_REASON
    _own_acceptance_check = eligibility_exempt_reason == _TEXT_JOB_REASON
    try:
        _escalate_threshold = float(os.environ.get("LLM_ROUTER_ESCALATE_THRESHOLD", "0.4"))
    except ValueError:
        _escalate_threshold = 0.4
    # Guard 1: don't escalate a short answer to a short prompt — a terse reply is
    # proportionate (a 2-token "OK" is correct, not inadequate).
    try:
        _escalate_min_prompt_tokens = int(
            os.environ.get("LLM_ROUTER_ESCALATE_MIN_PROMPT_TOKENS", "24")
        )
    except ValueError:
        _escalate_min_prompt_tokens = 24
    # Guard 3: don't escalate once the dispatch has already spent this long —
    # escalation must not compound latency on an already-slow request.
    try:
        _escalate_deadline_s = float(
            os.environ.get("LLM_ROUTER_ESCALATE_DEADLINE_S", "20")
        )
    except ValueError:
        _escalate_deadline_s = 20.0
    _dispatch_started = time.monotonic()

    # ── P3: premium spend hard-cap ───────────────────────────────────────────
    # Reserve the expensive big guns (Opus/o3/Fable/gpt-5.5/gpt-5.6-sol) for when
    # they're genuinely needed: once a provider's budget pressure crosses this
    # cap, skip its premium models and fall back to cheaper tiers. Default 0.85 =
    # only protect quota when genuinely stressed; set lower (e.g. 0.5) for
    # maximum savings, at some cost to complex-task quality.
    try:
        _premium_max_pressure = float(
            os.environ.get("LLM_ROUTER_PREMIUM_MAX_PRESSURE", "0.85")
        )
    except ValueError:
        _premium_max_pressure = 0.85
    # T3-S1: track candidates skipped because their projected cost would
    # exceed ``max_cost_per_task``. If the whole chain is skipped this way,
    # raise CostBudgetExceeded with the cheapest projection so the caller
    # knows what cap would have let the turn run.
    cost_skipped: list[tuple[str, float]] = []  # (model, projected_cost)
    # T4-M2: track candidates skipped because the per-classification
    # provider allow-list refused them (the identity-level T1-M3
    # per-provider/per-model RBAC gate that used to also populate this
    # list was removed with rbac_routing.py — see GH#68/#70/#71). If the
    # whole chain is skipped this way, raise PermissionDenied with the
    # offending model so the caller knows to broaden the allow-list or
    # change the chain.
    rbac_skipped: list[tuple[str, str]] = []  # (model, why)
    # T3-XL1: track candidates skipped because the agent's routing policy
    # refused them (non-preferred provider under strict mode, or per-turn
    # cost cap breach). Same final-raise contract as rbac_skipped — if
    # nothing in the chain was attempted, raise PermissionDenied.
    policy_skipped: list[tuple[str, str]] = []  # (model, why)
    _policy_active_mode = _policy_mode() if routing_policy is not None else "off"

    # N22: set when a local model times out in THIS call (see the skip at the top of the loop).
    _local_timed_out_in_call = False
    _chain_as_built = list(models_to_try)  # LOCAL-TIMEOUT-1: the emergency check compares against this
    models_to_try = _demote_timed_out_local(_drop_missing_local(models_to_try), exempt=pinned_model)
    for attempt, model in enumerate(models_to_try, start=1):
        provider = provider_from_model(model)
        model_name = model.split("/", 1)[1] if "/" in model else model

        # N22: a rejected answer is already in hand, so the floor is what this call returns if the
        # rest of the chain fails. A local model that timed out in this call, or is still inside its
        # timeout cooldown, would only add its full timeout (120 s each) before that same floor is
        # served: M0-3 rerun3 spent 268 s on two llamacpp/classifier models after the coder answer
        # failed the syntax gate. Skip it; a remote model still runs. The in-call flag deliberately skips
        # EVERY later ollama model, not just the one that timed out: one local timeout means the local
        # scheduler is stuck, and the next local model most likely hangs the same way.
        if (
            _best_rejected is not None
            and model.startswith("ollama/")
            and model != pinned_model
            and (_local_timed_out_in_call or _local_in_timeout_cooldown(model))
        ):
            chain_errors.append((model, "skipped:local_timeout_with_answer_in_hand"))
            skip_causes.note(model, skip_causes.LOCAL_TIMEOUT)
            continue

        if not tracker.is_healthy(provider):
            # F23: a persisted usage-limit bench (until=epoch) is not a breaker trip.
            _bench_until = provider_reset.get_provider_reset_until(provider)
            if _bench_until is not None:
                skip_causes.note(model, skip_causes.BENCH, kind="provider_reset", until=_bench_until)
            else:
                skip_causes.note(model, skip_causes.BREAKER)
            await _notify(ctx, "warning", f"⚠️  {provider} unhealthy — trying next")
            log.info("Skipping unhealthy provider: %s", provider)
            route_log.warning(
                "provider_unhealthy_skip",
                correlation_id=correlation_id,
                provider=provider,
                model=model,
            )
            continue

        # T4-M2: per-classification provider allow-list. Operators pin
        # which providers may see which task types (e.g. CODE must
        # never leave the on-prem provider). Independent of identity
        # RBAC — applies to every turn, identity-less or not.
        from llm_router.classification_allowlist import (
            MODE_STRICT as _CLS_STRICT,
            MODE_WARN as _CLS_WARN,
            check_classification_provider as _check_classification_provider,
        )
        _cls_mode, _cls_ok = _check_classification_provider(task_type, provider)
        if _cls_mode == _CLS_STRICT and not _cls_ok:
            route_log.info(
                "classification_allowlist_skip",
                correlation_id=correlation_id,
                task_type=task_type.value,
                provider=provider,
                model=model,
            )
            rbac_skipped.append(
                (model, f"classification:{task_type.value}->{provider}")
            )
            skip_causes.note(model, skip_causes.ALLOWLIST)
            continue
        elif _cls_mode == _CLS_WARN and not _cls_ok:
            route_log.warning(
                "classification_allowlist_warn",
                correlation_id=correlation_id,
                task_type=task_type.value,
                provider=provider,
                model=model,
            )

        # T3-S1: per-candidate cost cap. Project this model's cost using
        # ``session_spend._estimate_cost(model, input_tokens, output_tokens)``
        # — the same primitive the global reservation uses, so the cap is
        # apples-to-apples with the budget reservation accounting. Skip
        # over-budget candidates; if no model fits, raise after the loop.
        if max_cost_per_task is not None and max_cost_per_task > 0:
            try:
                from llm_router.session_spend import _estimate_cost as _est_per_model
                est_in = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                est_out = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else 500
                projected = _est_per_model(model, est_in, est_out)
            except Exception as _err:
                # Cost estimator is best-effort. If it can't price this
                # model (unknown id, etc.) we err on the safe side and
                # treat as over-budget — better to fall through to a
                # known-priced model than to run a call we cannot bound.
                log.debug("cost_estimator_unknown_model", model=model, error=str(_err))
                projected = float("inf")

            if projected > max_cost_per_task:
                await _notify(
                    ctx,
                    "info",
                    f"💰 skipping {model} — projected ${projected:.4f} > cap ${max_cost_per_task:.4f}",
                )
                route_log.info(
                    "model_cost_skip",
                    correlation_id=correlation_id,
                    model=model,
                    projected_cost=projected,
                    max_cost_per_task=max_cost_per_task,
                )
                cost_skipped.append((model, projected))
                skip_causes.note(model, skip_causes.BUDGET)
                continue

        # T3-XL1: agent-aware routing policy gates. Two checks, both
        # mode-gated by LLM_ROUTER_AGENT_POLICY_MODE (off | warn | strict):
        #   * provider preference — strict skips non-preferred candidates
        #     entirely; warn logs but proceeds.
        #   * per-turn cost cap   — always skips candidates whose projected
        #     cost would breach the policy's cap (safety contract, not a
        #     preference; only the master "off" switch can disable it).
        # Off mode short-circuits all policy logic above and below.
        if routing_policy is not None and _policy_active_mode != "off":
            if routing_policy.preferred_providers:
                if provider not in routing_policy.preferred_providers:
                    if _policy_active_mode == "strict":
                        route_log.info(
                            "agent_policy_provider_skip",
                            correlation_id=correlation_id,
                            provider=provider,
                            model=model,
                            preferred=list(routing_policy.preferred_providers),
                        )
                        policy_skipped.append(
                            (model, f"policy:provider:{provider}")
                        )
                        skip_causes.note(model, skip_causes.AGENT_POLICY)
                        continue
                    else:  # warn — log, proceed
                        route_log.warning(
                            "agent_policy_provider_warn",
                            correlation_id=correlation_id,
                            provider=provider,
                            model=model,
                            preferred=list(routing_policy.preferred_providers),
                        )
            if routing_policy.max_cost_per_turn_usd is not None:
                try:
                    from llm_router.session_spend import _estimate_cost as _est_turn
                    _est_in_turn = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                    _est_out_turn = (
                        max_tokens
                        if isinstance(max_tokens, int) and max_tokens > 0
                        else 500
                    )
                    _turn_projected = _est_turn(model, _est_in_turn, _est_out_turn)
                except Exception as exc:
                    # inf fails CLOSED (the model is rejected as too expensive),
                    # which is the right default — but a persistent failure here
                    # rejects every candidate and looks like a routing policy
                    # decision rather than a broken estimator.
                    from llm_router import failopen
                    failopen.record("CHZ-FO-ROUTER-TURN-PROJECTION", exc, detail=str(model))
                    _turn_projected = float("inf")
                if _turn_projected > routing_policy.max_cost_per_turn_usd:
                    route_log.info(
                        "agent_policy_turn_cost_skip",
                        correlation_id=correlation_id,
                        model=model,
                        projected_cost=_turn_projected,
                        cap=routing_policy.max_cost_per_turn_usd,
                    )
                    policy_skipped.append(
                        (model, f"policy:turn_cost:{_turn_projected:.4f}")
                    )
                    skip_causes.note(model, skip_causes.AGENT_POLICY)
                    continue

        # Quality feedback: skip models with poor track record for this task pattern.
        # CHZ-AUD-C-02 (extended by GH#64): an EXPLICIT model_override OR an
        # explicit routing.yaml per-task pin must be honored exactly — the
        # process-global quality circuit-breaker must NOT silently substitute a
        # different model for either kind of caller/user pin. A pin is exactly
        # as intentional as a caller's model= override. Only models that are
        # neither must be subject to the breaker.
        try:
            from llm_router.quality_feedback import (
                format_skip_marker, get_quality_stats, should_skip_model,
            )
            if (
                model not in (model_override, pinned_model)
                and not _own_acceptance_check  # judged by its own check, not by the scores of other calls
                and should_skip_model(model, task_type.value, c.value)
            ):
                log.info("Skipping low-quality model for %s/%s: %s", task_type.value, c.value, model)
                route_log.info(
                    "model_quality_skip",
                    correlation_id=correlation_id,
                    model=model,
                    task_type=task_type.value,
                    complexity=c.value,
                )
                # GH#64: previously this `continue` happened BEFORE the model was
                # ever appended to chain_attempts, so the exclusion left no trace
                # anywhere a user or routing_quality.jsonl reader could see — it
                # looked exactly as if the model had never been offered as a
                # candidate at all. Appending a marker (instead of the bare model
                # id) makes the exclusion visible in the response's chain_attempts
                # and the verbose "→ Chain: a [✗] → b [✓]" rendering, while
                # `quality_feedback.is_skip_marker` lets downstream consumers
                # (e.g. the route-quality ledger's chosen_model/chosen_tier)
                # distinguish it from a real dispatch attempt.
                _stats = get_quality_stats(model, task_type.value, c.value)
                _avg, _n = _stats if _stats is not None else (0.0, 0)
                chain_attempts.append(format_skip_marker(model, _avg, _n))
                skip_causes.note(model, skip_causes.QUALITY)
                continue
        except Exception as e:
            log.warning("quality_feedback_failed", error=str(e))

        # Refresh provider budget state for each attempt so long fallback walks
        # do not keep routing to providers that exhausted their budget mid-chain.
        budget_state = await get_budget_state(provider)
        if budget_state.pressure >= 0.8:
            route_log.warning(
                "provider_budget_pressure_high",
                correlation_id=correlation_id,
                provider=provider,
                model=model,
                pressure=budget_state.pressure,
            )
        if budget_state.pressure >= 1.0:
            await _notify(ctx, "warning", f"⚠️  {provider} budget exhausted — trying next")
            log.info("Skipping budget-exhausted provider: %s", provider)
            last_error = BudgetExceededError(f"{provider} budget exhausted")
            chain_errors.append((model, "budget exhausted"))
            skip_causes.note(model, skip_causes.BUDGET)
            continue

        # ── P3: premium spend hard-cap ───────────────────────────────────────
        # Under budget pressure, hold back the expensive big guns and let the
        # chain fall through to cheaper tiers. The emergency BUDGET fallback at
        # the end catches the (rare) case where nothing cheaper remains, so this
        # never strands a task. Media tasks are exempt (their models are
        # specialized, not cost-tier "premium").
        if (
            task_type not in MEDIA_TASK_TYPES
            and budget_state.pressure >= _premium_max_pressure
            and any(mark in model for mark in _PREMIUM_MODEL_MARKERS)
        ):
            await _notify(
                ctx, "info",
                f"💰 {model_name} (premium) held back — {provider} at "
                f"{budget_state.pressure:.0%} pressure (cap {_premium_max_pressure:.0%})",
            )
            log.info(
                "Premium cap: skipping %s — %s pressure %.2f >= cap %.2f",
                model, provider, budget_state.pressure, _premium_max_pressure,
            )
            route_log.info(
                "premium_capped",
                correlation_id=correlation_id,
                model=model,
                provider=provider,
                pressure=budget_state.pressure,
                cap=_premium_max_pressure,
            )
            chain_errors.append((model, f"premium_capped@{budget_state.pressure:.2f}"))
            skip_causes.note(model, skip_causes.BUDGET)
            continue

        # D-373: the Plus meter is reserved for agent-route. Asked BEFORE anything is built or reserved for this entry (the
        # context pack, the token reservation, the heartbeat), and answered as a policy skip, not a provider fault: no
        # health failure (two would open the breaker on Codex for 30 s), no attempt_failed row, and the walk goes on to the
        # next entry. ``run_codex`` asks again as the backstop for every other caller.
        if provider == "codex" and task_type not in MEDIA_TASK_TYPES:
            _reserved = _codex_reserve_refusal()
            if _reserved is not None:
                route_log.info(
                    "routing_policy_skip",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    fallback_reason="codex_meter_reserved",
                )
                chain_errors.append((model, "skipped:codex_meter_reserved"))
                skip_causes.note(model, skip_causes.POLICY, detail="codex_meter_reserved")
                continue

        # Show provider context for QUOTA_BALANCED
        provider_context = f" [{provider.upper()}]" if profile == RoutingProfile.QUOTA_BALANCED else ""
        await _notify(ctx, "info", f"⏳ {model_name}{provider_context} working...")

        if profile == RoutingProfile.QUOTA_BALANCED:
            log.debug(
                "🧪 QUOTA_BALANCED attempting model: %s (%s) — Attempt %d/%d",
                model_name,
                provider.upper(),
                attempt,
                len(models_to_try),
            )

        chain_attempts.append(model)
        await _notify(ctx, "info", f"Routing to: {model}")
        # P1-7: reserve token pressure against the ACTUAL provider for the life
        # of this provider call, released in the attempt's finally (success OR
        # failure) so the reservation is symmetric, exactly-once, attributed to
        # the right provider, and never leaks on fallback/exhaustion. Replaces
        # the old hardcoded reserve_tokens("anthropic", 500) up front +
        # scattered, asymmetric releases.
        _res_tokens = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else 500
        reserve_tokens(provider, _res_tokens)
        # Start heartbeat so the user sees progress during long API calls.
        # 3s interval means first beat at 3s — within the "10s before any
        # indication" threshold the user cares about. Cancelled in finally.
        _hb_task = asyncio.create_task(
            _heartbeat_notify(ctx, model_name, provider, interval_s=5.0, warn_after_s=30.0)
        )
        try:
            with traced_span(
                "provider_call",
                tracer_name="llm_router.router",
                correlation_id=correlation_id,
                attempt=attempt,
                model=model,
                provider=provider,
                task_type=task_type,
            ) as provider_span:
                if task_type in MEDIA_TASK_TYPES:
                    response = await _call_media(task_type, provider, model_name, prompt,
                                                 _filter_media_params(task_type, media_params),
                                                 correlation_id=correlation_id)
                elif provider == "codex" and (
                    _brokered := await _maybe_broker_dispatch(
                        "codex", model_name,
                        await _cli_prompt_with_context(prompt, "codex", caller_context, config, _cli_scope_root(scope_root),
                                                       conversation=conversation, context_door=context_door),
                    )
                ) is not None:
                    # P1 phase 2: local Codex disabled (headless daemon) but the
                    # interactive session broker ran it with live credentials.
                    response = _brokered
                elif provider == "codex":
                    async def _codex_on_event(ev_type: str, text: str) -> None:
                        if ev_type == "item.completed" and text:
                            await _notify(ctx, "info", f"⚡ codex: {text}")
                        elif ev_type == "turn.started":
                            await _notify(ctx, "info", f"⏳ {model_name} — generating...")
                        elif ev_type == "turn.completed":
                            await _notify(ctx, "info", f"✓ {model_name} — {text}")
                    _codex_scope_root = _cli_scope_root(scope_root)
                    codex_result = await run_codex(
                        await _cli_prompt_with_context(prompt, "codex", caller_context, config, _codex_scope_root,
                                                       conversation=conversation, context_door=context_door),
                        model=model_name, on_event=_codex_on_event,
                        # OKF-SCOPE-06: context_root (not working_dir) — the
                        # session's project scope is for OKF retrieval only
                        # here, not for moving where the Codex subprocess runs.
                        context_root=_codex_scope_root,
                        caller=_codex_caller(),  # D-373: the Plus meter is reserved for agent-route
                    )
                    if not codex_result.success:
                        # The chain error below keeps only the first 200 chars;
                        # a usage-limit reset time can sit past that, so parse
                        # the full CLI output first.
                        _err = RuntimeError(
                            _format_subprocess_chain_error(
                                "Codex", codex_result.exit_code, codex_result.content
                            )
                        )
                        provider_reset.note_provider_error(
                            provider, _err, text=codex_result.content or "",
                            alternatives=[provider_from_model(m) for m in models_to_try[attempt:]],
                        )
                        raise _err
                    in_tokens = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                    out_tokens = max(1, len(codex_result.content) // 4)
                    response = LLMResponse(
                        content=codex_result.content,
                        model=f"codex/{model_name}",
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        cost_usd=0.0,
                        latency_ms=codex_result.duration_sec * 1000,
                        provider="codex",
                    )
                elif provider == "gemini_cli" and (
                    _brokered := await _maybe_broker_dispatch(
                        "gemini_cli", model_name,
                        await _cli_prompt_with_context(prompt, "gemini_cli", caller_context, config, _cli_scope_root(scope_root),
                                                       conversation=conversation, context_door=context_door),
                    )
                ) is not None:
                    # P1 phase 2: local Gemini CLI disabled but the session broker ran it.
                    response = _brokered
                elif provider == "gemini_cli":
                    async def _gemini_on_event(ev_type: str, text: str) -> None:
                        if text:
                            await _notify(ctx, "info", f"⚡ gemini: {text}")
                    _gemini_scope_root = _cli_scope_root(scope_root)
                    gemini_result = await run_gemini_cli(
                        await _cli_prompt_with_context(prompt, "gemini_cli", caller_context, config, _gemini_scope_root,
                                                       conversation=conversation, context_door=context_door),
                        model=model_name, on_event=_gemini_on_event,
                        # OKF-SCOPE-06: see the codex branch above.
                        context_root=_gemini_scope_root,
                    )
                    if not gemini_result.success:
                        # Same rationale as the Codex branch above: the chain
                        # error keeps only the first 200 chars, so parse the
                        # full CLI output for a reset time before truncating.
                        _err = RuntimeError(
                            _format_subprocess_chain_error(
                                "Gemini CLI",
                                gemini_result.exit_code,
                                gemini_result.content,
                            )
                        )
                        provider_reset.note_provider_error(
                            provider, _err, text=gemini_result.content or "",
                            alternatives=[provider_from_model(m) for m in models_to_try[attempt:]],
                        )
                        raise _err
                    in_tokens = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                    out_tokens = max(1, len(gemini_result.content) // 4)
                    response = LLMResponse(
                        content=gemini_result.content,
                        model=f"gemini_cli/{model_name}",
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        cost_usd=0.0,
                        latency_ms=gemini_result.duration_sec * 1000,
                        provider="gemini_cli",
                    )
                elif provider == "anthropic" and not tools and claude_offload_available(config):
                    # Claude Code CLI dispatch (subscription auth, no API key), taken
                    # ONLY when offload is truly available: subscription on + `claude`
                    # CLI installed + combined 5h/weekly pressure under the cap. When
                    # not available, anthropic/* falls through to the normal completion
                    # path (below) — so it degrades gracefully and stays mockable.
                    async def _claude_on_event(ev_type: str, text: str) -> None:
                        if text:
                            await _notify(ctx, "info", f"⚡ claude: {text}")
                    _claude_scope_root = _cli_scope_root(scope_root)
                    _claude_isolate = claude_resume.isolate_enabled(config)
                    # Isolated: the subprocess runs in a neutral empty dir (project settings and
                    # CLAUDE.md resolve from the cwd); the resume key must carry that same dir.
                    _claude_cwd = (claude_agent_isolated_cwd()[0] if _claude_isolate else None) or os.getcwd()
                    _claude_moved = _claude_isolate and _claude_cwd != os.getcwd()
                    _key, _entry = claude_resume.plan(
                        config, model_name, _claude_scope_root, _claude_cwd,
                        conversation=conversation)
                    _discarded: float | None = 0.0
                    try:
                        while True:
                            # ONE call site. A resumed turn sends only the new request (the CLI
                            # session already holds the history and the injected context) plus
                            # any explicit caller_context. A fresh turn folds the session buffer
                            # exactly as before. Pass 2 happens only when settle() refuses a
                            # resumed answer, with the entry cleared. The key stays in flight
                            # until the finally below, so a concurrent call runs fresh.
                            claude_result = await run_claude(
                                claude_resume.resume_prompt(prompt, caller_context) if _entry is not None else
                                await _cli_prompt_with_context(prompt, "anthropic", caller_context, config, _claude_scope_root,
                                                               conversation=conversation, context_door=context_door),
                                model=model_name, on_event=_claude_on_event,
                                # OKF-SCOPE-06: see the codex branch above.
                                context_root=_claude_scope_root,
                                # Only the subprocess cwd moves; context scoping is untouched.
                                **({"subprocess_cwd": _claude_cwd} if _claude_moved else {}),
                                resume_session_id=_entry.session_id if _entry is not None else None,
                                # --output-format json: session id + per-call tokens for the ledger.
                                structured=claude_resume.enabled(config),
                                inject_context=_entry is None,
                                isolate=claude_resume.isolate_enabled(config),
                            )
                            _settled = claude_resume.settle(_key, _entry, claude_result)
                            if not _settled.retry:
                                break
                            _discarded = (None if _discarded is None or _settled.discarded_cost_usd is None
                                          else _discarded + _settled.discarded_cost_usd)
                            _entry = None
                    finally:
                        claude_resume.release(_key)
                    if not claude_result.success:
                        # Same rationale as the Codex branch above: the chain
                        # error keeps only the first 200 chars, so parse the
                        # full CLI output for a reset time before truncating.
                        _err = RuntimeError(
                            _format_subprocess_chain_error(
                                "Claude CLI",
                                claude_result.exit_code,
                                claude_result.content,
                            )
                        )
                        provider_reset.note_provider_error(
                            provider, _err, text=claude_result.content or "",
                            alternatives=[provider_from_model(m) for m in models_to_try[attempt:]],
                        )
                        raise _err
                    in_tokens = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                    out_tokens = max(1, len(claude_result.content) // 4)
                    # Use the CLI's own per-call usage when available.
                    _cli_usage = getattr(claude_result, "usage", None)
                    if _cli_usage is not None:
                        in_tokens = _cli_usage.get("input", in_tokens)
                        out_tokens = _cli_usage.get("output", out_tokens)
                    response = LLMResponse(
                        content=claude_result.content,
                        model=f"anthropic/{model_name}",
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        cost_usd=0.0,
                        latency_ms=claude_result.duration_sec * 1000,
                        provider="anthropic",
                        cache_creation_input_tokens=_cli_usage.get("cache_write", 0) if _cli_usage else 0,
                        cache_read_input_tokens=_cli_usage.get("cache_read", 0) if _cli_usage else 0,
                        # What the call would cost on the metered API (incl. a discarded retry's);
                        # None when the CLI did not report it. NOT billed: cost_usd stays 0.0.
                        api_equivalent_cost_usd=(None if _settled.api_cost_usd is None or _discarded is None
                                                 else _settled.api_cost_usd + _discarded),
                        cli_session_resumed=_settled.resumed,
                        # The CLI writes its prompt cache with the 1-hour TTL (probe 2026-11-23:
                        # $4.00/M on Sonnet 5.5 = 2.0x input); cost.log_usage prices on that.
                        cache_write_1h=_cli_usage is not None,
                    )
                    if _discarded != 0.0:
                        # After a discarded retry the token fields are the FINAL call's only (a
                        # failed call reports none); api_equivalent_cost_usd adds the discarded
                        # call's cost when known and is None when it is not.
                        log.info("claude offload: resumed answer discarded and redone fresh "
                                 "(tokens are the final call's; discarded cost %s)",
                                 "unknown" if _discarded is None else f"${_discarded:.6f}")
                else:
                    response = await _call_text(
                        model, prompt, system_prompt, temperature, max_tokens, task_type,
                        caller_context=caller_context,
                        conversation=conversation,
                        context_door=context_door,
                        user_prompt=user_prompt,
                        scope_root=scope_root,
                        use_thinking=use_thinking,
                        correlation_id=correlation_id,
                        tools=tools, tool_choice=tool_choice,
                    )

                set_span_attributes(
                    provider_span,
                    response_model=response.model,
                    response_provider=response.provider,
                    cost_usd=response.cost_usd,
                    latency_ms=response.latency_ms,
                )

            # ── Contract verification gates (v8.8.0) ────────────────────────
            # Build implicit contract and verify response passes gates.
            # On gate failure, skip to next model (same as provider error).
            _contract = build_contract(
                contract_id=correlation_id,
                task_type=task_type,
                complexity=c,
                model=model,
            )
            if _contract.gates and task_type not in MEDIA_TASK_TYPES and not response.tool_calls:
                _gates_passed, _gate_results = run_gates(_contract, response.content)
                if not _gates_passed:
                    _failed = [r for r in _gate_results if not r.passed]
                    _fail_summary = "; ".join(f"{r.gate.value}: {r.reason}" for r in _failed)
                    log.info(
                        "Gate verification failed on %s: %s — trying next model",
                        model, _fail_summary,
                    )
                    route_log.info(
                        "gate_verification_failed",
                        correlation_id=correlation_id,
                        model=model,
                        gates_failed=_fail_summary,
                    )
                    chain_errors.append((model, f"gate_failed: {_fail_summary}"))
                    _failed_attempt_cost += float(response.cost_usd or 0.0)  # billable, rejected
                    _emit_ledger_attempt(
                        response, model, task_type, profile,
                        event_type="attempt_rejected", rejected=True,
                        rejection_reason=f"gate_failed:{_fail_summary}",
                        correlation_id=correlation_id,
                        ledger_route_id=ledger_route_id,
                    )
                    _remember_rejected(response)  # exhaustion floor (lever ①)
                    continue
            else:
                _gate_results = []

            # ── P2: quality-gated escalation ─────────────────────────────────
            # Score the cheap answer with content heuristics (no LLM call). If it
            # is inadequate AND a pricier fallback remains AND we have not already
            # escalated this dispatch, treat it as a soft miss and advance the
            # chain — exactly like a failed gate above. Always record the score so
            # `should_skip_model` keeps learning, even when we don't escalate
            # (last model in chain, media task, or feature disabled).
            # A text job (`_own_acceptance_check`) is neither scored nor recorded: see its definition.
            if (
                _escalate_on_quality
                and not _own_acceptance_check
                and task_type not in MEDIA_TASK_TYPES
                and not response.tool_calls
            ):
                try:
                    from llm_router.quality_feedback import record_quality, score_response
                    _qs = score_response(response.content, task_type.value, model, c.value)
                    record_quality(model, task_type.value, c.value, _qs.score)
                    # Guards (see escalation-state block): a short answer to a short
                    # prompt is proportionate; escalating a SIMPLE task into a slow
                    # reasoning model buys latency not quality; and escalation must
                    # not compound latency on an already-slow dispatch.
                    _next_model = models_to_try[attempt] if attempt < len(models_to_try) else ""
                    # The user's words, not the assembled context — see the
                    # `user_prompt` parameter. Injected material is not intent.
                    _intent_text = user_prompt if user_prompt is not None else prompt
                    _short_prompt = (len(_intent_text) // 4) < _escalate_min_prompt_tokens
                    _slow_target = (
                        c == Complexity.SIMPLE
                        and any(mk in _next_model for mk in _SLOW_MODEL_MARKERS)
                    )
                    _over_budget = (time.monotonic() - _dispatch_started) >= _escalate_deadline_s
                    if (
                        not _escalated
                        and attempt < len(models_to_try)
                        and _qs.score < _escalate_threshold
                        and not _short_prompt
                        and not _slow_target
                        and not _over_budget
                    ):
                        _escalated = True
                        log.info(
                            "Quality-gated escalation: %s scored %.2f (< %.2f) on "
                            "%s/%s — escalating to %s",
                            model, _qs.score, _escalate_threshold,
                            task_type.value, c.value, _next_model,
                        )
                        route_log.info(
                            "quality_escalation",
                            correlation_id=correlation_id,
                            model=model,
                            score=_qs.score,
                            threshold=_escalate_threshold,
                            reasons=list(_qs.reasons),
                        )
                        chain_errors.append((model, f"low_quality:{_qs.score:.2f}"))
                        _failed_attempt_cost += float(response.cost_usd or 0.0)  # billable, rejected
                        _emit_ledger_attempt(
                            response, model, task_type, profile,
                            event_type="attempt_rejected", rejected=True,
                            rejection_reason=f"low_quality:{_qs.score:.2f}",
                            correlation_id=correlation_id,
                            ledger_route_id=ledger_route_id,
                        )
                        await _notify(
                            ctx, "info",
                            f"↑ escalating: {model_name} answer scored "
                            f"{_qs.score:.2f} (<{_escalate_threshold:.2f})",
                        )
                        _remember_rejected(response)  # exhaustion floor (lever ①)
                        continue
                except Exception as _esc_err:  # never let scoring break routing
                    log.debug("quality escalation check skipped: %s", _esc_err)

            tracker.record_success(provider)
            await cost.log_usage(
                response, task_type, profile, correlation_id=correlation_id,
                reason=REASON_ROUTER_CHAIN,
            )
            # Phase 0 (Gap 1): credit the realistic $ baseline + classifier/failed-
            # attempt cost ONCE, on the accepted attempt only (R6 — rejected
            # attempts above stay cost-only). Fail-open: a computation error here
            # must never break the routed turn or drop the accepted ledger row.
            _classifier_cost_usd = (
                classification_data.get("classifier_cost_usd", 0.0)
                if classification_data else 0.0
            )
            try:
                _baseline_model = _pricing.savings_baseline_model()
                _baseline_equivalent_cost_usd = cost._get_baseline_cost(
                    response.input_tokens or 0, response.output_tokens or 0, _baseline_model,
                )
            except Exception as exc:
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-BASELINE-COST", exc)
                _baseline_equivalent_cost_usd = None
            # Phase 0 (Gap 2): baseline_tokens is the actual_proxy for
            # quota-tokens-saved — the actual input+output token count on
            # this accepted attempt, used downstream (subscription host_mode)
            # in place of a fabricated $ baseline.
            _baseline_tokens = (response.input_tokens or 0) + (response.output_tokens or 0)
            _emit_ledger_attempt(
                response, model, task_type, profile,
                event_type="attempt_completed", accepted=True,
                correlation_id=correlation_id,
                classifier_cost_usd=_classifier_cost_usd,
                failed_attempt_cost_usd=_failed_attempt_cost,
                baseline_equivalent_cost_usd=_baseline_equivalent_cost_usd,
                baseline_tokens=_baseline_tokens,
                ledger_route_id=ledger_route_id,
            )
            _emit_ledger_terminal(correlation_id, "accepted", route_succeeded=True)
            # P1-7: the token reservation is released in this attempt's finally.

            # ── Store receipt + track reclaimed tokens (v8.8.0) ────────────
            _receipt = compute_receipt(
                contract=_contract,
                gate_results=_gate_results,
                latency_ms=response.latency_ms,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                cost_usd=response.cost_usd,
            )
            # Fire-and-forget receipt storage (never blocks response).
            # Tracked so shutdown can drain it — an untracked pending write
            # leaks its aiosqlite connection when the loop closes.
            _spawn_bg(store_receipt(_receipt), name="store_receipt")
            # Bridge the receipt into ~/.llm-router/savings_log.jsonl so the
            # dashboard / session-end summary see gateway-routed calls too.
            # Without this, JSONL consumers showed $0 while receipts.db had
            # hundreds of rows (2026-07-12). Sync append, fire-and-forget —
            # the helper swallows all errors internally.
            try:
                from llm_router.hooks.savings_logger import log_receipt_savings
                log_receipt_savings(
                    _receipt,
                    session_id=os.environ.get("LLM_ROUTER_SESSION_ID", "") or correlation_id or "",
                )
            except Exception as _sl_err:
                log.debug("savings_log bridge skipped: %s", _sl_err)

            # CHZ-AUD-B-05: single shared finalization for the post-success
            # side-effects (session-spend meter, North-Star route-quality ledger,
            # context buffers, routing-decision analytics + usage auto-logging,
            # daily-spend alert, semantic-cache store). The emergency BUDGET
            # fallback path calls the SAME helper, so the two paths can no longer
            # drift. All sub-steps are fail-open.
            #
            # CHZ-AUD (RED-1 re-audit): this call MUST be isolated in its own
            # try/except, distinct from the per-model provider-error handler below.
            # Otherwise a bug inside finalization (which runs AFTER cost.log_usage
            # + the attempt_completed ledger row) is caught by that handler, logged
            # as "model failed", written as a CONTRADICTORY attempt_failed for the
            # same attempt, and the already-generated, already-billed response is
            # discarded and a second real provider call is made. Finalization is
            # telemetry — it must never fail the routed turn.
            _budget_warning = ""
            try:
                _budget_warning = await _finalize_successful_route(
                    response=response,
                    model=model,
                    provider=provider,
                    task_type=task_type,
                    profile=profile,
                    prompt=prompt,
                    classification_data=classification_data,
                    chain_attempts=chain_attempts,
                    chain_errors=chain_errors,
                    correlation_id=correlation_id,
                    failed_attempt_cost=_failed_attempt_cost,
                    config=config,
                    receipt=_receipt,
                    suppress_ledger=suppress_ledger,
                    effective_complexity=effective_complexity,
                    semantic_key=semantic_key,
                )
            except Exception as _fin_err:  # noqa: BLE001 — finalize never fails the turn
                log.warning("finalize_successful_route failed (non-fatal): %s", _fin_err)

            # Enhanced notification showing provider for QUOTA_BALANCED
            provider_tag = f" [{response.provider.upper()}]" if profile == RoutingProfile.QUOTA_BALANCED else ""
            _done_msg = f"✅ {model_name}{provider_tag} — {response.latency_ms:.0f}ms · ${response.cost_usd:.6f}"
            await _notify(ctx, "info", _done_msg)

            # Log routing decision with quota context
            route_log.info(
                "routing_decision",
                correlation_id=correlation_id,
                task_type=task_type.value,
                complexity=effective_complexity,
                profile=profile.value,
                model=response.model,
                provider=response.provider,
                cost_usd=response.cost_usd,
                latency_ms=response.latency_ms,
            )

            # Additional log for QUOTA_BALANCED to show which provider was selected
            if profile == RoutingProfile.QUOTA_BALANCED:
                log.info(
                    "📊 QUOTA_BALANCED model selected: %s (%s provider) | Cost: $%.6f | Latency: %.0fms",
                    response.model,
                    response.provider.upper(),
                    response.cost_usd,
                    response.latency_ms,
                )
            set_span_attributes(
                route_span,
                final_model=response.model,
                final_provider=response.provider,
                cost_usd=response.cost_usd,
                latency_ms=response.latency_ms,
                attempts=attempt,
            )

            # (Daily-spend alert + semantic-cache store now run inside
            # _finalize_successful_route — CHZ-AUD-B-05 — so both the primary and
            # the emergency BUDGET fallback paths perform them identically.)

            async with _budget_lock():
                _pending_spend = max(0.0, _pending_spend - _reservation)
            return _enrich_response(
                response, classification_data, effective_complexity,
                task_type, chain_attempts,
                failed_attempt_cost=_failed_attempt_cost,  # RED1-8-01
                chain_errors=chain_errors,
                budget_warning=_budget_warning,
            )

        except Exception as e:
            from llm_router.eligibility_routing import OverflowSwitchRefused as _OverflowRefused
            from llm_router.local_privacy import PrivateEndpointRefused as _EndpointRefused
            if isinstance(e, (_OverflowRefused, _EndpointRefused)):
                # LC-12g: a policy refusal, not a provider fault. No health failure (two would bench the
                # daemon), no attempt_failed row, no "failed ... trying next"; the walk stops. llm_text_job
                # reads the cause off the exhaustion error. LC-12h: nor a chain error (no fallback occurred).
                await _notify(ctx, "warning", f"{model}: local-only call refused ({e}) - stops here")
                route_log.warning(
                    "routing_policy_refusal",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    error_type=type(e).__name__,
                    fallback_reason=("overflow_switch_refused" if isinstance(e, _OverflowRefused)
                                     else "private_endpoint_refused"),
                )
                last_error = e
                break
            _note_local_timeout(model, e)  # LOCAL-TIMEOUT-1
            _model_missing = _note_local_missing(model, e)  # PHANTOM-LOCAL-1
            if model.startswith("ollama/") and _is_timeout_error(e):
                _local_timed_out_in_call = True  # N22
            # A reported reset time ("try again at 06:39", Retry-After: 7200,
            # anthropic-ratelimit-*-reset) benches the provider until then,
            # across processes. Independent of the classification below: the
            # Codex usage-limit text is not recognised as a rate limit.
            provider_reset.note_provider_error(
                provider, e, _response_headers(e),
                alternatives=[provider_from_model(m) for m in models_to_try[attempt:]],
            )
            is_rate_limit = _is_rate_limit_error(e)
            is_content_filter = not is_rate_limit and _is_content_filter_error(e)
            is_auth = not is_rate_limit and not is_content_filter and _is_auth_error(e)
            from llm_router.mcp_door import AttemptCapExceeded as _AttemptCapExceeded
            if isinstance(e, _AttemptCapExceeded):
                # D-141/D-154: a door-imposed cap is not a provider fault. Keep its
                # own reason and no health failure; only the local model's order
                # changes via LOCAL-TIMEOUT-1, leaving other Ollama models available.
                _note_local_timeout(model)
                await _notify(ctx, "warning", f"{model} hit the MCP deadline cap — trying next...")
                route_log.warning(
                    "routing_fallback",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    error_type=type(e).__name__,
                    fallback_reason="deadline_cap",
                )
            elif is_rate_limit:
                await _notify(ctx, "warning", f"{model} rate-limited — switching provider...")
                log.warning("Rate limit on %s, switching to next", model)
                route_log.warning(
                    "routing_fallback",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    error_type=type(e).__name__,
                    fallback_reason="rate_limit",
                )
                # Extract Retry-After header if available for more accurate cooldown
                retry_after = _extract_retry_after(e)
                tracker.record_rate_limit(provider, cooldown_seconds=retry_after)
            elif is_content_filter:
                log.info("Content filter on %s, trying next model silently", model)
            elif is_auth:
                hint = _auth_error_hint(provider)
                await _notify(ctx, "warning", hint)
                log.warning("Auth error on %s: %s", model, e)
                route_log.warning(
                    "routing_fallback",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    error_type=type(e).__name__,
                    fallback_reason="auth_error",
                )
                tracker.record_failure(provider)
            else:
                await _notify(ctx, "warning", f"{model} failed: {e} — trying next...")
                log.warning("Model %s failed: %s", model, e)
                route_log.warning(
                    "routing_fallback",
                    correlation_id=correlation_id,
                    model=model,
                    provider=provider,
                    error_type=type(e).__name__,
                    fallback_reason="provider_error",
                )
                if not _model_missing:
                    # One model Ollama does not have says nothing about Ollama: counting it benched
                    # every installed model behind it (PHANTOM-LOCAL-1).
                    tracker.record_failure(provider)
            # CHZ-AUD-A-01: record the FAILED provider attempt in the execution
            # ledger. Provider errors (rate-limit/auth/outage/generic) were
            # invisible to the ledger — only accepted/rejected attempts emitted —
            # so cost/savings dashboards under-counted real attempts. Fail-open.
            import types as _types_a01
            _emit_ledger_attempt(
                _types_a01.SimpleNamespace(
                    provider=provider, cost_usd=0.0, input_tokens=0,
                    output_tokens=0, model=model, latency_ms=0.0,
                ),
                model, task_type, profile,
                event_type="attempt_failed",
                correlation_id=correlation_id,
                rejection_reason=f"{type(e).__name__}: {e}"[:200],
                ledger_route_id=ledger_route_id,
            )
            last_error = e
            chain_errors.append((model, f"{type(e).__name__}: {e}"))
            continue
        finally:
            # Cancel heartbeat task — fires on success, failure, and unexpected exits.
            _hb_task.cancel()
            try:
                await _hb_task
            except asyncio.CancelledError:
                pass
            # P1-7: release this attempt's reservation against the same provider
            # it was reserved on — fires on success-return, fallback continue,
            # and any unexpected exit, so the pressure oracle never leaks.
            release_tokens(provider, _res_tokens)

    # LOCAL-OVERRIDE-1: an explicit override of a model on the user's own machine
    # fails instead of walking the BUDGET chain, which can hold paid cloud models.
    # A prompt sent to a local server must not leave the machine because that
    # server is down. A cloud override keeps the fallback (owner decision).
    # The provider is the part before the first "/": a bare "ollama" is a valid
    # override (see the format check in _build_and_filter_chain).
    _local_override = (
        bool(model_override)
        and model_override.split("/", 1)[0] in _QA_STRIP_PROVIDERS
    )
    _would_fall_back = profile != RoutingProfile.BUDGET and task_type not in MEDIA_TASK_TYPES
    if _local_override and _would_fall_back:
        log.warning(
            "Explicit local override %s exhausted; BUDGET emergency fallback skipped",
            model_override,
        )
        route_log.info(
            "emergency_fallback_skipped",
            correlation_id=correlation_id,
            reason="local_model_override",
            model=model_override,
        )

    # ── Emergency fallback: try BUDGET chain when primary chain exhausts ────
    # LC-12b / D-277: a pass-routed text job (flag unset) never walks the BUDGET chain, which can hold paid
    # cloud models; the primary chain is the passed local model alone, so exhausting it is the end.
    # LC-12h: nor does a call the secret door made local-only (the BUDGET chain can hold cloud models).
    from llm_router import eligibility_routing, local_privacy
    _pass_only_call = eligibility_routing.pass_only_call(eligibility_exempt_reason)
    _secret_call = local_privacy.secret_dispatch_active()
    _sub_prefix = _subscription_blocked_prefix(sub_blocked_name, config)
    _sub_dropped = False  # UN-09b S1: the block removed an entry from the emergency chain
    if (_pass_only_call or _secret_call) and _would_fall_back:
        route_log.info(
            "emergency_fallback_skipped",
            correlation_id=correlation_id,
            reason="pass_only_text_job" if _pass_only_call else "secret_local_only",
        )
    if _would_fall_back and not _local_override and not _pass_only_call and not _secret_call:
        await _notify(
            ctx, "warning",
            f"⚠️  {profile.value} chain exhausted — trying budget models as fallback"
        )
        log.warning(
            "Primary %s chain exhausted, attempting BUDGET emergency fallback",
            profile.value
        )
        emergency_chain = await _build_and_filter_chain(
            task_type, RoutingProfile.BUDGET, None, complexity_hint, Complexity.SIMPLE, config
        )
        if _sub_prefix:  # UN-09b S1: the named request's block holds on this chain too
            _kept = [m for m in emergency_chain if not m.startswith(_sub_prefix)]
            _sub_dropped = len(_kept) < len(emergency_chain)
            emergency_chain = _kept
        # D-116: apply shared Q&A ordering here too; timeout demotion below still wins.
        emergency_chain = _strip_local_for_qa(emergency_chain, task_type)
        emergency_chain = _drop_failed_eligibility(  # F106: the call's lane tier, not BUDGET's
            emergency_chain, task_type, lane_complexity or c, eligibility_exempt_reason
        )
        if emergency_chain and capability_needs is not None:
            # P2.4: the emergency chain is filtered too; the primary chain already was.
            from llm_router import capability_filter as _cf
            emergency_chain = _cf.filter_chain(emergency_chain, capability_needs)
        if emergency_chain and emergency_chain != _chain_as_built:
            emergency_chain = _demote_timed_out_local(_drop_missing_local(emergency_chain))  # LOCAL-TIMEOUT-1
            for attempt, model in enumerate(emergency_chain, start=len(models_to_try) + 1):
                provider = provider_from_model(model)
                model_name = model.split("/", 1)[1] if "/" in model else model

                if not tracker.is_healthy(provider):
                    log.info("Skipping unhealthy provider in emergency fallback: %s", provider)
                    continue

                # T3-S1: apply the per-turn cost cap to the emergency
                # chain too — a tighter cap that can't be met by any
                # provider must still raise rather than bypass via
                # fallback. Same projection helper as the primary loop.
                if max_cost_per_task is not None and max_cost_per_task > 0:
                    try:
                        from llm_router.session_spend import _estimate_cost as _est_per_model_eb
                        est_in_eb = max(1, (len(prompt) + _messages_chars(conversation)) // 4)
                        est_out_eb = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else 500
                        projected_eb = _est_per_model_eb(model, est_in_eb, est_out_eb)
                    except Exception as exc:
                        from llm_router import failopen
                        failopen.record("CHZ-FO-ROUTER-TASK-PROJECTION", exc, detail=str(model))
                        projected_eb = float("inf")
                    if projected_eb > max_cost_per_task:
                        cost_skipped.append((model, projected_eb))
                        continue

                # P1-7: same per-attempt symmetric reservation as the primary
                # loop — the emergency path previously never released, leaking
                # the up-front reservation whenever a budget fallback succeeded.
                _res_tokens = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else 500
                reserve_tokens(provider, _res_tokens)
                try:
                    await _notify(ctx, "info", f"⏳ {model_name} (emergency fallback) working...")

                    if task_type in MEDIA_TASK_TYPES:
                        response = await _call_media(
                            task_type, provider, model_name, prompt,
                            _filter_media_params(task_type, media_params),
                            correlation_id=correlation_id
                        )
                    else:
                        response = await _call_text(
                            model, prompt, system_prompt, temperature, max_tokens, task_type,
                            caller_context=caller_context,
                            conversation=conversation,
                            context_door=context_door,
                            user_prompt=user_prompt,
                            scope_root=scope_root,
                            use_thinking=use_thinking,
                            correlation_id=correlation_id,
                            tools=tools, tool_choice=tool_choice,
                        )

                    tracker.record_success(provider)
                    await cost.log_usage(
                        response, task_type, RoutingProfile.BUDGET,
                        correlation_id=correlation_id,
                        reason=REASON_ROUTER_BUDGET_FALLBACK,
                    )
                    # Phase 0 (Gap 1): symmetric with the primary accepted-attempt
                    # site above — same fail-open baseline derivation.
                    _classifier_cost_usd_eb = (
                        classification_data.get("classifier_cost_usd", 0.0)
                        if classification_data else 0.0
                    )
                    try:
                        _baseline_model_eb = _pricing.savings_baseline_model()
                        _baseline_equivalent_cost_usd_eb = cost._get_baseline_cost(
                            response.input_tokens or 0, response.output_tokens or 0, _baseline_model_eb,
                        )
                    except Exception as exc:
                        from llm_router import failopen
                        failopen.record("CHZ-FO-ROUTER-BASELINE-COST-EB", exc)
                        _baseline_equivalent_cost_usd_eb = None
                    # Phase 0 (Gap 2): symmetric with the primary accepted-attempt
                    # site above — actual_proxy baseline_tokens.
                    _baseline_tokens_eb = (response.input_tokens or 0) + (response.output_tokens or 0)
                    _emit_ledger_attempt(
                        response, model, task_type, RoutingProfile.BUDGET,
                        event_type="attempt_completed", accepted=True,
                        correlation_id=correlation_id,
                        classifier_cost_usd=_classifier_cost_usd_eb,
                        failed_attempt_cost_usd=_failed_attempt_cost,
                        baseline_equivalent_cost_usd=_baseline_equivalent_cost_usd_eb,
                        baseline_tokens=_baseline_tokens_eb,
                        ledger_route_id=ledger_route_id,
                    )
                    _emit_ledger_terminal(correlation_id, "accepted", route_succeeded=True)

                    # CHZ-AUD-B-05: record the winning budget model in the chain
                    # BEFORE finalization so the route-quality ledger sees it, then
                    # run the SAME finalization helper the primary path uses. The
                    # emergency path previously skipped the session-spend meter,
                    # route-quality ledger, context buffers, routing-decision
                    # analytics, daily-spend alert and semantic cache entirely.
                    chain_attempts.append(model)
                    _budget_warning = ""
                    try:
                        _budget_warning = await _finalize_successful_route(
                            response=response,
                            model=model,
                            provider=provider,
                            task_type=task_type,
                            profile=profile,
                            prompt=prompt,
                            classification_data=classification_data,
                            chain_attempts=chain_attempts,
                            chain_errors=chain_errors,
                            correlation_id=correlation_id,
                            failed_attempt_cost=_failed_attempt_cost,
                            config=config,
                            receipt=None,
                            suppress_ledger=suppress_ledger,
                            effective_complexity=effective_complexity,
                            semantic_key=semantic_key,
                        )
                    except Exception as _fin_err:  # noqa: BLE001 — finalize never fails the turn
                        log.warning("finalize_successful_route (emergency) failed (non-fatal): %s", _fin_err)

                    route_log.info(
                        "emergency_fallback_success",
                        correlation_id=correlation_id,
                        task_type=task_type.value,
                        original_profile=profile.value,
                        fallback_model=response.model,
                        fallback_provider=response.provider,
                        cost_usd=response.cost_usd,
                        latency_ms=response.latency_ms,
                    )

                    await _notify(
                        ctx, "info",
                        f"✅ Emergency fallback {model_name} — {response.latency_ms:.0f}ms · ${response.cost_usd:.6f}"
                    )

                    async with _budget_lock():
                        _pending_spend = max(0.0, _pending_spend - _reservation)
                    return _enrich_response(
                        response, classification_data, effective_complexity,
                        task_type, chain_attempts,
                        failed_attempt_cost=_failed_attempt_cost,  # RED1-8-01
                        chain_errors=chain_errors,
                        budget_warning=_budget_warning,
                    )

                except Exception as e:
                    _note_local_timeout(model, e)  # LOCAL-TIMEOUT-1: same as the primary loop
                    _note_local_missing(model, e)  # PHANTOM-LOCAL-1: same as the primary loop
                    chain_attempts.append(model)
                    log.warning(
                        "Emergency fallback model %s failed: %s", model, e
                    )
                    provider_reset.note_provider_error(
                        provider, e, _response_headers(e),
                        alternatives=[provider_from_model(m) for m in emergency_chain[attempt - len(models_to_try):]],
                    )
                    # CHZ-AUD-A-01 (sibling): the emergency BUDGET fallback loop's
                    # provider-failure path must record the failed attempt in the
                    # execution ledger too — the primary loop already does, so
                    # leaving this out under-counted real billable attempts on any
                    # turn that fell through to the budget chain. Fail-open.
                    import types as _types_a01eb
                    _emit_ledger_attempt(
                        _types_a01eb.SimpleNamespace(
                            provider=provider, cost_usd=0.0, input_tokens=0,
                            output_tokens=0, model=model, latency_ms=0.0,
                        ),
                        model, task_type, RoutingProfile.BUDGET,
                        event_type="attempt_failed",
                        correlation_id=correlation_id,
                        rejection_reason=f"{type(e).__name__}: {e}"[:200],
                        ledger_route_id=ledger_route_id,
                    )
                    last_error = e
                    chain_errors.append((model, f"{type(e).__name__}: {e}"))
                    continue
                finally:
                    release_tokens(provider, _res_tokens)

    last_is_auth = last_error is not None and _is_auth_error(last_error)
    setup_hint = (
        " Run `llm-router setup` to configure provider API keys, or "
        "`llm-router doctor` to diagnose all issues."
        if last_is_auth else
        f" Run `{route_call('llm_health')}` to see circuit breaker status, or "
        "`llm-router doctor` to diagnose all issues."
    )
    set_span_attributes(
        route_span,
        attempts=len(models_to_try),
        last_error_type=type(last_error).__name__ if last_error else None,
    )
    async with _budget_lock():
        _pending_spend = max(0.0, _pending_spend - _reservation)
    # P1-7: no hardcoded token release here — each attempt released its own
    # reservation in its finally, so nothing is outstanding at chain exhaustion.

    # T3-S1: if the chain was exhausted *because* every candidate's
    # projected cost exceeded ``max_cost_per_task`` (no actual provider
    # errors, no successes), raise CostBudgetExceeded with the cheapest
    # projection so the caller knows what cap would have let the turn
    # run. This precedes the generic RuntimeError so the caller catches
    # the specific cost-cap signal.
    if max_cost_per_task is not None and cost_skipped and not chain_attempts:
        cheapest_model, cheapest_cost = min(cost_skipped, key=lambda kv: kv[1])
        raise CostBudgetExceeded(
            f"Per-task cost cap exceeded: cheapest available model "
            f"{cheapest_model} would cost ~${cheapest_cost:.4f}, cap is "
            f"${max_cost_per_task:.4f}. Raise max_cost_per_task or "
            f"allow a cheaper model in the chain.",
            projected_cost=cheapest_cost,
            cap=max_cost_per_task,
        )

    # T1-M3 + T3-XL1: if the chain was exhausted because every candidate
    # was refused by either the identity allow-list (RBAC) or the agent
    # routing policy, raise PermissionDenied with the first offending
    # pair so the caller can broaden the policy or change the chain.
    # Precedes the generic RuntimeError for the same reason as the
    # cost-cap raise.
    if (rbac_skipped or policy_skipped) and not chain_attempts and not cost_skipped:
        # GH#68: this used to raise `enterprise.rbac.PermissionDenied`, but that
        # module is not shipped, so the import itself raised ModuleNotFoundError
        # and hid the real reason for the refusal. The path is still very much
        # live — `rbac_skipped` is populated by the classification allowlist
        # (T4-M2), not by the removed enterprise RBAC — so it needs a real
        # exception rather than a dead import.
        # AC-6/INV-ROUTE-005: a pre-dispatch denial is a terminal 'cancelled' state
        # (no billable attempt was made) — record it instead of leaving it invisible.
        _emit_ledger_terminal(correlation_id, "cancelled", route_succeeded=False)
        _denied = rbac_skipped or policy_skipped
        _why = ", ".join(f"{m} ({reason})" for m, reason in _denied[:5])
        raise RoutingDenied(
            "Every candidate model was refused by policy before dispatch: "
            f"{_why}. Broaden the policy or change the chain."
        )

    # Build diagnostic chain summary showing every model that was tried
    chain_summary = ""
    if chain_errors:
        lines = [f"  {i+1}. {m}: {err}" for i, (m, err) in enumerate(chain_errors)]
        chain_summary = "\nChain failures:\n" + "\n".join(lines) + "\n"

    # Exhaustion floor (lever ①): the chain is exhausted, but if a model actually
    # produced an answer that was only rejected by a gate/quality *heuristic*, that
    # answer is a far better outcome than raising and returning nothing. Gates catch
    # garbage, not wrong answers — so return the best heuristic-rejected response as
    # a degraded floor rather than failing the whole route. This is the fix for the
    # clean-benchmark exhaustion (5 hard prompts → q=1): a real frontier answer was
    # discarded because it lacked Markdown markers. Only a genuine failure (no model
    # ever returned content) still raises.
    if _best_rejected is not None:
        log.warning(
            "Chain exhausted by heuristic rejections for %s/%s — returning best "
            "rejected answer as a degraded floor (%d chars from %s) instead of "
            "failing the route.%s",
            task_type.value, profile.value,
            len(_best_rejected.content), _best_rejected.model, chain_summary,
        )
        route_log.warning(
            "exhaustion_floor_returned",
            correlation_id=correlation_id,
            floor_model=_best_rejected.model,
            floor_chars=len(_best_rejected.content),
            chain_errors=[{"model": m, "reason": r} for m, r in chain_errors],
        )
        # The floor answer's cost is already in _failed_attempt_cost (billed when
        # rejected); accepting it here does not re-bill. Terminal state is 'accepted'
        # — an answer WAS returned — with the degradation captured in the logs above.
        _emit_ledger_terminal(correlation_id, "accepted", route_succeeded=True)
        # N22: the floor answer was served, so its real usage row (tokens, cost, provider, the caller's
        # session) must exist. Only the accepted-attempt path wrote one, so a floor-served call left
        # just the LEDGER-EVERY-EXIT-1 safety-net row (provider=none, error_unledgered_exit, success=0).
        # Rejected attempts never wrote usage, so this does not double count. Fail-open.
        try:
            await cost.log_usage(
                _best_rejected, task_type, profile, correlation_id=correlation_id,
                success=False, reason=cost.REASON_DEGRADED_FLOOR,
            )
        except Exception as _fu_err:  # noqa: BLE001 -- telemetry never fails the turn
            log.warning("exhaustion-floor usage row failed (non-fatal): %s", _fu_err)
        # RED1-8-01: the floor answer's own cost is ALREADY inside
        # _failed_attempt_cost (billed when it was rejected), so subtract it to
        # avoid double-counting — settlement adds response.cost_usd back.
        _floor_extra = max(0.0, _failed_attempt_cost - float(getattr(_best_rejected, "cost_usd", 0.0) or 0.0))
        # CHZ-AUD-B-05 (RED-1 re-audit): the exhaustion floor is a FOURTH success
        # path that returned content to the caller but skipped finalization — the
        # degraded answer never reached the context buffers or routing analytics.
        # served_from_cache=True records context + analytics without re-billing
        # (its cost is already accounted) or re-emitting a completion ledger row
        # (the 'accepted' terminal above is the signal). Fail-open.
        try:
            await _finalize_successful_route(
                response=_best_rejected,
                model=_best_rejected.model, provider=_best_rejected.provider,
                task_type=task_type, profile=profile, prompt=prompt,
                classification_data=classification_data,
                chain_attempts=chain_attempts, chain_errors=chain_errors,
                correlation_id=correlation_id, failed_attempt_cost=_floor_extra,
                config=config, receipt=None, served_from_cache=True,
                effective_complexity=effective_complexity,
                # T-08/T-10: EVERY candidate was gate-rejected and the best
                # rejected answer was served anyway. This row is the only
                # record that the caller got content the router did not
                # endorse, and it is stamped route_succeeded=False.
                ledger_outcome="degraded",
            )
        except Exception as _fin_err:  # noqa: BLE001 — finalize never fails the turn
            log.warning("finalize_successful_route (exhaustion-floor) failed (non-fatal): %s", _fin_err)
        return _enrich_response(
            _best_rejected, classification_data, effective_complexity,
            task_type, chain_attempts,
            failed_attempt_cost=_floor_extra,
            # T-10: the caller is getting content this router rejected. Say so.
            quality_degraded=True,
            quality_degraded_reason=(
                "every candidate was rejected by a dispatch gate; "
                "the best rejected answer was served"
            ),
            chain_errors=chain_errors,
        )

    _emit_ledger_terminal(correlation_id, "failed", route_succeeded=False)
    # C-01: and the quality ledger, which until now could not represent a failed
    # route at all. The execution ledger above has always recorded this; the file
    # every quality metric and Ground Truth sampling reads did not.
    _emit_quality_terminal(
        outcome="failed",
        correlation_id=correlation_id,
        task_type=task_type,
        profile=profile,
        chain_attempts=list(chain_attempts),
        chain_errors=list(chain_errors),
        prompt=prompt,
        complexity=effective_complexity,
        classification_method=_classification_method(classification_data),
    )
    # UN-09b S1: the base failure (same type and prefix: 502 at the doors, error_all_models_failed in the ledger;
    # a model WAS tried and failed, so this is not the no-provider refusal), with one fixed clause when the block
    # removed an emergency entry.
    _sub_note = f" {_sub_prefix}* was not tried: the named model is blocked in subscription mode." if _sub_dropped else ""
    # UX-25: the last chain row IS the last error, so printing both showed one message twice (a
    # 300-character memory-guard text twice in a row). When the chain ends with it, "Last error:"
    # names the type and points at that row; with no matching row the full text stays.
    _last_row = f"{type(last_error).__name__}: {last_error}" if last_error is not None else ""
    if chain_errors and chain_errors[-1][1] == _last_row:
        _last_clause = f"{type(last_error).__name__} (failure {len(chain_errors)} below)"
    else:
        _last_clause = str(last_error)
    raise RuntimeError(
        f"All models failed for {task_type.value}/{profile.value}.{_sub_note} "
        f"Last error: {_last_clause}.{chain_summary}{setup_hint}"
    ) from last_error  # LC-12g: llm_text_job reads an OverflowSwitchRefused cause


#: R15. Reported stop reasons that mean the generation did not complete
#: normally. Anything the backend does NOT report ("") is unknown, not failure.
_FAILED_FINISH_REASONS = frozenset({"content_filter", "length"})


def _finish_reason_is_failure(response) -> bool:
    """Did the backend say this generation did not finish cleanly?

    Kept as a named predicate rather than inlined at the one call site, so the
    set of reasons is greppable and so the accompanying counter has something
    to attach to. `tool_calls` is deliberately NOT here: since A.2-t it is how a
    tool-call answer ends, and the dispatch loop accepts it as a complete answer.
    """
    reason = getattr(response, "finish_reason", "") or ""
    if reason not in _FAILED_FINISH_REASONS:
        return False
    # No try/except. `failopen.record` never raises BY CONSTRUCTION — it runs
    # inside handlers that exist because propagating was unacceptable, and
    # `test_recording_never_raises_on_a_weird_exception` pins that. Wrapping it
    # was reflex, and the T-14 ratchet was right to flag it: a silent handler
    # in this module is indistinguishable from the ones this audit spent its
    # time removing, and a reader cannot tell a redundant one from a real one.
    from llm_router import failopen
    failopen.record(
        f"CHZ-FINISH-{reason.upper().replace('_', '-')}",
        detail=f"{getattr(response, 'provider', '?')}/"
               f"{getattr(response, 'model', '?')}",
    )
    return True


def _response_is_usable(text: str) -> bool:
    """Wrapper so a grounding import failure cannot break routing.

    The fallback is the OLD behaviour — "non-empty means success" — which is
    degraded, not broken. It is recorded because a silent degradation here would
    quietly restore the constant reward this change exists to remove.
    """
    try:
        from llm_router.grounding import response_is_usable
        return response_is_usable(text)
    except Exception as exc:                                 # noqa: BLE001
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-SUCCESS-SIGNAL", exc)
        return bool((text or "").strip())


def _route_error_reason(exc: BaseException) -> str:
    """The ``usage.reason`` code for a call that reached dispatch and failed (LEDGER-ERR-1)."""
    if isinstance(exc, asyncio.CancelledError):
        return REASON_ERROR_CANCELLED
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):  # incl. WallClockExceeded, DeadlineExceeded
        return REASON_ERROR_TIMEOUT
    if isinstance(exc, BudgetExceededError):
        return REASON_ERROR_BUDGET
    if isinstance(exc, RoutingDenied):
        return REASON_ERROR_DENIED
    if type(exc) is RuntimeError and str(exc).startswith("All models failed"):
        return REASON_ERROR_ALL_FAILED
    return REASON_ERROR_OTHER


async def _record_route_error(
    exc: BaseException,
    task_type: TaskType,
    profile: RoutingProfile,
    correlation_id: str,
    attempts: list[str],
    models_to_try: list[str],
    started_monotonic: float,
    complexity: str = "moderate",
    reason: str | None = None,
) -> None:
    """LEDGER-ERR-1: leave the failed call's one per-session ledger row. FAIL-OPEN.

    M0-3 rerun 2026-10-10: calls that ended in an MCP tool error (all providers timed out,
    every candidate skipped as unhealthy) wrote no ``usage`` / ``routing_decisions`` row,
    so per-session accounting could not see them. Every writer ran only on success.

    Runs from the three terminal handlers around dispatch. Shielded so a cancel that is
    already unwinding cannot abort the insert half way; ``cost.log_route_error`` skips the
    write when a row with this correlation id exists, so a late cancel after an answer was
    recorded does not add a second row.
    """
    try:
        import time as _time

        from llm_router.quality_feedback import is_skip_marker

        real = [a for a in attempts if not is_skip_marker(a)]
        attempted = real[-1] if real else (models_to_try[0] if models_to_try else None)
        await asyncio.shield(
            cost.log_route_error(
                task_type, profile,
                reason=reason or _route_error_reason(exc),
                correlation_id=correlation_id,
                attempted_model=attempted,
                latency_ms=(_time.monotonic() - started_monotonic) * 1000.0,
                complexity=complexity,
            )
        )
    except BaseException as _err:  # noqa: BLE001 — telemetry never changes the failure
        # A second cancel during the shielded write lands here too: the insert task keeps
        # running; the original exception is what the caller must see.
        log.debug("route-error usage row failed (non-fatal): %r", _err)


@_ci_scope.traced
async def route_and_call(
    task_type: TaskType,
    prompt: str,
    *,
    profile: RoutingProfile | None = None,
    complexity_hint: Complexity | str | None = None,
    system_prompt: str | None = None,
    model_override: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    media_params: dict | None = None,
    ctx: Any | None = None,
    classification_data: dict | None = None,
    caller_context: str | None = None,
    # Stage A: the project the CALLER is working in, for OKF retrieval scope.
    # Without it, scope falls back to this process's cwd — which for a long-lived
    # MCP server or gateway is wherever it happened to be launched, not where the
    # asker is. On the machine this was found on that is `$HOME`, so a question
    # about `_write_source_concept` retrieved nothing while 1068 documents about
    # that exact repository sat one directory away. See okf.find_relevant.
    project_root: str | Path | None = None,
    identity: TurnIdentity | None = None,
    max_cost_per_task: float | None = None,
    max_wall_clock_seconds: float | None = None,
    deadline_monotonic: float | None = None,
    idempotency_key: str | None = None,
    agent_session_id: str | None = None,
    suppress_ledger: bool = False,
    route_directive_id: str | None = None,
    messages: list[dict] | None = None,
    context_door: str = "gateway",
    tools: list[dict] | None = None,
    tool_choice: object | None = None,
    # F112 / D-242: internal. A caller whose output is gated by a mechanical acceptance check
    # with a fallback (llm_text_job, llm_edit) names itself here; the F106 failed-lane filter
    # then keeps the chain and only records ``eligibility_bypassed``. Never an MCP parameter.
    eligibility_exempt_reason: str | None = None,
    # LC-12h repair 1: the secret door's per-request override as a flag (the ``cloud:`` prompt prefix and the gateway
    # header do the same). The override is counted by category only.
    allow_cloud: bool = False,
) -> LLMResponse:
    """Route a request to the best available model and return the response.

    Full routing flow:
      1. **Budget check** — if a monthly budget is configured and exceeded,
         raise ``BudgetExceededError`` immediately (fail-fast).
      2. **Model chain** — resolve the ordered list of candidate models from
         the routing profile, or use ``model_override`` if provided.
      3. **Provider filter** — drop any models whose provider has no API key.
      4. **Health check** — skip providers the circuit breaker has marked
         unhealthy (too many recent failures).
      5. **Dispatch** — call the model via ``_call_text`` (LiteLLM) or
         ``_call_media`` (direct API), depending on ``task_type``.
      6. **Fallback** — on failure, record the error in the health tracker
         and try the next model in the chain.
      7. **Cost logging** — on success, log token usage and cost to SQLite.

    Args:
        task_type: What kind of task this is (query, code, image, etc.).
        prompt: The user's prompt text.
        profile: Explicit routing profile override (budget/balanced/premium).
            When omitted, profile is derived from complexity_hint. Prefer
            passing complexity_hint and letting the router pick the profile.
        complexity_hint: Task complexity — "simple", "moderate", or "complex".
            Drives profile selection: simple→BUDGET, moderate→BALANCED,
            complex→PREMIUM. Ignored when profile is explicitly set.
            When both are None, falls back to a fast prompt-length heuristic.
        system_prompt: Optional system prompt prepended to text LLM calls.
        model_override: Force a specific model, bypassing the routing table.
        temperature: Sampling temperature override for text calls.
        max_tokens: Max output tokens override for text calls.
        media_params: Extra keyword arguments forwarded to media generators
            (e.g. image size, video duration).
        ctx: MCP RequestContext for streaming progress notifications.
        classification_data: Optional dict with classification and recommendation
            metadata for quality logging. When provided, a routing decision is
            logged to the ``routing_decisions`` table after a successful call.
        caller_context: Optional context string from the MCP tool caller
            (e.g. recent conversation summary). Injected alongside session
            buffer and persistent history into the LLM messages.
        messages: Caller conversation so far as {"role", "content"} chat dicts,
            excluding the current request. prompt is sent verbatim and never
            trimmed; build_pack drops a trailing user message equal to it.
            None preserves existing behavior. Each attempt builds a pack
            (``door=context_door``) with its target provider, gating conversation at call time through
            session_store.allows_session_content (only local/ollama are privacy-local).
            Disallowed attempts receive just the request, plus explicit context.
            Leading assistant turns are dropped for API providers. Pack failures
            record CHZ-FO-ROUTER-<DOOR>-PACK and send the plain prompt. The semantic
            cache key includes a hash of messages to isolate conversations.
        context_door: The P1.1 door that supplied ``messages``; ``"gateway"``
            (the default; D-43(c)). The SDK door does not come through here: it
            packs inside its own build_chain/execute_chain path (D-98). It names
            the pack's door and the fail-open code (``CHZ-FO-ROUTER-GATEWAY-PACK``).
            Ignored when ``messages`` is None.
        tools, tool_choice: A.2-t, the caller's function-calling request in OpenAI form
            (gateway door). Only API models that can return tool calls are tried (the
            codex / gemini_cli CLI backends are out), and a tool-call reply is a usable
            answer: ``LLMResponse.tool_calls``. The caller bypasses the semantic cache
            (``semantic_cache.REQUEST_HAS_TOOLS``).
        deadline_monotonic: Track-3 agent-safety absolute deadline.
            When set, the routed turn refuses to start if
            ``time.monotonic()`` is already past this value (raises
            ``DeadlineExceeded`` before any provider is contacted),
            and otherwise caps its dispatch wall-clock at
            ``min(deadline_remaining, max_wall_clock_seconds)`` so a
            slow provider can't bleed past the workflow deadline.
            Designed to be set by a parent workflow and passed verbatim
            into every nested ``route_and_call`` so children inherit
            the same deadline without each level having to recompute
            it. Use ``time.monotonic()`` (not ``time.time()``) so the
            deadline is wall-clock-jump-resistant.
        idempotency_key: Track-3 agent-safety dedupe key. When the same
            key is presented again within the store's TTL window (default
            1 hour, override via ``LLM_ROUTER_IDEMPOTENCY_PATH`` for the
            store path), the original ``LLMResponse`` is returned
            **without contacting any provider** — no cost incurred and
            an audit row is written with
            ``outcome="idempotency_dedupe"``. The default of ``None``
            preserves pre-T3-M4 behaviour: every call hits the provider.
            Agent platforms set this on logically-identical retries so a
            crash-and-replay does not duplicate side effects or spend.
            Keys are opaque to llm_router; callers choose the hashing
            recipe that fits their workflow.
        max_wall_clock_seconds: Track-3 agent-safety wall-clock cap. When
            provided, the dispatch loop runs inside an ``asyncio.wait_for``
            shield of ``max_wall_clock_seconds``; on timeout the budget
            reservation is released, an audit row with
            ``action="timeout"`` is written, and ``WallClockExceeded``
            (a ``TimeoutError`` subclass carrying ``cap_seconds``) is
            raised. Use on agent workloads that must abort rather than
            burn provider time indefinitely. The cap covers the full
            chain walk including emergency fallback — a per-model
            timeout is not applied here.
        max_cost_per_task: Tier-2 / Track-3 agent-safety hard cap. When
            provided, the router computes a projected cost for each
            candidate model before dispatch (input + estimated output
            tokens × per-model rate) and **skips** any model whose
            projected cost would exceed this cap. If no model in the
            chain fits, ``CostBudgetExceeded`` is raised before any
            provider is contacted, so the caller pays nothing for the
            denial. Use this on agent workloads where a single turn
            should not be allowed to spend more than $X regardless of
            what the routing chain would otherwise pick.
        identity: Tier-1 audit attribution (``user_id`` + ``user_email`` +
            ``org_id``). When ``None`` (the default), the routing path
            resolves identity from the operator's env via
            :func:`llm_router.identity.current_identity` — so existing call
            sites continue to work unchanged. Every successful routed
            turn (cached hit included) appends one
            ``AuditEventType.ROUTING_DECISION`` row attributed to this
            identity. The write is best-effort: failures are logged at
            WARNING and never break the turn. Set
            ``LLM_ROUTER_AUDIT_DISABLED=1`` to skip the append entirely.

    Returns:
        An ``LLMResponse`` with the model output, cost, and latency.

    Raises:
        BudgetExceededError: Monthly spend has reached the configured limit.
        ValueError: No models available for the given task/profile combo.
        RuntimeError: All candidate models failed (wraps the last error).
    """
    config = get_config()
    skip_causes.begin()  # F23: fresh per-call list of passed-over entries
    # LC-12h: the per-request secret override (`cloud:` prefix) is read and stripped before anything sees the text.
    from llm_router import local_privacy as _lp
    prompt, _secret_override = _lp.split_override(prompt, system_prompt, caller_context)
    _secret_override = _lp.override_requested(prefix=_secret_override, flag=allow_cloud)
    correlation_id = uuid4().hex[:8]
    _call_started = time.monotonic()  # QHYG3: pre-dispatch refusals report the real elapsed time
    # Phase 0.5 (Option A sidecar bridge): when the hook minted a directive id
    # for this turn (threaded down from an MCP door), the BILLABLE-ROW
    # route_id uses that id so it matches the adoption row's route_id and the
    # execution ledger's join actually fires. None (all non-MCP callers/CLI/
    # tests) falls back to correlation_id — byte-identical to pre-0.5 behavior.
    # session_id resolution is UNCHANGED (still correlation_id-based).
    _ledger_route_id = route_directive_id or correlation_id

    # Tier-1 identity resolution. Done once per turn before any model call
    # so both the cached-hit and cold-fetched return paths share the same
    # ``TurnIdentity``. Resolution is env-driven and never raises.
    if identity is None:
        identity = current_identity()

    # F4: per-identity quota gate. Enterprise-gated (LLM_ROUTER_QUOTA_MODE; default
    # strict under enterprise, off in developer). strict + already-over-cap →
    # refuse BEFORE any reservation / dispatch / provider call (zero spend);
    # warn → breadcrumb + proceed. Post-success spend is recorded via
    # record_consumption() so the next over-cap call is refused.
    # 🥷 Backslash-security: Enforce auth/authz to prevent unauthorized access.
    _quota_mode, _quota_breached, _quota_info = check_quota(identity)
    if _quota_breached and _quota_mode in ("strict", "warn"):
        if _quota_mode == "strict":
            raise raise_quota_denied(_quota_info)

    # T3-M2: deadline pre-flight. If the parent workflow's deadline
    # has already passed, refuse to start any work — write a
    # best-effort audit row tagged ``outcome="deadline_exceeded"`` and
    # raise immediately. Done BEFORE the idempotency lookup so a
    # cached response isn't accidentally returned for a past-deadline
    # call. Uses time.monotonic() to be jump-resistant.
    if deadline_monotonic is not None:
        import time as _t_dl
        _dl_now = _t_dl.monotonic()
        _dl_remaining = deadline_monotonic - _dl_now
        if _dl_remaining <= 0:
            raise DeadlineExceeded(
                f"Routed turn refused: workflow deadline "
                f"{deadline_monotonic:.3f} (monotonic) already passed "
                f"by {-_dl_remaining:.3f}s before dispatch.",
                deadline_monotonic=deadline_monotonic,
                over_by_seconds=-_dl_remaining,
            )

    # T3-M4: idempotency dedupe BEFORE any reservation or dispatch.
    # When the caller supplies a key, a prior result (if any) is
    # returned immediately, no provider contacted, no spend incurred.
    # A best-effort audit row is written so the SIEM can see that the
    # turn was served from the dedupe store rather than the provider.
    # Failures of the dedupe store are logged at WARNING and never
    # break the turn — fail-open on the dedupe path.
    if idempotency_key:
        try:
            _cached_resp = _get_idempotency_store().lookup(idempotency_key)
        except Exception as _idem_err:  # noqa: BLE001 — fail-open
            log.warning("idempotency_lookup_failed", error=str(_idem_err))
            _cached_resp = None
        if _cached_resp is not None:
            # AC-6/INV-ROUTE-005: a cache hit is a real terminal outcome (no billable
            # attempt) — record it so every route ends in exactly one recorded state.
            _emit_ledger_terminal(correlation_id, "bypassed", route_succeeded=True, agent_session_id=agent_session_id)
            # CHZ-AUD-B-05 (sibling): idempotency dedupe is also a success path —
            # record the served exchange's context + analytics (served_from_cache
            # skips spend/ledger/store). Runs before profile resolution, so pass a
            # neutral profile default (only used by the skipped ledger block).
            # effective_complexity isn't computed yet at this point in the
            # function (that happens after profile resolution below), so derive
            # the same honest fallback from the raw complexity_hint here — this
            # only matters for the classification_data=None routing_decisions
            # row (#60), not for actual model selection on this cache-hit path.
            _pre_profile_complexity = (
                complexity_hint.value if hasattr(complexity_hint, "value")
                else str(complexity_hint or "moderate")
            )
            try:
                await _finalize_successful_route(
                    response=_cached_resp,
                    model=getattr(_cached_resp, "model", "cache") or "cache",
                    provider=getattr(_cached_resp, "provider", "cache") or "cache",
                    task_type=task_type,
                    profile=profile if profile is not None else RoutingProfile.BALANCED,
                    prompt=prompt, classification_data=classification_data,
                    chain_attempts=[], chain_errors=[], correlation_id=correlation_id,
                    failed_attempt_cost=0.0, config=config, receipt=None,
                    served_from_cache=True,
                    effective_complexity=_pre_profile_complexity,
                    # T-08: a keyed replay of an earlier answer. Distinct from a
                    # semantic cache hit — same prompt vs. same idempotency key.
                    ledger_outcome="deduplicated",
                )
            except Exception as _fin_err:  # noqa: BLE001 — dedupe fail-open: never break the served turn
                log.warning("finalize_successful_route (idempotency) failed (non-fatal): %s", _fin_err)
            return _cached_resp

    # T4-M1: prompt redaction immediately before the prompt heads to any
    # downstream component (context-prep, dispatcher, provider). Off by
    # default (LLM_ROUTER_REDACTION env unset / off); when on, the scrubbed
    # prompt replaces the original variable used throughout the rest of
    # the body. Counts are stashed for the success-path audit row.
    prompt, _redaction_counts = _maybe_redact(prompt)
    if messages:
        # The caller's history goes to the same providers as the prompt.
        messages, _msg_counts = _redact_messages(messages)
        for _k, _v in _msg_counts.items():
            _redaction_counts[_k] = _redaction_counts.get(_k, 0) + _v
    # Budget estimates see the history too; before P1.1 doors 6-7 it was inside prompt.
    _history_chars = _messages_chars(messages)

    # Tier-2 / partial OBS-001 — bind routing-turn identity into structlog
    # contextvars so every log line emitted by this turn (and any nested
    # call it makes) carries the same ``request_id`` / ``user_id`` /
    # ``org_id`` / ``agent_id`` keys without manual threading.
    #
    # ``request_id`` is the existing 8-hex correlation_id — repurposed so
    # operators have one consistent name across logs, audit rows, and any
    # future OTel spans. tenant_id is intentionally absent here; it lands
    # in Tier 3 once the multi-tenancy product decision is made.
    import structlog
    _ctx_payload = {
        "request_id": correlation_id,
        "user_id": identity.user_id,
        "org_id": identity.org_id,
    }
    if identity.agent_id:
        _ctx_payload["agent_id"] = identity.agent_id
    # T1-M1 (Q-P-2 Phase 3a): tenant_id is bound into log contextvars
    # when present. In Phase 3a ``current_identity()`` resolves it
    # from ``LLM_ROUTER_TENANT_ID`` env → ``org_id`` fallback so the field
    # is always populated in production; the if-guard keeps direct
    # ``TurnIdentity(...)`` callers (tests, internal helpers) honest.
    if identity.tenant_id:
        _ctx_payload["tenant_id"] = identity.tenant_id
    structlog.contextvars.bind_contextvars(**_ctx_payload)

    # UN-09 review M2: subscription mode blocks a named anthropic/* (or gemini/*) model, so the name is not served.
    # From here on the call is un-named: the profile, the chain build and every post-build pass (D-116 Q&A order,
    # F106, precision tier, specialist, bandit, secret door) apply exactly as for an un-named call. The blocked
    # provider is dropped right after the build. Keeping the name made all those passes skip the fallback chain.
    _sub_blocked = _subscription_blocked_prefix(model_override, config)
    _sub_blocked_name = model_override if _sub_blocked else None
    if _sub_blocked:
        log.warning(
            "model_override %r blocked in subscription mode — routing as an un-named call without %s",
            model_override, _sub_blocked,
        )
        model_override = None

    # ── Profile resolution (foundational routing rule) ────────────────────────
    profile, c, use_thinking = _resolve_profile(
        profile, complexity_hint, classification_data, prompt, model_override, config
    )
    # F25 / D-170 (4): a row the MCP ledger guard writes for this call names this profile.
    _ci_scope.note_ledger_profile(profile)
    effective_complexity = c.value if hasattr(c, "value") else str(complexity_hint or "moderate")
    # F106: the eligibility lane tier, read from the call's own complexity even under profile=.
    _lane_c = _lane_complexity(complexity_hint, classification_data, c)
    available = config.available_providers
    with traced_span(
        "route_and_call",
        tracer_name="llm_router.router",
        correlation_id=correlation_id,
        task_type=task_type,
        complexity=effective_complexity,
        profile=profile,
        model_override=model_override,
        prompt_chars=len(prompt),
    ) as route_span:
        route_log = log.bind(
            correlation_id=correlation_id,
            task_type=task_type.value,
            profile=profile.value,
            complexity=effective_complexity,
        )

        # Budget enforcement — block calls if daily or monthly budget is exceeded.
        # _pending_spend tracks in-flight estimated costs so concurrent callers
        # see the full committed + pending total (prevents TOCTOU overrun).
        global _pending_spend
        _reservation: float = 0.0
        # TQ-007: DAILY spend caps do NOT hard-block here. When a daily cap is
        # exceeded we record the reason and, after the model chain is built,
        # DOWNGRADE to free-local providers (Ollama/Codex/Gemini-CLI) so work
        # keeps flowing at $0. Only if no free-local provider is available does
        # enforce mode decide: `hard` blocks, `smart`/`soft` fall through to
        # Claude. Caps apply whenever configured, independent of enforce mode
        # (enforce mode only governs the no-free-fallback branch). The MONTHLY
        # budget below is a separate, harder ceiling and still hard-blocks.
        _enforce_mode = "smart"
        _daily_cap_exc: BudgetExceededError | None = None
        _cap_downgrade_applied: str = ""  # RED2-02: reason string when downgrade fired
        async with _budget_lock():
            from llm_router.repo_config import effective_config as _get_repo_config_for_budget
            _repo_cfg_budget = _get_repo_config_for_budget()
            _enforce_mode = _repo_cfg_budget.effective_enforce()

            def _enforce_or_warn(exc: BudgetExceededError) -> None:
                if _enforce_mode == "soft":
                    route_log.warning("Budget cap exceeded (soft enforce — call proceeding): %s", exc)
                else:
                    raise exc

            # Guard: llm_router_daily_spend_limit may be MagicMock in tests
            _raw_daily = getattr(config, "llm_router_daily_spend_limit", 0.0)
            _env_daily_limit = float(_raw_daily) if isinstance(_raw_daily, (int, float)) else 0.0
            # routing.yaml daily_caps["_total"] is a second source for the same
            # global cap. When both are set, use whichever is more restrictive —
            # a cap is a safety ceiling, so the tighter of the two should win.
            _yaml_daily_limit = _repo_cfg_budget.total_daily_cap() or 0.0
            _daily_candidates = [v for v in (_env_daily_limit, _yaml_daily_limit) if v > 0]
            _daily_limit = min(_daily_candidates) if _daily_candidates else 0.0
            if _daily_limit > 0:
                daily_spend = await cost.get_daily_spend()
                if daily_spend + _pending_spend >= _daily_limit:
                    # TQ-007: record for downgrade instead of blocking here.
                    _daily_cap_exc = BudgetExceededError(
                        f"Daily spend limit of ${_daily_limit:.2f} exceeded "
                        f"(spent: ${daily_spend:.4f} today, local time). "
                        "Resets at local midnight. "
                        "To raise the limit: set LLM_ROUTER_DAILY_SPEND_LIMIT env var "
                        "or routing.yaml's daily_caps._total."
                    )

            # Per-task daily cap enforcement — two sources: org-policy.yaml
            # (cents, org-wide) and routing.yaml's daily_caps (dollars,
            # per-user/repo). task_caps is stored in CENTS (see OrgPolicy.
            # task_caps docstring in policy.py, and policy.py:569's
            # `${v/100:.2f}` display formatting, which already treats it that
            # way correctly). This comparison used to compare the raw cents
            # value directly against a dollar-denominated spend without
            # converting — task_caps: {code: 5000} meant as a $50/day cap was
            # silently enforced as $5000/day, 100x too permissive. When both
            # sources are set for a task, use whichever is more restrictive.
            from llm_router.policy import get_task_cap, load_org_policy
            org_policy = load_org_policy()
            task_cap_cents = get_task_cap(task_type.value, org_policy)
            _org_task_cap = (task_cap_cents / 100) if task_cap_cents else 0.0
            _yaml_task_cap = _repo_cfg_budget.daily_cap_for(task_type.value) or 0.0
            _task_cap_candidates = [v for v in (_org_task_cap, _yaml_task_cap) if v > 0]
            task_cap = min(_task_cap_candidates) if _task_cap_candidates else 0.0
            if task_cap > 0:
                task_daily_spend = await cost.get_daily_spend_by_task_type(task_type.value)
                if task_daily_spend + _pending_spend >= task_cap:
                    # TQ-007: record for downgrade instead of blocking here. A
                    # per-task cap is the tighter signal, so it wins over a
                    # not-yet-hit total cap; if both are hit, either exc is fine.
                    _daily_cap_exc = BudgetExceededError(
                        f"Task-type daily limit for {task_type.value} (${task_cap:.2f}) exceeded "
                        f"(spent: ${task_daily_spend:.4f} today, local time). "
                        f"Resets at local midnight. "
                        f"To raise the limit: update ~/.llm-router/org-policy.yaml task_caps "
                        f"or routing.yaml's daily_caps.{task_type.value}."
                    )

            if config.llm_router_monthly_budget > 0:
                monthly_spend = await cost.get_monthly_spend()
                budget = config.llm_router_monthly_budget
                if monthly_spend + _pending_spend >= budget:
                    _enforce_or_warn(BudgetExceededError(
                        f"Monthly budget of ${budget:.2f} exceeded "
                        f"(spent: ${monthly_spend:.2f}). "
                        f"To continue: run {route_call('llm_usage')} to see the breakdown, or "
                        f"or switch profiles via {route_tool('llm_set_profile')} to use cheaper models. "
                        "To raise the limit: set LLM_ROUTER_MONTHLY_BUDGET env var."
                    ))
                if (monthly_spend + _pending_spend) >= budget * 0.9:
                    log.warning(
                        "Monthly budget at %.0f%% ($%.2f / $%.2f)",
                        100 * monthly_spend / budget, monthly_spend, budget,
                    )
                    set_span_attributes(route_span, monthly_budget_pressure=monthly_spend / budget)

            # Reserve estimated cost inside the lock so the next concurrent caller
            # includes this call's expected spend in its budget check.
            try:
                from llm_router.session_spend import _estimate_cost as _est_fn
                _reservation = _est_fn("gpt-4o", (len(prompt) + _history_chars) // 4, 500)
            except Exception as e:
                log.debug("cost_estimation_failed", error=str(e))
                _reservation = 0.0
            _pending_spend += _reservation
            # P1-7: the in-process token-pressure reservation moved into the
            # dispatch loop, where it's keyed to the ACTUAL provider and released
            # symmetrically per attempt (was: two hardcoded
            # reserve_tokens("anthropic", 500) here, asymmetrically released).

        # RED1-3-01/02/03 + RED1-2-02: single idempotent reservation release.
        # route_and_call has no top-level try/finally and its many early exits
        # (empty-chain ValueError, semantic-cache-hit return, reserve_envelope
        # failure, and the TQ-007 cap raises) each ran BEFORE _dispatch_model_loop
        # — the only place that released the reservation — so _pending_spend (and,
        # once reserved, the distributed envelope) leaked, biasing every later cap
        # check. This helper releases both exactly once; the guard flag makes it
        # safe to call at every early-exit path without double-decrementing.
        # _env_key is None until reserve_envelope runs, so early exits release only
        # _pending_spend.
        _env_key = None
        _reservation_released = False

        async def _release_reservation_if_held() -> None:
            nonlocal _reservation_released, _env_key
            global _pending_spend
            if _reservation_released:
                return
            _reservation_released = True
            async with _budget_lock():
                _pending_spend = max(0.0, _pending_spend - _reservation)
            if _env_key is not None:
                try:
                    await release_envelope(_env_key, _reservation)
                except Exception as exc:  # noqa: BLE001 — release must never break the exit path
                    # An unreleased budget reservation stays held, so subsequent
                    # calls see less headroom than they have. Silent leakage of a
                    # money control.
                    from llm_router import failopen
                    failopen.record("CHZ-FO-ROUTER-ENVELOPE-RELEASE", exc)

        # Structural compaction — shrink prompt before sending to external LLMs
        # Guard: compaction_mode/threshold may be MagicMock in test mocks
        compaction_mode = getattr(config, "compaction_mode", "structural")
        compaction_threshold = getattr(config, "compaction_threshold", 4000)
        # TJCHAIN-3: a text job's input is already fitted to the lane by its own builder (gitinput.condense keeps every
        # changed file named) and the lane was qualified on whole inputs. Compaction kept the first 20 and last 10 lines,
        # so the model wrote about a change it could not see. It is not cut a second time.
        from llm_router.eligibility_routing import TEXT_JOB_REASON as _TEXT_JOB_REASON
        if (
            isinstance(compaction_mode, str)
            and compaction_mode != "off"
            and isinstance(compaction_threshold, int)
            and task_type not in MEDIA_TASK_TYPES
            and eligibility_exempt_reason != _TEXT_JOB_REASON
        ):
            prompt, compaction_result = await compact_structural(
                prompt, compaction_threshold,
            )
            if compaction_result.tokens_saved_estimate > 0:
                log.info(
                    "Compacted prompt: %d→%d chars (~%d tokens saved) [%s]",
                    compaction_result.original_length,
                    compaction_result.compacted_length,
                    compaction_result.tokens_saved_estimate,
                    ", ".join(compaction_result.strategies_applied),
                )
                set_span_attributes(
                    route_span,
                    compacted=True,
                    compacted_chars=compaction_result.compacted_length,
                    tokens_saved_estimate=compaction_result.tokens_saved_estimate,
                )

        models_to_try = await _build_and_filter_chain(
            task_type, profile, model_override, complexity_hint, c, config
        )
        if _sub_blocked:
            models_to_try = [m for m in models_to_try if not m.startswith(_sub_blocked)]

        # GH#64: recompute the same explicit per-task pin _build_and_filter_chain
        # derives internally (repo_cfg.model_override), so the quality
        # circuit-breaker in _dispatch_model_loop can exempt it exactly like
        # model_override (CHZ-AUD-C-02). Not returned from _build_and_filter_chain
        # itself to avoid changing that function's return contract for its other
        # callers (including the emergency BUDGET chain build below, and tests
        # that stub it directly) — the pin lookup is a cheap, side-effect-free
        # dict read, so recomputing it here is not a meaningful duplication risk.
        pinned_model = (
            get_repo_config().model_override(task_type.value)
            if (not model_override and profile not in (RoutingProfile.PREMIUM, RoutingProfile.REASONING))
            else None
        )

        # TQ-007 cap-downgrade is applied LAST (after precision-tier,
        # subject-specialist and bandit reorder) — see below, just before the
        # empty-chain check. Applying it here was a bug (RED1-01/RED1-02): those
        # later steps re-prepend paid models, defeating the filter.

        # #27 / Option B — precision-tier routing. A short prompt demanding an exact,
        # verifiable answer (arithmetic / code output / precise count) is the regime
        # where cheap local models give confident-but-WRONG terse answers with no
        # runtime signal to catch them (the Gate-16 non-robustness root cause). Front
        # the reliable cheap metered model (gpt-4o-mini, ~$0.0003) for these so
        # correctness is robust at negligible cost. Guarded by availability, not
        # blocked, and no explicit override. Everything else stays cheap-local-first.
        if (
            models_to_try and not model_override
            and _needs_precise_answer(prompt)
            and "openai" in getattr(config, "available_providers", set())
            and "openai" not in _blocked_providers()
        ):
            _ptier = "openai/gpt-4o-mini"
            # W1-2 (UN-09 replay): an entry injected after the chain build still answers to the resource map and
            # the user's rules. Without this the tier fronted a provider the map had disconnected (1 of 118
            # router and 1 of 118 gateway replay requests routed to it).
            if _front_allowed(_ptier, config, task_type):
                models_to_try = [_ptier] + [m for m in models_to_try if m != _ptier]
                log.debug("Precision-tier: fronting %s for an exact-answer prompt", _ptier)

        # Subject specialist override (Plan 07 Phase 3 B.2b).
        # If the active routing policy declares a specialist for the
        # classifier's subject (e.g. {"code": "openrouter/qwen-coder"}),
        # surface that specialist as the first model tried. Pure
        # transformation; degrades to no-op on any error so routing always
        # makes forward progress.
        if models_to_try and not model_override:
            try:
                from llm_router.policy import (
                    apply_subject_specialist_by_subject,
                    get_active_policy,
                )
                subject_str = (classification_data or {}).get("subject")
                if subject_str:
                    _before_spec = models_to_try
                    models_to_try = apply_subject_specialist_by_subject(
                        models_to_try, subject_str, get_active_policy()
                    )
                    # W1-2 (UN-09 review S2): a specialist fronted after the build answers to the map and rules too.
                    # UN-09b S1: and to the subscription block of a named request.
                    if models_to_try[:1] != _before_spec[:1] and not _front_allowed(
                            models_to_try[0], config, task_type, blocked_prefix=_sub_blocked):
                        models_to_try = _before_spec
            except Exception as _spec_err:
                log.debug(
                    "Subject specialist override skipped (continuing): %s",
                    _spec_err,
                )

        # Plan 07 Cat E — epsilon-greedy bandit reorder.
        # Replaces judge.reorder_by_quality's hard < 0.7 threshold with a
        # proper exploit/explore split over (profile, subject, model) outcome
        # telemetry. Cold-starts to the static order until each candidate
        # has telemetry.MIN_SAMPLES_FOR_SIGNAL samples, so the first weeks of
        # routing behave identically to today.
        #
        # v10.0.0 migration knob: ``LLM_ROUTER_BANDIT=off`` skips the reorder
        # entirely so users who need byte-identical pre-v10 routing (e.g. for
        # reproducible A/B comparisons against a v9 baseline) can opt out.
        # Disabling forgoes the self-improvement gains the bandit provides.
        _bandit_off = os.environ.get("LLM_ROUTER_BANDIT", "on").lower() in {"off", "0", "false", "no"}
        if models_to_try and not model_override and not _bandit_off:
            try:
                from llm_router.bandit import EpsilonGreedyBandit
                _bandit = EpsilonGreedyBandit()
                _subject = (classification_data or {}).get("subject") or "general"
                models_to_try = await _bandit.reorder(
                    models_to_try,
                    profile=profile.value,
                    subject=_subject,
                )
            except Exception as _bandit_err:
                # L-07. This was `log.debug` alone, and the failure is invisible
                # at any normal log level. The bandit is how routing IMPROVES
                # itself: if its store corrupts, every subsequent route silently
                # degrades to the static chain, for the life of the process and
                # every process after it, with nothing counting the degradation.
                #
                # Routing must still proceed -- a self-improvement mechanism is
                # not worth failing a turn over -- so this stays fail-open. What
                # changes is that the loss is COUNTED, the same fix applied to
                # the ledger emits after "66 dropped events produced no error,
                # no log and no counter".
                log.debug("Bandit reorder skipped (continuing): %s", _bandit_err)
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-BANDIT-REORDER", _bandit_err)

        # P0.15 (DISC-PROMOTE-1): the specialist and the bandit's explore step can move any
        # entry to the front, an unvalidated local model included. Sink it again.
        if models_to_try and not model_override:
            models_to_try = sink_unvalidated(
                models_to_try, task_type.value,
                _gate_configured_names(get_config(), get_repo_config()))

        # P2.3 single site: precision/specialist/bandit run before this pass
        # and can only change subscription ties; D-116 and TQ-007 run after it.
        if models_to_try and not model_override and profile == RoutingProfile.QUOTA_BALANCED:
            models_to_try = _quota_score_chain(models_to_try, task_type, exempt=pinned_model)

        # D-116 (amends D-14/D-114/D-115): insert local Q&A models after the last
        # non-Claude entry, before trailing Claude entries. Applied after the chain
        # build, the subject specialist and the bandit reorder (either can add a local
        # model), and before the daily-cap step. An explicit model_override is the
        # caller's own pin and is left alone.
        if models_to_try and not model_override:
            models_to_try = _strip_local_for_qa(models_to_try, task_type)

        # F106 / D-235: drop a local model from a lane it measurably failed (powered `failed`
        # verdict in local_eligibility.json). Same placement and override exemption as D-116:
        # after every step that can add a local entry, before the daily-cap step.
        _elig_before = list(models_to_try)
        # LC-12b / D-277: a pass-routed text job (flag unset) is served by the passed local model ALONE.
        # `_pass_only` is read here; `_pass_model` is whoever leads the chain after the eligibility step
        # (that step refuses unless a routable passed model leads). The final chain is cut to it below.
        from llm_router import eligibility_routing as _er
        _pass_only = _er.pass_only_call(eligibility_exempt_reason)
        _pass_model: str | None = None
        if models_to_try and not model_override:
            try:
                models_to_try = _drop_failed_eligibility(
                    models_to_try, task_type, _lane_c, eligibility_exempt_reason)
            except _er.PassedModelNotInChain:
                await _release_reservation_if_held()  # PR #705 review: the reservation was taken above
                raise
            if _pass_only and models_to_try:
                _pass_model = models_to_try[0]
        _elig_dropped = [m for m in _elig_before if m not in models_to_try]

        # TQ-007 (applied LAST — RED1-01/RED1-02 fix): a daily spend cap was
        # exceeded → confine the FINAL chain to free-local providers. This runs
        # after every chain-mutation step (precision-tier fronting, subject
        # specialist, bandit reorder), each of which could otherwise re-prepend a
        # paid model after an earlier filter. Keeping this as the last transform
        # guarantees dispatch never sees a paid provider once the cap is hit.
        # If ≥1 free-local model survives → run free ($0). If none → enforce mode
        # decides: `hard` blocks (caller pays nothing); `smart`/`soft` fall
        # through to Claude. Caps apply whenever configured; enforce mode governs
        # only this no-free branch.
        if _daily_cap_exc is not None:
            _FREE_LOCAL_PROVIDERS = {"ollama", "codex", "gemini_cli"}
            _free_chain = [
                m for m in models_to_try
                if provider_from_model(m) in _FREE_LOCAL_PROVIDERS
            ]

            if _free_chain:
                route_log.warning(
                    "Daily cap exceeded — downgrading to free-local providers "
                    "(%d model(s), $0). %s",
                    len(_free_chain), _daily_cap_exc,
                )
                models_to_try = _free_chain
                _cap_downgrade_applied = str(_daily_cap_exc)  # RED2-02: surface it
            else:
                # No free-local survivor. Q-SMART-PAID (RED2-2-01): the previous
                # smart/soft branch left the (paid, non-Claude) chain untouched
                # and let it dispatch — a SILENT metered paid call under an
                # exceeded cap, despite the log saying "falling through to Claude".
                # Correct behavior: smart/soft genuinely falls through to Claude,
                # i.e. restrict to anthropic/Claude models if the chain has any;
                # otherwise (and always under hard) BLOCK — never silently call a
                # non-Claude paid provider once the cap is hit.
                _claude_chain = [
                    m for m in models_to_try if provider_from_model(m) == "anthropic"
                ]
                if _enforce_mode != "hard" and _claude_chain:
                    route_log.warning(
                        "Daily cap exceeded, no free-local provider — falling "
                        "through to Claude (enforce=%s): %s",
                        _enforce_mode, _daily_cap_exc,
                    )
                    models_to_try = _claude_chain
                    _cap_downgrade_applied = str(_daily_cap_exc)
                else:
                    # hard, OR smart/soft with no Claude to fall through to →
                    # block. Any remaining candidate is a metered paid provider
                    # the cap forbids.
                    await _release_reservation_if_held()
                    if _elig_dropped:
                        # F106: the dropped local models were the free-local survivors the cap
                        # would have served; name both causes, not the cap alone.
                        raise BudgetExceededError(
                            f"{_daily_cap_exc} Also, local eligibility (F106) removed "
                            f"{', '.join(_elig_dropped)}: measurably failed the "
                            f"{task_type.value}/{_lane_c.value} lane in local_eligibility.json. "
                            "Set LLM_ROUTER_IGNORE_ELIGIBILITY=1 to route to it anyway."
                        ) from _daily_cap_exc
                    raise _daily_cap_exc

        # P2.4: the capability filter is the LAST transform (RED1-01/RED1-02: a hard
        # filter placed before the specialist or the bandit is undone by them). It
        # excludes, never reorders, and only on KNOWN lack of vision or window: this
        # door has no tools array, and the prompt-text tools regex is shadow only
        # (D-165), so a pinned or unpinned perplexity research call keeps its slot.
        # An explicit model_override is not exempt from vision or window: hard means hard.
        _cap_needs = None
        _cap_excluded: list = []
        if models_to_try:
            try:
                from llm_router import capability_filter as _cf
                if _cf.enabled():
                    _cap_needs = _cf.merge(
                        _cf.needs_from_prompt(prompt, task_type.value, system_prompt or ""),
                        _cf.needs_from_messages(messages, prompt, system_prompt or ""),
                    )
                    if tools:  # A.2-t: a real request tools array is the HARD tools need (D-165)
                        _cap_needs = _cf.merge(_cap_needs, _cf.Needs(tools=True))
                    models_to_try, _cap_excluded = _cf.filter_chain_report(models_to_try, _cap_needs)
            except Exception as _cap_err:  # noqa: BLE001 - fail-open: the chain stays as built
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-CAPABILITY-FILTER", _cap_err)
            if tools:
                # A.2-t: the CLI backends return text only, whatever the filter is set to.
                _cli = [m for m in models_to_try if provider_from_model(m) in ("codex", "gemini_cli")]
                models_to_try = [m for m in models_to_try if m not in _cli]
                _cap_excluded = list(_cap_excluded) + [(m, "CLI backend cannot return tool calls") for m in _cli]

        # LC-12b / D-277: the LAST chain transform. Every step above (eligibility, TQ-007 cap, P2.4 capability
        # filter, CLI-backend strip) has run, so none can add, reorder or remove an entry afterwards. The chain
        # becomes the passed local model alone; if a step removed it, the call refuses before any model call.
        if _pass_only:
            # LC-12d: defense in depth - the survivor must itself be the passed local model, not merely "first".
            _tj_ctx = _er._text_job_ctx.get()
            _leads = False
            _live_why: str | None = None
            if _pass_model is not None and _pass_model in models_to_try:
                try:
                    from llm_router.resolver.inventory import is_ollama_cloud_model
                    # LC-12e: an Ollama cloud model (-cloud / :cloud tag) is never the local survivor; its prompt
                    # would leave the machine. Inside the try: an import error is a refusal, not a leaked reservation.
                    _leads = (bool(_tj_ctx) and not is_ollama_cloud_model(_pass_model)
                              and _er.passed_model_leads([_pass_model], _tj_ctx[0], _tj_ctx[1], time.time()))
                    # LC-12f: the discovery cache can lag an `ollama cp` of a cloud model onto the passed name
                    # by up to its TTL; one localhost GET of the live `/api/tags` row narrows that window, for
                    # the path that sends user text, to the milliseconds between this check and the generate call.
                    _live_why = (await asyncio.to_thread(_er.live_check_refusal, _pass_model, _tj_ctx[0], time.time())
                                 if _leads else None)
                except _er.EligibilityStepFailed:  # already counted by the helper; the cause text stays accurate
                    await _release_reservation_if_held()
                    raise
                except Exception as _lead_exc:  # noqa: BLE001 - fail closed: an unverifiable survivor is refused (N1)
                    _er.record_fail_closed(_er.FC_CUT_CHECK, _lead_exc)
                    await _release_reservation_if_held()
                    raise _er.EligibilityStepFailed(
                        f"the eligibility step failed ({type(_lead_exc).__name__}); local-only routing refuses") from _lead_exc
            if _live_why:
                _er.record_fail_closed(_er.FC_LIVE_CHECK)
                await _release_reservation_if_held()
                raise _er.LiveCheckRefused(_live_why)  # the reason alone; llm_text_job words the hand-back
            if _pass_model is None or _pass_model not in models_to_try or not _tj_ctx or not _leads:
                await _release_reservation_if_held()
                raise _er.PassedModelNotInChain(
                    f"the passed local model is not in the final {task_type.value} chain")
            models_to_try = [_pass_model]
            from llm_router.proxy.local_mode import estimate_prompt_tokens
            try:
                _job_window = _er._route_time_ctx(_pass_model)
            except Exception:  # noqa: BLE001 -- unknown window leaves the existing guards in charge
                _job_window = None
            if _job_window and estimate_prompt_tokens({"system": system_prompt, "prompt": prompt}) > 0.9 * (_job_window - 256):
                await _release_reservation_if_held()
                raise _er.PassedModelNotInChain("digit-aware whole-prompt estimate exceeds the local context budget")

        # LC-12h / D-28 A: the secret door, after every chain transform (none can add a cloud entry back). A prompt
        # with a secret goes to loopback, non-cloud local models only, or nowhere; the dispatch below is then private
        # (no semantic cache, no judge queue, no emergency fallback, direct client, overflow kept local).
        # Only the NEW request and what this call attached are scanned, never ``messages`` (earlier turns): each was
        # scanned when it was the new request, and one past secret must not refuse every later turn. SECURITY.md.
        _secret_hits = _lp.scan_secrets(prompt, system_prompt, caller_context)
        _lp.note_history_secrets(messages)
        _secret_private = bool(_secret_hits)
        if _secret_private and _secret_override:
            for _h in _secret_hits:
                _lp.count_secret_event("overridden", _h.label)
            _secret_private = False  # the caller asked for this request to go as ordinary traffic
        if _secret_private:
            _local_chain = _lp.local_only_chain(models_to_try)
            _pinned_cloud = bool(model_override) and not _lp.stays_local(model_override)
            if not _local_chain or _pinned_cloud:
                for _h in _secret_hits:
                    _lp.count_secret_event("refused", _h.label)
                await _release_reservation_if_held()
                raise _lp.refusal(_secret_hits, model_override=model_override if _pinned_cloud else None)
            models_to_try = _local_chain
        _private = _pass_only or _secret_private

        if not models_to_try:
            set_span_attributes(
                route_span,
                available_providers=sorted(available),
                candidate_count=0,
            )
            if _cap_excluded:
                await _release_reservation_if_held()
                from llm_router import capability_filter as _cf
                raise RouterInputError(
                    f"No providers available for {task_type.value}/{profile.value}. "
                    f"Capability filter excluded: {_cf.describe(_cap_excluded)}. "
                    f"Configured providers: {available or 'none'}. "
                    "Fix: remove the request's tools or images, shorten the prompt, or connect "
                    "a model that supports them; LLM_ROUTER_CAPABILITY_ROUTING=0 turns the filter off."
                )
            # #32: when a LLM_ROUTER_BLOCK_PROVIDERS hard filter is active (see
            # _blocked_providers) and the chain came out empty, surface the block
            # as a likely cause — otherwise the generic "install Ollama / set a key"
            # message is misleading (the fix may just be to unblock a provider).
            await _release_reservation_if_held()  # RED1-3-01: don't leak on empty-chain
            if _elig_dropped:
                raise NoRoutableModelsError(
                    f"No routable models for {task_type.value}/{_lane_c.value}: every remaining "
                    f"candidate ({', '.join(_elig_dropped)}) measurably failed this lane in "
                    "local_eligibility.json (F106). Fix: connect a non-local provider, or set "
                    "LLM_ROUTER_IGNORE_ELIGIBILITY=1 to route to it anyway.",
                    task_type, profile,
                )
            _blocked = _blocked_providers()
            if _blocked:
                raise NoRoutableModelsError(
                    f"No routable models for {task_type.value}/{profile.value} with "
                    f"LLM_ROUTER_BLOCK_PROVIDERS={sorted(_blocked)} active — the hard "
                    f"provider block may have removed every candidate. Configured "
                    f"providers: {sorted(available) or 'none'}. Fix: remove a provider "
                    f"from LLM_ROUTER_BLOCK_PROVIDERS, or ensure a non-blocked provider "
                    f"(e.g. ollama/*) has a reachable model.",
                    task_type, profile,
                )
            if _sub_blocked:
                # UN-09 review S7: the named model was blocked by subscription mode and nothing else reachable is left.
                _sub_refusal = NoRoutableModelsError(
                    f"No routable models for {task_type.value}/{profile.value}: {_sub_blocked_name} is not served "
                    f"in subscription mode (every {_sub_blocked}* model is dropped from a named request), and no "
                    f"other provider is reachable. Configured providers: {sorted(available) or 'none'}. Fix: call "
                    "without a model name, or connect another provider (an API key or a local ollama model).",
                    task_type, profile,
                )
                await _record_route_error(_sub_refusal, task_type, profile, correlation_id, [], [],
                                          _call_started, reason=REASON_ERROR_NAMED_MODEL_BLOCKED)
                raise _sub_refusal
            from llm_router.runtime_offer import runtime_offer

            # The install offer only when no Ollama is configured; with one, the
            # fix is doctor (its models were all filtered out or unreachable).
            _offer = "" if "ollama" in available else (
                "\n" + runtime_offer(api_keys=False) + "\nOr:"
            )
            raise NoRoutableModelsError(
                f"No providers available for {task_type.value}/{profile.value}. "
                f"Configured providers: {available or 'none'}. "
                f"Fix: run `llm-router doctor` to diagnose.{_offer}\n"
                "  • Set GEMINI_API_KEY or OPENAI_API_KEY in ~/.llm-router/.env\n"
                "  • Set LLM_ROUTER_CLAUDE_SUBSCRIPTION=true if you have Claude Pro/Max",
                task_type, profile,
            )

        # Resolved ONCE, here, and reused by the semantic-cache key, context
        # prep, OKF and enrichment below (moved above the cache check for
        # P0.5). It once was computed further down, for OKF only, which is why
        # context_prep never received it — see `_prepare` below.
        #
        # An explicit project_root wins: a caller that named a project meant it.
        # Otherwise ask the MCP client for its workspace roots, the only
        # per-connection signal a long-lived server has. `resolve_scope` then
        # walks whatever comes back to its repo root, because the client reports
        # whatever it likes and `result_cache` turns that string into a file
        # path — a second spelling there orphans a database nothing reopens.
        _scope_root: str | None = None
        try:
            _raw_root = project_root
            if _raw_root is None:
                from llm_router.mcp_roots import root_from_ctx as _root_from_ctx
                _raw_root = await _root_from_ctx(ctx)
            if _raw_root is not None:
                from llm_router.semantic.scope import resolve_scope as _resolve_scope
                _scope_root = str(_resolve_scope(_raw_root))
        except Exception as _scope_err:  # noqa: BLE001 — scope is an improvement
            log.debug("Project scope resolution failed: %s", _scope_err)

        # P0.5 (R-CTX-7): one key for check AND store — the raw prompt (before
        # OKF/<repo_state> injection below) plus a hash of the conversation
        # context, the caller's system prompt (before context_prep enriches
        # it below) and the caller's scope. Built unconditionally so a
        # model_override turn still stores under the same key.
        _semantic_key = None
        try:
            _semantic_key = _semantic_cache_key(
                prompt, caller_context, _scope_root, system_prompt, messages=messages,
            )
        except Exception as _key_err:  # noqa: BLE001 — the cache is an optimisation
            log.debug("Semantic cache key failed: %s", _key_err)

        # Semantic dedup cache — skip the LLM call entirely when the same request
        # (same key) was answered recently: exact text, or cosine similarity ≥
        # threshold when Ollama is configured. Within 24 hours.
        # LC-12g / D-277: never on a pass-only text job. The check embeds the prompt through Ollama's
        # /api/embeddings (urllib: honours HTTP_PROXY, no loopback check), and a hit could return an
        # answer a cloud model wrote, which breaks "the local model alone".
        # LC-12h: nor on the secret door (same two reasons: the embedding POST, and a cached cloud answer).
        # UN-09b S1: nor for a request whose named model subscription mode blocked: a cached answer may be Claude's.
        if task_type not in MEDIA_TASK_TYPES and not model_override and not _private and not _sub_blocked:
            try:
                from llm_router import semantic_cache
                cached = await semantic_cache.check(prompt, task_type, key=_semantic_key)
                if cached is not None:
                    await _notify(ctx, "info", "⚡ Semantic cache hit — skipping LLM call")
                    set_span_attributes(
                        route_span,
                        semantic_cache_hit=True,
                        final_model=cached.model,
                        final_provider=cached.provider,
                        cost_usd=cached.cost_usd,
                        latency_ms=cached.latency_ms,
                    )
                    # P0.8-e: the per-call ledger row. A cache hit left no row with the
                    # caller's session_id anywhere (routing_decisions rejects provider
                    # "cache"; the lookup row had no session), so per-session accounting
                    # silently missed cache-served calls. 0 tokens and $0 from `cached`
                    # itself, so spend and savings are unchanged; fail-open.
                    try:
                        await cost.log_usage(
                            cached, task_type, profile, correlation_id=correlation_id,
                            reason=REASON_CACHE_HIT,
                        )
                    except Exception as _cu_err:  # noqa: BLE001 — telemetry never breaks routing
                        log.debug("cache-hit usage row failed (non-fatal): %s", _cu_err)
                    # AC-6/INV-ROUTE-005: semantic-cache hit is a bypassed terminal state.
                    _emit_ledger_terminal(correlation_id, "bypassed", route_succeeded=True, agent_session_id=agent_session_id)
                    # CHZ-AUD-B-05 (sibling): a cache-served turn is a real success
                    # path — record the exchange into the context buffers and
                    # routing analytics so it is not lost. served_from_cache=True
                    # skips spend/ledger/semantic-store (would double-count).
                    try:
                        await _finalize_successful_route(
                            response=cached, model=cached.model, provider=cached.provider,
                            task_type=task_type, profile=profile, prompt=prompt,
                            classification_data=classification_data, chain_attempts=[],
                            chain_errors=[], correlation_id=correlation_id,
                            failed_attempt_cost=0.0, config=config, receipt=None,
                            served_from_cache=True,
                            effective_complexity=effective_complexity,
                            # T-08: a cache hit is neither a success nor a failure. It now
                            # gets its own row rather than none at all.
                            ledger_outcome="cache_hit",
                        )
                    except Exception as _fin_err:  # noqa: BLE001 — must not fall through to a real call
                        # CHZ-AUD (RED-1): a finalize failure here must NOT be caught
                        # by the outer semantic-cache `except` (which falls through to
                        # real chain dispatch, discarding this cache hit and making a
                        # billed provider call). Swallow it and serve the cached result.
                        log.warning("finalize_successful_route (semantic-cache) failed (non-fatal): %s", _fin_err)
                    # C-01: a cache hit is the third terminal state, and it was
                    # absent from the quality ledger entirely. `_finalize_...`
                    # runs with the cache flag set — which the ledger gate
                    # skips so spend is not double-counted — correct for spend,
                    # but it left "how often did we serve from cache?"
                    # unanswerable from the file that should answer it.
                    _emit_quality_terminal(
                        outcome="cache_hit",
                        correlation_id=correlation_id,
                        task_type=task_type,
                        profile=profile,
                        chain_attempts=[],
                        chain_errors=[],
                        prompt=prompt,
                        final_model=cached.model,
                        complexity=effective_complexity,
                        classification_method=_classification_method(classification_data),
                    )
                    await _release_reservation_if_held()  # RED1-3-02: cache-hit fast path
                    return cached
            except Exception as _sc_err:
                log.debug("Semantic cache check failed (continuing): %s", _sc_err)

        set_span_attributes(
            route_span,
            semantic_cache_hit=False,
            candidate_count=len(models_to_try),
            top_model=models_to_try[0],
        )

        # Format model chain for visibility: "model1 → model2 → model3" (up to 3 shown)
        chain_display = " → ".join([m.split("/", 1)[1] if "/" in m else m for m in models_to_try[:3]])
        if len(models_to_try) > 3:
            chain_display += f" + {len(models_to_try) - 3} more"

        route_log.info(
            "route_start",
            correlation_id=correlation_id,
            task_type=task_type.value,
            complexity=effective_complexity,
            profile=profile.value,
            top_model=models_to_try[0],
            model_chain=chain_display,
            candidate_count=len(models_to_try),
        )
        _chain_msg = f"🤖 Routing: {chain_display} ({task_type.value}/{effective_complexity})"
        await _notify(ctx, "info", _chain_msg)
        if ctx is not None:
            try:
                await ctx.report_progress(5, 100, _chain_msg)
            except Exception as exc:
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-PROGRESS-CHAIN", exc)

        # Warn when a RESEARCH task falls back to a non-web-grounded model.
        # Perplexity is the only model in the chain with real-time web access.
        # If it's unavailable (no API key, circuit open), subsequent models will
        # produce plausible but potentially stale answers with no source citations.
        if task_type == TaskType.RESEARCH and "perplexity" not in models_to_try[0]:
            log.warning(
                "RESEARCH task routed to %s — this model has no web access. "
                "Add PERPLEXITY_API_KEY for web-grounded research answers.",
                models_to_try[0],
            )
            await _notify(
                ctx, "warning",
                "⚠️  No web-grounded model available — answer may not reflect current information. "
                "Set PERPLEXITY_API_KEY for real-time web access.",
            )

        # Cost-threshold escalation check (v4.0): block expensive calls before they happen.
        # Uses the same config reference already resolved above (respects mocks in tests).
        config_for_escalation = config
        _escalate_above = getattr(config_for_escalation, "llm_router_escalate_above", 0.0)
        if isinstance(_escalate_above, (int, float)) and _escalate_above > 0 and task_type not in MEDIA_TASK_TYPES:
            try:
                from llm_router.calibration import predict_cost
                from llm_router.session_spend import get_session_spend
                _top_model = models_to_try[0] if models_to_try else ""
                # Plan 07 Cat F: use empirical p95 output distribution instead of
                # hardcoded 500. Budget gates want worst-case projection — under-
                # projecting silently busts budget; over-projecting just adds an
                # approval prompt (asymmetric cost ⇒ pick p95).
                _estimated = predict_cost(
                    _top_model, task_type, (len(prompt) + _history_chars) // 4, quantile=0.95,
                )
                _session_total = get_session_spend().total_usd
                if _estimated > config_for_escalation.llm_router_escalate_above:
                    from llm_router.tools.admin import _set_pending_approval
                    _set_pending_approval({"model": _top_model, "estimated_cost": _estimated})
                    raise BudgetExceededError(
                        f"Call to {_top_model} (estimated ${_estimated:.4f}) exceeds "
                        f"LLM_ROUTER_ESCALATE_ABOVE=${config_for_escalation.llm_router_escalate_above:.2f}. "
                        f"Run llm_approve_route(approve=True) to proceed or "
                        f"llm_approve_route(downgrade_to='gemini/gemini-2.5-flash') to use a cheaper model."
                    )
                if (config_for_escalation.llm_router_hard_stop_above > 0
                        and _session_total >= config_for_escalation.llm_router_hard_stop_above):
                    raise BudgetExceededError(
                        f"Session spend ${_session_total:.4f} has reached the hard stop limit "
                        f"(LLM_ROUTER_HARD_STOP_ABOVE=${config_for_escalation.llm_router_hard_stop_above:.2f}). "
                        f"No further calls will be made this session. "
                        f"Unset LLM_ROUTER_HARD_STOP_ABOVE to continue."
                    )
            except BudgetExceededError:
                async with _budget_lock():
                    _pending_spend = max(0.0, _pending_spend - _reservation)
                raise
            except Exception as e:
                log.warning("budget_escalation_check_failed", error=str(e))

        # ── Context preparation (v7.7) ──────────────────────────────────────────
        # Enrich the system prompt with task-specific behavioral rules when the
        # caller hasn't provided a custom system prompt. This gives cheap models
        # focused instructions that improve response quality. `_scope_root` is
        # resolved above, before the semantic-cache check.
        if system_prompt is None and task_type not in MEDIA_TASK_TYPES and models_to_try:
            try:
                from llm_router.context_prep import prepare_prompt as _prepare
                _prepared = _prepare(
                    user_prompt=prompt,
                    task_type=task_type,
                    complexity=c,
                    target_model=models_to_try[0],
                    project_dir=_scope_root,
                )
                system_prompt = _prepared.full_system
                if _prepared.context_source != "none":
                    route_log.info(
                        "context_prep enriched prompt (source=%s, tokens~%d)",
                        _prepared.context_source,
                        _prepared.estimated_total_tokens,
                    )
            except Exception as _prep_err:
                log.debug("Context preparation failed (continuing without): %s", _prep_err)

        # T3-XL1: resolve the effective agent routing policy and apply it.
        # Lazy imports keep the top-level cost of router.py unchanged and
        # avoid a circular dependency with llm_router.tools.agents (which
        # imports router transitively via session_spend bookkeeping).
        _routing_policy = None
        if agent_session_id is not None:
            try:
                from llm_router.tools.agents import get_session_store
                _routing_policy = get_session_store().effective_policy(
                    agent_session_id
                )
            except Exception as _pol_err:
                # Policy lookup is best-effort: a missing session, schema
                # mismatch, or store error must never break routing.
                # Fail-open with a log line so operators can investigate.
                route_log.warning(
                    "agent_policy_lookup_failed",
                    correlation_id=correlation_id,
                    agent_session_id=agent_session_id,
                    error=str(_pol_err),
                )
                _routing_policy = None
        if _routing_policy is not None and _policy_mode() != "off":
            models_to_try = _apply_routing_policy(
                models_to_try, _routing_policy, effective_complexity
            )
            if _pass_only and models_to_try != [_pass_model]:  # LC-12b: the policy may only reorder
                await _release_reservation_if_held()
                raise _er.PassedModelNotInChain("a routing policy changed the pass-only chain")

        # P0-3: distributed budget-envelope reservation. Enterprise-gated
        # (LLM_ROUTER_ENVELOPE_MODE; strict under enterprise, off in developer) and
        # a no-op unless an operator registered an envelope for this turn's key.
        # Reserve the estimate now; settle (release+commit / release) at the
        # success / cancel / timeout seams below, mirroring the in-process
        # _pending_spend reservation so a maintainer keeps them in lock-step.
        # 🥷 Backslash-security: Enforce auth/authz to prevent unauthorized access.
        _env_key = None
        _env_mode, _env_ok, _env_key = await reserve_envelope(identity, _reservation)
        if not _env_ok:
            # RED1-3-03: the envelope was NOT reserved (not _env_ok), so release
            # only the in-process _pending_spend reservation — null _env_key first
            # so the helper does not try to release an envelope that never held.
            _env_key = None
            await _release_reservation_if_held()
            raise BudgetExceededError(
                "Routed turn refused: budget envelope exhausted for this "
                "identity's org/user rollup (LLM_ROUTER_ENVELOPE_MODE=strict)."
            )

        # OKF #1: context injection — prepend relevant knowledge bundle docs to prompt.
        # OKF #3: seed model catalog on first run (no-op if docs already exist).
        # Both are best-effort; any failure falls through to normal routing.
        # Bound before the try: if attachment fails, `prompt` is still the
        # user's words and the gates below must not see an unbound name.
        _user_prompt = prompt
        try:
            _okf.seed_model_catalog()
            # The choke point, not a private copy. `tests/test_okf_choke_point.py`
            # exempted router.py by name because this block predated it; the
            # exemption is gone and the rule now has no exceptions.
            #
            # This is NOT a pure deduplication. `inject()` composes three sources
            # where this composed one, so the swap was measured first —
            # scripts/shadow_diff_router_injection.py, 12 router-shaped prompts:
            # the OKF half is byte-identical 12/12, and the entire delta is the
            # <repo_state> block, which every other execution path already
            # carried. Retrieval does not change.
            #
            # The delta is uniform ACROSS prompts at any one moment and is not a
            # fixed number of bytes: <repo_state> renders the branch name, the
            # last commit subject and the dirty-file list, so it measured ~211
            # bytes on a clean tree and ~260 on a dirty one. An audit caught an
            # earlier version of this comment calling it "a constant +252",
            # which would have been quoted later as a fixed cost.
            #
            # No `session_id`: that would add the session-context block to every
            # routed prompt, and this door does not know its target provider yet,
            # so the privacy gate could not be applied. `retrieval_sid` is
            # the narrower thing: the session lets a follow-up ("do it") search
            # with the prior turn's words, and no session text enters the prompt.
            # Gated inside inject() on context_signal.is_reply_shaped, so a
            # standalone prompt retrieves exactly as before.
            from llm_router import context_injection as _ctx_inject
            try:
                from llm_router.session_store import resolve_session_id as _rsid
                _retr_sid = _rsid(None)
            except Exception:  # noqa: BLE001 — a missing session is not a failure
                _retr_sid = None

            _before = prompt
            prompt = _ctx_inject.inject(
                prompt, root=_scope_root, retrieval_sid=_retr_sid,
                session_root=_scope_root)
            if prompt != _before and ctx is not None:
                _spawn_bg(
                    _notify(ctx, "info", "📚 OKF: repo context attached"),
                    name="okf_notify",
                )
        except Exception as exc:  # noqa: BLE001
            from llm_router import failopen
            failopen.record("CHZ-FO-ROUTER-OKF-NOTIFY", exc)

        # Dispatch through the extracted model loop, which handles both primary
        # and emergency BUDGET fallback chains atomically.
        # T3-S2: optional wall-clock cap. ``asyncio.wait_for`` is used (not
        # ``asyncio.timeout``) for Python 3.10 compatibility — the project
        # supports 3.10+. On timeout, release the budget reservation, write
        # a timeout audit row, and raise WallClockExceeded.
        _attempt_trace: list[str] = []
        # D-141: an MCP door's readable error/deadline text names the models this list records.
        from llm_router.mcp_door import attach_trace as _mcp_attach_trace
        _mcp_attach_trace(_attempt_trace)
        _dispatch_coro = _dispatch_model_loop(
            models_to_try=models_to_try,
            task_type=task_type,
            profile=profile,
            prompt=prompt,
            user_prompt=_user_prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            media_params=media_params,
            ctx=ctx,
            classification_data=classification_data,
            caller_context=caller_context,
            use_thinking=use_thinking,
            correlation_id=correlation_id,
            complexity_hint=complexity_hint,
            c=c,
            config=config,
            route_span=route_span,
            route_log=route_log,
            _reservation=_reservation,
            max_cost_per_task=max_cost_per_task,
            effective_complexity=effective_complexity,
            pinned_model=pinned_model,  # GH#64: honor explicit routing.yaml pin
            identity=identity,
            routing_policy=_routing_policy,
            suppress_ledger=suppress_ledger,
            model_override=model_override,  # CHZ-AUD-C-02: honor explicit pin
            ledger_route_id=_ledger_route_id,
            scope_root=_scope_root,
            semantic_key=_semantic_key,
            lane_complexity=_lane_c,  # F106
            eligibility_exempt_reason=eligibility_exempt_reason,  # F112
            chain_attempts_out=_attempt_trace,
            conversation=messages,
            context_door=context_door,
            capability_needs=_cap_needs,
            tools=tools,
            tool_choice=tool_choice,
            sub_blocked_name=_sub_blocked_name,  # UN-09b S1
        )
        # T3-S2 + T3-M1: combined timeout + cancel handling. Both failure
        # modes share the same cleanup contract — release the budget
        # reservation under _budget_lock, write a best-effort cleanup
        # audit row, and raise the appropriate exception type. Done in
        # one try/except so a future maintainer can't accidentally add
        # a cleanup branch in one and forget the other.
        import time as _t
        _dispatch_started = _t.monotonic()
        # T3-M2: compute the effective wall-clock cap from BOTH the
        # per-call cap AND the workflow deadline. The tighter wins;
        # ``deadline_is_tighter`` controls which exception we raise on
        # timeout so callers can distinguish "this single call ran
        # long" (WallClockExceeded — try a different model) from
        # "the workflow's deadline is up" (DeadlineExceeded — stop
        # the workflow).
        _wc_cap = max_wall_clock_seconds if (max_wall_clock_seconds is not None and max_wall_clock_seconds > 0) else None
        _dl_remaining_at_dispatch = (
            (deadline_monotonic - _dispatch_started)
            if deadline_monotonic is not None else None
        )
        # Deadline may have expired during routing setup (chain-build, audit, locks).
        # Re-check before dispatch rather than passing a negative timeout to wait_for
        # (negative timeout skips wait_for entirely, defeating the deadline).
        if _dl_remaining_at_dispatch is not None and _dl_remaining_at_dispatch <= 0:
            async with _budget_lock():
                _pending_spend = max(0.0, _pending_spend - _reservation)
            await release_envelope(_env_key, _reservation)
            raise DeadlineExceeded(
                f"Routed turn exceeded workflow deadline during routing setup "
                f"(deadline_monotonic={deadline_monotonic:.3f}, "
                f"expired {-_dl_remaining_at_dispatch:.3f}s before dispatch).",
                deadline_monotonic=deadline_monotonic,
                over_by_seconds=-_dl_remaining_at_dispatch,
            )
        if _wc_cap is not None and _dl_remaining_at_dispatch is not None:
            _effective_timeout = min(_wc_cap, _dl_remaining_at_dispatch)
            _deadline_is_tighter = _dl_remaining_at_dispatch < _wc_cap
        elif _wc_cap is not None:
            _effective_timeout = _wc_cap
            _deadline_is_tighter = False
        elif _dl_remaining_at_dispatch is not None:
            _effective_timeout = _dl_remaining_at_dispatch
            _deadline_is_tighter = True
        else:
            _effective_timeout = None
            _deadline_is_tighter = False
        # CHZ-AUD-A-02: bind the ledger session override to this agent_session_id
        # for exactly the dispatch span — every ledger row emitted inside
        # _dispatch_model_loop (attempts + terminals) then attributes to the agent
        # session. Reset unconditionally in the finally so the ContextVar never
        # leaks past this call (success, timeout, cancel, or all-models-failed).
        _led_tok = (
            _LEDGER_SESSION_OVERRIDE.set(agent_session_id) if agent_session_id else None
        )
        # LC-12g: providers and semantic_cache read the router's pass-only predicate for this dispatch.
        # LC-12h: and the secret door's marker (local_privacy.private_dispatch_active reads both). Set here, not where
        # `_pass_only` is computed: between there and this line are early returns and raises (the cache-hit fast
        # path, the refusals), and route_and_call runs in its caller's task, so a set without a finally spanning
        # all of them would leak the marker into the caller. The one network step in between, the semantic cache
        # check, is skipped on both private paths (`not _private` above).
        _po_tok = _er.set_pass_only_dispatch(_pass_only)
        _sd_tok = _lp.set_secret_dispatch(_secret_private)
        try:
            if _effective_timeout is not None and _effective_timeout > 0:
                response = await asyncio.wait_for(
                    _dispatch_coro, timeout=_effective_timeout
                )
            else:
                response = await _dispatch_coro
        except asyncio.CancelledError as _cancel_err:
            try:
                _cancel_err.chain_attempts = list(_attempt_trace)
            except (AttributeError, TypeError):
                pass
            await _record_route_error(_cancel_err, task_type, profile, correlation_id,
                                      _attempt_trace, models_to_try, _dispatch_started,
                                      effective_complexity)
            # T3-M1: external cancellation (parent agent killed, host
            # client disconnected, supervisor pulled the plug). The
            # routing path must release its budget reservation before
            # propagating the cancel — otherwise a cancelled turn leaks
            # _pending_spend forever. Re-raise so the asyncio cancellation
            # chain remains intact.
            # Best-effort async cleanup: release the budget reservation + envelope.
            async with _budget_lock():
                _pending_spend = max(0.0, _pending_spend - _reservation)
            await release_envelope(_env_key, _reservation)
            raise
        except asyncio.TimeoutError as _to_err:
            try:
                _to_err.chain_attempts = list(_attempt_trace)
            except (AttributeError, TypeError):
                pass
            elapsed = _t.monotonic() - _dispatch_started
            await _record_route_error(_to_err, task_type, profile, correlation_id,
                                      _attempt_trace, models_to_try, _dispatch_started,
                                      effective_complexity)
            async with _budget_lock():
                _pending_spend = max(0.0, _pending_spend - _reservation)
            await release_envelope(_env_key, _reservation)
            # T3-M2: distinguish deadline-driven timeout from
            # wall-clock-driven timeout. ``_deadline_is_tighter`` was
            # computed at the start of the try block.
            if _deadline_is_tighter and deadline_monotonic is not None:
                _deadline_err = DeadlineExceeded(
                    f"Routed turn exceeded workflow deadline "
                    f"(deadline_monotonic={deadline_monotonic:.3f}, "
                    f"elapsed ~{elapsed:.3f}s in dispatch) before any "
                    "model returned.",
                    deadline_monotonic=deadline_monotonic,
                    over_by_seconds=elapsed - (_dl_remaining_at_dispatch or 0.0),
                )
                try:
                    _deadline_err.chain_attempts = list(_attempt_trace)
                except (AttributeError, TypeError):
                    pass
                raise _deadline_err from _to_err
            # Wall-clock-driven timeout (existing T3-S2 path).
            _wall_clock_err = WallClockExceeded(
                f"Routed turn exceeded max_wall_clock_seconds="
                f"{max_wall_clock_seconds:.3f}s "
                f"(elapsed ~{elapsed:.3f}s) before any model returned.",
                cap_seconds=max_wall_clock_seconds,
                elapsed_seconds=elapsed,
            )
            try:
                _wall_clock_err.chain_attempts = list(_attempt_trace)
            except (AttributeError, TypeError):
                pass
            raise _wall_clock_err from _to_err
        except Exception as _disp_err:
            # Preserve the exact dispatch trace for callers on chain exhaustion.
            try:
                _disp_err.chain_attempts = list(_attempt_trace)
            except (AttributeError, TypeError):  # exception type refuses attributes: keep the original error
                pass
            await _record_route_error(_disp_err, task_type, profile, correlation_id,
                                      _attempt_trace, models_to_try, _dispatch_started,
                                      effective_complexity)
            # RED1-4-02: _dispatch_model_loop releases _pending_spend on its
            # all-models-failed tail (RuntimeError) but never the distributed
            # budget envelope, and route_and_call only caught Cancelled/Timeout —
            # so in strict-envelope mode the backend hold leaked on every
            # all-failed turn. Release ONLY the envelope here (the dispatch already
            # released _pending_spend on this path; releasing it again would
            # re-introduce the RED1-4-01 double-decrement) and re-raise.
            # release_envelope(None, ...) is a safe no-op in off-mode.
            try:
                await release_envelope(_env_key, _reservation)
            except Exception as exc:  # noqa: BLE001 — cleanup must not mask the original error
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-ENVELOPE-CLEANUP", exc)
            raise
        finally:
            # CHZ-AUD-A-02: always clear the ledger session override so it cannot
            # leak into a later route on this task (nested/sequential calls).
            # LC-12h: reset in reverse order of the sets (secret, pass-only, then the ledger override).
            _lp.reset_secret_dispatch(_sd_tok)
            _er.reset_pass_only_dispatch(_po_tok)
            if _led_tok is not None:
                _LEDGER_SESSION_OVERRIDE.reset(_led_tok)
        # RED1-5-02: do NOT release _pending_spend here. This line is reached only
        # after `_dispatch_model_loop` returned a successful response, and every
        # success return in that loop already released the reservation exactly once
        # (primary-chain success at ~2630, emergency-BUDGET success at ~2782). A
        # second release here double-decremented the shared in-process counter and,
        # under true concurrency, erased a sibling turn's still-outstanding
        # reservation — defeating the TOCTOU daily/monthly pre-check the counter
        # exists for. The iteration-4 belief that removing this "broke 11 tests" was
        # disproven: those failures came from a leaky TEST (un-drained bg-tasks),
        # not this decrement (identical failures with and without it). With that
        # test fixed, single-release is correct and GATE-green.
        # RED1-8-01: the TRUE turn cost is this final response's cost PLUS the
        # already-billed cost of any prior attempts a gate/quality check rejected
        # (carried out of the dispatch loop on chain_attempt_cost_usd). Settling
        # only response.cost_usd under-counted real spend in BOTH enforcement
        # mechanisms, letting cumulative spend exceed a cap undetected.
        _true_cost = float(getattr(response, "cost_usd", 0.0) or 0.0) + float(
            getattr(response, "chain_attempt_cost_usd", 0.0) or 0.0
        )
        # F4: record real per-identity spend so the next over-cap turn is
        # refused. No-op off-mode / zero-cost (cached/local/free) turns.
        record_consumption(identity, _true_cost)
        # P0-3: settle the budget envelope — release the estimate reservation and
        # commit the actual spend so the shared envelope reflects true cost.
        await commit_envelope(_env_key, _reservation, _true_cost)
        # T3-M4: persist the result for a future replay under the same
        # idempotency_key. Best-effort; a write failure must not break
        # the success path the caller is about to receive.
        if idempotency_key:
            try:
                _get_idempotency_store().store(idempotency_key, response)
            except Exception as _idem_err:  # noqa: BLE001 — fail-open
                log.warning("idempotency_store_failed", error=str(_idem_err))

        # OKF #4: side-effect enrichment — write SourceFile concept docs from
        # file mentions in the prompt+response. Fire-and-forget; never blocks.
        # OKF #2: verified-only session capture — record this turn's user prompt +
        # extracted structure under sessions/<id>/ so future prompts (this session
        # or any other) can retrieve it. Both are best-effort and never block.
        try:
            _resp_text = getattr(response, "content", "") or ""
            _resp_model = getattr(response, "model", "") or ""
            # OKF-SCOPE-02: both writers are told which project this turn belongs
            # to. Without it they recomputed the destination from the process cwd
            # — and the MCP server's cwd is $HOME, which has no .git, so every
            # project's turns landed in one shared bucket.
            _write_root = _scope_root or project_root or _okf.project_root()
            _spawn_bg(
                _okf.enrich_from_response(
                    prompt, _resp_text, _resp_model, root=_write_root,
                ),
                name="okf_enrich",
            )
            if agent_session_id:
                _spawn_bg(
                    asyncio.to_thread(
                        _okf.record_session_turn,
                        agent_session_id, prompt, _resp_text, _resp_model,
                        root=_write_root,
                    ),
                    name="okf_session",
                )
        except Exception as exc:  # noqa: BLE001
            from llm_router import failopen
            failopen.record("CHZ-FO-ROUTER-OKF-SESSION", exc)

        # RED2-02: surface a daily-cap downgrade on the response so a caller/CLI/
        # dashboard can explain the (cheaper, local) route instead of leaving an
        # unexplained quality drop. LLMResponse is a frozen dataclass, so build a
        # copy with the fields set (mutation would raise FrozenInstanceError).
        # Best-effort — never break the return.
        if _cap_downgrade_applied:
            try:
                import dataclasses as _dc
                response = _dc.replace(
                    response,
                    cap_downgraded=True,
                    cap_downgrade_reason=_cap_downgrade_applied,
                )
            except Exception as exc:  # noqa: BLE001
                from llm_router import failopen
                failopen.record("CHZ-FO-ROUTER-CAP-DOWNGRADE", exc)

        return response


# Non-ollama target window for the pack when the registry does not know the model
# (D-101: a known model gets min(registry window, context_pack.CLOUD_WINDOW_CAP)).
_MCP_NON_LOCAL_WINDOW = 8192
# Owner decision (P1.1 door 7): gateway clients (Cursor, Codex, any OpenAI/Anthropic
# SDK) send their own whole conversation, so a cloud attempt keeps up to this much
# of it before the pack falls back to the last 7 messages.
_GATEWAY_NON_LOCAL_WINDOW = 32_768


def _pack_window(model: str, door: str) -> int:
    """The target window a context pack is built for: a local model's num_ctx; a
    cloud model's registry window capped at ``CLOUD_WINDOW_CAP`` (D-101); else the
    gateway's or the MCP non-local default."""
    if model.startswith("ollama/"):
        from llm_router import local_models
        return local_models.num_ctx(model.split("/", 1)[1])
    from llm_router.context_pack import CLOUD_WINDOW_CAP
    from llm_router.model_registry import context_window

    known = context_window(model)
    if known:
        return min(known, CLOUD_WINDOW_CAP)
    return _GATEWAY_NON_LOCAL_WINDOW if door == "gateway" else _MCP_NON_LOCAL_WINDOW


# Keys under which a message carries text the context pack sends
# (``context_pack._render_block`` / ``_from_chat`` / ``_from_item``): message and
# block ``content``/``text``, OpenAI ``tool_calls[].function``, tool ``output``.
# Everything else (ids, images, files, thinking signatures) is never sent as text,
# so it is neither redacted nor counted.
_TEXT_KEYS = frozenset({"content", "text", "tool_calls", "function", "output"})
# Tool payloads the pack sends whole (``json.dumps`` of a dict input): every string
# inside them is text, whatever its key.
_PAYLOAD_KEYS = frozenset({"input", "arguments", "action"})


def _walk_text(value, fn, *, payload: bool = False):
    """``value`` with ``fn`` applied to every string the pack would send: under
    ``_TEXT_KEYS`` at message/block level, and anywhere inside ``_PAYLOAD_KEYS``."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_walk_text(v, fn, payload=payload) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if payload or k in _PAYLOAD_KEYS:
                out[k] = _walk_text(v, fn, payload=True)
            elif k in ("content", "output") and isinstance(v, dict):
                # A dict tool result is sent json-dumped (context_pack._as_text).
                out[k] = _walk_text(v, fn, payload=True)
            elif k in _TEXT_KEYS:
                out[k] = _walk_text(v, fn)
            else:
                out[k] = v
        return out
    return value


def _messages_chars(messages: list | None) -> int:
    """Characters of text in a caller's message list that the pack would send
    (content, content blocks, tool-call arguments/inputs/outputs), for the budget estimates that used to see
    only ``prompt`` (the gateway door carries the history outside it)."""
    n = 0

    def count(text: str) -> str:
        nonlocal n
        n += len(text)
        return text

    for m in messages or []:
        if isinstance(m, dict):
            _walk_text(m, count)
    return n


def _redact_messages(messages: list) -> tuple[list, dict[str, int]]:
    """T4-M1 redaction over a caller's message list: every string the pack would
    send (content, content blocks, tool-call arguments and inputs, tool outputs;
    ``_walk_text``). Fail-closed like the prompt (``maybe_redact`` raises when
    redaction is on but unavailable)."""
    counts: dict[str, int] = {}

    def scrub(text: str) -> str:
        out, found = _maybe_redact(text)
        for k, v in found.items():
            counts[k] = counts.get(k, 0) + v
        return out

    out = [_walk_text(m, scrub) if isinstance(m, dict) else m for m in messages]
    return out, counts
_MCP_SUMMARY_ONLY_MAX_TOKENS = 500


def _pack_target_provider(model: str) -> str:
    """Return the provider receiving this attempt's session content."""
    return provider_from_model(model)


async def _call_text(
    model: str,
    prompt: str,
    system_prompt: str | None,
    temperature: float | None,
    max_tokens: int | None,
    task_type: TaskType,
    *,
    caller_context: str | None = None,
    conversation: list | None = None,
    context_door: str = "gateway",
    user_prompt: str | None = None,
    scope_root: str | None = None,
    use_thinking: bool = False,
    correlation_id: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: object | None = None,
) -> LLMResponse:
    """Dispatch a text completion call through LiteLLM's unified API.

    Builds the messages list with the shared MCP context pack:
      [system_prompt?] → [pack.system?] → [context...] → [recent...] → [request]

    Session content is built and gated per attempt. Reuse the project block
    already injected for this turn; explicit caller context supplements history.
    Pack failures fall back to the original prompt without context.

    Args:
        model: LiteLLM model identifier (e.g. ``"openai/gpt-4o"``).
        prompt: The user's prompt text.
        system_prompt: Optional system message prepended to the conversation.
        temperature: Sampling temperature (None = provider default).
        max_tokens: Maximum output tokens (None = provider default).
        task_type: Used to inject task-specific parameters (e.g. research
            tasks add a recency filter for Perplexity).
        caller_context: Explicit context, deduplicated against transcript turns.
        conversation: Caller history excluding the current request. None keeps
            MCP context handling; the gateway pack gates history per provider attempt.
        context_door: The door that supplied ``conversation`` ("gateway");
            used as the pack's door and in the fail-open code.
        user_prompt: Raw request before project context injection.
        scope_root: Explicit project root for the pack's project layer.

    Returns:
        An ``LLMResponse`` with the generated text, cost, and latency.
    """
    config = get_config()
    messages: list[dict[str, str]] = []

    # Inject system prompt (user-provided or Caveman mode)
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    else:
        # Apply Caveman mode if no user system prompt
        caveman_mode = getattr(config, "caveman_mode", "full")
        if caveman_mode != "off":
            from llm_router.caveman import CavemanIntensity, get_caveman_prompt, should_use_caveman
            if should_use_caveman(model):
                try:
                    caveman_intensity = CavemanIntensity(caveman_mode)
                    messages.append({"role": "system", "content": get_caveman_prompt(caveman_intensity)})
                except ValueError:
                    # Invalid caveman mode — skip
                    pass

    # Guard: context_enabled may be MagicMock in test mocks.
    user_content = prompt
    context_enabled = getattr(config, "context_enabled", True)
    context_on = isinstance(context_enabled, bool) and context_enabled
    # A caller's own conversation (SDK / gateway doors) is sent even with context
    # injection off: that setting governs the router's project and session
    # context, not what the caller explicitly passed.
    if context_on or conversation is not None:
        try:
            from llm_router import call_identity, context_pack, session_store

            request = user_prompt if user_prompt is not None else prompt
            project = ""
            if user_prompt is not None and prompt != user_prompt and prompt.endswith(user_prompt):
                project = prompt[:-len(user_prompt)].strip()
            provider = _pack_target_provider(model)
            pack_messages = []
            if conversation is not None:
                pack = context_pack.build_pack(
                    request,
                    messages=conversation,
                    project_root=scope_root if context_on else None,
                    target_window=_pack_window(model, context_door),
                    door=context_door,
                    project=project if context_on else "",
                    target_provider=provider,
                )
                if pack.system and context_on:
                    pack_messages.append({"role": "system", "content": pack.system})
                if caller_context:
                    pack_messages.append({
                        "role": "system", "content": "[Additional context]\n" + caller_context,
                    })
            else:
                pack = context_pack.build_pack(
                    request,
                    session_id=call_identity.call_session_id(),
                    project_root=scope_root,
                    target_window=_pack_window(model, "mcp"),
                    door="mcp",
                    project=project,
                    target_provider=provider,
                )
                if pack.system:
                    pack_messages.append({"role": "system", "content": pack.system})
                additional = caller_context
                if additional and any(additional.strip() in m["content"] for m in pack.recent):
                    additional = None
                if session_store.allows_session_content(provider):
                    context_tokens = getattr(config, "context_max_tokens", 1500)
                    if pack.recent:
                        context_tokens = min(context_tokens, _MCP_SUMMARY_ONLY_MAX_TOKENS)
                    pack_messages.extend(await build_context_messages(
                        caller_context=additional,
                        query=request,
                        include_current_session=not bool(pack.recent),
                        max_session_messages=getattr(config, "context_max_messages", 5),
                        max_previous_sessions=getattr(config, "context_max_previous_sessions", 3),
                        max_context_tokens=context_tokens,
                        is_free_model=provider in ("ollama", "gemini_cli"),
                        target_provider=provider,
                        project_root=scope_root,
                    ))
                elif additional:
                    pack_messages.append({
                        "role": "system", "content": "[Additional context]\n" + additional,
                    })
            # build_pack(target_provider=provider) already applied the privacy gate.
            recent = list(pack.recent)
            while recent and recent[0]["role"] == "assistant":
                recent.pop(0)
            pack_messages.extend(recent)
            messages.extend(pack_messages)
            user_content = pack.request
        except Exception as exc:
            from llm_router import failopen
            failopen.record(
                f"CHZ-FO-ROUTER-{context_door.upper()}-PACK" if conversation is not None
                else "CHZ-FO-ROUTER-MCP-PACK", exc,
            )

    messages.append({"role": "user", "content": user_content})

    extra = {}
    # Perplexity's sonar models support a recency filter that limits
    # search results to the last week, keeping research answers current.
    # Only apply to Perplexity models — other providers reject this field.
    if task_type == TaskType.RESEARCH and "perplexity" in model.lower():
        extra["extra_body"] = {"search_recency_filter": "week"}
    # A.2-t: the caller's function-calling request, forwarded as given (OpenAI form).
    if tools:
        extra["tools"] = tools
        if tool_choice is not None:
            extra["tool_choice"] = tool_choice

    # Extended thinking — enabled for deep_reasoning complexity.
    # Each provider exposes a different API surface:
    #   • Anthropic claude-sonnet-4+ / claude-opus-4+:
    #       extra["thinking"] = {type: enabled, budget_tokens: 16000}
    #       temperature MUST be 1 (API constraint).
    #   • Google Gemini 2.5 Pro:
    #       extra["thinkingConfig"] = {thinkingBudget: 8192}
    #       No temperature constraint — leave caller's temperature untouched.
    #   • OpenAI o3, DeepSeek-R1: reason natively; no extra parameter needed.
    if use_thinking:
        if model.startswith("anthropic/"):
            extra["thinking"] = {"type": "enabled", "budget_tokens": 16000}
            # Extended thinking requires temperature=1 (Anthropic API constraint)
            temperature = 1
        elif "gemini-2.5" in model:
            # Gemini 2.5 Pro / Flash support thinkingConfig via the LiteLLM passthrough.
            # budget 8192 ≈ half the Anthropic budget — sufficient for most proofs without
            # the cost overhead of the full 16K allocation.
            extra["thinkingConfig"] = {"thinkingBudget": 8192}

    if config.prompt_cache_enabled:
        from llm_router.prompt_cache import inject_cache_control
        messages = inject_cache_control(messages, model, min_tokens=config.prompt_cache_min_tokens)

    return await providers.call_llm(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_params=extra or None,
    )


async def _call_media(
    task_type: TaskType,
    provider: str,
    model_name: str,
    prompt: str,
    params: dict | None,
    correlation_id: str | None = None,
) -> LLMResponse:
    """Dispatch a media generation call to the appropriate provider SDK.

    Unlike text calls, media generation bypasses LiteLLM entirely. Each
    provider (fal, OpenAI, Stability, etc.) has its own generator function
    registered in ``media.IMAGE_GENERATORS``, ``media.VIDEO_GENERATORS``,
    or ``media.AUDIO_GENERATORS``. This function looks up the correct
    generator by provider name and forwards the prompt and params.

    Args:
        task_type: The media modality (IMAGE, VIDEO, or AUDIO).
        provider: Provider name extracted from the model string.
        model_name: Model name without the provider prefix.
        prompt: The generation prompt.
        params: Optional provider-specific parameters (size, duration, etc.).

    Returns:
        An ``LLMResponse`` with ``media_url`` set to the generated asset URL.

    Raises:
        ValueError: No generator registered for the provider, or unknown
            media task type.
    """
    params = params or {}

    if task_type == TaskType.IMAGE:
        generators = media.IMAGE_GENERATORS
        if provider not in generators:
            raise ValueError(f"No image generator for provider: {provider}")
        return await generators[provider](prompt, model=model_name, **params)

    elif task_type == TaskType.VIDEO:
        generators = media.VIDEO_GENERATORS
        if provider not in generators:
            raise ValueError(f"No video generator for provider: {provider}")
        return await generators[provider](prompt, model=model_name, **params)

    elif task_type == TaskType.AUDIO:
        generators = media.AUDIO_GENERATORS
        if provider not in generators:
            raise ValueError(f"No audio generator for provider: {provider}")
        return await generators[provider](prompt, model=model_name, **params)


# ━━━ Phase C v0.3.2: Streaming Integration with RouterStreamEvent ━━━
# The route_and_stream function provides structured event streaming from providers,
# mapped to router-level RouterStreamEvent objects with full routing metadata.
#
# Safety invariants:
#   - attempt.committed marks the commit barrier: no fallback after first visible output
#   - output.delta preserves message order (never buffered or throttled)
#   - visited_models tracking prevents duplicate attempts in fallback chain
#   - All usage/audit settlement happens exactly once
#   - No recursion risk from streaming: each provider stream is independent


async def route_and_stream(
    task_type: TaskType,
    prompt: str,
    *,
    profile: RoutingProfile | None = None,
    complexity_hint: Complexity | str | None = None,
    system_prompt: str | None = None,
    model_override: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    ctx: Any | None = None,
    classification_data: dict | None = None,
    caller_context: str | None = None,
    identity: TurnIdentity | None = None,
    max_cost_per_task: float | None = None,
    max_wall_clock_seconds: float | None = None,
    deadline_monotonic: float | None = None,
    idempotency_key: str | None = None,
    allow_cloud: bool = False,  # LC-12h repair 1: the secret door's per-request override (see route_and_call)
) -> AsyncIterator[RouterStreamEvent]:
    """Stream a request to the best available model, yielding structured events.

    This is the streaming variant of route_and_call (Phase C v0.3.2). It yields
    a sequence of RouterStreamEvent objects representing the full routing pipeline:
    - route.started: Route initiated with chain
    - attempt.started: Attempting a model from the chain
    - attempt.buffering: Buffering output (if gates/judges active)
    - attempt.committed: First visible output; fallback now disabled (commit barrier)
    - output.delta: Content chunks (only after commit)
    - usage.final: Token usage and cost
    - route.completed: Route succeeded
    - route.aborted: Route failed with reason

    Preflight checks are identical to route_and_call:
      1. Budget check (monthly limit)
      2. Identity resolution (audit attribution)
      3. RBAC gate (Permission.ROUTE_PROMPT)
      4. Quota envelope check
      5. Idempotency dedupe
      6. Deadline/wall-clock validation
      7. Model chain resolution and filtering

    Args:
        task_type: What kind of task (query, code, analyze, generate, etc.).
        prompt: User's prompt text.
        profile: Explicit routing profile override.
        complexity_hint: Task complexity for profile selection.
        system_prompt: Optional system message prepended to the call.
        model_override: Force a specific model, bypassing the chain.
        temperature: Sampling temperature override for text calls.
        max_tokens: Max output tokens override.
        ctx: MCP RequestContext for progress notifications.
        classification_data: Optional classification metadata for logging.
        caller_context: Context string from the MCP caller.
        identity: Tier-1 audit attribution (user_id + org_id).
        max_cost_per_task: Hard cap on projected cost per model attempt.
        max_wall_clock_seconds: Wall-clock timeout for the entire chain walk.
        deadline_monotonic: Agent-safety absolute deadline (time.monotonic()).
        idempotency_key: Dedup key for Track-3 agent-safety crash-and-replay.

    Yields:
        RouterStreamEvent dicts with routing metadata and provider content.
        Critical: attempt.committed marks commit barrier (no fallback after).
        All events carry base fields: seq, type, correlation_id, ts_monotonic_ms

    Raises:
        BudgetExceededError: Monthly spend exceeded.
        ValueError: No models available for task/profile.
        RuntimeError: All models failed (wraps last error).
        DeadlineExceeded: Absolute deadline passed before route could start.
        WallClockExceeded: Wall-clock timeout during dispatch.
    """
    config = get_config()
    from llm_router import local_privacy as _lp_ov
    prompt, _secret_override = _lp_ov.split_override(prompt, system_prompt, caller_context)  # LC-12h: the `cloud:` override, stripped first
    _secret_override = _lp_ov.override_requested(prefix=_secret_override, flag=allow_cloud)
    correlation_id = uuid4().hex[:8]
    seq = 0  # Event counter

    # Tier-1 identity resolution
    if identity is None:
        identity = current_identity()

    # ── PREFLIGHT: Deadline check ─────────────────────────────────────────
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        raise DeadlineExceeded(
            f"Deadline {deadline_monotonic} already passed "
            f"(current {time.monotonic()})",
            deadline=deadline_monotonic,
        )

    # ── PREFLIGHT: Profile & complexity resolution ────────────────────────
    c: Complexity
    use_thinking: bool
    profile, c, use_thinking = _resolve_profile(
        profile, complexity_hint, classification_data, prompt, model_override, config
    )

    effective_complexity = c.value if hasattr(c, "value") else str(complexity_hint or "moderate")

    # ── Build model chain ──────────────────────────────────────────────────
    models_to_try = get_model_chain(
        profile,
        task_type,
        failure_rates=None,
        latency_stats=None,
        acceptance_scores=None,
        is_subscription_mode=config.llm_router_claude_subscription or config.llm_router_gemini_subscription,
    )

    # F108 / D-235: the F106 eligibility filter on the stream door (same function, lane tier from
    # the call's own complexity, model_override exempt, fail-open). Events carry the dropped ids.
    # F109 / D-116: the Q&A reorder route_and_call applies, before the eligibility filter.
    if models_to_try and not model_override:
        models_to_try = _strip_local_for_qa(models_to_try, task_type)
    # LC-12b: no exempt_reason here, so the pass-first requirement (exempt text-job branch only) cannot fire on
    # the stream door; `llm_text_job` calls route_and_call, never this door.
    _elig_before = list(models_to_try)
    if models_to_try and not model_override:
        models_to_try = _drop_failed_eligibility(
            models_to_try, task_type, _lane_complexity(complexity_hint, classification_data, c))
    _elig_dropped = [m for m in _elig_before if m not in models_to_try]

    if not models_to_try:
        error_detail = f"No models available for {task_type.value} / {profile.value}"
        if _elig_dropped:
            error_detail += (
                f" (local eligibility removed {', '.join(_elig_dropped)} for the "
                f"{task_type.value} lane in local_eligibility.json; "
                "LLM_ROUTER_IGNORE_ELIGIBILITY=1 turns the filter off)")
        from llm_router.runtime_offer import runtime_offer

        raise RouterInputError(
            f"{error_detail}. "
            "Fix: run `llm-router doctor` to diagnose, then:\n"
            f"{runtime_offer()}"
        )

    # F14 (D-159): the same capability filter as route_and_call, same needs rules. This
    # door has no tools array and the prompt-text tools regex is shadow only (D-165), so
    # only a KNOWN lack of vision (the host's ``[Image #N]`` marker) or window excludes.
    # ``system_prompt`` is never sent by this door, so it is not counted. A filter-emptied
    # chain raises ValueError before the first event, like the empty chain above.
    try:
        from llm_router import capability_filter as _cf
        _cap_excluded: list = []
        if _cf.enabled():
            models_to_try, _cap_excluded = _cf.filter_chain_report(
                models_to_try, _cf.needs_from_prompt(prompt, task_type.value))
    except Exception as _cap_err:  # noqa: BLE001 - fail-open: the chain stays as built
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-CAPABILITY-FILTER", _cap_err)
        _cap_excluded = []
    if not models_to_try and _cap_excluded:
        raise RouterInputError(
            f"No providers available for {task_type.value}/{profile.value}. "
            f"Capability filter excluded: {_cf.describe(_cap_excluded)}. "
            "Fix: remove the request's images, shorten the prompt, or connect "
            "a model that supports them; LLM_ROUTER_CAPABILITY_ROUTING=0 turns the filter off."
        )

    # LC-12h / D-28 A: the secret door, as in route_and_call: loopback local models only, or refused.
    from llm_router import local_privacy as _lp
    _secret_hits = _lp.scan_secrets(prompt, system_prompt, caller_context)
    _secret_private = bool(_secret_hits)
    if _secret_private and _secret_override:
        for _h in _secret_hits:
            _lp.count_secret_event("overridden", _h.label)
        _secret_private = False
    if _secret_private:
        models_to_try = _lp.local_only_chain(models_to_try)
        if not models_to_try:
            for _h in _secret_hits:
                _lp.count_secret_event("refused", _h.label)
            raise _lp.refusal(_secret_hits)

    # ── Emit route.started event ──────────────────────────────────────────
    seq += 1
    yield {
        "seq": seq,
        "type": "route.started",
        "correlation_id": correlation_id,
        "ts_monotonic_ms": time.monotonic() * 1000,
        "task_type": task_type.value,
        "profile": profile.value,
        "complexity": effective_complexity,
        "candidate_count": len(models_to_try),
        "chain_preview": models_to_try[:3],
        "buffered_mode": False,  # Phase C v0.3.2 doesn't buffer (pass-through)
        "eligibility_skipped": _elig_dropped,  # F108: failed_eligibility drops, [] when none
    }

    # ── STREAMING DISPATCH LOOP: Walk chain with fallback ──────────────────
    visited_models: set[str] = set()
    attempt_index = 0
    committed = False

    try:
        for model in models_to_try:
            if model in visited_models:
                log.debug("Skipping duplicate model in fallback: %s", model)
                continue

            visited_models.add(model)
            attempt_index += 1

            # Emit attempt.started
            seq += 1
            provider = provider_from_model(model)
            yield {
                "seq": seq,
                "type": "attempt.started",
                "correlation_id": correlation_id,
                "ts_monotonic_ms": time.monotonic() * 1000,
                "attempt_index": attempt_index,
                "model": model,
                "provider": provider,
                "emergency_fallback": False,
            }

            try:
                # CHZ-AUD-B-07: build_context_messages is async + keyword-only; the
                # previous synchronous POSITIONAL call always raised TypeError, so
                # streaming was structurally broken. Await it with keyword args,
                # matching the non-streaming path (B-01: fall back to live prompt).
                _stream_msgs = await build_context_messages(
                    caller_context=caller_context or prompt,
                    target_provider=provider,
                )
                # Stream provider events and map to router-level events
                async for provider_event in providers.call_llm_stream_events(
                    model=model,
                    messages=_stream_msgs,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    private=_secret_private,
                ):
                    if provider_event["type"] == "delta":
                        # On first delta: emit attempt.committed (commit barrier)
                        if not committed:
                            seq += 1
                            committed = True
                            yield {
                                "seq": seq,
                                "type": "attempt.committed",
                                "correlation_id": correlation_id,
                                "ts_monotonic_ms": time.monotonic() * 1000,
                                "attempt_index": attempt_index,
                                "model": model,
                                "visible_output_started": True,
                            }

                        # Emit output.delta
                        seq += 1
                        delta = provider_event["delta"]
                        yield {
                            "seq": seq,
                            "type": "output.delta",
                            "correlation_id": correlation_id,
                            "ts_monotonic_ms": time.monotonic() * 1000,
                            "attempt_index": attempt_index,
                            "model": model,
                            "text": delta["text"],
                            "chars": delta["chars"],
                            "approx_tokens": delta["approx_tokens"],
                        }

                    elif provider_event["type"] == "usage":
                        # Emit usage.final (delivered exactly once)
                        seq += 1
                        usage = provider_event["usage"]
                        yield {
                            "seq": seq,
                            "type": "usage.final",
                            "correlation_id": correlation_id,
                            "ts_monotonic_ms": time.monotonic() * 1000,
                            "model": model,
                            "provider": provider,
                            "input_tokens": usage["input_tokens"],
                            "output_tokens": usage["output_tokens"],
                            "cost_usd": usage["cost_usd"],
                            "latency_ms": usage["latency_ms"],
                        }

                # ── COMMIT BARRIER: After usage.final, no fallback ─────────
                # The successful stream has committed. Record and complete.
                seq += 1
                yield {
                    "seq": seq,
                    "type": "route.completed",
                    "correlation_id": correlation_id,
                    "ts_monotonic_ms": time.monotonic() * 1000,
                    "final_model": model,
                    "final_provider": provider,
                    "chain_attempts": list(visited_models),
                    "used_emergency_fallback": False,
                    "cached": False,
                }
                # Mark Ollama as warm so the next request skips classifier
                if provider == "ollama":
                    try:
                        from llm_router.discover import mark_ollama_ok
                        mark_ollama_ok()
                    except Exception as exc:
                        from llm_router import failopen
                        failopen.record("CHZ-FO-ROUTER-OLLAMA-MARK", exc)
                return

            except Exception as e:
                # Provider call failed. Emit attempt.failed and try next model.
                if not committed:
                    # Only emit failure if we haven't committed yet
                    seq += 1
                    yield {
                        "seq": seq,
                        "type": "attempt.failed",
                        "correlation_id": correlation_id,
                        "ts_monotonic_ms": time.monotonic() * 1000,
                        "attempt_index": attempt_index,
                        "model": model,
                        "provider": provider,
                        "reason_kind": "provider_error",
                        "detail": str(e)[:200],
                        "retry_after_s": None,
                        "will_fallback": attempt_index < len(models_to_try),
                    }
                    log.debug("Attempt %d failed, trying next: %s", attempt_index, e)
                else:
                    # Already committed: cannot fallback. Surface error and abort.
                    seq += 1
                    yield {
                        "seq": seq,
                        "type": "route.aborted",
                        "correlation_id": correlation_id,
                        "ts_monotonic_ms": time.monotonic() * 1000,
                        "outcome": "attempted_after_commit",
                        "detail": f"Model {model} failed after commit: {str(e)[:200]}",
                    }
                    return

        # ── All models exhausted without success ──────────────────────────
        seq += 1
        yield {
            "seq": seq,
            "type": "route.aborted",
            "correlation_id": correlation_id,
            "ts_monotonic_ms": time.monotonic() * 1000,
            "outcome": "all_models_failed",
            "detail": f"All {len(models_to_try)} models failed",
        }

    except Exception as e:
        # Top-level unhandled exception during streaming. The route.aborted event
        # below DOES surface it to the caller, so this is not silent — but it is
        # not COUNTED, and a rising rate of internal_error aborts is the thing an
        # operator needs to see before users report it.
        from llm_router import failopen
        failopen.record("CHZ-FO-ROUTER-STREAM-ABORT", e)
        seq += 1
        yield {
            "seq": seq,
            "type": "route.aborted",
            "correlation_id": correlation_id,
            "ts_monotonic_ms": time.monotonic() * 1000,
            "outcome": "internal_error",
            "detail": f"Internal routing error: {str(e)[:200]}",
        }
    # F33: every abort path above has yielded its ``route.aborted`` event; the generator
    # simply ends. (It used to fall through to ``raise ValueError("Unknown media task
    # type")``, which hid the abort behind a stray exception for the caller.)
