"""AUD1218-CLAUDE-CONFIG-DIR: the installer, the verify/status readers and the hooks use the directory
Claude Code itself reads.

Measured on Claude Code 2.1.339 (docs/bugs/AUD1218-CLAUDE-CONFIG-DIR.md): with ``CLAUDE_CONFIG_DIR`` set
and non-empty, settings.json, hooks, rules, transcripts and ``.claude.json`` all live inside it and
``~/.claude`` is not read; unset or empty, the directory is ``~/.claude`` and ``.claude.json`` is its sibling.
Before the fix every one of these paths was ``~/.claude``: the install reported success and wrote into a
directory Claude Code never read.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import llm_router
import llm_router.install_hooks as ih
from llm_router import paths

HOOKS = Path(llm_router.__file__).resolve().parent / "hooks"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """A machine that sets CLAUDE_CONFIG_DIR: HOME=<tmp>/home, CLAUDE_CONFIG_DIR=<tmp>/cfg, no llm_router sandbox."""
    home, cfg = tmp_path / "home", tmp_path / "cfg"
    home.mkdir()
    cfg.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    # Not a sandboxed run: the sandbox (LLM_ROUTER_HOME, LLM_ROUTER_CLAUDE_DIR) is ahead of CLAUDE_CONFIG_DIR on purpose.
    # State then goes to <home>/.llm-router, which is inside tmp_path.
    monkeypatch.delenv("LLM_ROUTER_HOME", raising=False)
    monkeypatch.delenv("LLM_ROUTER_CLAUDE_DIR", raising=False)
    # conftest pins `.claude.json` to a scratch file for every test; here its real resolution is under test.
    monkeypatch.setattr(ih, "_CLAUDE_JSON_PATH", ih._LazyHostPath(ih.claude_json_path))
    # No real `claude` binary in a test: the direct JSON merge is the path under test.
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "claude" else real_which(name, *a, **k))
    return home, cfg


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_claude_config_dir_rule_matches_claude_code(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert paths.claude_config_dir() == home / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")  # empty counts as unset
    assert paths.claude_config_dir() == home / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert paths.claude_config_dir() == tmp_path / "cfg"


def test_installer_paths_follow_claude_config_dir(config_dir):
    home, cfg = config_dir
    assert ih.claude_dir() == cfg
    assert ih.settings_path() == cfg / "settings.json"
    assert ih.hooks_dst() == cfg / "hooks"
    assert ih.rules_dir() == cfg / "rules"
    # Claude Code keeps .claude.json INSIDE the directory when the variable is set.
    assert ih.claude_json_path() == cfg / ".claude.json"


def test_claude_json_is_a_sibling_of_dot_claude_when_the_variable_is_unset(config_dir, monkeypatch):
    home, _cfg = config_dir
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert ih.claude_dir() == home / ".claude"
    assert ih.claude_json_path() == home / ".claude.json"


def test_the_sandbox_stays_ahead_of_claude_config_dir(tmp_path, monkeypatch):
    """A sandboxed run on a machine that sets CLAUDE_CONFIG_DIR must not write the real config (T-15)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "real-claude-config"))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "sandbox"))
    monkeypatch.delenv("LLM_ROUTER_CLAUDE_DIR", raising=False)
    monkeypatch.setattr(ih, "_CLAUDE_JSON_PATH", ih._LazyHostPath(ih.claude_json_path))  # undo the conftest pin
    assert ih.claude_dir() == tmp_path / "sandbox" / "claude-home"
    assert ih.claude_json_path() == tmp_path / "sandbox" / ".claude.json"
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_DIR", str(tmp_path / "explicit"))
    assert ih.claude_dir() == tmp_path / "explicit"


