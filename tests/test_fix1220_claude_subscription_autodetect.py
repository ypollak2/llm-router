"""FIX1220-FRESH-DEFAULTS (item 3): a claude.ai login turns subscription mode on when the variable is unset."""
from __future__ import annotations

import json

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
