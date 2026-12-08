"""all_ollama_models() honours the single-local-model rule (model_discovery.available_ollama_models does).

Bug: a stale discovery cache listing many models was returned even with one local model configured, so
chain injection re-added old models. No test here contacts Ollama.
"""
from __future__ import annotations

import pytest

from llm_router import config as config_mod
from llm_router import discover, local_profile
from llm_router.config import RouterConfig

CACHED = ["ollama/qwen3.6:35b-a3b-coding", "ollama/qwen3-coder:30b", "ollama/qwen4:q2kxl"]


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(discover, "get_cached_ollama_models", lambda: list(CACHED))
    monkeypatch.setattr(config_mod, "probe_ollama", lambda url: True)
    return RouterConfig(ollama_base_url="http://127.0.0.1:1")


def _live_cache_path(monkeypatch):
    # pytest re-sets PYTEST_CURRENT_TEST per phase, so drop it inside the test body: the method
    # skips the discovery cache while it is set.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)


def test_single_local_model_ignores_discovery_cache(cfg, monkeypatch):
    _live_cache_path(monkeypatch)
    monkeypatch.setattr(local_profile, "local_model_name", lambda environ=None: "qwen4:q2kxl")
    assert cfg.all_ollama_models() == ["ollama/qwen4:q2kxl"]


def test_unset_returns_discovery_cache(cfg, monkeypatch):
    _live_cache_path(monkeypatch)
    monkeypatch.setattr(local_profile, "local_model_name", lambda environ=None: None)
    assert cfg.all_ollama_models() == CACHED


def test_cloud_only_returns_empty_not_discovery_cache(cfg, monkeypatch):
    _live_cache_path(monkeypatch)
    # local_model_name() is None for CLOUD_ONLY too, so only the explicit effective() check keeps the cache out.
    monkeypatch.setattr(local_profile, "effective", lambda hw=None, environ=None: local_profile.CLOUD_ONLY)
    monkeypatch.setattr(local_profile, "local_model_name", lambda environ=None: None)
    assert cfg.all_ollama_models() == []