def test_real_install_writes_into_claude_config_dir_and_nothing_into_home_dot_claude(config_dir):
    home, cfg = config_dir
    actions = ih.install()

    written = _files(cfg)
    assert "settings.json" in written
    assert os.path.join("hooks", "llm_router-auto-route.py") in written
    assert os.path.join("rules", "llm_router.md") in written
    settings = json.loads((cfg / "settings.json").read_text(encoding="utf-8"))
    commands = [h["command"] for entry in settings["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
    assert any(str(cfg / "hooks" / "llm_router-auto-route.py") in c for c in commands), commands

    # The MCP entry is in the .claude.json that Claude Code reads on this machine: the one inside the directory.
    assert "llm_router" in json.loads((cfg / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]

    # Nothing in the directory Claude Code does not read on this machine.
    assert not (home / ".claude").exists(), _files(home / ".claude")
    assert not (home / ".claude.json").exists()
    # The install says which directory it used.
    assert f"Claude config directory: {cfg}" in actions


def test_install_check_names_the_directory(config_dir, capsys):
    _home, cfg = config_dir
    from llm_router.commands.install import _run_install

    _run_install(["--check"])
    assert f"Claude config directory: {cfg}" in capsys.readouterr().out
    assert _files(cfg) == [], "--check must not write"


def test_verify_and_status_readers_follow_claude_config_dir(config_dir):
    home, cfg = config_dir
    from llm_router import northstar, proxy_liveness
    from llm_router.commands.resolve import configured_model_from_claude_settings

    (cfg / "settings.json").write_text(json.dumps({"model": "from-config-dir"}), encoding="utf-8")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "from-home"}), encoding="utf-8")

    assert configured_model_from_claude_settings() == "from-config-dir"
    assert proxy_liveness._user_settings(None) == cfg / "settings.json"
    assert proxy_liveness._user_settings(home) == home / ".claude" / "settings.json"  # an explicit home still wins
    assert northstar.claude_projects_dir() == cfg / "projects"


def test_subscription_autodetect_reads_dot_claude_json_from_claude_config_dir(config_dir):
    home, cfg = config_dir
    from llm_router import claude_subscription as cs

    (home / ".claude.json").write_text(json.dumps({}), encoding="utf-8")
    (cfg / ".claude.json").write_bytes(b"\xef\xbb\xbf" + json.dumps({"oauthAccount": {}}).encode())  # BOM too
    assert cs.oauth_account_present() is True


def _load_hook(name: str):
    spec = importlib.util.spec_from_file_location(f"aud1218_{name.replace('-', '_')}", HOOKS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cc_usage_track_hook_reads_agent_definitions_from_claude_config_dir(config_dir):
    _home, cfg = config_dir
    (cfg / "agents").mkdir()
    (cfg / "agents" / "reviewer.md").write_text("---\nname: reviewer\nmodel: haiku\n---\nbody\n", encoding="utf-8")
    hook = _load_hook("cc-usage-track")
    _kind, model, _note = hook._definition_model("reviewer", None)
    assert model is not None and "haiku" in model, (_kind, model, _note)


def test_auto_route_hook_process_looks_for_the_installed_hook_in_claude_config_dir(config_dir, tmp_path):
    """The real hook, run as a process the way Claude Code runs it: its own staleness check must read
    ``$CLAUDE_CONFIG_DIR/hooks`` (an old copy is planted there) and not ``~/.claude/hooks`` (absent)."""
    home, cfg = config_dir
    (cfg / "hooks").mkdir()
    (cfg / "hooks" / "llm_router-auto-route.py").write_text("#!/usr/bin/env python3\n# llm_router-hook-version: 1\n",
                                                            encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_ROUTER_")}
    env.update(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(cfg),
               LLM_ROUTER_HOME=str(tmp_path / "state"), LLM_ROUTER_NO_DETACHED_SPAWN="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, str(HOOKS / "auto-route.py")], input=b"{}", env=env,
                          capture_output=True, timeout=120)
    stderr = proc.stderr.decode("utf-8", "replace")
    assert "hook is outdated (installed v1," in stderr, stderr[-600:]
