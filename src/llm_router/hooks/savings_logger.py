"""Persist DIRECT routing savings to ``~/.llm-router/savings_log.jsonl``.

Background:
    ``auto-route.py`` can answer a prompt by calling a cheap external model
    (Ollama / Gemini / OpenAI) via ``direct_executor.execute_chain``. When
    that succeeds, the model produced the answer for ~free, but historically
    no savings record was persisted. As a result, ``session-end.py``'s
    ``_sync_import_savings_log()`` had nothing to flush and the dashboard
    showed $0.00 saved for any session that relied entirely on DIRECT routing.

This module fixes that gap by appending one JSONL record per successful
DIRECT execution. ``session-end.py`` already flushes ``savings_log.jsonl``
into the ``savings_stats`` table on session end, so the dashboard picks
the data up without any further wiring.

Schema (must stay in sync with ``hooks/session-end.py::_sync_import_savings_log``):

    {
        "timestamp":        "<iso-8601 UTC>",
        "session_id":       "<claude code session id>",
        "task_type":        "query|code|analyze|generate|...",
        "complexity":       "simple|moderate|complex",
        "estimated_saved":  <float, USD>,
        "external_cost":    <float, USD, actual provider cost>,
        "model":            "<provider>/<model>",
        "host":             "claude_code"   # or codex/gemini-cli/opencode
    }
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from llm_router import pricing as _pricing

if TYPE_CHECKING:
    from llm_router.hooks.direct_executor import DirectResult
    from llm_router.receipt_store import Receipt


# Strong references to fire-and-forget persistence tasks scheduled on an already
# running loop (the gateway / SDK async path). Without this the loop would keep
# only a weak reference and the task could be GC'd before it finishes writing.
_INFLIGHT_PERSISTS: set = set()


# ── Pricing table (USD per 1M tokens) ────────────────────────────────────────
# Conservative rates as of late 2025 / early 2026. Used only for relative
# savings estimation in the JSONL — not for billing. Unknown models map to
# (0.0, 0.0) so they don't crash and don't claim spurious savings.

# WP-03: the rates come from llm_router.pricing now; only provider→model membership
# is stated here. This table's own history is the argument for that. Its comment
# recorded a hand-update on 2026-07-10 to undo a ~3x inflation, and it was the
# ONLY table in the codebase that had o3 right — "repriced from stale $15/$60"
# while three others kept $15/$60. A fix applied to one copy is not a fix; it is
# a divergence with a good changelog entry.
_PROVIDER_MODELS: dict[str, tuple[str, ...]] = {
    # Claude — baseline references: what the subscription would otherwise spend.
    "claude": ("claude-haiku-4-5", "claude-sonnet-5", "claude-opus-4-8"),
    "gemini": ("gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.0-pro"),
    "openai": ("gpt-4o-mini", "gpt-4o", "o3"),
}

# Prepaid or local: marginal cost is genuinely zero for every model served this
# way, which is why these are wildcards rather than per-model rates.
_ZERO_MARGINAL_PROVIDERS: tuple[str, ...] = ("ollama", "codex")
_ZERO_RATE = (0.0, 0.0)

_PRICING_PER_MTOK: dict[tuple[str, str], tuple[float, float]] = {
    **{
        (_provider, _model): (_p.input, _p.output)
        for _provider, _models in _PROVIDER_MODELS.items()
        for _model in _models
        if (_p := _pricing.price_for(_model)) is not None
    },
    **{(_provider, "*"): _ZERO_RATE for _provider in _ZERO_MARGINAL_PROVIDERS},
}

# 2026-07-12 (user decision): savings are reported as OPUS-EQUIVALENT only — the
# counterfactual does not vary by complexity. The earlier complexity-tiered
# ("honest") baseline was dropped because it did not reflect how the user
# actually works. WP-05 keeps that decision and finishes it: the flat baseline is
# no longer restated here as a per-complexity table, it is read from the one
# policy in llm_router.pricing. The table shape was itself the hazard — a mapping
# keyed by complexity invites a future edit to make one row differ, which is
# precisely how this file and cost.py ended up 5x apart.
_SAVINGS_LOG_FILENAME = "savings_log.jsonl"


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


def _lookup_rate(provider: str, model: str) -> tuple[float, float]:
    """Return (input_rate, output_rate) in USD per 1M tokens."""
    key = (provider, model)
    if key in _PRICING_PER_MTOK:
        return _PRICING_PER_MTOK[key]
    wildcard = (provider, "*")
    if wildcard in _PRICING_PER_MTOK:
        return _PRICING_PER_MTOK[wildcard]
    return (0.0, 0.0)


def _cost_for(provider: str, model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = _lookup_rate(provider, model)
    return (input_tokens / 1_000_000) * in_rate + (output_tokens / 1_000_000) * out_rate


def _baseline_cost(complexity: str, input_tokens: int, output_tokens: int) -> float:
    """Counterfactual cost at the one savings baseline.

    ``complexity`` is accepted (callers still pass it, and it stays in the logged
    record) but deliberately does not select a model — see the note above.
    """
    del complexity  # retained in the signature; no longer a baseline input
    try:
        from llm_router import pricing as _pricing

        in_rate, out_rate = _pricing.savings_baseline_rates()
    except Exception:
        # A hook must never crash. Fall open to the current Opus list rate,
        # which is what the policy resolves to — not 0.0, which would log every
        # routed call as having saved nothing.
        in_rate, out_rate = 5.0, 25.0
    return (input_tokens / 1_000_000) * in_rate + (output_tokens / 1_000_000) * out_rate


def _net(baseline_usd: float, actual_usd: float) -> float:
    """`savings.net_saved`, with a SIGNED fallback. See AUD-06."""
    try:
        from llm_router.savings import net_saved
        return net_saved(baseline_usd, actual_usd)
    except Exception:  # noqa: BLE001
        return float(baseline_usd) - float(actual_usd)


def _detect_synthetic() -> bool:
    """Is this process writing test data? Delegates to the canonical detector.

    Fail-CLOSED: if the detector cannot be reached we cannot certify the row as
    production, so it is stamped synthetic rather than counted as real money.
    Same rule and same reasoning as `agentic/telemetry._detect_synthetic`; the
    ANSWER always comes from `routing_quality.detect_synthetic`, never from a
    second copy of the rules.
    """
    try:
        from llm_router.routing_quality import detect_synthetic
        return bool(detect_synthetic())
    except Exception:  # noqa: BLE001
        return True


def _savings_log_path() -> Path:
    """Path is resolved at call time so test fixtures that patch Path.home() work."""
    return _router_home() / _SAVINGS_LOG_FILENAME


def _response_is_usable(text: str) -> bool:
    """See router._response_is_usable — the fallback is the old constant-ish
    signal, so a silent degradation would undo A2 without anyone noticing."""
    try:
        from llm_router.grounding import response_is_usable
        return response_is_usable(text)
    except Exception as exc:                                 # noqa: BLE001
        try:
            from llm_router import failopen
            failopen.record("CHZ-FO-SAVINGS-SUCCESS-SIGNAL", exc)
        except Exception:                                    # noqa: BLE001
            pass
        return bool((text or "").strip())


def log_direct_savings(
    result: "DirectResult",
    task_type: str,
    complexity: str,
    session_id: str,
    *,
    host: str = "claude_code",
    realized: bool = True,
) -> None:
    """Append a savings record for a successful DIRECT routing.

    ``realized`` says whether the routed answer actually REPLACED Claude's turn.
    It defaults to True because most callers sit on a substituting path, but the
    UserPromptSubmit hook's echo mode does not: there the draft is injected as
    advisory context and Claude still answers at full price. Crediting those was
    a real defect — $0.426410 was booked on 2026-09-12 for drafts the log itself
    recorded as discarded.

    A non-realized call still writes a row, with ``estimated_saved`` 0.0 and
    ``mode`` "echo". Dropping the row instead would make "the draft was not
    used" indistinguishable from "the hook never ran", and those need different
    fixes.

    Fire-and-forget — never raises. Any filesystem or serialization failure
    is silently swallowed so the calling hook (``auto-route.py``) stays
    snappy and robust on the user's critical path.
    """
    try:
        provider = result.model.provider
        model = result.model.model
        input_tokens = max(0, int(result.input_tokens or 0))
        output_tokens = max(0, int(result.output_tokens or 0))

        external_cost = _cost_for(provider, model, input_tokens, output_tokens)
        baseline = _baseline_cost(complexity, input_tokens, output_tokens)
        # AUD-06: signed. A DIRECT route to a paid external model CAN cost more
        # than the Claude baseline it replaced — small prompts where the
        # external per-call minimum exceeds the delta — and clamping here made
        # that case indistinguishable from a route that broke even.
        estimated_saved = _net(baseline, external_cost) if realized else 0.0

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "task_type": task_type,
            "complexity": complexity,
            "estimated_saved": estimated_saved,
            "mode": "block" if realized else "echo",
            "external_cost": external_cost,
            "model": f"{provider}/{model}",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "host": host,
            # T-05/R6: provenance stamped BY THE PRODUCER.
            #
            # `cost.import_savings_log` copies an entry's own provenance and
            # correctly refuses to invent one — `_detect_synthetic()` there
            # would describe the importing process, not the call. But this
            # record carried no provenance at all, so every row it produced
            # landed `is_simulated = NULL`.
            #
            # That was invisible while nothing filtered. Once the money
            # surfaces filter fail-closed (`COALESCE(is_simulated, 1) = 0`),
            # NULL means "never measured" and drops out — and this hook is the
            # LARGEST producer of savings_stats rows, so genuinely real routing
            # was about to start reporting $0.00. Found by reading 58 rows this
            # session's own hook had just written, all NULL.
            "is_simulated": 1 if _detect_synthetic() else 0,
        }

        path = _savings_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

        # Mirror this DIRECT routing into the SESSION-scoped ledger
        # (~/.llm-router/session_spend.json). llm_session_spend / llm_session_savings
        # read THAT ledger, not usage.db — so without this, a session that routes
        # exclusively through the DIRECT hook path (never the MCP llm_* tools)
        # reports $0 spent / $0 saved even though usage.db recorded real savings.
        # record()        → actual spend (≈$0 for local models) + call_count
        # record_reclaimed → opus-equivalent + net savings (drives the headline #)
        try:
            from llm_router.session_spend import get_session_spend

            _spend = get_session_spend()
            _spend.record(
                model=f"{provider}/{model}",
                tool="direct",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=external_cost,
            )
            # record() above is the real spend and is true either way — the
            # local call happened. record_reclaimed drives the headline savings
            # number, so it only fires when a Claude turn was actually replaced.
            if realized:
                _spend.record_reclaimed(
                    tokens_reclaimed=input_tokens + output_tokens,
                    opus_equivalent_usd=baseline,
                    gates_passed=True,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    session_id=session_id,
                )
        except Exception:
            pass
    except Exception:
        # Silent — savings logging must never break the routing hook.
        pass


def log_receipt_savings(
    receipt: "Receipt",  # llm_router.receipt_store.Receipt (duck-typed; no import cycle)
    session_id: str,
    *,
    host: str = "router",
) -> None:
    """Append a savings record for a router/gateway-routed call.

    Bridges the receipt path (router.py → receipts.db) into
    ``savings_log.jsonl`` so the dashboard/session-end summary see the same
    calls. Before this bridge existed, gateway-routed turns landed ONLY in
    receipts.db and the JSONL ledger stayed empty (488 receipts vs 0 lines,
    2026-07-12). Savings are opus-equivalent by construction — see
    receipt_store.compute_receipt.

    Fire-and-forget — never raises.
    """
    try:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "task_type": receipt.task_type,
            "complexity": receipt.complexity,
            # AUD-06: pass the receipt's figure through SIGNED. `savings_usd`
            # is computed upstream by `receipt_store.compute_receipt`, which
            # can legitimately produce a negative for a route that cost more
            # than the opus-equivalent baseline. Clamping here discarded a loss
            # the receipt had correctly recorded — the bridge destroying the
            # information it exists to carry.
            "estimated_saved": float(receipt.savings_usd),
            "external_cost": float(receipt.cost_usd),
            "model": receipt.model,
            "input_tokens": int(receipt.input_tokens),
            "output_tokens": int(receipt.output_tokens),
            "host": host,
            # T-05/R6: same provenance gap as the DIRECT record above.
            "is_simulated": 1 if _detect_synthetic() else 0,
        }
        path = _savings_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        # Silent — savings logging must never break the routing path.
        pass


#: classifier_type -> judge-sampler door, for the callers that are not the main-session
#: hook. Anything else through ``log_direct_to_db`` is the DIRECT hook path (P3.1-2).
_DOOR_BY_CLASSIFIER = {"sdk": "sdk", "agent-route": "agent", "agent-route-cli": "agent"}


def log_direct_to_db(
    result: "DirectResult",
    *,
    prompt: str,
    task_type: str,
    complexity: str,
    classifier_type: str = "hook",
    profile: str = "balanced",
    session_id: str = "",
    door: str | None = None,
    layer: str | None = None,
    confidence: float | None = None,
    reason: str | None = None,
) -> None:
    """Persist a successful DIRECT routing into the ``usage`` and
    ``routing_decisions`` tables of ``~/.llm-router/usage.db``.

    The DIRECT (hook) path historically only appended to
    ``savings_log.jsonl`` (via :func:`log_direct_savings`), so the two tables
    that the routing view / summary read from — ``usage`` and
    ``routing_decisions`` — stayed frozen whenever the hook answered prompts
    inline instead of routing through the MCP tools. This mirrors what the
    MCP path's ``cost.log_usage`` / ``cost.log_routing_decision`` do, so
    DIRECT-routed turns become visible everywhere the MCP path is.

    W0-1: ``layer`` / ``confidence`` / ``reason`` are the classifier's, when the caller has them (the
    engine Decision's layer and confidence); ``layer`` falls back to the ``classifier_type`` label and
    ``reason`` to ``direct``. A confidence the caller did not pass stays NULL.

    Fire-and-forget — never raises. The routing hook stays snappy and robust
    even if the DB is locked or the import graph changes.
    """
    try:
        from llm_router import decision_stamp as _decision_stamp
        from llm_router.call_identity import ledger_session_id as _ledger_session_id
        from llm_router.call_identity import scope as _call_identity_scope
        from llm_router.cost import (
            log_routing_decision as _cost_log_routing_decision,
            log_usage as _cost_log_usage,
        )
        from llm_router.types import LLMResponse, RoutingProfile, TaskType

        provider = result.model.provider
        model = result.model.model
        input_tokens = max(0, int(result.input_tokens or 0))
        output_tokens = max(0, int(result.output_tokens or 0))
        latency_ms = float(result.latency_ms or 0)
        cost_usd = _cost_for(provider, model, input_tokens, output_tokens)

        # Also append to model_tracking.jsonl — the per-decision log the
        # session-end dashboard reads. Without this, gateway/SDK routings land in
        # usage.db (the routing report) but stay invisible in `llm_router summary`.
        try:
            from llm_router.model_tracking import log_routing_decision as _mt_log
            _mt_log(task_type=task_type, complexity=complexity,
                    classification_method=classifier_type,
                    selected_model=model, provider=provider,
                    cost_usd_estimate=cost_usd, notes=classifier_type)
        except Exception:
            pass

        # Map the hook's string fields onto the typed enums the cost API wants.
        # P0.8: an unrecognised task type is stored as NULL with the label kept in
        # task_type_raw. It used to be logged as QUERY, a value nobody classified.
        try:
            _task: TaskType | None = TaskType(task_type)
            _task_raw: str | None = None
        except ValueError:
            _task = None
            _task_raw = str(task_type)[:64] if task_type is not None else None
        try:
            _profile = RoutingProfile(profile)
        except ValueError:
            _profile = RoutingProfile.BALANCED

        response = LLMResponse(
            content=getattr(result, "text", "") or "",
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            provider=provider,
        )

        # An empty string used to log success, so a model that returned nothing
        # was reinforced exactly like one that answered.
        #
        # T-10: a floor-served answer is not a success either. Same rule as
        # router.py's bandit feed — the response's own degradation flag outranks
        # re-deriving usability from content the router already rejected.
        _usable = (
            False if getattr(response, "quality_degraded", False)
            else _response_is_usable(response.content)
        )

        async def _persist() -> None:
            # P1.10: the usage row and the routing_decisions row of this turn share one
            # task_id (the session's current human turn) and one trace_id.
            with _call_identity_scope(_ledger_session_id(session_id)):
                await _persist_rows()

        async def _persist_rows() -> None:
            await _cost_log_usage(
                response,
                _task,
                _profile,
                success=_usable,
                complexity=complexity,
                session_id=_ledger_session_id(session_id) or "",
                task_type_raw=_task_raw,
                reason="direct",
            )
            # P0.8 (R-EVL-1): the DIRECT path measures none of the classifier
            # confidence, its latency, budget pressure, a downshift or the quality
            # mode, so each is NULL. They were written as 0.0 / False / "balanced"
            # (live copy 2026-10-07: 63 of 63 DIRECT rows at confidence 0.0), which
            # read as measured values.
            await _cost_log_routing_decision(
                prompt=prompt,
                task_type=_task.value if _task is not None else None,
                task_type_raw=_task_raw,
                profile=_profile.value,
                classifier_type=classifier_type,
                classifier_model=None,
                classifier_confidence=None,
                classifier_latency_ms=None,
                complexity=complexity,
                recommended_model=model,
                base_model=model,
                was_downshifted=None,
                budget_pct_used=None,
                quality_mode=None,
                final_model=model,
                final_provider=provider,
                success=_usable,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                reason_code="direct",
                **_decision_stamp.stamp(classifier_type, confidence, reason or "direct", layer=layer),
                # CHZ-JUDGE-QUEUE cause (a): this call used to omit `response=`
                # entirely, so cost.log_routing_decision's `if success and
                # response:` judge-queue trigger never fired for a single
                # DIRECT/hook-routed turn — a real, non-empty answer existed
                # (`response` below) but was never handed to the judge queue.
                response=response.content,
                # The hook's own payload session id. It was accepted by this function
                # and then dropped, so every DIRECT row landed with session_id NULL and
                # O3 could not scope it to a session. Ids only: free text, a non-string
                # or a placeholder ("sdk", "unknown") is stored as NULL.
                session_id=_ledger_session_id(session_id),
                door=door or _DOOR_BY_CLASSIFIER.get(classifier_type, "hook"),
            )

        # Persist. The standalone UserPromptSubmit hook is synchronous with no
        # ambient loop, so asyncio.run is correct there. Inside the gateway / SDK
        # a loop IS already running: schedule the coroutine on it (fire-and-forget
        # with a strong reference) instead of dropping it. Previously the running-
        # loop branch did nothing, so gateway/LoopHole routings were never metered
        # (and older builds left an un-awaited coroutine → "never awaited" warning).
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            asyncio.run(_persist())
        else:
            task = loop.create_task(_persist())
            _INFLIGHT_PERSISTS.add(task)
            task.add_done_callback(_INFLIGHT_PERSISTS.discard)
    except Exception:
        # Silent — DB persistence must never break the routing hook.
        pass
