"""Provider health tracking with circuit breaker pattern.

Implements a dual-track health system: one track for hard failures (connection
errors, 5xx responses) and another for rate limits (429s). Rate limits use a
shorter cooldown because they typically clear faster than infrastructure issues.

Each provider gets its own ``ProviderHealth`` state, managed by a central
``HealthTracker`` singleton. The circuit breaker prevents routing to providers
that are likely to fail, reducing wasted latency and API costs.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from llm_router.config import get_config

from llm_router import paths


def _snapshot_path() -> Path:
    """Path to the cross-process provider-health snapshot (INV-HEALTH-001)."""
    override = os.environ.get("LLM_ROUTER_HEALTH_SNAPSHOT")
    if override:
        return Path(override)
    return paths.state_path("provider_health.json")


def read_health_snapshot(path: Path | None = None) -> dict:
    """Read the router's persisted circuit-breaker snapshot. FAIL-OPEN → {} on any error.

    Lets a separate process (``llm-router doctor``) report the SAME breaker state the
    router enforces, closing the doctor↔router divergence (audit C10). Returns
    ``{"ts": float, "providers": {name: {...}}}`` or ``{}`` if no snapshot exists.
    """
    try:
        p = path or _snapshot_path()
        if not p.exists():
            return {}
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return {}


RATE_LIMIT_COOLDOWN_SECONDS = 15
"""Cooldown period (seconds) after a 429 rate-limit error before retrying.
Shorter than failure cooldown because rate limits typically resolve quickly
once the provider's token bucket refills."""


def effective_circuit_state(entry: dict, now: float | None = None) -> str:
    """The state the router would enforce NOW for one snapshot entry.

    The snapshot records ``circuit_state`` at write time, and the router writes it only
    when it records a call. An open breaker expires after ``health_cooldown_seconds``
    and a rate limit after ``RATE_LIMIT_COOLDOWN_SECONDS`` (``ProviderHealth.is_healthy``),
    so a snapshot left by a process that stopped (a reboot, a closed session) would
    otherwise read "open" forever. Seen 2026-12-03: doctor reported ollama open from a
    29 h old snapshot while the live router had ollama healthy. An entry without a
    usable epoch keeps its recorded state. A rate limit uses the entry's
    ``rate_limit_cooldown_s`` (a Retry-After the router honoured) when present, else the default.
    """
    state = entry.get("circuit_state", "unknown")
    now = time.time() if now is None else now
    if state == "rate_limited":
        since = _epoch(entry.get("rate_limit_epoch"))
        if since is None:
            return state
        cooldown = entry.get("rate_limit_cooldown_s")
        if not isinstance(cooldown, (int, float)) or isinstance(cooldown, bool) or cooldown <= 0:
            cooldown = RATE_LIMIT_COOLDOWN_SECONDS
        if now - since < cooldown:
            return state
        failures = entry.get("consecutive_failures")
        if not isinstance(failures, int) or isinstance(failures, bool):
            return "unknown"  # the rate limit expired; whether a breaker sits behind it is unrecorded
        state = "open" if failures >= get_config().health_failure_threshold else "closed"
    if state == "open":
        since = _epoch(entry.get("last_failure_epoch"))
        if since is not None and now - since >= get_config().health_cooldown_seconds:
            return "closed"
    return state


