"""FU1220-WINDOWS-FU item 3: install_manifest reads and writes rules and config text as UTF-8.

Before this change `_remove_text_block`, `_remove_toml_table` and `_remove_codex_agents_block`
(and the JSON reads) used the locale encoding. On Windows that is cp1252: a rules block written
by install (UTF-8, with non-ASCII) was not found on uninstall, so it was left behind.
The cp1252 default is simulated on any OS, as in tests/test_fix1220_windows.py.
"""

from __future__ import annotations

from llm_router import install_manifest as im
from tests.test_fix1220_windows import _force_cp1252_default

BLOCK = "<!-- llm_router:start -->\n# Routing rules ✓ café\n<!-- llm_router:end -->\n"


def test_uninstall_removes_a_utf8_rules_block_under_a_cp1252_default(monkeypatch, tmp_path):
    _force_cp1252_default(monkeypatch)
    agents = tmp_path / "AGENTS.md"
    agents.write_bytes(("# My notes é\n\n" + BLOCK).encode("utf-8"))

    actions = im._remove_text_block(agents, BLOCK)

    assert actions and "llm_router block" in actions[0], actions
    assert agents.read_bytes() == "# My notes é\n\n".encode("utf-8")


def test_uninstall_keeps_utf8_text_around_a_removed_toml_table(monkeypatch, tmp_path):
    _force_cp1252_default(monkeypatch)
    config = tmp_path / "config.toml"
    # U+010D is c4 8d in UTF-8; 0x8D is undefined in cp1252, so a cp1252 read raises.
    kept = "# \u010de\u0161tina \u2713\n[model]\nname = 'Jos\u00e9'\n\n"
    config.write_bytes((kept + "[llm_router_fu]\nkey = 'v'\n").encode("utf-8"))

    actions = im._remove_toml_table(config, "llm_router_fu")

    assert actions and "Removed [llm_router_fu]" in actions[0], actions
    assert config.read_bytes() == kept.encode("utf-8")


def test_uninstall_removes_a_utf8_rules_block_even_when_the_locale_is_utf8(tmp_path):
    """The same file, read the normal way: the fix must not change the UTF-8 path."""
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# notes\n\n" + BLOCK, encoding="utf-8")
    assert im._remove_text_block(agents, BLOCK)
    assert agents.read_text(encoding="utf-8") == "# notes\n\n"
