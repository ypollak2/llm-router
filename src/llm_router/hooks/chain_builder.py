"""Pressure-aware model chain builder for direct hook execution.

Builds ordered model chains based on:
  - Task complexity (simple / moderate / complex)
  - Quota pressure zone (green / yellow / orange / red / critical)
  - Available providers (Ollama running? API keys present?)

The 80/20 rule: ~80% of prompts are simple/moderate and always go to
cheap/free models. ~20% are complex and MAY use Claude when pressure allows.

Claude models appear in the chain but are skipped by direct_executor
(they can't be called from the hook). Standard mode falls through when
they are the only option left; zero-Claude mode blocks the submission.
"""

from __future__ import annotations

import logging
import os
import json

from llm_router.hooks.direct_executor import ModelSpec

log = logging.getLogger("llm_router.hooks.chain_builder")


# ── Available Models ──────────────────────────────────────────────────────────

def _router_home():
    """Router state dir, resolved per call so LLM_ROUTER_HOME is honoured.

    M-04: this was a module constant bound at import, so a hook launched with
    LLM_ROUTER_HOME set still wrote to the operator's real home directory.

    Imports locally: hooks are standalone scripts with varied import headers and
    several do not import Path or os at module scope.
    """
    import os as _os
    from pathlib import Path as _P

    base = _os.environ.get("LLM_ROUTER_HOME", "").strip()
    return _P(base).expanduser() if base else _P.home() / ".llm-router"


#: D-60c = A: an unvalidated local model may appear only on simple
#: query/generate/analyze chains, and only after the chain's last entry.
_GATE_NON_CRITICAL_TASKS = frozenset({"query", "generate", "analyze"})


def _ollama_models(task_type: str = "code", *, critical: bool = True
                   ) -> tuple[list[ModelSpec], list[ModelSpec]]:
    """Ollama models available right now, as ``(front, tail)`` (P0.15, DISC-PROMOTE-1).

    This used to read two env vars and fall back to a hardcoded
    "qwen3.5:latest". It was the hot path — every draft chain came through here
    — and it ignored both `discovery.json` and the operator's configured model.
    An operator who set LLM_ROUTER_ENSEMBLE_PRIMARY=ollama/qwen3.8:latest got
    qwen3.5 on all 69 of a day's draft calls and nothing said why.

    `model_discovery` is now the single answer to this question, shared with the
    hook. It returns [] rather than a guess when Ollama is unreachable, which
    surfaces as "no free-tier model available" instead of a chain built on a
    model that may not be installed.

    ``front`` is what the user configured or what was installed when this version
    first ran; the caller places it as before. ``tail`` is every other model, and
    only on a non-critical chain (else it is empty: the model is absent). The
    caller appends ``tail`` after the chain's last entry. The gate is
    ``model_discovery.order_for_chain``; ``LLM_ROUTER_PROMOTE_GATE=off`` puts
    every model in ``front``.
    """
    from llm_router.model_discovery import (
        available_ollama_models, local_model, order_for_chain, prefer_first)
    # The user's local model (their setting, else discovery order) leads; nothing is
    # added or ranked by name, so the promote gate's front/tail split is untouched.
    installed = list(available_ollama_models())
    front, tail = order_for_chain(
        [f"ollama/{m}" for m in prefer_first(installed, local_model(installed) or "")],
        task_type, critical=critical)
    return (
        _demote_unreliable([ModelSpec("ollama", m.removeprefix("ollama/")) for m in front]),
        [ModelSpec("ollama", m.removeprefix("ollama/")) for m in tail],
    )


# A model is demoted, never dropped: a slow model that sometimes answers still
# beats no model, and dropping one on a thin sample would be a self-fulfilling
# verdict it could never recover from.
_DEMOTE_ABOVE = 0.5      # timeout rate at which a model stops leading the chain
_MIN_EVIDENCE = 5        # attempts before the rate is worth believing


