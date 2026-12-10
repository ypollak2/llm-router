"""Honest savings accounting for a completed/surfaced delegation.

``actual_usd`` is everything the ledger was charged — *including* failed cheap-tier
attempts that later escalated. So churn that eats the gain shows up as low or even
negative savings, never hidden (the audit's honest-accounting lesson, B-7).
"""
from __future__ import annotations

from dataclasses import dataclass

from llm_router.agentic.ledger import TaskLedger


@dataclass(frozen=True)
class Savings:
    actual_usd: float          # everything actually spent, incl. failed attempts
    baseline_usd: float        # cost if every milestone ran once on the baseline tier
    saved_usd: float           # baseline - actual (can be ≤ 0 under heavy escalation)
    efficiency: float          # baseline / actual (∞ when actual == 0)

    def render(self) -> str:
        """``spent $X.XXXX · up to $Y.YY (upper bound) · <window>`` (UX-MONEY-1, owner decision
        2026-12-08). ``actual_usd`` is real billed spend and stays; the per-delegation
        ``baseline - actual`` and the efficiency multiplier stay in the dataclass for JSON readers
        but are never printed as a saving: the only savings figure is the router's v2 upper bound
        (``ledger_view.upper_bound``), or ``no bound yet``."""
        from llm_router import ledger_view as _lv

        bound = _lv.upper_bound(window="today") or "no bound yet"
        return f"spent ${self.actual_usd:.4f} · {bound}"


def compute_savings(ledger: TaskLedger, baseline_cost_per_milestone: float) -> Savings:
    """Savings vs running every milestone once on the baseline (premium) tier."""
    actual = ledger.spent_usd
    baseline = len(ledger.milestones) * max(0.0, baseline_cost_per_milestone)
    saved = baseline - actual
    efficiency = (baseline / actual) if actual > 0 else float("inf")
    return Savings(actual, baseline, saved, efficiency)
