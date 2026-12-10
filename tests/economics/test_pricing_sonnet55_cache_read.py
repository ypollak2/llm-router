"""Claude Sonnet 5.5 cache reads cost $0.10/M, not the derived 0.1x of $2 ($0.20).

Source: the Claude API reference bundled with Claude Code (claude-api skill),
``shared/models.md``: "Claude Sonnet 5.5 - Successor to Claude Sonnet 5 in the
Sonnet line, at the same prices ($2 / $10 per MTok), except cache reads at
$0.10." and ``shared/prompt-caching.md``: "0.05x on Claude Opus 5.5
($0.20/MTok) and Claude Sonnet 5.5 ($0.10/MTok)". Found by the ECON audit of
2026-12-10 (SAVEFIX-A1).
"""

from __future__ import annotations

import pytest

from llm_router import pricing

SPELLINGS = [
    "claude-sonnet-5-5",
    "anthropic/claude-sonnet-5-5",
    "CLAUDE-SONNET-5-5",
    "claude-sonnet-5-5-20260101",
    "anthropic/claude-sonnet-5-5-20260101",
    "claude-sonnet-5-5[1m]",
]


@pytest.mark.parametrize("model", SPELLINGS)
def test_sonnet_5_5_cache_read_is_ten_cents(model: str) -> None:
    assert pricing.resolve(model) == "claude-sonnet-5-5"
    assert pricing.cache_read_rate(model) == pytest.approx(0.10)
    assert pricing.rates_per_m(model)["cache_read"] == pytest.approx(0.10)


def test_claude_code_sonnet_alias_reads_at_ten_cents() -> None:
    assert pricing.cache_read_rate(pricing.claude_code_model("sonnet")) == pytest.approx(0.10)


def test_sonnet_5_5_other_rates_unchanged() -> None:
    """Only the cache read is special: input, output and both cache writes stay standard."""
    assert pricing.input_rate("claude-sonnet-5-5") == pytest.approx(2.00)
    assert pricing.output_rate("claude-sonnet-5-5") == pytest.approx(10.00)
    assert pricing.cache_write_rate("claude-sonnet-5-5") == pytest.approx(2.50)
    assert pricing.cache_write_1h_rate("claude-sonnet-5-5") == pytest.approx(4.00)


def test_sonnet_5_5_cost_of_a_million_cache_reads() -> None:
    assert pricing.cost_usd("claude-sonnet-5-5", 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.10)
