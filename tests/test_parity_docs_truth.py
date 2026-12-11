"""PARITY-DOCS-TRUTH: docs may not claim what was not measured or is known false."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "src" / "llm_router" / "rules"
README = (ROOT / "README.md").read_text(encoding="utf-8")
MATRIX = (ROOT / "guide" / "HOST_SUPPORT_MATRIX.md").read_text(encoding="utf-8")

_STATUS = re.compile(r"^(Measured live|Ran live, 0 routed calls|Built, not measured live|Built, not checked|Not built)")


def _works_with_rows() -> list[list[str]]:
    section = README.split("## Works With", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if line.startswith("| **"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows


def test_every_works_with_row_has_a_status() -> None:
    rows = _works_with_rows()
    assert len(rows) >= 15, "the Works With table was not found"
    for row in rows:
        assert len(row) == 3, row
        assert _STATUS.match(row[2]), f"no status for {row[0]}"


def test_only_measured_hosts_are_measured() -> None:
    measured = {r[0] for r in _works_with_rows() if r[2].startswith("Measured live")}
    assert measured == {"**Claude Code** (default)", "**Codex CLI**"}


def test_rules_have_no_unsourced_turn_share() -> None:
    for f in RULES.glob("*.md"):
        assert "90% of turns" not in f.read_text(encoding="utf-8"), f.name


def test_openclaw_and_opencode_rules_name_registered_tools() -> None:
    from llm_router.tool_surface import CONSOLIDATED_TOOLS

    for name in ("openclaw-rules.md", "opencode-rules.md"):
        text = (RULES / name).read_text(encoding="utf-8")
        for legacy in (
            "llm_query",
            "llm_research",
            "llm_generate",
            "llm_analyze",
            "llm_code",
            "llm_reason",
            "llm_auto",
        ):
            assert legacy not in text, (name, legacy)
        tools = set(re.findall(r"`(llm[a-z_]*)(?:\(|`)", text))
        assert tools, f"{name}: no tool names found, so the check below would pass vacuously"
        for tool in tools:
            assert tool in CONSOLIDATED_TOOLS, (name, tool)


def test_copilot_cli_rules_do_not_claim_plugin_autoload() -> None:
    text = (RULES / "copilot-cli-rules.md").read_text(encoding="utf-8")
    assert "loaded automatically by Copilot CLI" not in text


def test_factory_manifests_do_not_claim_enforcement() -> None:
    for name in ("plugin.json", "marketplace.json"):
        raw = (ROOT / ".factory-plugin" / name).read_text(encoding="utf-8")
        json.loads(raw)
        assert "enforces routing policy" not in raw
    # The interface text shown in Droid: no price, no savings figure or prompt, no auto-routing claim.
    plugin = json.loads((ROOT / ".factory-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".factory-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    iface = plugin["interface"]
    fields = {
        "description": [plugin["description"]],
        "shortDescription": [iface["shortDescription"]],
        "longDescription": [iface["longDescription"]],
        "capabilities": iface["capabilities"],
        "defaultPrompt": iface["defaultPrompt"],
        "marketplace description": [p["description"] for p in market["plugins"]],
    }
    for field, values in fields.items():
        assert values, field
        for value in values:
            low = value.lower()
            assert "$" not in value, (field, value)
            assert "saved" not in low and "savings" not in low, (field, value)
            assert "automatically routes" not in low and not re.search(r"auto-?rout", low), (field, value)


def test_factory_manifest_declares_no_missing_mcp_file() -> None:
    plugin = json.loads((ROOT / ".factory-plugin" / "plugin.json").read_text(encoding="utf-8"))
    ref = plugin.get("mcpServers")
    if isinstance(ref, str):
        assert (ROOT / ref).exists() or (ROOT / ".factory-plugin" / ref).exists(), ref


def test_matrix_does_not_contradict_itself_on_pi_and_codex() -> None:
    assert "not installable" not in MATRIX.lower()
    assert "Explicit MCP routing only" not in MATRIX
    assert "Pi (pi.dev) ❌ (not installable" not in MATRIX


def test_matrix_has_a_row_for_each_audited_host() -> None:
    table = MATRIX.split("## Status by host", 1)[1].split("\n## ", 1)[0]
    for host in (
        "Claude Desktop",
        "Factory Droid",
        "Copilot CLI",
        "Qwen Code",
        "Hermes Agent",
        "Hermes Desktop",
    ):
        assert re.search(rf"^\| (?:GitHub )?{host}", table, re.M), host


def test_feature_table_columns_match_their_hosts() -> None:
    """The Qwen Code merge wrote Qwen's cells under the Gemini CLI header; keep them apart."""
    table = MATRIX.split("## Feature Availability by Host", 1)[1].split("**Legend:**", 1)[0]
    lines = [ln for ln in table.strip().splitlines() if ln.startswith("|")]
    header = [c.strip() for c in lines[0].strip("|").split("|")]
    auto = next(ln for ln in lines if ln.startswith("| **Auto-Routing Hooks**"))
    cells = dict(zip(header, (c.strip() for c in auto.strip("|").split("|"))))
    assert cells["Gemini CLI"] == "⚠️ Prompt hook only", cells
    assert "†" in cells["Qwen Code"], cells
    assert "tool hold" in cells["Codex CLI"], cells


def test_remeasure_corrections_stay_corrected() -> None:
    """DOCS-REMEASURE-CORRECTIONS: claims the 2026-12-11 run files contradict must not come back."""
    for name, text in (("README.md", README), ("HOST_SUPPORT_MATRIX.md", MATRIX)):
        # Qwen Code's hooks wrote 12 + 50 (v1) and 12 + 155 (v2) hook ledger rows.
        assert "no hook ledger rows" not in text, name
        # The Codex PreToolUse hold ran live in `suggest` mode (hold, door_call, released events).
        assert "hold is built, not measured live" not in text, name
        assert "hold unmeasured" not in text, name
        assert "configured and not used" not in text, name
    assert "Hooks catch every decision" not in MATRIX
