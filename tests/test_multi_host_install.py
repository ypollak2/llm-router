"""Tests for multi-host install functions (v3.5.0).

Validates that each _install_*_files() function writes the correct files
to a temporary home directory without touching the real filesystem.
"""

from __future__ import annotations

import json
import os
import pathlib

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _patch_home(monkeypatch, tmp_path):
    """Redirect Path.home() to tmp_path so no real files are touched."""
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    for var in ("COPILOT_HOME", "OPENCLAW_CONFIG_PATH", "OPENCLAW_WORKSPACE_DIR"):
        monkeypatch.delenv(var, raising=False)
    # A real opencode on this machine's PATH must not decide the config shape under test.
    monkeypatch.setenv("PATH", os.pathsep.join(
        d for d in os.environ.get("PATH", "").split(os.pathsep) if not os.path.exists(os.path.join(d, "opencode"))))
    return tmp_path


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers used by multiple install functions
# ─────────────────────────────────────────────────────────────────────────────

class TestMergeJsonMcpBlock:
    def test_creates_new_file(self, tmp_path):
        from llm_router.cli import _merge_json_mcp_block

        config = tmp_path / "config.json"
        actions = _merge_json_mcp_block(config, "llm_router", {"command": "uvx"})
        assert config.exists()
        data = json.loads(config.read_text())
        assert data["mcpServers"]["llm_router"] == {"command": "uvx"}
        assert any("Added" in a for a in actions)

    def test_merges_into_existing_file(self, tmp_path):
        from llm_router.cli import _merge_json_mcp_block

        config = tmp_path / "config.json"
        config.write_text(json.dumps({"mcpServers": {"other": {}}}))
        _merge_json_mcp_block(config, "llm_router", {"command": "uvx"})
        data = json.loads(config.read_text())
        assert "other" in data["mcpServers"]
        assert "llm_router" in data["mcpServers"]

    def test_idempotent_second_call(self, tmp_path):
        from llm_router.cli import _merge_json_mcp_block

        config = tmp_path / "config.json"
        _merge_json_mcp_block(config, "llm_router", {"command": "uvx"})
        actions2 = _merge_json_mcp_block(config, "llm_router", {"command": "uvx"})
        assert any("skipped" in a for a in actions2)


class TestAppendRoutingRules:
    def test_creates_new_file(self, tmp_path):
        from llm_router.cli import _append_routing_rules

        dest = tmp_path / "instructions.md"
        actions = _append_routing_rules(dest, "opencode-rules.md")
        assert dest.exists()
        assert "llm_router" in dest.read_text().lower()
        assert any("Created" in a for a in actions)

    def test_appends_to_existing_file(self, tmp_path):
        from llm_router.cli import _append_routing_rules

        dest = tmp_path / "instructions.md"
        dest.write_text("# Existing instructions\n")
        _append_routing_rules(dest, "opencode-rules.md")
        content = dest.read_text()
        assert "# Existing instructions" in content
        assert "llm_router" in content.lower()

    def test_idempotent_second_call(self, tmp_path):
        from llm_router.cli import _append_routing_rules

        dest = tmp_path / "instructions.md"
        _append_routing_rules(dest, "opencode-rules.md")
        actions2 = _append_routing_rules(dest, "opencode-rules.md")
        assert any("skipped" in a for a in actions2)


# ─────────────────────────────────────────────────────────────────────────────
# OpenCode
# ─────────────────────────────────────────────────────────────────────────────

