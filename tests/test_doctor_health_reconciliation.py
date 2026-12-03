"""C10 / INV-HEALTH-001: doctor and router reconcile on provider circuit state.

Before the fix, `llm_router doctor` never read the router's in-memory HealthTracker, so
it could print "all healthy" while the router was skipping a provider whose breaker
was open. The router now persists a wall-clock snapshot; doctor reads it. This proves:
  1. a breaker the router trips is visible cross-process via the snapshot, and
  2. doctor surfaces it as an issue (does not report the provider fully healthy),
     with a reason consistent with the router's own is_healthy() decision.

Hermetic: the snapshot path is redirected to a tmp file; the tracker is a fresh
instance (no shared singleton state).
"""
from __future__ import annotations

from llm_router.health import HealthTracker, effective_circuit_state, read_health_snapshot


def test_router_trip_is_visible_cross_process(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))

    tracker = HealthTracker()
    # Two hard failures trip the breaker (config.health_failure_threshold == 2).
    tracker.record_failure("openai")
    tracker.record_failure("openai")

    # Router-side truth: the provider is unhealthy.
    assert tracker.is_healthy("openai") is False

    # Cross-process truth: a SEPARATE reader (what doctor uses) sees the same thing.
    snap = read_health_snapshot()
    assert snap["providers"]["openai"]["circuit_state"] == "open"
    assert snap["providers"]["openai"]["consecutive_failures"] == 2


def test_recovery_clears_the_snapshot_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    tracker = HealthTracker()
    tracker.record_failure("openai")
    tracker.record_failure("openai")
    assert read_health_snapshot()["providers"]["openai"]["circuit_state"] == "open"

    # A success clears the breaker AND refreshes the shared snapshot.
    tracker.record_success("openai")
    assert tracker.is_healthy("openai") is True
    assert read_health_snapshot()["providers"]["openai"]["circuit_state"] == "closed"


def test_doctor_reports_open_breaker_as_issue(tmp_path, monkeypatch):
    """The C10 scenario: keys present + breaker open ⇒ doctor must flag it, not
    report the provider fully healthy. We assert doctor's issue-derivation logic
    directly against the snapshot (the same read doctor performs)."""
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    tracker = HealthTracker()
    tracker.record_failure("openai")
    tracker.record_failure("openai")

    from llm_router.commands.doctor import _open_breakers

    snap = read_health_snapshot()
    open_breakers = _open_breakers(snap.get("providers", {}))
    # doctor appends one issue per open breaker → its summary can't be "all healthy".
    assert open_breakers == ["openai"]


def test_read_snapshot_fail_open_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "nope.json"))
    assert read_health_snapshot() == {}  # no snapshot → empty, never raises


# ── a snapshot outlives the process that wrote it (2026-12-03) ───────────────
# After a reboot doctor reported "ollama circuit breaker is open" from a snapshot
# written 29 h earlier by a router process that no longer existed; the live router
# had ollama healthy. The router expires an open breaker after
# health_cooldown_seconds, so doctor must apply the same expiry.

def _entry(**kw):
    base = {"circuit_state": "open", "consecutive_failures": 2, "last_failure_epoch": 1000.0,
            "rate_limited": False, "rate_limit_epoch": 0.0}
    base.update(kw)
    return base


def test_open_breaker_reads_open_within_cooldown():
    assert effective_circuit_state(_entry(), now=1000.0 + 1) == "open"


def test_open_breaker_reads_closed_after_cooldown():
    from llm_router.config import get_config
    cooldown = get_config().health_cooldown_seconds
    assert effective_circuit_state(_entry(), now=1000.0 + cooldown) == "closed"
    assert effective_circuit_state(_entry(), now=1000.0 + 29 * 3600) == "closed"


def test_open_breaker_without_epoch_keeps_recorded_state():
    assert effective_circuit_state(_entry(last_failure_epoch=0.0), now=10**10) == "open"


def test_rate_limit_expires_after_default_cooldown():
    from llm_router.health import RATE_LIMIT_COOLDOWN_SECONDS
    e = _entry(circuit_state="rate_limited", consecutive_failures=0, rate_limit_epoch=1000.0)
    assert effective_circuit_state(e, now=1000.0 + 1) == "rate_limited"
    assert effective_circuit_state(e, now=1000.0 + RATE_LIMIT_COOLDOWN_SECONDS) == "closed"


def test_expired_rate_limit_falls_through_to_an_open_breaker():
    from llm_router.health import RATE_LIMIT_COOLDOWN_SECONDS
    e = _entry(circuit_state="rate_limited", rate_limit_epoch=1000.0, last_failure_epoch=1000.0)
    assert effective_circuit_state(e, now=1000.0 + RATE_LIMIT_COOLDOWN_SECONDS) == "open"


def test_expired_rate_limit_without_a_failure_count_reads_unknown():
    from llm_router.health import RATE_LIMIT_COOLDOWN_SECONDS
    e = _entry(circuit_state="rate_limited", rate_limit_epoch=1000.0)
    del e["consecutive_failures"]
    assert effective_circuit_state(e, now=1000.0 + RATE_LIMIT_COOLDOWN_SECONDS) == "unknown"


def test_rate_limit_honours_a_recorded_retry_after():
    e = _entry(circuit_state="rate_limited", consecutive_failures=0, rate_limit_epoch=1000.0,
               rate_limit_cooldown_s=120)
    assert effective_circuit_state(e, now=1000.0 + 60) == "rate_limited"
    assert effective_circuit_state(e, now=1000.0 + 120) == "closed"


def test_snapshot_records_the_retry_after_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    tracker = HealthTracker()
    tracker.record_rate_limit("openai", cooldown_seconds=120)
    st = read_health_snapshot()["providers"]["openai"]
    assert st["rate_limit_cooldown_s"] == 120
    assert effective_circuit_state(st) == "rate_limited"


def test_doctor_open_breakers_flags_a_fresh_trip_and_drops_an_expired_one(tmp_path, monkeypatch):
    """Exercises doctor's own filter (commands.doctor._open_breakers), not a copy of it."""
    from llm_router.commands.doctor import _open_breakers
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "health.json"))
    tracker = HealthTracker()
    tracker.record_failure("ollama")
    tracker.record_failure("ollama")
    providers = read_health_snapshot()["providers"]
    assert _open_breakers(providers) == ["ollama"]
    later = providers["ollama"]["last_failure_epoch"] + 29 * 3600
    assert _open_breakers(providers, now=later) == []