def _demote_unreliable(models: list[ModelSpec]) -> list[ModelSpec]:
    """Move chronically-timing-out models to the back of the chain.

    Order used to be static — complexity x zone x task_type, with no reference to
    latency, timeouts or history — and there was nothing to reference: no failed
    attempt was recorded anywhere. Measured 2026-09-14, the first model in the
    chain timed out on 72 of 166 attempts and 50 of a 99-minute run produced
    nothing, while the fallback behind it answered in ~12s.

    A model with no record is untouched: absent evidence must read as "unknown",
    never as "bad", or a newly pulled model could never earn its place.
    """
    try:
        from llm_router import attempt_log
        stats = attempt_log.summary()
    except Exception:                                        # noqa: BLE001
        return models
    if not stats:
        return models

    def unreliable(spec: ModelSpec) -> bool:
        s = stats.get(spec.model)
        if not s or s["attempts"] < _MIN_EVIDENCE:
            return False
        return s["timeout_rate"] > _DEMOTE_ABOVE

    keep = [m for m in models if not unreliable(m)]
    demoted = [m for m in models if unreliable(m)]
    return keep + demoted if keep else models


def _has_gemini() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", ""))


def _has_openai() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY", ""))


# ── Pressure Zone Calculator ─────────────────────────────────────────────────

def pressure_zone(session_pct: float, resets_at: str = "") -> str:
    """Determine the quota pressure zone.

    Args:
        session_pct: Current 5h session quota usage as percentage (0-100).
        resets_at: ISO timestamp when the 5h window resets (for time-adjusted pressure).

    Returns:
        Zone string: green / yellow / orange / red / critical
    """
    effective = _effective_pressure(session_pct, resets_at)

    if effective < 30:
        return "green"
    elif effective < 50:
        return "yellow"
    elif effective < 70:
        return "orange"
    elif effective < 85:
        return "red"
    else:
        return "critical"


def _effective_pressure(raw_pct: float, resets_at: str) -> float:
    """Adjust pressure based on time remaining in the 5h window.

    If we've used 40% quota but 80% of the window has passed, we're spending
    slowly → effective pressure is lower than raw suggests.

    If we've used 40% but only 20% has passed, we're burning fast → higher.
    """
    if not resets_at:
        return raw_pct

    try:
        from datetime import datetime, timezone
        reset_dt = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        window_total_sec = 5 * 3600  # 5 hours
        remaining_sec = max(0, (reset_dt - now).total_seconds())
        elapsed_pct = 1.0 - (remaining_sec / window_total_sec)

        if elapsed_pct <= 0.05:
            return raw_pct  # Too early to judge rate

        # spending_rate: >1 means burning faster than time passes
        spending_rate = (raw_pct / 100.0) / elapsed_pct
        adjusted = raw_pct * max(spending_rate, 0.5)  # Floor at 0.5x to avoid over-optimism
        return min(adjusted, 100.0)
    except Exception:
        return raw_pct


# ── Read Current Pressure ─────────────────────────────────────────────────────

def get_current_pressure() -> tuple[str, float]:
    """Read pressure from usage.json and return (zone, raw_pct).

    Returns ("green", 0.0) if usage data unavailable.
    """
    usage_path = _router_home() / "usage.json"
    try:
        data = json.loads(usage_path.read_text(encoding="utf-8"))
        session_pct = float(data.get("session_pct", 0.0))
        resets_at = data.get("session_resets_at", "")
        zone = pressure_zone(session_pct, resets_at)
        return zone, session_pct
    except Exception:
        return "green", 0.0


# ── Chain Builder ─────────────────────────────────────────────────────────────

# Shared model specs
_GEMINI_FLASH = ModelSpec("gemini", "gemini-2.5-flash")
_GEMINI_PRO = ModelSpec("gemini", "gemini-2.0-pro")
_GPT4O_MINI = ModelSpec("openai", "gpt-4o-mini")
_GPT4O = ModelSpec("openai", "gpt-4o")
_CLAUDE_SONNET = ModelSpec("claude", "claude-sonnet-4-6", quota_cost=1.0)


def _claude_opus() -> ModelSpec:
    """Opus spec from the proxy's opus tier, never a literal (plan v16 P0.2).

    Resolved on use, not at import: the policy load costs tens of ms and most
    hook paths never build a complex chain. "opus" is Claude Code's alias.
    """
    try:
        from llm_router.proxy.tiers import tier_model
        model = tier_model("opus") or "opus"
    except ImportError:
        model = "opus"
    return ModelSpec("claude", model, quota_cost=3.0)


