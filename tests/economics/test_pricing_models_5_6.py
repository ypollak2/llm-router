"""Opus 5.6 and Sonnet 5.6 list prices (platform.claude.com/docs/en/about-claude/pricing, "Model pricing" and
footnote 2, checked 2026-12-25): $4/$20 with $0.20 cache reads, $2/$10 with $0.10 cache reads."""

from __future__ import annotations

import pytest

from llm_router import pricing


@pytest.mark.parametrize("model,inp,out,read,w5,w1h", [
    ("claude-opus-5-6", 4.00, 20.00, 0.20, 5.00, 8.00),
    ("claude-sonnet-5-6", 2.00, 10.00, 0.10, 2.50, 4.00),
])
def test_rates(model, inp, out, read, w5, w1h):
    for spelling in (model, f"anthropic/{model}", f"{model}[1m]", f"{model}-20261201"):
        assert pricing.resolve(spelling) == model
        assert pricing.input_rate(spelling) == pytest.approx(inp)
        assert pricing.output_rate(spelling) == pytest.approx(out)
        assert pricing.cache_read_rate(spelling) == pytest.approx(read)
        assert pricing.cache_write_rate(spelling) == pytest.approx(w5)
        assert pricing.cache_write_1h_rate(spelling) == pytest.approx(w1h)
