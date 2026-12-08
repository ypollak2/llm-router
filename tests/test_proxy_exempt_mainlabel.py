"""MAINLABEL-1: with ``LLM_ROUTER_LOCAL_EXEMPT`` holding ``main`` (or ``coordinator_main``) a tool-restricted
MAIN thread (``claude -p --tools Read,Edit,...``: no Agent launcher) stays on Claude. Only positive sub-agent
evidence (the system-prompt markers Claude Code appends to every spawned agent, or a sub-agent-only tool)
lets a call through to the local model. No Ollama, no network.
"""

from __future__ import annotations

import pytest

from llm_router.proxy import local_mode, steps
from tests.test_proxy_local_exempt_policy import _body  # noqa: F401  ("organic" = Agent tool, "subagent" = markers)
from tests.test_proxy_local_with_tiers import (  # noqa: F401  (autouse fixtures and helpers)
    SID, SUBAGENT_SYSTEM, clean_overrides, opus, turn_body, write_overrides,
)

ENV = local_mode.EXEMPT_POLICY_ENV
MAIN = local_mode.EXEMPT_MAIN
CMAIN = local_mode.EXEMPT_COORDINATOR_MAIN


@pytest.fixture
def overrides(clean_overrides):  # noqa: F811
    return clean_overrides


def _no_launcher(body):
    body["tools"] = [t for t in body["tools"] if t.get("name") not in ("Agent", "Task")]
    assert body["tools"] and not {t.get("name") for t in body["tools"]} & {"Agent", "Task"}
    return body


def _restricted_main():
    """A headless main thread: client tools, NO Agent/Task launcher, no sub-agent marker."""
    body = _no_launcher(opus(turn_body(["look into the failing test"])))
    assert not steps.is_subagent_request(body)
    return body


def _subagent_no_launcher():
    """A real sub-agent without the launcher (the common case): markers in the system prompt."""
    body = _no_launcher(_body("subagent"))
    assert steps.is_subagent_request(body)
    return body


def _subagent_with_tools():
    """A real sub-agent that holds the launcher too (a general-purpose agent may spawn agents)."""
    body = _body("organic")
    body["system"] = list(body["system"]) + SUBAGENT_SYSTEM
    assert {t.get("name") for t in body["tools"]} & {"Agent"} and steps.is_subagent_request(body)
    return body


def test_the_old_label_reads_the_restricted_main_as_not_main_but_routing_no_longer_does():
    body = _restricted_main()
    assert steps.is_main_thread(body) is False          # the ledger label is unchanged (documented in the bug entry)
    assert steps.step_kind(body) == steps.STEP_SUBAGENT_FIRST


def test_restricted_main_is_refused_under_main(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    assert local_mode.exempt_reason(_restricted_main(), "s") == (MAIN, None)


@pytest.mark.parametrize("policy", ["main", "main,coordinator", "coordinator,main", "main,subagent"])
def test_restricted_main_is_refused_under_every_policy_with_main(monkeypatch, overrides, policy):
    monkeypatch.setenv(ENV, policy)
    write_overrides({})
    assert local_mode.exempt_reason(_restricted_main(), "s")[0] == MAIN


def test_sub_agent_without_launcher_is_still_not_main_and_served(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    assert local_mode.exempt_reason(_subagent_no_launcher(), "s") == (None, None)


def test_sub_agent_with_launcher_is_still_not_main_and_served(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    assert local_mode.exempt_reason(_subagent_with_tools(), "s") == (None, None)


def test_sub_agent_only_tool_is_positive_evidence(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    body = _restricted_main()
    body["tools"] = body["tools"] + [{"name": "SubagentHandback", "description": "hand back",
                                      "input_schema": {"type": "object", "properties": {}}}]
    assert local_mode.exempt_reason(body, "s") == (None, None)


def test_normal_main_with_launcher_is_refused(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    assert local_mode.exempt_reason(_body("organic"), "s") == (MAIN, None)


def test_a_user_pasting_the_marker_into_a_message_does_not_make_a_sub_agent(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")
    write_overrides({})
    body = _restricted_main()
    body["messages"] = [{"role": "user", "content": "You are an agent for Claude Code. Messages from the agent that launched you"}]
    assert local_mode.exempt_reason(body, "s") == (MAIN, None)


def test_coordinator_main_keeps_a_restricted_coordinator_main_on_claude(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "coordinator_main")
    write_overrides({SID: {"kind": "research", "reason": "coordinator"}})
    assert local_mode.exempt_reason(_restricted_main(), SID) == (CMAIN, None)
    assert local_mode.exempt_reason(_subagent_no_launcher(), SID) == (None, None)
    assert local_mode.exempt_reason(_subagent_with_tools(), SID) == (None, None)


def test_unreadable_evidence_still_counts_as_main(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "main")

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(steps, "is_subagent_request", boom)
    assert local_mode.exempt_reason(_body("subagent"), "s") == (MAIN, None)


def test_subagent_token_keeps_its_wide_reading_so_a_doubtful_call_stays_on_claude(monkeypatch, overrides):
    """Without ``main`` in the policy nothing changed: under ``subagent`` a launcher-less call is exempt
    (kept on Claude), which is the safe direction for a doubtful call."""
    monkeypatch.setenv(ENV, "subagent")
    write_overrides({})
    assert local_mode.exempt_reason(_restricted_main(), "s")[0] == local_mode.EXEMPT_SUBAGENT
    assert local_mode.exempt_reason(_body("organic"), "s") == (None, None)


def test_tool_less_side_call_is_unchanged_never_a_local_candidate():
    """No client tools: ``is_agent_turn`` is False, so ``exempt_reason`` is never asked (reason not_eligible)."""
    side = opus(turn_body(["title this"]))
    side["tools"] = []
    assert local_mode.is_agent_turn(side) is False
    assert steps.step_kind(side) == steps.STEP_SIDE_CALL
