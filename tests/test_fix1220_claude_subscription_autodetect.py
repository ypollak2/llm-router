"""FIX1220-FRESH-DEFAULTS (item 3): a Claude login (oauthAccount) with no ANTHROPIC_API_KEY turns subscription mode on when the variable is unset."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from llm_router import claude_subscription as cs
from llm_router import install_hooks as ih

VAR = "LLM_ROUTER_CLAUDE_SUBSCRIPTION"


@pytest.fixture
def claude_json(monkeypatch, tmp_path):
    path = tmp_path / "host" / ".claude.json"
    path.parent.mkdir()
    monkeypatch.setattr(ih, "_CLAUDE_JSON_PATH", path)
    monkeypatch.delenv(VAR, raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return path


def test_unset_with_oauth_account_is_subscription(claude_json):
    claude_json.write_text(json.dumps({"oauthAccount": {"x": 1}}))
    assert cs.is_enabled() is True


def test_unset_without_file_is_not_subscription(claude_json):
    assert not claude_json.exists()
    assert cs.is_enabled() is False


def test_unset_with_file_but_no_oauth_account_is_not_subscription(claude_json):
    claude_json.write_text(json.dumps({"projects": {}}))
    assert cs.is_enabled() is False


@pytest.mark.parametrize("value", ["false", "0", "off", "no"])
def test_explicit_false_wins_over_oauth_account(claude_json, monkeypatch, value):
    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    monkeypatch.setenv(VAR, value)
    assert cs.is_enabled() is False


@pytest.mark.parametrize("value", ["true", "1", "yes", "on"])
def test_explicit_true_without_login_is_subscription(claude_json, monkeypatch, value):
    monkeypatch.setenv(VAR, value)
    assert cs.is_enabled() is True


def test_router_config_follows_the_same_rule(claude_json, monkeypatch):
    from llm_router.config import RouterConfig

    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    assert RouterConfig().llm_router_claude_subscription is True
    monkeypatch.setenv(VAR, "false")
    assert RouterConfig().llm_router_claude_subscription is False


def test_config_lite_follows_the_same_rule(claude_json):
    from llm_router.config_lite import config_value

    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    assert config_value("llm_router_claude_subscription") is True


def test_api_key_present_blocks_autodetect(claude_json, monkeypatch):
    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert cs.is_enabled() is False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")
    assert cs.is_enabled() is True


def test_explicit_true_still_wins_with_api_key(claude_json, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv(VAR, "true")
    assert cs.is_enabled() is True


def test_router_config_api_key_blocks_autodetect(claude_json, monkeypatch):
    from llm_router.config import RouterConfig

    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert RouterConfig().llm_router_claude_subscription is False


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_or_blank_value_is_unset(claude_json, monkeypatch, value):
    monkeypatch.setenv(VAR, value)
    assert cs.is_enabled() is False
    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    assert cs.is_enabled() is True


@pytest.mark.parametrize("value", ["t", "y", "on", "1", "true", "yes", "TRUE", " Yes "])
def test_truthy_words_agree_with_router_config(claude_json, monkeypatch, value):
    from llm_router.config import RouterConfig

    monkeypatch.setenv(VAR, value)
    assert cs.is_enabled() is True
    assert RouterConfig(llm_router_claude_subscription=value.strip()).llm_router_claude_subscription is True


@pytest.mark.parametrize("value", ["f", "n", "off", "0", "false", "no", "FALSE"])
def test_falsy_words_agree_with_router_config(claude_json, monkeypatch, value):
    from llm_router.config import RouterConfig

    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    monkeypatch.setenv(VAR, value)
    assert cs.is_enabled() is False
    assert RouterConfig(llm_router_claude_subscription=value).llm_router_claude_subscription is False


def test_deeply_nested_json_is_not_a_login(claude_json):
    claude_json.write_text("[" * 200000 + "]" * 200000)
    assert cs.oauth_account_present() is False


def test_result_is_cached_per_file_state(claude_json, monkeypatch):
    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    assert cs.oauth_account_present() is True
    calls = []
    real = json.loads
    monkeypatch.setattr(cs.json, "loads", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert cs.oauth_account_present() is True
    assert calls == []
    claude_json.write_text(json.dumps({"projects": {"a": 1}}))
    assert cs.oauth_account_present() is False
    assert calls == [1]


HOOKS = Path(__file__).resolve().parents[1] / "src" / "llm_router" / "hooks"


def _cc_mode(hook: str, name: str) -> bool:
    spec = importlib.util.spec_from_file_location(name, HOOKS / hook)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m._CC_MODE


@pytest.mark.parametrize("hook", ["session-start.py", "auto-route.py"])
def test_hook_cc_mode_follows_login_autodetect(claude_json, monkeypatch, hook):
    monkeypatch.setenv("LLM_ROUTER_ZERO_CLAUDE", "off")
    assert _cc_mode(hook, "h_none") is False
    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    assert _cc_mode(hook, "h_login") is True
    monkeypatch.setenv(VAR, "")
    assert _cc_mode(hook, "h_empty") is True
    monkeypatch.setenv(VAR, "false")
    assert _cc_mode(hook, "h_false") is False
    monkeypatch.delenv(VAR)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert _cc_mode(hook, "h_key") is False


def test_setup_wizard_does_not_write_when_detected(claude_json, monkeypatch, tmp_path, capsys):
    from llm_router.commands import setup

    claude_json.write_text(json.dumps({"oauthAccount": {}}))
    env_path = tmp_path / "state" / ".env"
    monkeypatch.setattr(setup.paths, "state_path", lambda *_a, **_k: env_path)
    monkeypatch.setattr("builtins.input", lambda *_a: "")
    for k in ("LLM_ROUTER_GEMINI_SUBSCRIPTION",):
        monkeypatch.delenv(k, raising=False)
    setup._run_setup()
    out = capsys.readouterr().out
    assert "detected from your Claude login" in out
    assert "already set" not in out.split("Step 2")[0]
    text = env_path.read_text() if env_path.exists() else ""
    assert "LLM_ROUTER_CLAUDE_SUBSCRIPTION" not in text