def _epoch(value: object) -> float | None:
    """A recorded wall-clock epoch, or None when absent, non-numeric or the writer's 0.0 "never"."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


@dataclass
class ProviderHealth:
    """Health state for a single LLM provider, tracking two failure modes.

    The dual-track design separates rate limits from hard failures because they
    have different recovery characteristics: rate limits clear in seconds, while
    infrastructure failures may take minutes.

    Attributes:
        consecutive_failures: Number of hard failures in a row since the last
            success. Resets to 0 on any successful call.
        last_failure_time: Monotonic timestamp of the most recent hard failure,
            used to compute cooldown elapsed time.
        total_calls: Lifetime count of all calls (successes + failures + rate limits).
        total_failures: Lifetime count of hard failures (does not reset on success).
        rate_limited: Whether the provider is currently in rate-limit cooldown.
        rate_limit_time: Monotonic timestamp of the most recent rate-limit event.
        rate_limit_count: Lifetime count of rate-limit events.
    """

    consecutive_failures: int = 0
    last_failure_time: float = 0.0
    # Wall-clock (epoch) mirrors of the monotonic timestamps. INV-HEALTH-001: the
    # monotonic clock is process-relative and cannot be shared with another process
    # (e.g. `llm-router doctor` runs as a separate CLI process); the epoch mirrors let the
    # circuit state be serialized and read cross-process. 0.0 = never.
    last_failure_epoch: float = 0.0
    rate_limit_epoch: float = 0.0
    total_calls: int = 0
    total_failures: int = 0
    rate_limited: bool = False
    rate_limit_time: float = 0.0
    rate_limit_count: int = 0
    _rate_limit_cooldown: int = field(default=RATE_LIMIT_COOLDOWN_SECONDS, init=False, repr=False)

    def record_success(self) -> None:
        """Record a successful API call.

        Resets both the consecutive failure counter and the rate-limit flag,
        since a success proves the provider is operational.
        """
        self.consecutive_failures = 0
        self.rate_limited = False
        self.total_calls += 1

    def record_failure(self) -> None:
        """Record a hard failure (connection error, 5xx, timeout, etc.).

        Increments both the consecutive and lifetime failure counters and
        timestamps the event for cooldown tracking.
        """
        self.consecutive_failures += 1
        self.total_failures += 1
        self.total_calls += 1
        self.last_failure_time = time.monotonic()
        self.last_failure_epoch = time.time()

    def record_rate_limit(self, cooldown_seconds: int | None = None) -> None:
        """Record a 429/rate-limit error.

        Uses a separate, shorter cooldown than hard failures because rate
        limits typically resolve within seconds once the provider's token
        bucket refills.
        
        Args:
            cooldown_seconds: Override the default RATE_LIMIT_COOLDOWN_SECONDS.
                Useful when provider includes Retry-After header.
        """
        self.rate_limited = True
        self.rate_limit_time = time.monotonic()
        self.rate_limit_epoch = time.time()
        self.rate_limit_count += 1
        self.total_calls += 1
        # Store custom cooldown if provided; otherwise uses class constant
        self._rate_limit_cooldown = cooldown_seconds or RATE_LIMIT_COOLDOWN_SECONDS

    def is_healthy(self) -> bool:
        """Determine whether this provider should receive traffic.

        Checks are evaluated in priority order:
        1. **Rate limit**: If currently rate-limited and cooldown hasn't elapsed,
           return False. If cooldown has elapsed, clear the flag and continue.
        2. **Hard failures**: If consecutive failures exceed the configured
           threshold and cooldown hasn't elapsed, return False. If cooldown
           has elapsed, reset failures and allow a retry (half-open state).
        3. **Default**: Return True (healthy).

        Returns:
            True if the provider is considered healthy enough to try.
        """
        # Check rate limit first (shorter cooldown)
        if self.rate_limited:
            elapsed = time.monotonic() - self.rate_limit_time
            if elapsed < self._rate_limit_cooldown:
                return False
            self.rate_limited = False

        config = get_config()
        if self.consecutive_failures < config.health_failure_threshold:
            return True
        # Check if cooldown has elapsed
        elapsed = time.monotonic() - self.last_failure_time
        if elapsed >= config.health_cooldown_seconds:
            # Reset and allow retry (circuit breaker half-open → closed)
            self.consecutive_failures = 0
            return True
        return False

    @property
    def status(self) -> str:
        """Human-readable status string for display in health reports.

        Returns:
            One of:
            - ``"rate-limited (Xs remaining)"`` with seconds until cooldown ends
            - ``"healthy"``
            - ``"unhealthy (failures=N)"`` with the current consecutive count
        """
        if self.rate_limited:
            elapsed = time.monotonic() - self.rate_limit_time
            remaining = max(0, self._rate_limit_cooldown - elapsed)
            return f"rate-limited ({remaining:.0f}s remaining)"
        if self.is_healthy():
            return "healthy"
        return f"unhealthy (failures={self.consecutive_failures})"

    @property
    def circuit_state(self) -> str:
        """Coarse circuit-breaker state for cross-process reporting.

        ``open`` = currently refusing traffic (failures over threshold within
        cooldown, or rate-limited); ``closed`` = healthy. Note ``is_healthy()``
        has the side effect of half-opening an expired breaker; ``circuit_state``
        is read AFTER that, so an expired breaker reads ``closed`` (retryable).
        """
        healthy = self.is_healthy()
        if self.rate_limited:
            return "rate_limited"
        return "closed" if healthy else "open"


@dataclass
class HealthTracker:
    """Central registry of per-provider health states.

    Lazily creates a ``ProviderHealth`` instance for each provider on first
    access. All providers share the same tracker singleton (via ``get_tracker()``),
    so health state persists across routing calls within a process lifetime.

    Attributes:
        _providers: Internal dict mapping provider name to its ProviderHealth.
    """

    _providers: dict[str, ProviderHealth] = field(default_factory=dict)

    def _get(self, provider: str) -> ProviderHealth:
        """Get or create the health state for a provider.

        Args:
            provider: Provider name (e.g. "openai", "gemini", "anthropic").

        Returns:
            The ProviderHealth instance for this provider.
        """
        if provider not in self._providers:
            self._providers[provider] = ProviderHealth()
        return self._providers[provider]

    def is_healthy(self, provider: str) -> bool:
        """Check whether a provider is healthy enough to receive traffic.

        Args:
            provider: Provider name.

        Returns:
            True if the provider's circuit breaker is closed or half-open AND
            the provider has not reported a reset time that is still in the
            future (see ``llm_router.provider_reset``; persisted, so hook
            processes and the MCP server agree). An unreadable reset record
            fails open, i.e. does not block.
        """
        from llm_router import provider_reset

        if provider_reset.is_provider_reset_blocked(provider):
            return False
        return self._get(provider).is_healthy()

    def record_success(self, provider: str) -> None:
        """Record a successful call to the given provider.

        Args:
            provider: Provider name.
        """
        # KPI G4: a success while the provider is benched means the bench was
        # wrong. Reads the small reset file; writes only when it is benched.
        from llm_router import provider_reset

        provider_reset.note_provider_success(provider)
        had_failures = self._get(provider).consecutive_failures > 0
        self._get(provider).record_success()
        if had_failures:  # a breaker just cleared — refresh the shared snapshot
            self.write_snapshot()

    def record_failure(self, provider: str) -> None:
        """Record a hard failure for the given provider.

        Args:
            provider: Provider name.
        """
        self._get(provider).record_failure()
        self.write_snapshot()  # state changed → refresh shared snapshot

    def record_rate_limit(self, provider: str, cooldown_seconds: int | None = None) -> None:
        """Record a rate-limit (429) error for the given provider.

        Args:
            provider: Provider name.
            cooldown_seconds: Override the default RATE_LIMIT_COOLDOWN_SECONDS.
                Useful when provider includes Retry-After header.
        """
        self._get(provider).record_rate_limit(cooldown_seconds)
        self.write_snapshot()

    def snapshot(self) -> dict[str, dict]:
        """Serialize per-provider circuit state with WALL-CLOCK timestamps.

        INV-HEALTH-001: this is the bridge that lets a separate process (``llm_router
        doctor``) see the same breaker state the router enforces. Epoch (not
        monotonic) timestamps make it cross-process meaningful.
        """
        out: dict[str, dict] = {}
        for provider, h in self._providers.items():
            out[provider] = {
                "circuit_state": h.circuit_state,
                "consecutive_failures": h.consecutive_failures,
                "total_failures": h.total_failures,
                "total_calls": h.total_calls,
                "rate_limited": h.rate_limited,
                "last_failure_epoch": h.last_failure_epoch,
                "rate_limit_epoch": h.rate_limit_epoch,
                "rate_limit_cooldown_s": h._rate_limit_cooldown,
            }
        return out

    def write_snapshot(self, path: "Path | None" = None) -> bool:
        """Persist :meth:`snapshot` to disk. FAIL-OPEN — never raises into routing."""
        try:
            p = path or _snapshot_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ts": time.time(), "providers": self.snapshot()}))
            tmp.replace(p)
            return True
        except Exception:  # noqa: BLE001
            return False

    def reset_stale(self, max_age_seconds: float = 1800.0) -> list[str]:
        """Reset circuit breakers for providers whose last failure is older than max_age_seconds.

        Prevents stale failures (e.g. from yesterday's outage) from blocking
        providers that are healthy again. Called at session start so each new
        Claude Code session begins with clean provider health state.

        Args:
            max_age_seconds: Age threshold in seconds (default 30 minutes).

        Returns:
            List of provider names that were reset.
        """
        now = time.monotonic()
        reset = []
        for provider, health in self._providers.items():
            if health.consecutive_failures > 0:
                age = now - health.last_failure_time
                if age >= max_age_seconds:
                    health.consecutive_failures = 0
                    reset.append(provider)
            if health.rate_limited:
                age = now - health.rate_limit_time
                if age >= max_age_seconds:
                    health.rate_limited = False
                    if provider not in reset:
                        reset.append(provider)
        return reset

    def status_report(self) -> dict[str, str]:
        """Generate a health report for all configured providers.

        Iterates over all providers listed in the router config (not just those
        that have been called), so the report always shows the full picture.

        Returns:
            Dict mapping provider name to a status string like
            ``"healthy | key configured | 42 calls"``.
        """
        config = get_config()
        available = config.available_providers
        report = {}
        for provider in sorted(available):
            health = self._get(provider)
            has_key = "key configured" if provider in available else "no key"
            report[provider] = f"{health.status} | {has_key} | {health.total_calls} calls"
        return report


# Module-level singleton
_tracker: HealthTracker | None = None
"""Lazily-initialized singleton instance. Use ``get_tracker()`` to access."""


def get_tracker() -> HealthTracker:
    """Get or create the global HealthTracker singleton.

    All routing code shares this instance so health state accumulates across
    calls within the same process.

    Returns:
        The shared HealthTracker instance.
    """
    global _tracker
    if _tracker is None:
        _tracker = HealthTracker()
    return _tracker


def reset_tracker_for_tests() -> None:
    """Reset the global HealthTracker singleton.

    A test that makes a real (failing) provider call marks that provider
    unhealthy in this process-lifetime singleton — with no reset, that
    failure silently poisons every later test in the same pytest run that
    expects the same provider to be healthy, even though they have nothing
    to do with each other. Call this from an autouse fixture so each test
    starts with a clean slate.
    """
    global _tracker
    _tracker = None
