"""``--serve local-agent`` default step time limit: 900 s (owner, 2026-12-25). An explicit value still wins."""

from __future__ import annotations

import pytest

from llm_router.proxy import local_mode, server as ps


class _Stop(Exception):
    pass


def _budget(monkeypatch, argv):
    seen = []

    def capture(cfg, *a, **kw):
        seen.append(cfg.step_budget_s)
        raise _Stop

    monkeypatch.setattr(ps, "_local_agent_preflight", lambda cfg: [])
    monkeypatch.setattr(ps, "build_app", capture)
    with pytest.raises(_Stop):
        ps.cmd_proxy(argv)
    return seen[0]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("LLM_ROUTER_PROXY_STEP_BUDGET_S", raising=False)


@pytest.mark.parametrize("extra", [[], ["--local-with-tiers", "--tiers", "conversation"]])
def test_local_agent_default_is_900_seconds(monkeypatch, extra):
    assert local_mode.DEFAULT_STEP_BUDGET_S == 900.0
    assert _budget(monkeypatch, ["--steps", "off", "--serve", "local-agent", *extra]) == 900.0


def test_an_explicit_limit_wins(monkeypatch):
    assert _budget(monkeypatch, ["--steps", "off", "--serve", "local-agent", "--step-budget-s", "120"]) == 120.0
    monkeypatch.setenv("LLM_ROUTER_PROXY_STEP_BUDGET_S", "300")
    assert _budget(monkeypatch, ["--steps", "off", "--serve", "local-agent"]) == 300.0