def build_chain(complexity: str, zone: str, task_type: str, *,
                qa_last_resort: bool = False) -> list[ModelSpec]:
    """Build an ordered model chain based on complexity and pressure zone.

    The chain is ordered cheapest-first. Claude models are included when
    pressure allows - direct_executor skips them (can't call from hook).
    A caller outside zero-Claude mode can then fall through to Claude.

    D-14 = A (P0.3): default normal hook mode strips local Q&A models even
    if the chain becomes empty or Claude-only: the hook turn falls through to
    the host Claude session. Callers without that fallback (the SDK and the
    zero-Claude hook) pass ``qa_last_resort=True`` for D-114/D-115/D-116: insert
    local entries after the last non-Claude entry and before trailing Claude entries.
    Listed providers may fail at call time; local is then tried before Claude,
    accepting that a weaker local answer may win over a working Claude.
    ``code`` and other non-Q&A types are unchanged.

    Args:
        complexity: simple / moderate / complex / deep_reasoning
        zone: green / yellow / orange / red / critical
        task_type: query / research / generate / analyze / code
        qa_last_resort: retain local Q&A models after the last non-Claude entry

    Returns:
        Ordered list of ModelSpec to try.
    """
    from llm_router.qa_policy import strip_local_for_qa

    chain = strip_local_for_qa(_build_chain(complexity, zone, task_type), task_type,
                               keep_if_only_local=qa_last_resort)
    # P1.8: read-only use of the resource map; no fresh map file, no change.
    try:
        from llm_router import map_reader

        mapped = map_reader.apply_to_chain(
            chain, key=lambda s: f"{'anthropic' if s.provider == 'claude' else s.provider}/{s.model}",
            task=task_type)
    except Exception:
        # Not a skipped step: the eligibility filter below still has to run on this chain.
        return _drop_failed_eligibility(chain, complexity, task_type)
    return _drop_failed_eligibility(_sink_unvalidated_specs(mapped, task_type), complexity, task_type)


def _drop_failed_eligibility(chain: list[ModelSpec], complexity: str, task_type: str
                             ) -> list[ModelSpec]:
    """F108 / D-235: the F106 filter (``eligibility_routing.filter_chain``) on the hook DIRECT,
    agent-route and SDK chains, which all come through ``build_chain``. Last step, after the map
    reorder and the unvalidated sink, so nothing can put a failed local model back. The call's
    own complexity is the tier (``complex`` has no lane). One cached ``stat`` per call. Fails
    open: the chain stays as built if the filter raises."""
    if not chain:
        return chain
    try:
        from llm_router import eligibility_routing

        ids = [f"{s.provider}/{s.model}" for s in chain]
        kept = set(eligibility_routing.filter_chain(ids, task_type, complexity))
        if len(kept) == len(set(ids)):
            return chain
        dropped = [i for i in ids if i not in kept]
        log.debug("F109: failed-eligibility dropped %s for %s/%s", dropped, task_type, complexity)
        return [s for s, i in zip(chain, ids) if i in kept]
    except Exception as exc:  # noqa: BLE001 - fail-open: the chain stays as built
        from llm_router import failopen
        failopen.record("CHZ-FO-HOOK-ELIGIBILITY-FILTER", exc)
        return chain


def _sink_unvalidated_specs(chain: list[ModelSpec], task_type: str) -> list[ModelSpec]:
    """The map ranks ``ollama/*`` by provider, so it can swap an unvalidated tail model
    into a front slot (P0.15, D-60c = A). Put every unvalidated local model back last."""
    from llm_router.model_discovery import sink_unvalidated

    ids = [f"{s.provider}/{s.model}" for s in chain]
    sunk = sink_unvalidated(ids, task_type)
    if sunk == ids:
        return chain
    pos = {i: n for n, i in enumerate(ids)}
    return [chain[pos[i]] for i in sunk]