class TestInstallOpenCode:
    def test_writes_mcp_config(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)

        _install_opencode_files()

        # PARITY-HOST-INSTALL-PATHS: OpenCode reads opencode.json, mcp.<name> {type, command[]}
        config = tmp_path / ".config" / "opencode" / "opencode.json"
        assert config.exists()
        assert not (tmp_path / ".config" / "opencode" / "config.json").exists()
        data = json.loads(config.read_text())
        assert data["mcp"]["llm_router"] == {"type": "local", "command": ["llm-router"]}
        assert data["instructions"] == [str(tmp_path / ".config" / "opencode" / "instructions.md")]

    def test_writes_routing_rules(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)

        _install_opencode_files()

        instructions = tmp_path / ".config" / "opencode" / "instructions.md"
        assert instructions.exists()
        assert "llm_router" in instructions.read_text().lower()

    def test_returns_action_list(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)

        actions = _install_opencode_files()
        assert isinstance(actions, list)
        assert len(actions) > 0

    def test_idempotent_second_run(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)

        _install_opencode_files()
        actions2 = _install_opencode_files()
        skipped = [a for a in actions2 if "skipped" in a]
        assert len(skipped) >= 2  # config + rules both skipped


# ─────────────────────────────────────────────────────────────────────────────
# Gemini CLI
# ─────────────────────────────────────────────────────────────────────────────

