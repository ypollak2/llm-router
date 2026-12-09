"""Shared types for LLM Router.

Defines all enums, dataclasses, and lookup tables used across the router.
All dataclasses are ``frozen=True`` — they are immutable value objects.
This prevents accidental mutation and makes them safe to cache and share
across async tasks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from llm_router import pricing as _pricing
from llm_router.capabilities import CapabilityRequirement, RelevantContext


# ── Provider Indicators ───────────────────────────────────────────────────────
# Colored emoji icons used in CLI output and MCP tool responses to make it
# easy to visually identify which provider handled a request at a glance.
# Each provider is assigned a unique color/shape to avoid confusion.

PROVIDER_ICONS: dict[str, str] = {
    "openai": "\U0001f7e2",       # green circle
    "anthropic": "\U0001f7e3",    # purple circle
    "gemini": "\U0001f535",       # blue circle
    "perplexity": "\U0001f7e0",   # orange circle
    "mistral": "\U0001f534",      # red circle
    "deepseek": "\U0001f929",     # star-struck (cyan star)
    "groq": "\U0001f7e1",        # yellow circle
    "together": "\U0001faa9",     # mirror (reflective)
    "xai": "\u26aa",             # white circle
    "cohere": "\U0001f7e4",      # brown circle
    "fal": "\U0001f4a0",         # diamond with dot
    "stability": "\U0001f30c",   # milky way
    "elevenlabs": "\U0001f3b5",  # musical note
    "runway": "\U0001f3ac",      # clapper board
    "replicate": "\U0001f504",   # counterclockwise arrows
    "ollama": "\U0001f999",      # llama emoji
    "huggingface": "\U0001f917", # hugging face emoji
    "lm_studio": "\U0001f4bb",   # laptop (local server)
    "vllm": "\u26a1",            # lightning bolt (fast local)
}


def colorize_model(model: str) -> str:
    """Prefix a model name with its provider's emoji indicator for CLI display.

    Args:
        model: Model identifier in ``provider/model`` format.

    Returns:
        Emoji-prefixed model string (e.g. ``"🟢 openai/gpt-4o"``).
    """
    provider = model.split("/")[0] if "/" in model else model
    icon = PROVIDER_ICONS.get(provider, "\u2b1c")  # default: white square
    return f"{icon} {model}"


def colorize_provider(provider: str) -> str:
    """Prefix a provider name with its emoji indicator for CLI display.

    Args:
        provider: Provider name (e.g. ``"openai"``).

    Returns:
        Emoji-prefixed provider string (e.g. ``"🟢 openai"``).
    """
    icon = PROVIDER_ICONS.get(provider, "\u2b1c")
    return f"{icon} {provider}"


class TaskType(str, Enum):
    """The type of task a user prompt represents.

    Text tasks (QUERY through CODE) are routed through LiteLLM.
    Media tasks (IMAGE, VIDEO, AUDIO) are routed through provider-specific APIs.
    INTROSPECT short-circuits routing entirely — those prompts are about
    the host's OWN local state and need read-only Bash + SQL against
    ``~/.llm-router/*``, not an LLM call.
    """

    QUERY = "query"           # Factual lookups, simple questions
    RESEARCH = "research"     # Web-augmented research (Perplexity, etc.)
    GENERATE = "generate"     # Content generation, writing, brainstorming
    ANALYZE = "analyze"       # Deep analysis, comparison, evaluation
    CODE = "code"             # Code generation, refactoring, debugging
    INTROSPECT = "introspect"  # Local-state queries — no LLM call, native tools only
    COORDINATE = "coordinate"  # Multi-agent orchestration — advisory-only, never direct
    IMAGE = "image"           # Image generation (DALL-E, Flux, Imagen, etc.)
    VIDEO = "video"           # Video generation (Runway, Kling, Veo, etc.)
    AUDIO = "audio"           # Audio/TTS generation (ElevenLabs, OpenAI TTS)


class RoutingProfile(str, Enum):
    """Routing quality/cost tier that determines which model chain to use.

    Each profile maps to a different row in the routing table, with models
    ordered from preferred to fallback.
    """

    BUDGET = "budget"       # Cheapest viable models
    BALANCED = "balanced"   # Quality/cost sweet spot (default)
    PREMIUM = "premium"     # Best available, cost secondary
    REASONING = "reasoning"  # Dedicated reasoning chain: R1 → o1 → Gemini thinking → Opus+thinking
    QUOTA_BALANCED = "quota_balanced"  # Balance usage across Claude/Gemini CLI/Codex
    SUBSCRIPTION_LOCAL = "subscription_local"  # One paid seat + free local/internal bucket; cost-inverted reorder (see subscription_local_routing.py)


class Tier(str, Enum):
    """User subscription tier, controlling access to advanced features.

    The FREE tier provides basic routing. PRO and TEAM unlock additional
    features listed in ``PRO_FEATURES``.
    """

    FREE = "free"
    PRO = "pro"
    TEAM = "team"


# Features that require PRO or TEAM tier. When a FREE user tries to access
# a gated feature, the MCP tool returns an upgrade prompt instead of
# executing the action. This set is checked at the tool handler level.
PRO_FEATURES = {
    "multi_step",       # Multi-step orchestration
    "budget_optimizer",  # Monthly budget with auto-downshift
    "benchmarks",       # Weekly quality benchmark routing
    "synergy",          # Synergy detection & recommendations
    "analytics",        # Full usage breakdown & projections
    "custom_profiles",  # User-defined routing profiles
    "savings_report",   # Monthly savings report
}


class Complexity(str, Enum):
    """Prompt complexity level as determined by the classifier.

    Maps directly to routing profiles via ``COMPLEXITY_TO_PROFILE`` in
    ``profiles.py``: simple->budget, moderate->balanced, complex->premium,
    deep_reasoning->premium with extended thinking enabled.
    """

    SIMPLE = "simple"               # Facts, math, lookups — fast/cheap models suffice
    MODERATE = "moderate"           # Multi-step reasoning, code gen, writing
    COMPLEX = "complex"             # Architecture, research synthesis, novel algorithms
    DEEP_REASONING = "deep_reasoning"  # Formal proofs, philosophical analysis, first-principles
                                        # derivation — routes to REASONING profile (R1/o1/thinking)


COMPLEXITY_ICONS: dict[str, str] = {
    "simple": "\U0001f7e1",           # yellow circle
    "moderate": "\U0001f535",         # blue circle
    "complex": "\U0001f7e3",          # purple circle
    "deep_reasoning": "\U0001f9e0",   # brain (extended thinking)
}


class Subject(str, Enum):
    """Topical axis orthogonal to (complexity, task_type).

    Subject lets policies route the same task_type differently based on what
    the prompt is *about*. Example: a CODE task in BALANCED might normally
    use gpt-4o, but a policy could declare `specialists.code = qwen-coder`
    to route code tasks to a specialist model regardless of complexity.

    Added in Plan 07 Phase 3 (Category B). Default subject is GENERAL.
    """

    GENERAL = "general"          # Catchall when no specific subject detected
    CODE = "code"                # Programming, refactoring, debugging
    MEDICAL = "medical"          # Clinical, pharmacology, diagnosis
    MATH = "math"                # Equations, proofs, calculations
    PHYSICS = "physics"          # Mechanics, EM, quantum
    HISTORY = "history"          # Historical periodization, events
    LAW = "law"                  # Statute, jurisprudence
    BUSINESS = "business"        # Finance, ops, strategy
    NARRATIVE = "narrative"      # Reading comprehension, summarization
    REASONING = "reasoning"      # Logic puzzles, multi-step inference
    CLOZE = "cloze"              # Fill-blank, sense disambiguation
    TRIVIA = "trivia"            # Factoids, lookups
    SCIENTIFIC = "scientific"    # Chemistry, biology, research methods
    CREATIVE = "creative"        # Writing, brainstorming, poetry
    META = "meta"                # Questions about LLM behaviour itself


@dataclass(frozen=True)
class ClassificationResult:
    """Result of a complexity classification from the classifier module.

    Attributes:
        complexity: The classified complexity tier (simple/moderate/complex).
        confidence: Classifier's self-reported confidence (0.0-1.0).
            Zero indicates a fallback result where no classifier succeeded.
        reasoning: Brief explanation from the classifier (e.g. "factual lookup").
        inferred_task_type: Task type the classifier detected, or None if it
            couldn't determine one (the caller may override this).
        classifier_model: Which model performed the classification (for debugging).
        classifier_cost_usd: Cost of the classification LLM call itself.
        classifier_latency_ms: Latency of the classification LLM call.
    """

    complexity: Complexity
    confidence: float
    reasoning: str
    inferred_task_type: TaskType | None
    classifier_model: str
    classifier_cost_usd: float
    classifier_latency_ms: float
    subject: Subject = Subject.GENERAL
    # CF-2: capability-aware classification. default_factory keeps existing callers
    # (which don't pass these) valid.
    capabilities: CapabilityRequirement = field(default_factory=CapabilityRequirement)
    relevant_context: RelevantContext | None = None
    # W0-1: the engine layer that decided (``L1`` / ``L3`` / ``cache`` / ``fallback``), None when
    # the rules classified. Stamped on the routing_decisions row as ``layer``.
    layer: str | None = None

    @property
    def shadow_tier(self) -> str | None:
        """Would-be tier under ``LLM_ROUTER_LOCAL_TIER=shadow`` ("local" or None).

        A property, not a field: cached results must not freeze a flag value.
        Record-only; nothing in routing reads it."""
        from llm_router import local_tier

        return local_tier.would_be_tier(self.inferred_task_type, self.complexity)

    def header(self) -> str:
        """Format a one-line summary for CLI/MCP display.

        Returns:
            Human-readable string like ``"[S] simple (95%) | task: query | via gemini/... ($0.000001, 42ms)"``.
        """
        tag = {"simple": "[S]", "moderate": "[M]", "complex": "[C]", "deep_reasoning": "[D]"}.get(self.complexity.value, "[?]")
        task = self.inferred_task_type.value if self.inferred_task_type else "auto"
        return (
            f"{tag} {self.complexity.value} ({self.confidence:.0%}) "
            f"| task: {task} "
            f"| via {self.classifier_model} "
            f"(${self.classifier_cost_usd:.6f}, {self.classifier_latency_ms:.0f}ms)"
        )


class QualityMode(str, Enum):
    """User preference for model quality vs. cost trade-off.

    Used by ``model_selector.select_model`` to override the default
    complexity-based selection.
    """

    BEST = "best"           # Always use strongest model (opus)
    BALANCED = "balanced"   # Match model to task complexity (default)
    CONSERVE = "conserve"   # Favor cheapest viable model (haiku when possible)


# Claude Code models ordered by capability (index = rank).
# Used by model_selector to convert between model names and numeric indices
# for the downshift arithmetic (e.g. index 2 - shift 1 = index 1 = sonnet).
CLAUDE_MODELS = ["haiku", "sonnet", "opus"]

# Relative quality scores (0.0-1.0) for each Claude model tier.
# Used by analytics and savings calculations to quantify the quality
# trade-off when downshifting models under budget pressure.
MODEL_QUALITY: dict[str, float] = {
    "haiku": 0.6,
    "sonnet": 0.85,
    "opus": 1.0,
}

# Blended cost per 1K tokens (average of input and output pricing).
#
# WP-03: derived from llm_router.pricing rather than restated. The old literals were
# $0.045 for Opus (the retired $15/$75 tier) and $0.001 for Haiku — which did not
# even match its own comment, since $1/$5 blends to $0.003. Two wrong numbers and
# a comment that disagreed with one of them is what a hand-maintained copy decays
# into; the comment is the only part anyone re-reads, and nobody re-does the
# arithmetic.
MODEL_COST_PER_1K: dict[str, float] = {
    _family: _blended
    for _family in ("haiku", "sonnet", "opus")
    if (_blended := _pricing.blended_per_1k(_family)) is not None
}

# Approximate generation speed (tokens per second) for each model tier.
# Used by the savings calculator to estimate time saved by routing simple
# tasks to faster models instead of always using opus.
MODEL_SPEED_TPS: dict[str, float] = {
    "haiku": 200.0,    # fastest
    "sonnet": 120.0,   # mid
    "opus": 60.0,      # slowest, deepest reasoning
}

# Default model for each complexity tier before any budget adjustment.
# This is the starting point for model_selector's decision tree.
COMPLEXITY_BASE_MODEL: dict[str, str] = {
    "simple": "haiku",
    "moderate": "sonnet",
    "complex": "opus",
    "deep_reasoning": "opus",  # Extended thinking uses Opus or Sonnet 3.7+ with thinking budget
}


@dataclass(frozen=True)
class RoutingRecommendation:
    """Full routing recommendation produced by ``model_selector.select_model``.

    Attributes:
        classification: The upstream complexity classification.
        recommended_model: The selected Claude model tier (haiku/sonnet/opus).
        base_model: What complexity alone would have selected (before budget
            adjustments). Compared with ``recommended_model`` to detect downshifts.
        budget_pct_used: Fraction of daily token budget consumed (0.0-1.0+).
        was_downshifted: True if budget pressure caused a lower model than
            complexity alone would have chosen.
        quality_mode: The quality mode that was active during selection.
        min_model: The minimum model floor that was enforced.
        reasoning: Human-readable explanation of the selection decision.
        external_fallback: Optional external model to try if Claude is unavailable
            (e.g. ``"openai/gpt-4o"`` when Claude subscription limits are tight).
    """

    classification: ClassificationResult
    recommended_model: str
    base_model: str
    budget_pct_used: float
    was_downshifted: bool
    quality_mode: QualityMode
    min_model: str
    reasoning: str
    external_fallback: str | None = None

    def header(self) -> str:
        """Format a one-line summary for CLI/MCP display.

        Returns:
            Human-readable string showing complexity, model choice, budget
            pressure bar, and any downshift/fallback indicators.
        """
        tag = {"simple": "[S]", "moderate": "[M]", "complex": "[C]", "deep_reasoning": "[D]"}.get(
            self.classification.complexity.value, "[?]",
        )
        model_tag = {"haiku": "H", "sonnet": "S", "opus": "O"}.get(self.recommended_model, "?")
        bar = _budget_bar(self.budget_pct_used, 10)

        parts = [
            f"{tag} {self.classification.complexity.value} ({self.classification.confidence:.0%})",
            f"-> [{model_tag}] {self.recommended_model}",
            f"| pressure: {bar} {self.budget_pct_used:.0%}",
        ]
        if self.was_downshifted:
            parts.append(f"| !! downshifted from {self.base_model}")
        if self.external_fallback:
            parts.append(f"| >> fallback: {self.external_fallback}")
        return " ".join(parts)


def _budget_bar(pct: float, width: int = 20) -> str:
    """Render an ASCII progress bar for budget consumption.

    Uses ``=`` for consumed portion and ``.`` for remaining, producing
    output like ``[========..........]``. This fixed-width representation
    works in both terminal and MCP markdown contexts.

    Args:
        pct: Fraction consumed (0.0-1.0+). Values above 1.0 render as full.
        width: Total character width of the bar (excluding brackets).

    Returns:
        ASCII bar string, e.g. ``"[========............]"``.
    """
    filled = round(pct * width)
    return "[" + "=" * filled + "." * (width - filled) + "]"


class RouterInputError(ValueError):
    """A ValueError the router itself wrote about the caller's request (bad ``model``
    format, missing prompt, no usable provider...). The HTTP surfaces echo its message in a
    400; any other ValueError (pydantic, JSON, a provider library) is not router-authored
    and is answered with ``<Class>: invalid request`` only (F91)."""


class BudgetExceededError(RuntimeError):
    """Raised when the monthly spend has reached or exceeded the configured budget.

    Caught at the MCP tool handler level to return a user-friendly message
    instead of a stack trace.
    """


class CostBudgetExceeded(BudgetExceededError):
    """Raised when the projected per-turn cost would exceed ``max_cost_per_task``.

    Tier-2 / Track-3 agent-safety: ``route_and_call(max_cost_per_task=$X)``
    asks the router to refuse any model whose projected cost for this turn
    would exceed ``$X``. The router walks the chain skipping over-budget
    candidates; if no model in the chain fits the cap, this exception is
    raised before any provider is contacted.

    The ``projected_cost`` and ``cap`` attributes carry the offending
    numbers so callers can render an actionable error (the cheapest
    candidate the chain offered, vs. what the caller allowed).
    """

    def __init__(self, message: str, *, projected_cost: float, cap: float):
        super().__init__(message)
        self.projected_cost = float(projected_cost)
        self.cap = float(cap)


class WallClockExceeded(TimeoutError):
    """Raised when a routed turn exceeds ``max_wall_clock_seconds``.

    Track-3 agent-safety (T3-S2): an agent-driven turn must be allowed
    to fail loudly rather than burn provider time indefinitely. When
    ``route_and_call(max_wall_clock_seconds=$T)`` is set and the call
    has not returned within $T seconds, the router cancels the
    in-flight ``_dispatch_model_loop``, releases its budget
    reservation, writes a timeout audit row, and raises this
    exception.

    Subclasses ``TimeoutError`` so callers using a generic
    ``try/except TimeoutError`` get the right behaviour without
    importing a llm_router-specific class. The ``cap_seconds`` and
    ``elapsed_seconds`` attributes carry the bounds the caller needs
    to render an actionable error.
    """

    def __init__(
        self,
        message: str,
        *,
        cap_seconds: float,
        elapsed_seconds: float | None = None,
    ):
        super().__init__(message)
        self.cap_seconds = float(cap_seconds)
        self.elapsed_seconds = (
            float(elapsed_seconds) if elapsed_seconds is not None else None
        )


class DeadlineExceeded(TimeoutError):
    """Raised when a routed turn outlives ``deadline_monotonic``.

    Track-3 agent-safety (T3-M2): the parent workflow propagates an
    absolute ``time.monotonic()`` deadline through every nested
    ``route_and_call``. Each turn:

    * Refuses to do work if the deadline has already passed (raises
      this exception before any provider is contacted).
    * Caps its dispatch wall-clock at ``min(deadline_remaining,
      max_wall_clock_seconds)`` so a slow provider can't bleed past
      the workflow deadline.
    * Distinguishes deadline-driven timeout (this exception) from
      single-call wall-clock timeout (``WallClockExceeded``) so the
      caller knows whether to retry: deadline = stop the workflow;
      wall-clock = a different model in the chain may still succeed.

    Subclasses ``TimeoutError`` so generic ``try/except TimeoutError``
    catches both this and ``WallClockExceeded`` — operators that
    don't need to distinguish can still write the simple form.

    The ``deadline_monotonic`` and ``over_by_seconds`` attributes
    carry the bounds the caller needs to render an actionable error.
    """

    def __init__(
        self,
        message: str,
        *,
        deadline_monotonic: float,
        over_by_seconds: float | None = None,
    ):
        super().__init__(message)
        self.deadline_monotonic = float(deadline_monotonic)
        self.over_by_seconds = (
            float(over_by_seconds) if over_by_seconds is not None else None
        )


@dataclass(frozen=True)
class LLMResponse:
    """Unified response from any LLM or media generation call.

    Attributes:
        content: The generated text content (empty string for media-only responses).
        model: The model identifier that produced this response.
        input_tokens: Number of input/prompt tokens consumed.
        output_tokens: Number of output/completion tokens generated.
        cost_usd: Estimated cost of this single call in USD.
        latency_ms: Wall-clock time for the API call in milliseconds.
        provider: Provider name (e.g. ``"openai"``, ``"fal"``).
        citations: Source URLs returned by research models (e.g. Perplexity).
        media_url: URL of the generated asset for image/video/audio responses.
    """

    content: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
    provider: str
    citations: list[str] = field(default_factory=list)
    media_url: str | None = None
    # Explainability fields (v8.2.0) — populated by router from classifier result
    confidence: float = 0.0
    classification_method: str = ""
    complexity: str = ""
    task_type_str: str = ""
    chain_attempts: list[str] = field(default_factory=list)
    # Semantic cache fields (v8.4.0) — llm_router's own LRU prompt cache
    cache_hit: bool = False
    cache_similarity: float = 0.0
    # RED2-02: set when a daily spend cap forced this turn to a free-local
    # provider (TQ-007 downgrade). Lets a caller / CLI / dashboard tell the user
    # "you hit your cap, so this used a cheaper local model" instead of leaving
    # an unexplained quality drop. `cap_downgrade_reason` carries the cap detail.
    cap_downgraded: bool = False
    cap_downgrade_reason: str = ""
    # RED1-8-01: total already-billed cost of PRIOR attempts in this turn that a
    # contract gate or quality-escalation rejected before this final response.
    # `cost_usd` is only this final attempt; the budget envelope + quota tracker
    # must settle `cost_usd + chain_attempt_cost_usd` to not under-count true spend.
    chain_attempt_cost_usd: float = 0.0
    # Anthropic prompt-caching token counts (v9.2.2) — populated when the
    # provider response includes a usage block with these fields. Used by
    # cost.py:_claude_cost for the 4-component billing formula matching
    # Claude Code's upstream cost calculation.
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # R15 (audit 2026-09-22). WHY the generation stopped, as the backend
    # reported it: "stop", "length", "content_filter", "tool_calls", ...
    #
    # This field did not exist. `gateway._finish_reason` read it with
    # `getattr(result, "finish_reason", None)` and fell through to the literal
    # "stop" on every single response — its docstring says "derived rather than
    # asserted, so a truncated answer is not reported as a complete one", and
    # for `LLMResponse` that was never true, because there was nothing to
    # derive from.
    #
    # The consequence is not cosmetic. A `content_filter` stop returns the
    # PARTIAL text generated before the filter fired. That text is usually
    # long enough and fluent enough to pass `response_is_usable`, so the
    # bandit recorded it as a win — rewarding whichever model gets censored
    # most cheaply.
    #
    # EMPTY MEANS THE BACKEND DID NOT SAY, and is treated as unknown, never as
    # "stop". Ollama and the CLI-backed providers report nothing, and inferring
    # success from silence is the substitution this audit keeps finding.
    finish_reason: str = ""
    # A.2-t: tool calls the model made, OpenAI shape: ``{"id", "type": "function",
    # "function": {"name", "arguments": <JSON string>}}``. Empty for a text answer and
    # for every provider path that cannot return tool calls (the CLI backends).
    tool_calls: list[dict] = field(default_factory=list)
    # T-10 (audit 2026-09-22). Set when the EXHAUSTION FLOOR served this
    # response: every candidate was rejected by a dispatch gate, and the
    # best-rejected answer was returned anyway because the alternative was
    # returning nothing.
    #
    # Before this, such a response came back through `_enrich_response` with no
    # marker at all, rendered with the same success tick as a clean answer, and
    # had `success` RECOMPUTED by `_response_is_usable()` on content the router
    # had just rejected — so a rejected answer fed the bandit as a win.
    #
    # Modelled on `cap_downgraded` above: a boolean the caller can branch on plus
    # a human reason, because "the answer is worse than usual and here is why" is
    # information the user is entitled to.
    quality_degraded: bool = False
    quality_degraded_reason: str = ""
    # F4 (D-139). How many tool-call-shaped blocks `toolcall_text.neutralise` removed
    # from `content` on its way out to an MCP caller. 0 = none removed. The visible
    # marker line in the answer carries the same number; this is the structured copy.
    toolcall_blocks_removed: int = 0
    # D-152: fences holding only a tool call are kept (they are content) but counted here.
    toolcall_fenced_seen: int = 0
    # W7 / S7. WHY each earlier chain entry failed before this response was served: ``(model, "<ErrorType>: <message>")``
    # in attempt order, the router's own ``chain_errors`` (entries it skipped or gate-rejected read "gate_failed: ...").
    # ``chain_attempts`` names the models; this says what happened to them, so a caller can tell a rescued timeout from
    # a rescued bad answer. Empty when nothing failed first. Additive: appended last so positional use is unchanged.
    chain_errors: list[tuple[str, str]] = field(default_factory=list)
    # Claude CLI offload (subscription, flat rate): what this one call would have cost on the
    # metered API, from the CLI's own ``total_cost_usd`` (a per-call delta under ``--resume``).
    # It is NOT billed spend, so ``cost_usd`` stays 0.0 as for every other subscription CLI.
    # None = not measured (never 0.0, which would read as "free"); only the Claude CLI sets it.
    api_equivalent_cost_usd: float | None = None
    # True when this call continued an existing CLI session (``--resume``) instead of starting one.
    cli_session_resumed: bool = False
    # True when ``cache_creation_input_tokens`` were written with the 1-hour TTL (2.0x input), as the
    # Claude CLI does; cost.log_usage then prices them at that rate. False = the 5-minute rate.
    cache_write_1h: bool = False
    # UX-09: the daily-spend warning (``LLM_ROUTER_DAILY_SPEND_LIMIT``), set ONCE per threshold crossing. It is shown
    # in the tool result and never as an OS notification or sound. "" = nothing to say.
    budget_warning: str = ""

    def summary(self) -> str:
        """Format a compact one-line summary for logging and CLI display.

        Returns:
            String like ``"[🟢 openai/gpt-4o] 150+200 tokens $0.000350 120ms"``.
        """
        tokens = f"{self.input_tokens}+{self.output_tokens} tokens" if self.input_tokens else ""
        parts = [f"[{colorize_model(self.model)}]"]
        if tokens:
            parts.append(tokens)
        parts.append(f"${self.cost_usd:.6f}")
        parts.append(f"{self.latency_ms:.0f}ms")
        # RED2-2-02 / RED2-3-01: make a daily-cap downgrade visible, and describe
        # it HONESTLY by the actual provider — a smart-mode cap fallthrough routes
        # to Claude (paid), not free-local, so don't claim "free-local" then.
        if self.quality_degraded:
            # T-10: never render a floor-served answer with a clean success tick.
            parts.insert(0, "⚠ DEGRADED")
            if self.quality_degraded_reason:
                parts.append(f"({self.quality_degraded_reason})")
        if self.cap_downgraded:
            parts.append(f"⬇ daily cap → {self._cap_downgrade_target()}")
        return " ".join(parts)

    def header(self) -> str:
        """Format a markdown header line for MCP tool responses.

        Returns:
            Markdown blockquote with model, tokens, cost, and latency.
        """
        tokens = f"{self.input_tokens + self.output_tokens} tokens" if self.input_tokens else ""
        parts = [f"> 🤖 **{colorize_model(self.model)}**"]
        if tokens:
            parts.append(tokens)
        parts.append(f"${self.cost_usd:.6f}")
        parts.append(f"{self.latency_ms:.0f}ms")
        if self.cap_downgraded:  # RED2-2-02 / RED2-3-01
            parts.append(f"⬇ daily cap reached → routed to {self._cap_downgrade_target()}")
        if self.budget_warning:  # UX-09: in band, once per crossing
            parts.append(self.budget_warning)
        return " · ".join(parts)

    def _cap_downgrade_target(self) -> str:
        """Honest description of where a cap downgrade actually routed (RED2-3-01).

        The smart/soft cap fallthrough routes to Claude (anthropic, PAID) — not a
        free/local model — so the message must reflect the real provider instead
        of unconditionally claiming "free-local".
        """
        prov = (self.provider or "").lower()
        if prov in ("ollama", "codex", "gemini_cli"):
            return "a free/local model"
        if prov == "anthropic":
            return "Claude (subscription)"
        return f"{prov or self.model}"


@dataclass(frozen=True)
class PipelineStep:
    """A single step in a multi-step orchestration pipeline.

    Attributes:
        task_type: What kind of task this step performs.
        prompt_template: Prompt text, which may contain ``{previous_result}``
            as a placeholder that gets replaced with the prior step's output.
        system_prompt: Optional system prompt for this step.
        model_override: Force a specific model for this step, bypassing
            profile-based routing.
    """

    task_type: TaskType
    prompt_template: str
    system_prompt: str | None = None
    model_override: str | None = None


# ── Adaptive Universal Router types (v5.0) ────────────────────────────────────


class ProviderTier(str, Enum):
    """Cost tier for a provider, used to enforce free-first ordering in chains.

    Ordered ascending by cost: LOCAL is always preferred, EXPENSIVE is last resort.
    Models within 5% quality score are ranked by tier (lower = preferred).
    """

    LOCAL = "local"              # Ollama, LM Studio, vLLM — zero monetary cost
    FREE_CLOUD = "free_cloud"    # HF Inference free tier, Groq free, Codex quota
    CHEAP_PAID = "cheap_paid"    # DeepSeek, Gemini Flash, GPT-4o-mini
    SUBSCRIPTION = "subscription"  # Claude Pro/Max, paid Codex tier
    EXPENSIVE = "expensive"      # o3, Claude Opus API, GPT-4o full


# Providers that are always locally hosted with zero monetary cost.
# These always receive budget_availability = 1.0 regardless of any quota state.
LOCAL_PROVIDERS: frozenset[str] = frozenset({"ollama", "lm_studio", "vllm", "llamacpp"})


@dataclass(frozen=True)
class ModelCapability:
    """Discovered capability record for a single model.

    Produced by the discovery layer (discover.py) and cached to
    ``~/.llm-router/discovery.json``.

    Attributes:
        model_id: Full model identifier (e.g. ``"ollama/qwen3:32b"``).
        provider: Provider name (e.g. ``"ollama"``, ``"openai"``).
        provider_tier: Cost tier for free-first chain ordering.
        task_types: Task types this model can serve.
        cost_per_1k: Blended cost per 1K tokens (0.0 for local/free models).
        latency_p50_ms: Measured P50 latency in ms (0.0 if not yet measured).
        context_window: Max context window in tokens.
        available: Whether this model is currently reachable.
    """

    model_id: str
    provider: str
    provider_tier: ProviderTier
    task_types: frozenset[TaskType]
    cost_per_1k: float = 0.0
    latency_p50_ms: float = 0.0
    context_window: int = 8192
    available: bool = True


@dataclass(frozen=True)
class BudgetState:
    """Real-time budget state for a single provider.

    Produced by the Budget Oracle (budget.py) and used by the scorer to
    compute ``budget_availability`` for each model in the chain.

    Attributes:
        provider: Provider name.
        pressure: Normalized 0.0 (fully available) to 1.0 (exhausted).
        spend_usd: Amount spent this billing period in USD.
        cap_usd: User-configured monthly cap in USD (0.0 = no cap).
        quota_pct: Quota consumption 0.0-1.0 for subscription providers.
        reset_at: ISO timestamp when quota/rate-limit resets (None if unknown).
    """

    provider: str
    pressure: float
    spend_usd: float = 0.0
    cap_usd: float = 0.0
    quota_pct: float = 0.0
    reset_at: str | None = None

    @property
    def availability(self) -> float:
        """Inverse of pressure — 1.0 = fully available, 0.0 = exhausted."""
        return max(0.0, 1.0 - self.pressure)


@dataclass(frozen=True)
class ComplexityWeights:
    """Scoring formula weights for a given complexity tier.

    All four weights must sum to 1.0. Used by scorer.py to compute
    the final model score from quality, latency, budget, and acceptance signals.
    """

    quality: float      # Benchmark score for this task type
    latency: float      # Speed: normalized inverse of measured P50 latency
    budget: float       # Budget availability: 1.0 = free/available, 0.0 = exhausted
    acceptance: float   # User acceptance rate from llm_rate feedback


# Scoring weight profiles per complexity tier.
# Simple tasks weight budget heavily — cheap models are preferred and quota is preserved.
# Complex tasks weight quality heavily — spend budget only when the task demands it.
COMPLEXITY_WEIGHTS: dict[str, ComplexityWeights] = {
    "simple": ComplexityWeights(quality=0.20, latency=0.25, budget=0.45, acceptance=0.10),
    "moderate": ComplexityWeights(quality=0.35, latency=0.20, budget=0.35, acceptance=0.10),
    "complex": ComplexityWeights(quality=0.55, latency=0.10, budget=0.20, acceptance=0.15),
    "deep_reasoning": ComplexityWeights(quality=0.60, latency=0.05, budget=0.20, acceptance=0.15),
}


@dataclass(frozen=True)
class ScoredModel:
    """A model with its computed composite score for a (task, complexity) pair.

    Produced by scorer.py and consumed by chain_builder.py to sort models
    into the optimal fallback chain.
    """

    model_id: str
    capability: ModelCapability
    score: float            # Final composite score (0.0–1.0)
    quality_score: float    # Benchmark score component
    budget_score: float     # Budget availability component
    latency_score: float    # Latency component
    acceptance_score: float  # User feedback component


@dataclass
class PipelineResult:
    """Aggregated result of a multi-step orchestration pipeline.

    Unlike other dataclasses in this module, this is mutable (not frozen)
    because the pipeline executor appends step results incrementally.

    Attributes:
        steps: List of individual step responses, in execution order.
        final_content: The content from the last step (the pipeline's output).
        total_cost_usd: Sum of all step costs.
        total_latency_ms: Sum of all step latencies (wall-clock, not parallel).
    """

    steps: list[LLMResponse] = field(default_factory=list)
    final_content: str = ""
    total_cost_usd: float = 0.0
    total_latency_ms: float = 0.0

    def summary(self) -> str:
        """Format a multi-line summary of all pipeline steps.

        Returns:
            Overview line plus one indented line per step with its summary.
        """
        lines = [f"Pipeline: {len(self.steps)} steps, ${self.total_cost_usd:.4f}, {self.total_latency_ms:.0f}ms"]
        for i, step in enumerate(self.steps, 1):
            lines.append(f"  Step {i}: {step.summary()}")
        return "\n".join(lines)