def _build_chain(complexity: str, zone: str, task_type: str) -> list[ModelSpec]:
    """``build_chain`` before the D-14 Q&A filter (the unchanged pre-P0.3 logic)."""
    # DISC-PROMOTE-1 (P0.15, door D2): only a simple query/generate/analyze chain
    # may carry an unvalidated local model, and then only after its last entry.
    ollama, unvalidated = _ollama_models(
        task_type, critical=not (complexity == "simple" and task_type in _GATE_NON_CRITICAL_TASKS))
    has_gemini = _has_gemini()
    has_openai = _has_openai()

    # ── Research: always fall through to llm_research MCP tool (Perplexity) ──
    # Ollama has a knowledge cutoff and cannot answer current-events or
    # time-sensitive questions accurately. Returning [] causes direct_executor
    # to return None, so the hook falls through to inject the ⚡ MANDATORY
    # ROUTE hint pointing to llm_research, which calls Perplexity or a
    # web-grounded model. This applies at ALL complexity levels for research.
    if task_type == "research":
        return []

    # Externals available based on API keys
    cheap_externals: list[ModelSpec] = []
    mid_externals: list[ModelSpec] = []

    if has_gemini:
        cheap_externals.append(_GEMINI_FLASH)
        mid_externals.append(_GEMINI_PRO)
    if has_openai:
        cheap_externals.append(_GPT4O_MINI)
        mid_externals.append(_GPT4O)

    # ── Simple: NEVER uses Claude — always direct ────────────────────────────
    if complexity == "simple":
        return ollama + cheap_externals + unvalidated

    # ── Moderate: Claude included only at low pressure ───────────────────────
    if complexity == "moderate":
        base = ollama + cheap_externals + mid_externals
        if zone == "green":
            # Plenty of quota — Claude Sonnet as fallback is fine
            return base + [_CLAUDE_SONNET]
        elif zone == "yellow":
            # Getting warm — Claude Sonnet as last resort only
            return base + [_CLAUDE_SONNET]
        else:
            # Orange/Red/Critical — no Claude for moderate
            return base

    # ── Complex: Claude leads at low pressure, excluded at high ──────────────
    # Ollama is excluded from complex chains for code/research tasks — Ollama
    # on complex reasoning causes UP-inversions (qwen3.5 winning tasks it
    # handles poorly). For these task types, let the chain fail through to
    # Claude (subscription) rather than degrade to local.
    high_risk = task_type in ("code", "research")
    if complexity in ("complex", "deep_reasoning"):
        if zone == "green":
            # Plenty of quota — Claude Opus leads for max quality
            return [_claude_opus()] + mid_externals + ([] if high_risk else ollama)
        elif zone == "yellow":
            # Comfortable — mid-tier externals lead, Claude Opus as premium fallback
            return mid_externals + ([] if high_risk else ollama) + [_claude_opus()]
        elif zone == "orange":
            # Getting tight — mid-tier externals lead, Claude Sonnet as last resort
            return mid_externals + ([] if high_risk else ollama) + [_CLAUDE_SONNET]
        elif zone == "red":
            # Preserve Claude — mid-tier first; skip Ollama for high-risk task types
            return mid_externals + ([] if high_risk else ollama) + cheap_externals
        else:
            # Critical — no Claude; mid-tier before Ollama, but skip Ollama for high-risk
            return mid_externals + ([] if high_risk else ollama) + cheap_externals

    # Fallback for unknown complexity
    return ollama + cheap_externals


def chain_has_claude(chain: list[ModelSpec]) -> bool:
    """Check if any model in the chain is a Claude model."""
    return any(m.provider == "claude" for m in chain)


def needs_claude_tools(prompt: str, task_type: str = "") -> bool:
    """Does this prompt require file and command tools?

    Thin wrapper over :func:`llm_router.capabilities.detect_capabilities` — the SINGLE
    shared predicate for exemption / routing / provisioning / permissions (CF-2). This
    module holds no regex of its own; all detection lives in ``capabilities``.

    Since P2.4 capability routing is on by default, so this returns the richer 8-bit
    vector's ``needs_tools`` (symbol/write/command aware). ``LLM_ROUTER_CAPABILITY_ROUTING=0``
    returns the LEGACY boolean, the pre-CF-2 behaviour.
    """
    from llm_router.capabilities import capability_routing_enabled, detect_capabilities
    decision = detect_capabilities(prompt, task_type)
    if capability_routing_enabled():
        return decision.required.needs_tools
    return decision.legacy_match