class TestInstallGeminiCli:
    def test_writes_settings_json(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_gemini_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_gemini_cli_files()

        settings = tmp_path / ".gemini" / "settings.json"
        assert settings.exists()
        data = json.loads(settings.read_text())
        assert "llm_router" in data["mcpServers"]

    def test_creates_extension_manifest(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_gemini_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_gemini_cli_files()

        manifest = tmp_path / ".gemini" / "extensions" / "llm_router" / "gemini-extension.json"
        assert manifest.exists()
        data = json.loads(manifest.read_text())
        assert data["name"] == "llm_router"

    def test_creates_hooks_json(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_gemini_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_gemini_cli_files()

        hooks = tmp_path / ".gemini" / "extensions" / "llm_router" / "hooks" / "hooks.json"
        assert hooks.exists()
        data = json.loads(hooks.read_text())
        assert "PostToolUse" in data["hooks"]

    def test_writes_routing_rules(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_gemini_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_gemini_cli_files()

        instructions = tmp_path / ".gemini" / "extensions" / "llm_router" / "INSTRUCTIONS.md"
        assert instructions.exists()
        assert "llm_router" in instructions.read_text().lower()

    def test_idempotent_second_run(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_gemini_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_gemini_cli_files()
        actions2 = _install_gemini_cli_files()
        skipped = [a for a in actions2 if "skipped" in a]
        assert len(skipped) >= 3


# ─────────────────────────────────────────────────────────────────────────────
# GitHub Copilot CLI
# ─────────────────────────────────────────────────────────────────────────────

class TestInstallCopilotCli:
    def test_writes_mcp_config(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_copilot_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_copilot_cli_files()

        mcp = tmp_path / ".copilot" / "mcp-config.json"
        assert mcp.exists()
        assert not (tmp_path / ".config" / "gh" / "copilot").exists()
        data = json.loads(mcp.read_text())
        assert data["mcpServers"]["llm_router"]["command"] == "llm-router"
        assert data["mcpServers"]["llm_router"]["type"] == "local"

    def test_writes_routing_rules(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_copilot_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_copilot_cli_files()

        instructions = tmp_path / ".copilot" / "copilot-instructions.md"
        assert instructions.exists()

    def test_idempotent(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_copilot_cli_files
        _patch_home(monkeypatch, tmp_path)

        _install_copilot_cli_files()
        actions2 = _install_copilot_cli_files()
        skipped = [a for a in actions2 if "skipped" in a]
        assert len(skipped) >= 2


# ─────────────────────────────────────────────────────────────────────────────
# OpenClaw
# ─────────────────────────────────────────────────────────────────────────────

class TestInstallOpenclaw:
    def test_writes_mcp_config(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_openclaw_files
        _patch_home(monkeypatch, tmp_path)

        _install_openclaw_files()

        mcp = tmp_path / ".openclaw" / "openclaw.json"
        assert mcp.exists()
        assert not (tmp_path / ".openclaw" / "mcp.json").exists()
        data = json.loads(mcp.read_text())
        assert data["mcp"]["servers"]["llm_router"] == {"command": "llm-router", "args": []}

    def test_writes_routing_rules(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_openclaw_files
        _patch_home(monkeypatch, tmp_path)

        _install_openclaw_files()

        instructions = tmp_path / ".openclaw" / "workspace" / "AGENTS.md"
        assert instructions.exists()

    def test_idempotent(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_openclaw_files
        _patch_home(monkeypatch, tmp_path)

        _install_openclaw_files()
        actions2 = _install_openclaw_files()
        assert any("skipped" in a for a in actions2)


# ─────────────────────────────────────────────────────────────────────────────
# Trae IDE
# ─────────────────────────────────────────────────────────────────────────────

class TestInstallTrae:
    def test_writes_mcp_config(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_trae_files
        _patch_home(monkeypatch, tmp_path)

        _install_trae_files()

        # Check that some mcp.json was written under the Trae dir
        mcp_files = list(tmp_path.rglob("mcp.json"))
        assert len(mcp_files) >= 1
        data = json.loads(mcp_files[0].read_text())
        assert "llm_router" in data["mcpServers"]

    def test_returns_action_list(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_trae_files
        _patch_home(monkeypatch, tmp_path)

        actions = _install_trae_files()
        assert isinstance(actions, list)
        assert len(actions) > 0

    def test_idempotent(self, monkeypatch, tmp_path):
        from llm_router.cli import _install_trae_files
        _patch_home(monkeypatch, tmp_path)

        _install_trae_files()
        actions2 = _install_trae_files()
        assert any("skipped" in a for a in actions2)


# ─────────────────────────────────────────────────────────────────────────────
# Factory Droid manifests
# ─────────────────────────────────────────────────────────────────────────────

class TestFactoryDroidManifest:
    def test_plugin_json_exists(self):
        import pathlib
        manifest = pathlib.Path(__file__).parent.parent / ".factory-plugin" / "plugin.json"
        assert manifest.exists(), ".factory-plugin/plugin.json must exist"

    def test_plugin_json_schema(self):
        import pathlib
        manifest = pathlib.Path(__file__).parent.parent / ".factory-plugin" / "plugin.json"
        data = json.loads(manifest.read_text())
        # The plugin name, accepting the downstream brand. This file is synced,
        # and the rewrite maps `llm_router` to `llm_router` (the Python package)
        # while the shipped manifest there is named `llm-router` (the brand).
        # One upstream name, two downstream ones; the comparison has to know
        # which kind it is looking at, and only the accepted set can say so.
        assert data["name"] in ("llm_router", "llm-router", "llm-routing"), (
            f"unexpected plugin name: {data['name']!r}"
        )
        assert "version" in data
        assert "mcpServers" in data or "skills" in data

    def test_marketplace_json_exists(self):
        import pathlib
        mkt = pathlib.Path(__file__).parent.parent / ".factory-plugin" / "marketplace.json"
        assert mkt.exists(), ".factory-plugin/marketplace.json must exist"

    def test_marketplace_version_matches_plugin(self):
        import pathlib
        plugin = pathlib.Path(__file__).parent.parent / ".factory-plugin" / "plugin.json"
        mkt = pathlib.Path(__file__).parent.parent / ".factory-plugin" / "marketplace.json"
        plugin_version = json.loads(plugin.read_text())["version"]
        mkt_version = json.loads(mkt.read_text())["plugins"][0]["version"]
        assert plugin_version == mkt_version


# ─────────────────────────────────────────────────────────────────────────────
# Rules files content
# ─────────────────────────────────────────────────────────────────────────────

class TestRulesFileContent:
    @pytest.mark.parametrize("rules_file", [
        "opencode-rules.md",
        "gemini-cli-rules.md",
        "copilot-cli-rules.md",
        "openclaw-rules.md",
        "trae-rules.md",
    ])
    def test_rules_file_exists(self, rules_file):
        import pathlib
        p = pathlib.Path(__file__).parent.parent / "src" / "llm_router" / "rules" / rules_file
        assert p.exists(), f"{rules_file} must exist in src/llm_router/rules/"

    @pytest.mark.parametrize("rules_file", [
        "opencode-rules.md",
        "gemini-cli-rules.md",
        "copilot-cli-rules.md",
        "openclaw-rules.md",
        "trae-rules.md",
    ])
    def test_has_llm_auto_guidance(self, rules_file):
        import pathlib
        p = pathlib.Path(__file__).parent.parent / "src" / "llm_router" / "rules" / rules_file
        content = p.read_text()
        assert "llm_auto" in content or 'llm(task="auto")' in content or "`llm_route`" in content, (
            f"{rules_file} must name an auto-routing door (llm_auto, llm(task=\"auto\") or llm_route)"
        )

    @pytest.mark.parametrize("rules_file", [
        "opencode-rules.md",
        "gemini-cli-rules.md",
        "copilot-cli-rules.md",
        "openclaw-rules.md",
        "trae-rules.md",
        "codex-rules.md",
        "llm_router.md",
    ])
    def test_has_token_efficient_section(self, rules_file):
        import pathlib
        p = pathlib.Path(__file__).parent.parent / "src" / "llm_router" / "rules" / rules_file
        content = p.read_text()
        assert "Token-Efficient" in content or "preamble" in content.lower(), \
            f"{rules_file} must have token-efficient response guidance"


# ─────────────────────────────────────────────────────────────────────────────
# PARITY-HOST-INSTALL-PATHS: merge, refuse, uninstall
# ─────────────────────────────────────────────────────────────────────────────

class TestHostConfigMergeAndUninstall:
    def test_opencode_keeps_user_keys_and_other_servers(self, monkeypatch, tmp_path):
        from llm_router.commands.install import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)
        cfg = tmp_path / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"theme": "ayu", "instructions": ["AGENTS.md"],
                                   "mcp": {"other": {"type": "local", "command": ["x"]}}}))
        _install_opencode_files()
        data = json.loads(cfg.read_text())
        assert data["theme"] == "ayu"
        assert data["mcp"]["other"] == {"type": "local", "command": ["x"]}
        assert data["instructions"][0] == "AGENTS.md" and len(data["instructions"]) == 2

    def test_opencode_v2_file_gets_mcp_servers_shape(self, monkeypatch, tmp_path):
        from llm_router.commands.install import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)
        cfg = tmp_path / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"mcp": {"servers": {"other": {"type": "local", "command": ["x"]}}}}))
        _install_opencode_files()
        data = json.loads(cfg.read_text())
        assert set(data["mcp"]) == {"servers"}
        assert data["mcp"]["servers"]["llm_router"]["command"] == ["llm-router"]

    @pytest.mark.parametrize("fn,rel", [
        ("_install_opencode_files", (".config", "opencode", "opencode.json")),
        ("_install_openclaw_files", (".openclaw", "openclaw.json")),
        ("_install_copilot_cli_files", (".copilot", "mcp-config.json")),
    ])
    def test_unparseable_config_is_refused_not_clobbered(self, monkeypatch, tmp_path, fn, rel):
        import llm_router.commands.install as install_mod
        _patch_home(monkeypatch, tmp_path)
        cfg = tmp_path.joinpath(*rel)
        cfg.parent.mkdir(parents=True)
        original = '{\n  // json5 comment\n  gateway: { port: 1 },\n}\n'
        cfg.write_text(original)
        actions = getattr(install_mod, fn)()
        assert cfg.read_text() == original
        assert any(a.startswith("SKIP ") for a in actions)

    def test_openclaw_and_copilot_keep_other_keys(self, monkeypatch, tmp_path):
        from llm_router.commands.install import _install_copilot_cli_files, _install_openclaw_files
        _patch_home(monkeypatch, tmp_path)
        oc = tmp_path / ".openclaw" / "openclaw.json"
        oc.parent.mkdir(parents=True)
        oc.write_text(json.dumps({"gateway": {"port": 1}, "mcp": {"servers": {"a": {"command": "a"}}}}))
        cp = tmp_path / ".copilot" / "mcp-config.json"
        cp.parent.mkdir(parents=True)
        cp.write_text(json.dumps({"mcpServers": {"b": {"command": "b"}}}))
        _install_openclaw_files()
        _install_copilot_cli_files()
        od = json.loads(oc.read_text())
        assert od["gateway"] == {"port": 1} and set(od["mcp"]["servers"]) == {"a", "llm_router"}
        assert set(json.loads(cp.read_text())["mcpServers"]) == {"b", "llm_router"}

    def test_manifest_uninstall_removes_only_our_entries(self, monkeypatch, tmp_path):
        from llm_router import install_manifest
        from llm_router.commands.install import (
            _install_copilot_cli_files, _install_openclaw_files, _install_opencode_files,
        )
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        oc = tmp_path / ".openclaw" / "openclaw.json"
        oc.parent.mkdir(parents=True)
        oc.write_text(json.dumps({"gateway": {"port": 1}}))
        op = tmp_path / ".config" / "opencode" / "opencode.json"
        op.parent.mkdir(parents=True)
        op.write_text(json.dumps({"theme": "ayu", "instructions": ["AGENTS.md"]}))
        _install_opencode_files()
        _install_openclaw_files()
        _install_copilot_cli_files()
        install_manifest.apply_uninstall()
        # Files that existed keep their own keys; the empty containers install made are pruned.
        assert json.loads(oc.read_text()) == {"gateway": {"port": 1}}
        assert json.loads(op.read_text()) == {"theme": "ayu", "instructions": ["AGENTS.md"]}
        # install created this file: nothing of the user's is left, so it is gone.
        assert not (tmp_path / ".copilot" / "mcp-config.json").exists()

    def test_uninstall_deletes_files_install_created(self, monkeypatch, tmp_path):
        from llm_router import install_manifest
        from llm_router.commands.install import (
            _install_copilot_cli_files, _install_openclaw_files, _install_opencode_files,
        )
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        files = [tmp_path / ".config/opencode/opencode.json", tmp_path / ".openclaw/openclaw.json",
                 tmp_path / ".copilot/mcp-config.json"]
        _install_opencode_files()
        _install_openclaw_files()
        _install_copilot_cli_files()
        assert all(f.exists() for f in files)
        install_manifest.apply_uninstall()
        assert not any(f.exists() for f in files)

    def test_uninstall_keeps_container_the_user_filled(self, monkeypatch, tmp_path):
        """A user who added a sibling server after install keeps `mcp` and the file."""
        from llm_router import install_manifest
        from llm_router.commands.install import _install_openclaw_files
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        oc = tmp_path / ".openclaw" / "openclaw.json"
        _install_openclaw_files()
        data = json.loads(oc.read_text())
        data["mcp"]["servers"]["mine"] = {"command": "x"}
        oc.write_text(json.dumps(data))
        install_manifest.apply_uninstall()
        assert json.loads(oc.read_text()) == {"mcp": {"servers": {"mine": {"command": "x"}}}}

    @pytest.mark.parametrize("fn,rel", [
        ("_install_opencode_files", (".config", "opencode", "opencode.json")),
        ("_install_openclaw_files", (".openclaw", "openclaw.json")),
        ("_install_copilot_cli_files", (".copilot", "mcp-config.json")),
    ])
    def test_refused_config_writes_nothing_else(self, monkeypatch, tmp_path, fn, rel):
        """A refused merge must not leave a hook script or instructions file behind."""
        import llm_router.commands.install as install_mod
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        cfg = tmp_path.joinpath(*rel)
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{ // jsonc\n}\n")
        actions = getattr(install_mod, fn)()
        assert actions[0].startswith("SKIP ")
        written = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file())
        assert written == [str(pathlib.Path(*rel))]

    def test_opencode_refused_instructions_list_writes_no_rules(self, monkeypatch, tmp_path):
        from llm_router.commands.install import _install_opencode_files
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        cfg = tmp_path / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"instructions": "AGENTS.md"}))
        actions = _install_opencode_files()
        assert any(a.startswith("SKIP ") for a in actions)
        assert not (cfg.parent / "instructions.md").exists()

    @pytest.mark.parametrize("host,rel", [
        ("opencode", (".config", "opencode", "opencode.json")),
        ("openclaw", (".openclaw", "openclaw.json")),
        ("copilot-cli", (".copilot", "mcp-config.json")),
    ])
    def test_install_host_says_not_wired_and_exits_1(self, monkeypatch, tmp_path, capsys, host, rel):
        from llm_router.commands.install import _install_host
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        cfg = tmp_path.joinpath(*rel)
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{ // jsonc\n}\n")
        with pytest.raises(SystemExit) as exc:
            _install_host(host)
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "not wired:" in out and "not plain JSON" in out
        assert "Restart" not in out

    def test_install_host_exits_zero_when_wired(self, monkeypatch, tmp_path, capsys):
        from llm_router.commands.install import _install_host
        _patch_home(monkeypatch, tmp_path)
        monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
        _install_host("openclaw")  # returns, no SystemExit
        assert "not wired" not in capsys.readouterr().out

    @pytest.mark.parametrize("version,existing,want", [
        ("2.0.1", {}, ("mcp", "servers")),
        ("1.19.6", {}, ("mcp",)),
        ("1.19.6", {"mcp": {"servers": {"x": {}}}}, ("mcp",)),   # the installed version wins over the file
        (None, {}, ("mcp",)),                                     # unknown: flat, unless the file says v2
        (None, {"mcp": {"servers": {"x": {}}}}, ("mcp", "servers")),
    ])
    def test_opencode_shape_follows_installed_version(self, monkeypatch, tmp_path, version, existing, want):
        from llm_router.commands.install import _opencode_mcp_key
        _patch_home(monkeypatch, tmp_path)
        node = tmp_path / "prefix" / "node_modules"
        monkeypatch.setenv("PATH", str(node / ".bin"))
        if version:
            (node / "opencode-ai" / "bin").mkdir(parents=True)
            (node / "opencode-ai" / "package.json").write_text(json.dumps({"name": "opencode-ai", "version": version}))
            (node / "opencode-ai" / "bin" / "opencode.exe").write_text("")
            (node / "opencode-ai" / "bin" / "opencode.exe").chmod(0o755)
            (node / ".bin").mkdir()
            (node / ".bin" / "opencode").symlink_to("../opencode-ai/bin/opencode.exe")
        cfg = tmp_path / "opencode.json"
        cfg.write_text(json.dumps(existing))
        assert _opencode_mcp_key(cfg) == want

    def test_opencode_unrelated_package_json_is_not_a_version(self, monkeypatch, tmp_path):
        from llm_router.commands.install import _opencode_version_from_package
        (tmp_path / "package.json").write_text(json.dumps({"name": "my-app", "version": "9.0.0"}))
        exe = tmp_path / "bin" / "opencode"
        exe.parent.mkdir()
        exe.write_text("")
        assert _opencode_version_from_package(str(exe)) is None

    def test_legacy_uninstall_cleans_new_and_old_locations(self, monkeypatch, tmp_path):
        from llm_router.commands.install import uninstall_host_integrations
        _patch_home(monkeypatch, tmp_path)
        for rel, body in {
            (".config", "opencode", "opencode.json"): {"mcp": {"llm_router": {}, "keep": {}}},
            (".config", "opencode", "config.json"): {"mcpServers": {"llm_router": {}}},
            (".openclaw", "openclaw.json"): {"mcp": {"servers": {"llm_router": {}, "keep": {}}}},
            (".copilot", "mcp-config.json"): {"mcpServers": {"llm_router": {}, "keep": {}}},
        }.items():
            f = tmp_path.joinpath(*rel)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(body))
        uninstall_host_integrations()
        assert json.loads((tmp_path / ".config/opencode/opencode.json").read_text())["mcp"] == {"keep": {}}
        assert json.loads((tmp_path / ".openclaw/openclaw.json").read_text())["mcp"]["servers"] == {"keep": {}}
        assert json.loads((tmp_path / ".copilot/mcp-config.json").read_text())["mcpServers"] == {"keep": {}}
        assert json.loads((tmp_path / ".config/opencode/config.json").read_text())["mcpServers"] == {}
