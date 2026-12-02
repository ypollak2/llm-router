"""LiteLLM wrapper for unified LLM API calls.

Provides two entry points for calling any LLM through LiteLLM's unified API:
- ``call_llm``: Standard request/response (returns full ``LLMResponse``).
- ``call_llm_stream``: Streaming variant that yields content chunks, ending
  with a JSON metadata trailer for the caller to parse.
- ``call_llm_stream_events``: Structured event streaming (Phase B v0.3.2).

Both functions handle OpenAI reasoning model quirks (temperature=1 requirement),
apply config defaults, and extract provider-specific features like Perplexity
citations.

Safety invariants (Phase B):
  - Structured events provide unambiguous state transitions
  - output.delta preserves message order (never buffered or throttled)
  - usage.final delivered exactly once per stream
  - Backward compatibility maintained: call_llm_stream() wraps call_llm_stream_events()
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from typing import TypedDict

# GH-74: litellm's own __init__.py unconditionally calls ``dotenv.load_dotenv()``
# (no path) the first time it is imported, unless ``LITELLM_MODE`` is already set
# to something other than "DEV" (its default). ``load_dotenv()`` with no
# arguments does an *upward filesystem search* from litellm's own install
# location (deep inside site-packages), not from this repo or from ``$HOME`` —
# so on a machine where any ancestor directory of the venv happens to contain a
# ``.env`` (e.g. a developer's personal ``~/.env`` with real provider keys for
# unrelated tools), importing litellm silently merges those keys into the real
# process ``os.environ`` for the lifetime of the interpreter. llm_router already
# owns its own, explicit config loading via ``RouterConfig`` (which reads
# ``~/.llm-router/.env``); it neither needs nor wants a second, uncontrolled,
# ancestor-directory dotenv load happening as a side effect of a third-party
# import. Setting ``LITELLM_MODE`` before the import (without clobbering an
# operator's explicit choice) opts out of that behaviour for good, in both
# production and tests — see tests/test_gh74_env_hermeticity.py.
os.environ.setdefault("LITELLM_MODE", "PROD")

import litellm

from llm_router.config import get_config
from llm_router.inference_robustness import (
    ensure_non_empty_content,
    extract_content,
    safe_max_tokens,
)
from llm_router.prompt_cache import inject_cache_control
from llm_router.types import LLMResponse

# LiteLLM emits noisy debug output by default (model mappings, retries, etc.)
# that clutters MCP server logs. Suppressing it keeps logs focused on routing.
litellm.suppress_debug_info = True

# Keys allowed in extra_params passed to LiteLLM.  Any key outside this set
# could redirect the call (api_key, base_url, api_base), leak credentials, or
# override provider selection.  New legitimate keys should be added here.
_ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset({
    "temperature",
    "max_tokens",
    "top_p",
    "top_k",
    "stop",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "n",
    "stream",
    "logprobs",
    "top_logprobs",
    # Provider-specific safe pass-through keys
    "extra_body",   # used for Perplexity search_recency_filter
    "thinking",     # used for Anthropic extended thinking
    # A.2-t: a caller's function-calling request (OpenAI form), gateway door only.
    "tools",
    "tool_choice",
})


# ━━━ Phase B v0.3.2: Provider-Level Structured Event Streaming ━━━
# These TypedDicts define the structured events yielded by call_llm_stream_events().
# They model the low-level provider streaming contract (before router-level mapping).


class ProviderStreamDelta(TypedDict):
    """Chunk of response content from provider stream."""
    text: str
    chars: int
    approx_tokens: int


class ProviderUsageInfo(TypedDict):
    """Final token usage and cost from provider."""
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float


class ProviderStreamEvent(TypedDict, total=False):
    """Provider-level streaming event (base + optional payloads).

    Fields:
      - type: "delta" (content chunk) or "usage" (final metadata)
      - delta: ProviderStreamDelta (only when type=="delta")
      - usage: ProviderUsageInfo (only when type=="usage")

    Safety: output.delta is never buffered or throttled. usage.final delivered once.
    """
    type: str  # "delta" or "usage"
    delta: ProviderStreamDelta
    usage: ProviderUsageInfo


def _ollama_num_ctx(model: str | None = None) -> int | None:
    """Configured Ollama context window (LLM_ROUTER_OLLAMA_NUM_CTX), or None.

    Returns None when unset or invalid so callers keep Ollama's own default —
    passing num_ctx is opt-in. A positive integer raises the context window
    for page-sized prompts/outputs that otherwise overflow the 4096 default
    and return empty content.
    """
    import os

    from llm_router.toolkit.adapters.ollama import LocalModelConflict, resolve_main_model, shared_runner_opts
    # num_ctx must match the model actually SENT: call_llm rewrites the caller's
    # name to LLM_ROUTER_LOCAL_MODEL later, so resolve it the same way first.
    # Otherwise the shared runner is hit with the table window and reloaded.
    if model and model.startswith(("ollama/", "ollama_chat/")):   # same guard as call_llm's rewrite
        try:
            model = resolve_main_model(model, quiet=True) or model
        except LocalModelConflict:        # cloud only: no local window to size; call_llm refuses the call itself
            pass
    shared = shared_runner_opts(model.split("/", 1)[-1] if model else None)
    if shared:   # one-model policy beats an explicit LLM_ROUTER_OLLAMA_NUM_CTX (CLSCTX-1)
        return shared[0]
    raw = os.environ.get("LLM_ROUTER_OLLAMA_NUM_CTX", "").strip()
    if not raw:
        # I2 (2026-09-24): unset now means the SHARED local window, not the
        # server default — the draft path and agent loop use it too, and a
        # num_ctx that differs between calls reloads the model (3-6s).
        try:
            from llm_router.hooks.agent_loop import _num_ctx
            return _num_ctx(model.split("/", 1)[-1] if model else None)
        except Exception:                                    # noqa: BLE001
            return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _ollama_window_candidates(model: str, current_window: int | None) -> list[str]:
    """Validated installed Ollama models with a larger known local window."""
    from llm_router import pack_overflow

    if not pack_overflow.enabled():
        return []
    try:
        from llm_router import local_models, model_discovery

        current = int(current_window or local_models.num_ctx(model))
        pool: list[str] = []
        for raw in model_discovery.available_ollama_models():
            if not isinstance(raw, str) or not raw.strip():
                continue
            name = raw.strip()
            if "/" in name:
                if not name.startswith("ollama/"):
                    continue
                name = name.split("/", 1)[1]
            table = local_models.NUM_CTX
            base = name.split(":", 1)[0]
            window = table.get(name, table.get(base, table.get(f"{base}:latest")))
            if window is None or window <= current or not local_models.serves_generate(name):
                continue
            pool.append(f"ollama/{name}")
        if not pool:
            return []
        front, _tail_unused = model_discovery.order_for_chain(pool, "generate", critical=True)
        validated = (set(model_discovery.grandfathered_ids())
                     | model_discovery._env_configured_ids()
                     | model_discovery._routing_yaml_pin_ids())
        return [m for m in front if m in validated]
    except Exception as exc:  # noqa: BLE001 - discovery failure must preserve escalation
        from llm_router import failopen

        failopen.record("CHZ-FO-PACK-OVERFLOW-DISCOVERY", exc, detail=f"model={model}")
        return []


def _private_refusals(model: str, api_base: str | None, pack, old_model: str, *, pass_only: bool,
                      private: bool) -> None:
    """LC-12g / LC-12h: the refusals of a private (local-only) Ollama call, before any request.

    * the model is not an Ollama model, or its daemon is not loopback: the text would leave the machine
      (:class:`local_privacy.PrivateEndpointRefused`);
    * PACK_OVERFLOW would switch models: on a pass-only text job always refused (the other model has no pass and
      got no live check); on the secret door refused only when the switch leaves the local set (not loopback, or an
      Ollama cloud model).
    """
    from llm_router import eligibility_routing as _er
    from llm_router import local_privacy
    if private and not local_privacy.stays_local(model, api_base):  # a cloud model, or a remote daemon
        raise local_privacy.PrivateEndpointRefused(
            f"{model} is not a local model on a loopback Ollama daemon ({local_privacy.ollama_api_base(api_base)}); "
            "local-only call refused")
    if pack is None or pack.action != "bigger_window":
        return
    if pass_only:
        _er.record_fail_closed(_er.FC_OVERFLOW_SWITCH)
        raise _er.OverflowSwitchRefused(
            f"the input does not fit {old_model}; the overflow switch to {pack.model} is refused")
    if private and not local_privacy.stays_local(pack.model, api_base):
        raise _er.OverflowSwitchRefused(
            f"the input does not fit {old_model}; the overflow switch to {pack.model} would leave this machine")


def _ollama_think_enabled() -> bool:
    """Whether Ollama's native <think> reasoning mode should stay ON.

    Off (``think: false``) by default. Evidence 2026-09-24/27: a hybrid-reasoning
    model called with default settings (ollama/qwen3.5:latest, via LiteLLM's
    ``ollama/`` provider -> Ollama's ``/api/generate``) returned
    ``message.content`` of 0 chars and ``28,663`` chars of chain-of-thought in
    the field LiteLLM exposes as ``message.reasoning_content``. Through the
    router that showed up as a 78s call that then hit the fallback
    (``routing_quality.jsonl`` row ``87a13c87``, ``fallback_reason=timeout``)
    and, separately, a hard ``litellm.Timeout`` at the 120s ceiling ("All
    models failed"). With ``"think": false`` the same model answered the same
    5-line prompt correctly in 3s. Every direct-HTTP Ollama caller in this repo
    (agent_loop.py, auto-route.py, tool_intercept.py, direct_executor.py,
    vision_registry.py) already hard-codes ``"think": False`` for exactly this
    reason; this was the one path (LiteLLM's ``acompletion``, used by the MCP
    ``llm()`` tool) that did not.

    Set ``LLM_ROUTER_OLLAMA_THINK=1`` to restore Ollama's own default
    (thinking on) for operators who want it.
    """
    import os

    raw = os.environ.get("LLM_ROUTER_OLLAMA_THINK", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


async def call_llm(
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_params: dict | None = None,
) -> LLMResponse:
    """Call an LLM via LiteLLM and return a standardized response.

    Flow:
    1. Apply config defaults for temperature and max_tokens if not provided.
    2. Detect OpenAI reasoning models (o1/o3/o4 series) and force temperature=1,
       which is the only value these models accept.
    3. Send the request to LiteLLM's async completion API.
    4. Extract cost via LiteLLM's built-in cost calculator.
    5. Extract Perplexity-specific citations if present.
    6. Return a unified ``LLMResponse`` with all metadata.

    Args:
        model: LiteLLM model string (e.g. ``"gemini/gemini-2.5-flash"``).
            Must include the provider prefix for non-OpenAI models.
        messages: Chat messages in OpenAI format
            (list of ``{"role": "...", "content": "..."}`` dicts).
        temperature: Sampling temperature override. Uses ``config.default_temperature``
            if None. Ignored (forced to 1) for reasoning models.
        max_tokens: Max output tokens override. Uses ``config.default_max_tokens``
            if None or 0.
        extra_params: Provider-specific parameters passed through to LiteLLM
            (e.g. ``{"top_p": 0.9}``). Merged into the call kwargs.

    Returns:
        An ``LLMResponse`` containing the generated content, token counts,
        cost, latency, provider name, and any citations.

    Raises:
        litellm.exceptions.APIError: On provider API errors (4xx/5xx).
        asyncio.TimeoutError: If the call exceeds ``config.request_timeout``.
    """
    config = get_config()
    temperature = temperature if temperature is not None else config.default_temperature
    max_tokens = max_tokens or config.default_max_tokens
    # Cap max_tokens at the model's known output limit (Plan 07 D.2) —
    # prevents OpenAI silent truncation and Anthropic 400-errors when
    # callers pass oversized values. Unknown models bypass the cap.
    max_tokens = safe_max_tokens(max_tokens, model)

    # O-series reasoning models only accept temperature=1
    model_name = model.split("/", 1)[-1] if "/" in model else model
    is_reasoning = model_name.startswith(("o1", "o3", "o4"))
    if is_reasoning:
        temperature = 1

    start = time.monotonic()

    # Inject provider-agnostic cache control hints (Anthropic: system message caching)
    cached_messages = inject_cache_control(messages, model)

    kwargs: dict = {
        "model": model,
        "messages": cached_messages,
        "temperature": temperature,
        "timeout": config.request_timeout,
    }

    # 🥷 Backslash-Security: Avoid shell by using safe APIs for LLM calls.
    # Ollama integration in LiteLLM has a bug where max_tokens causes empty responses.
    # Workaround: don't pass max_tokens to Ollama models (let them respond naturally).
    # This is safe since Ollama typically returns reasonable-length responses.
    if not model.startswith("ollama/"):
        kwargs["max_tokens"] = max_tokens
    else:
        # Ollama defaults to a 4096-token context window, which silently
        # overflows on page-sized prompts/outputs and returns EMPTY content
        # (surfaced downstream as EmptyResponseError → chain failover). Let
        # operators raise it via LLM_ROUTER_OLLAMA_NUM_CTX so large generations
        # don't empty out. Unset = keep Ollama's own default (no change).
        _num_ctx = _ollama_num_ctx(model)
        if _num_ctx:
            kwargs["num_ctx"] = _num_ctx
        # See _ollama_think_enabled(): off by default so a hybrid-reasoning
        # model doesn't burn the call's whole timeout budget on <think>.
        if not _ollama_think_enabled():
            kwargs["think"] = False

    if extra_params:
        safe = {k: v for k, v in extra_params.items() if k in _ALLOWED_EXTRA_PARAMS}
        kwargs.update(safe)

    # Plan 07 Cat D.4 — apply registered per-provider quirks so future
    # provider-specific behaviour (OpenRouter prefix re-prepending, new
    # reasoning-model temperature constraints, etc.) lands as a registry
    # entry rather than another inline branch here.
    from llm_router.profiles import provider_from_model
    from llm_router.provider_quirks import get_quirk
    _quirk = get_quirk(provider_from_model(model))
    kwargs["model"] = _quirk.transform_model_name(kwargs["model"])
    kwargs = _quirk.transform_request(kwargs)
    if kwargs["model"].startswith(("ollama/", "ollama_chat/")):
        from llm_router.toolkit.adapters.ollama import check_resident, resolve_main_model
        kwargs["model"] = model = resolve_main_model(kwargs["model"], "providers.call_llm")  # LLM_ROUTER_LOCAL_MODEL
        check_resident(model)   # raises LocalModelConflict -> ordinary local failure, router falls through
    if kwargs["model"].startswith(("ollama/", "ollama_chat/")) and not kwargs.get("api_base"):
        from llm_router.toolkit.adapters.ollama import get_local_model_url, url_for_model
        if get_local_model_url():  # LLM_ROUTER_LOCAL_MODEL_URL: main local model -> its own server
            kwargs["api_base"] = url_for_model(kwargs["model"])
    from llm_router import eligibility_routing as _er
    from llm_router import local_privacy
    # LC-12h: one predicate for the private paths (the pass-only text job and the secret door).
    _private = local_privacy.private_dispatch_active()
    _pass_only = _private and _er.pass_only_dispatch_active()
    if _private:
        _private_refusals(model, kwargs.get("api_base"), None, model, pass_only=_pass_only, private=True)

    if model.startswith("ollama/"):
        # Refuse to send what Ollama would silently truncate from the front. If
        # trimming leaves an untrimmable request, try a validated installed local
        # model with a larger known window before escalating.
        from llm_router.local_context_guard import check_overflow
        from llm_router.pack_overflow import PayloadPack
        old_model = kwargs["model"]
        pack = PayloadPack({"messages": cached_messages}, num_ctx=kwargs.get("num_ctx"),
                           model=kwargs["model"], site="providers.call_llm",
                           candidates=_ollama_window_candidates(kwargs["model"], kwargs.get("num_ctx")))
        cached_messages = kwargs["messages"] = pack.trim_to()["messages"]
        if _private:
            _private_refusals(kwargs["model"], kwargs.get("api_base"), pack, old_model,
                              pass_only=_pass_only, private=True)
        if pack.action == "bigger_window":
            from llm_router import failopen
            model = kwargs["model"] = pack.model
            kwargs["num_ctx"] = pack.num_ctx
            failopen.record("CHZ-FO-PACK-OVERFLOW-BIGGER-WINDOW",
                            detail=(f"site=providers.call_llm old_model={old_model} "
                                    f"new_model={pack.model} num_ctx={pack.num_ctx} action=bigger_window"))
        check_overflow({"messages": cached_messages}, num_ctx=kwargs.get("num_ctx"),
                       model=kwargs["model"], site="providers.call_llm")

    # D-141/D-154: inside a deadline-bound MCP call a LOCAL (ollama/) attempt gets at most
    # half the deadline (45 s of 90 s by default), so a busy Ollama queue falls through to
    # the next candidate before the overall deadline. Cloud attempts are not capped. The
    # cap raises AttemptCapExceeded (not a timeout: no LOCAL-TIMEOUT-1 cooldown).
    from llm_router.mcp_door import AttemptCapExceeded, attempt_cap_s
    _attempt_cap = attempt_cap_s(model)
    # LC-12h: every Ollama call to a loopback daemon goes direct (LC-12g did this for the pass-only path only).
    _direct = None
    if local_privacy.direct_ollama(kwargs["model"], kwargs.get("api_base")):
        await asyncio.to_thread(local_privacy.ensure_ollama_model_info, kwargs["model"], kwargs.get("api_base"))
        _direct = await local_privacy.direct_handler(config.request_timeout)
        kwargs["client"] = _direct[0]  # this call only; no global proxy or env change
    try:
        if _attempt_cap is not None:
            try:
                response = await asyncio.wait_for(
                    litellm.acompletion(**kwargs),  # llm_router: direct-ok (router provider layer)
                    timeout=_attempt_cap,
                )
            except TimeoutError as exc:
                raise AttemptCapExceeded(model, _attempt_cap) from exc
        else:
            response = await litellm.acompletion(**kwargs)  # llm_router: direct-ok (router provider layer)
    finally:
        if _direct is not None:
            await _direct[1].aclose()
    elapsed_ms = (time.monotonic() - start) * 1000

    content = extract_content(response.choices[0].message)
    tool_calls = _extract_tool_calls(response.choices[0].message)
    # Plan 07 D.3: surface empty-content responses as a routing failure
    # so the router falls through to the next model in the chain instead
    # of silently returning an empty LLMResponse. This also covers the
    # thinking-leak case: a hybrid-reasoning model that ignores `think:
    # false` (or runs with LLM_ROUTER_OLLAMA_THINK=1) and leaves `content`
    # empty while `reasoning_content` holds its chain-of-thought is never
    # treated as an empty *successful* answer — extract_content() does not
    # promote reasoning/thinking text into `content` (that would silently
    # return the model's scratch-pad as if it were the response), so an
    # empty `content` here always raises below rather than returning "".
    # A.2-t: a reply that is only tool calls has no text and is a complete answer.
    if not tool_calls:
        content = ensure_non_empty_content(content, model)
    usage = response.usage

    # LiteLLM provides cost calculation based on its internal pricing tables;
    # falls back to calibration.cost_for_tokens for models LiteLLM hasn't
    # catalogued (notably the OpenRouter open-weight pool, which lives in our
    # _PRICING_PER_M dict via Plan 06 Step 2 but not in LiteLLM's snapshot).
    #
    # v10.1 — Unknown-paid-model fallback. If both LiteLLM AND our pricing dict
    # come up empty for a paid model (e.g. a recently-added OpenRouter model
    # we haven't priced yet), fall back to a conservative rate so the dashboard
    # doesn't report $0 for a call that genuinely cost money. Mirrors the
    # logic in session_spend._estimate_cost so both surfaces agree.
    _prompt_tokens = int(getattr(response.usage, "prompt_tokens", 0) or 0)
    _completion_tokens = int(getattr(response.usage, "completion_tokens", 0) or 0)
    if model.startswith("ollama/"):
        # LiteLLM maps Ollama's own prompt_eval_count onto usage.prompt_tokens
        # for this provider; the preflight above already cleared this request,
        # so a truncation signature here means the window this process assumed
        # was wrong (cold server, another resident model, etc.) rather than a
        # request this guard should have refused.
        from llm_router.local_context_guard import check_truncated, effective_window, estimate_payload_tokens
        _window, _ = effective_window(num_ctx=kwargs.get("num_ctx"), model=model)
        check_truncated(_prompt_tokens, estimate_payload_tokens({"messages": cached_messages}), _window,
                        site="providers.call_llm", model=model)
    try:
        cost = litellm.completion_cost(completion_response=response)
    except Exception:
        from llm_router.calibration import cost_for_tokens
        cost = cost_for_tokens(model, _prompt_tokens, _completion_tokens)
    if cost == 0 and not any(
        model.startswith(p) for p in ("ollama", "codex", "gemini_cli", "openai_compat")
    ):
        # Unknown paid model. Bias high so anomaly detection has a signal.
        # 0.01 USD per 1K output tokens matches session_spend's legacy rate.
        cost = _completion_tokens * 0.01 / 1000

    # Perplexity models return source citations alongside the response
    citations: list[str] = []
    if hasattr(response, "citations"):
        citations = response.citations or []

    from llm_router.profiles import provider_from_model

    # Anthropic prompt-caching tokens — LiteLLM exposes these on the usage
    # block when the provider response includes them. Safe defaults for
    # non-Anthropic providers (which return 0). v9.2.2.
    cache_creation = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)

    # R15: carry the backend's own stop reason. Normalised to OpenAI's
    # vocabulary because that is what the gateway speaks; Anthropic's
    # `end_turn`/`max_tokens` arrive here through LiteLLM already translated,
    # but the mapping is applied anyway rather than assumed.
    finish_reason = _normalise_finish_reason(response)

    return LLMResponse(
        content=content,
        model=model,
        input_tokens=usage.prompt_tokens or 0,
        output_tokens=usage.completion_tokens or 0,
        cost_usd=cost,
        latency_ms=elapsed_ms,
        provider=provider_from_model(model),
        citations=citations,
        cache_creation_input_tokens=cache_creation,
        cache_read_input_tokens=cache_read,
        finish_reason=finish_reason,
        tool_calls=tool_calls,
    )


def _extract_tool_calls(message) -> list[dict]:
    """The message's tool calls as OpenAI-shape dicts (``[]`` when it made none).

    ``arguments`` is always a JSON string, as OpenAI sends it: LiteLLM already
    serialises Anthropic's ``input`` object, and a dict from another backend is
    dumped here. The gateway parses it back for Anthropic's ``tool_use.input``."""
    raw = message.get("tool_calls") if isinstance(message, dict) else getattr(message, "tool_calls", None)
    out: list[dict] = []
    for tc in raw or []:
        get = tc.get if isinstance(tc, dict) else (lambda k, d=None, _t=tc: getattr(_t, k, d))
        fn = get("function") or {}
        fget = fn.get if isinstance(fn, dict) else (lambda k, d=None, _f=fn: getattr(_f, k, d))
        args = fget("arguments")
        if args is None:
            args = ""
        elif not isinstance(args, str):
            args = json.dumps(args)
        out.append({"id": get("id") or f"call_{len(out)}", "type": "function",
                    "function": {"name": fget("name") or "", "arguments": args}})
    return out


#: R15. Backend stop reasons normalised to OpenAI's vocabulary.
_FINISH_REASON_ALIASES = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


def _normalise_finish_reason(response) -> str:
    """The backend's stop reason, or "" when it did not report one.

    Returns "" rather than "stop" for a backend that says nothing. Ollama and
    the CLI-backed providers report no reason at all, and defaulting them to
    "stop" would assert a clean completion on no evidence — which is precisely
    what `gateway._finish_reason` did for every response ever returned.
    """
    try:
        choices = getattr(response, "choices", None) or []
        raw = getattr(choices[0], "finish_reason", None) if choices else None
        if not raw:
            raw = getattr(response, "stop_reason", None)
        if not isinstance(raw, str) or not raw:
            return ""
        return _FINISH_REASON_ALIASES.get(raw, raw)
    except Exception:  # noqa: BLE001 — a missing field must not fail the call
        return ""


async def call_llm_stream_events(
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_params: dict | None = None,
    private: bool = False,
) -> AsyncIterator[ProviderStreamEvent]:
    """Stream an LLM response via LiteLLM, yielding structured provider events.

    Yields a sequence of ProviderStreamEvent objects representing the stream:
    - Multiple delta events with content chunks as they arrive
    - One final usage event with aggregated token counts and cost

    This is the provider-level streaming API (Phase B v0.3.2). The router layer
    (Phase C) maps these provider events to router-level RouterStreamEvent objects
    that include routing metadata and state tracking.

    Args:
        model: LiteLLM model string (e.g. ``"gemini/gemini-2.5-flash"``).
        messages: Chat messages in OpenAI format.
        temperature: Sampling temperature override. Uses config default if None.
        max_tokens: Max output tokens override. Uses config default if None.
        extra_params: Provider-specific parameters passed through to LiteLLM.
        private: LC-12h: the caller's secret door made this call local-only (also implied by the router's
            private-dispatch marker). A non-local model or a switch off the local set is refused.

    Yields:
        ProviderStreamEvent dicts with:
        - "delta" events: {type: "delta", delta: {text, chars, approx_tokens}}
        - "usage" event: {type: "usage", usage: {input_tokens, output_tokens, cost_usd, latency_ms}}

    Safety:
      - output deltas preserve message order (never buffered)
      - usage is delivered exactly once as final event
      - no recursion / re-entrancy risk from provider layer
    """
    config = get_config()
    temperature = temperature if temperature is not None else config.default_temperature
    max_tokens = max_tokens or config.default_max_tokens
    max_tokens = safe_max_tokens(max_tokens, model)

    model_name = model.split("/", 1)[-1] if "/" in model else model
    is_reasoning = model_name.startswith(("o1", "o3", "o4"))
    if is_reasoning:
        temperature = 1

    start = time.monotonic()

    # Inject provider-agnostic cache control hints
    cached_messages = inject_cache_control(messages, model)

    kwargs: dict = {
        "model": model,
        "messages": cached_messages,
        "temperature": temperature,
        "timeout": config.request_timeout,
        "stream": True,
    }

    # 🥷 Backslash-Security: Same Ollama workaround as in call_llm() above.
    if not model.startswith("ollama/"):
        kwargs["max_tokens"] = max_tokens
    else:
        _num_ctx = _ollama_num_ctx(model)
        if _num_ctx:
            kwargs["num_ctx"] = _num_ctx
        # See _ollama_think_enabled(): same reasoning as call_llm().
        if not _ollama_think_enabled():
            kwargs["think"] = False

    if extra_params:
        safe = {k: v for k, v in extra_params.items() if k in _ALLOWED_EXTRA_PARAMS}
        kwargs.update(safe)

    # Plan 07 Cat D.4 — apply registered per-provider quirks
    from llm_router.profiles import provider_from_model
    from llm_router.provider_quirks import get_quirk
    _quirk = get_quirk(provider_from_model(model))
    kwargs["model"] = _quirk.transform_model_name(kwargs["model"])
    kwargs = _quirk.transform_request(kwargs)
    if kwargs["model"].startswith(("ollama/", "ollama_chat/")):
        from llm_router.toolkit.adapters.ollama import check_resident, resolve_main_model
        kwargs["model"] = model = resolve_main_model(kwargs["model"], "providers.call_llm")  # LLM_ROUTER_LOCAL_MODEL
        check_resident(model)   # raises LocalModelConflict -> ordinary local failure, router falls through
    if kwargs["model"].startswith(("ollama/", "ollama_chat/")) and not kwargs.get("api_base"):
        from llm_router.toolkit.adapters.ollama import get_local_model_url, url_for_model
        if get_local_model_url():  # LLM_ROUTER_LOCAL_MODEL_URL: main local model -> its own server
            kwargs["api_base"] = url_for_model(kwargs["model"])
    from llm_router import eligibility_routing as _er
    from llm_router import local_privacy
    _private = private or local_privacy.private_dispatch_active()  # LC-12h: same refusals as call_llm()
    _pass_only = _private and _er.pass_only_dispatch_active()
    if _private:
        _private_refusals(model, kwargs.get("api_base"), None, model, pass_only=_pass_only, private=True)

    if model.startswith("ollama/"):
        # Same preflight as call_llm(): trim first, then try a validated larger
        # installed local window, then let check_overflow escalate.
        from llm_router.local_context_guard import check_overflow
        from llm_router.pack_overflow import PayloadPack
        old_model = kwargs["model"]
        pack = PayloadPack({"messages": cached_messages}, num_ctx=kwargs.get("num_ctx"),
                           model=kwargs["model"], site="providers.call_llm_stream_events",
                           candidates=_ollama_window_candidates(kwargs["model"], kwargs.get("num_ctx")))
        cached_messages = kwargs["messages"] = pack.trim_to()["messages"]
        if _private:
            _private_refusals(kwargs["model"], kwargs.get("api_base"), pack, old_model,
                              pass_only=_pass_only, private=True)
        if pack.action == "bigger_window":
            from llm_router import failopen
            model = kwargs["model"] = pack.model
            kwargs["num_ctx"] = pack.num_ctx
            failopen.record("CHZ-FO-PACK-OVERFLOW-BIGGER-WINDOW",
                            detail=(f"site=providers.call_llm_stream_events old_model={old_model} "
                                    f"new_model={pack.model} num_ctx={pack.num_ctx} action=bigger_window"))
        check_overflow({"messages": cached_messages}, num_ctx=kwargs.get("num_ctx"),
                       model=kwargs["model"], site="providers.call_llm_stream_events")

    # LC-12h: a loopback Ollama stream goes direct, like call_llm(); the client lives until the stream ends.
    _direct = None
    if local_privacy.direct_ollama(kwargs["model"], kwargs.get("api_base")):
        await asyncio.to_thread(local_privacy.ensure_ollama_model_info, kwargs["model"], kwargs.get("api_base"))
        _direct = await local_privacy.direct_handler(config.request_timeout)
        kwargs["client"] = _direct[0]
    try:
        async for event in _stream_events(kwargs, model, messages, cached_messages, start):
            yield event
    finally:
        if _direct is not None:
            await _direct[1].aclose()


async def _stream_events(kwargs: dict, model: str, messages: list[dict[str, str]], cached_messages,
                         start: float) -> AsyncIterator[ProviderStreamEvent]:
    """The body of :func:`call_llm_stream_events` from the LiteLLM call on (split out so the direct client of a
    loopback Ollama stream is closed in one ``finally``)."""
    response = await litellm.acompletion(**kwargs)  # llm_router: direct-ok (router provider layer)

    collected_content: list[str] = []
    saw_reasoning = False
    input_tokens = 0
    output_tokens = 0

    # Estimate token counts for deltas (before usage arrives)
    async for chunk in response:
        delta = chunk.choices[0].delta if chunk.choices else None
        if delta and delta.content:
            text = delta.content
            collected_content.append(text)
            # Rough estimate: 1 token ≈ 4 chars (OpenAI standard)
            chars = len(text)
            approx_tokens = max(1, len(text) // 4)
            yield {
                "type": "delta",
                "delta": {
                    "text": text,
                    "chars": chars,
                    "approx_tokens": approx_tokens,
                },
            }
        elif delta is not None and getattr(delta, "reasoning_content", None):
            # A hybrid-reasoning model (e.g. Ollama qwen3.5) streams its
            # chain-of-thought as `delta.reasoning_content`, never
            # `delta.content` — this loop otherwise has no way to tell
            # "no content yet" from "no content ever came, only thinking".
            saw_reasoning = True

        # The final chunk from most providers carries aggregated usage info
        if hasattr(chunk, "usage") and chunk.usage:
            input_tokens = chunk.usage.prompt_tokens or 0
            output_tokens = chunk.usage.completion_tokens or 0

    elapsed_ms = (time.monotonic() - start) * 1000
    full_content = "".join(collected_content)

    if model.startswith("ollama/") and input_tokens:
        from llm_router.local_context_guard import check_truncated, effective_window, estimate_payload_tokens
        _window, _ = effective_window(num_ctx=kwargs.get("num_ctx"), model=model)
        check_truncated(input_tokens, estimate_payload_tokens({"messages": cached_messages}), _window,
                        site="providers.call_llm_stream_events", model=model)

    # Plan 07 D.3 parity for the thinking-leak case. Evidence 2026-09-27: a
    # hybrid-reasoning model can burn the whole call on <think> and stream
    # ONLY reasoning deltas, never a `delta.content` chunk — this used to
    # complete as a normal "usage" event with an empty answer, i.e. an
    # empty response reported as a successful stream. Scoped to the
    # reasoning-was-seen case (rather than every empty stream) so a
    # genuinely empty response with no reasoning at all — some providers'
    # legitimate edge case — is unaffected. Raised before the commit
    # barrier (no "delta" event was yielded, so `committed` is still False
    # in router.py's dispatch loop), so it is treated as a failed attempt
    # and the router falls through to the next model in the chain — same
    # semantics as call_llm()'s ensure_non_empty_content() for non-streaming.
    if saw_reasoning and not full_content.strip():
        ensure_non_empty_content(full_content, model)

    # Estimate cost from token counts
    try:
        cost = litellm.completion_cost(
            model=model,
            prompt=str(messages),
            completion=full_content,
        )
    except Exception:
        cost = 0.0

    # Yield final usage event (delivered exactly once)
    yield {
        "type": "usage",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": round(cost, 8),
            "latency_ms": round(elapsed_ms, 1),
        },
    }


async def call_llm_stream(
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_params: dict | None = None,
    private: bool = False,
) -> AsyncIterator[str]:
    """Stream an LLM response via LiteLLM, yielding content chunks (compatibility wrapper).

    This is a backward-compatibility wrapper around call_llm_stream_events().
    It translates structured provider events back to the legacy text-based format.

    Yields text chunks as they arrive from the provider. After all content
    chunks, yields a final ``\\n[META]{...}`` trailer line containing a JSON
    object with model, provider, token counts, cost, and latency. Callers
    should detect the ``[META]`` prefix to separate content from metadata.

    Args:
        model: LiteLLM model string (e.g. ``"gemini/gemini-2.5-flash"``).
        messages: Chat messages in OpenAI format.
        temperature: Sampling temperature override. Uses config default if None.
        max_tokens: Max output tokens override. Uses config default if None.
        extra_params: Provider-specific parameters passed through to LiteLLM.

    Yields:
        Content text chunks as they arrive, followed by a single
        ``\\n[META]{...}`` JSON metadata line as the final item.

    Safety: Backward compatible with pre-v0.3.2 callers. All existing behavior preserved.
    """
    import json

    from llm_router.profiles import provider_from_model

    # Stream from provider layer and translate to legacy format
    async for event in call_llm_stream_events(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_params=extra_params,
        private=private,
    ):
        if event["type"] == "delta":
            # Yield content chunks as-is
            yield event["delta"]["text"]
        elif event["type"] == "usage":
            # Yield final metadata in legacy [META] format
            usage = event["usage"]
            meta = {
                "model": model,
                "provider": provider_from_model(model),
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "cost_usd": usage["cost_usd"],
                "latency_ms": usage["latency_ms"],
            }
            yield f"\n[META]{json.dumps(meta)}"
