"""DASH-5 (D9), rewritten for UX-MONEY-1 — the summary panels print no "saved" figure at all.

History: the Routing / Free panels printed a "gross saved" figure and the Codex / Gemini panels a
"realized" one (two definitions under one word). The owner rule (2026-12-08) allows one savings figure on
text, the upper bound, so the session panels now carry counts, tokens and real spend only.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

_HOOK_DIR = Path(__file__).parent.parent / "src" / "llm_router" / "hooks"
sys.path.insert(0, str(_HOOK_DIR))
_spec = importlib.util.spec_from_file_location("session_end", _HOOK_DIR / "session-end.py")
se = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(se)

_SRC = Path(__file__).resolve().parents[1] / "src" / "llm_router"


def _strip(text: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", text)


def test_routing_panel_prints_no_saved_or_percentage_figure():
    """UX-MONEY-1 (was: "saved" labelled gross). The routing panel carries counts, tokens, real spend
    and the priced baseline; no "saved", no overspent, no percentage-of-baseline figure."""
    tools = {"query": {"count": 5, "in": 5000, "out": 2500, "cost": 0.01,
                       "models": {"gpt-4o-mini": 5}}}
    # subscription=False explicitly: this asserts the CASH rendering, which
    # only a pay-per-token user sees.
    text = _strip("\n".join(se._format_routing_section(tools, subscription=False)))
    assert "saved" not in text and "overspent" not in text and "%" not in text.splitlines()[0], text
    assert "$0.0100 actual" in text and "baseline" in text


def test_free_section_prints_no_saved_figure():
    """The free panel carries calls and tokens per provider; no dollar saving, gross or otherwise."""
    free_rows = [{"provider": "ollama", "input_tokens": 1000, "output_tokens": 500}]
    text = _strip("\n".join(se._format_free_section(free_rows)))
    assert "saved" not in text and "$" not in text, text
    assert "1k↑ 500↓" in text


def test_no_saved_dollar_qualifier_left_in_the_hook_source():
    """Source guard: neither the old "gross saved" panel label nor the "realized $" figure is rendered."""
    txt = (_SRC / "hooks" / "session-end.py").read_text()
    assert "gross saved" not in txt and "realized ${realized" not in txt
