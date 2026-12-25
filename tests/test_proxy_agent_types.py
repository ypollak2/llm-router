"""``agent_types`` tier rule (proxy/agent_types.py): listed read-only sub-agents go from Opus to Sonnet, every other
sub-agent on Opus keeps its model. Also: Opus 5.6 / Sonnet 5.6 rows carry a tier and a cost. No network."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
import yaml

from llm_router.proxy import agent_types, backends as pb, server as ps, tiers as pt
from llm_router.proxy.cache_cost import Stickiness
from tests.test_proxy_tiers import (
    OPUS, SID, SONNET, Upstream, _app, _classify, _first, _post, _raw_policy, _req, _rows)

LISTED = ["Explore", "Plan"]                                              # owner 2026-12-25: research types only
REVIEW = ["claim-auditor", "task-reviewer", "env-doctor", "cost-sentinel"]  # taken off the list: they stay on Opus
RO = ("Read", "Bash", "WebFetch", "WebSearch")
RULE = {"to": "sonnet", "from": ["opus"], "types": LISTED}


@pytest.fixture
def moderate(monkeypatch):
    async def choose(text, pinned, *, anthropic=False):
        return {"task_type": "code", "complexity": "moderate", "chain_head": [], "model": None}
    monkeypatch.setattr(pb, "tier_classify", choose)


def _definition(name):
    return f"You are the {name} agent. " + f"Rules of {name}: look, compare and report. " * 8


@pytest.fixture(autouse=True)
def agents(tmp_path, monkeypatch):
    d = tmp_path / "claude" / "agents"
    d.mkdir(parents=True)
    for name in [*LISTED, *REVIEW, "qa-testing", "benchmark-designer"]:
        (d / f"{name}.md").write_text(f"---\nname: {name}\ntools: Read\n---\n\n{_definition(name)}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return d


def _tools(*names):
    return [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}} for n in names]


def _sub(name, tools=RO, model=OPUS, text="Check the claims in README.md", definition=None):
    """The shape Claude Code 2.1.358 sends: SDK line, definition body, then the notes appended to every agent."""
    system = ("You are a Claude agent, built on Anthropic's Claude Agent SDK.\n" + (definition or _definition(name)).strip()
              + "\n\nNotes:\n- Agent threads always have their cwd reset between bash calls, so use absolute paths.")
    return dict(_first(), model=model, system=[{"type": "text", "text": system}], tools=_tools(*tools),
                messages=[{"role": "user", "content": [{"type": "text", "text": text}]}])


def _policy(rule=RULE, **over):
    return pt.ClaudeTierPolicy.from_dict({**_raw_policy(), "agent_types": rule, **over}, conversation_level=True)


async def _decide(body, policy=None, complexity="simple", **kw):
    return await (policy or _policy()).decide(body, SID, Stickiness(), classify=_classify(complexity), **kw)


@pytest.mark.parametrize("name", LISTED)
@pytest.mark.parametrize("complexity", ["simple", "complex"])
async def test_every_listed_type_goes_to_sonnet_whatever_the_text(name, complexity):
    d = await _decide(_sub(name), complexity=complexity)
    assert (d.served_model, d.tier, d.reason, d.detail) == (SONNET, "sonnet", pt.REASON_AGENT_TYPE, name)


@pytest.mark.parametrize("name", REVIEW)
@pytest.mark.parametrize("complexity", ["simple", "moderate", "complex"])
async def test_review_types_stay_on_opus(name, complexity):
    d = await _decide(_sub(name), complexity=complexity)
    assert (d.served_model, d.rewritten, d.reason) == (OPUS, False, pt.REASON_AGENT_KEPT)


async def test_long_brief_and_later_calls_stay_on_sonnet():
    policy, sticky = _policy(), Stickiness()
    body = _sub("Explore", text="Do this:\n" + "\n".join(f"{i}. step {i} of the search" for i in range(400)))
    for _ in range(2):
        d = await policy.decide(body, SID, sticky, classify=_classify("complex"))
        assert (d.served_model, d.reason) == (SONNET, pt.REASON_AGENT_TYPE)
        body["messages"] += [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "error", "is_error": True}]}]


@pytest.mark.parametrize("complexity", ["simple", "moderate", "complex"])
@pytest.mark.parametrize("name,tools", [
    ("qa-testing", ("Read", "Write", "Edit", "Bash")),
    ("benchmark-designer", ("Read", "Write", "Edit", "Bash")),
    ("qa-testing", RO),                                       # not listed, even with read-only tools
    ("general-purpose", ("Agent", "Bash", "Edit", "Read", "Write")),
])
async def test_build_agents_are_never_routed(name, tools, complexity):
    for quota in (None, 0.95):
        policy = _policy()
        if quota:
            from llm_router.proxy import quota_pressure as qp
            policy._quota = lambda: qp.QuotaReading(quota, qp.STATE_OK)
        d = await _decide(_sub(name, tools), policy, complexity)
        assert (d.served_model, d.rewritten, d.reason) == (OPUS, False, pt.REASON_AGENT_KEPT)


@pytest.mark.parametrize("extra", ["Write", "Edit", "NotebookEdit", "MultiEdit", "Agent", "Task", "Skill",
                                   "mcp__files__write", "SomethingNew"])
@pytest.mark.parametrize("name", LISTED)
async def test_a_listed_type_that_holds_a_write_capable_tool_is_never_routed(name, extra):
    d = await _decide(_sub(name, (*RO, extra)))
    assert (d.served_model, d.reason) == (OPUS, pt.REASON_AGENT_KEPT)


async def test_a_name_in_the_brief_or_a_changed_prompt_is_not_a_type():
    d = await _decide(_sub("other", text=_definition("Explore")))  # the text is in a message, not in ``system``
    assert d.reason == pt.REASON_AGENT_KEPT
    d = await _decide(_sub("Explore", definition=_definition("Explore")[:-30]))
    assert d.reason == pt.REASON_AGENT_KEPT
    d = await _decide(_sub("x", definition=_definition("Explore") + "\n" + _definition("Plan")))  # two types: unsure
    assert d.reason == pt.REASON_AGENT_KEPT


async def test_a_fork_has_no_marker_but_its_agent_id_keeps_it():
    fork = dict(_first(), model=OPUS)
    assert (await _decide(fork, complexity="moderate", agent_thread=True)).reason == pt.REASON_AGENT_KEPT
    assert (await _decide(fork, complexity="moderate")).served_model == SONNET  # a main thread follows the policy


def _human_fork():
    return dict(_first(), model=OPUS)


async def test_a_kept_fork_does_not_move_its_parent():
    policy, sticky = _policy(), Stickiness()
    main = _human_fork()
    assert (await policy.decide(main, SID, sticky, classify=_classify("moderate"))).served_model == SONNET
    fork = await policy.decide(main, SID, sticky, classify=_classify("moderate"), agent_thread=True)
    assert (fork.served_model, fork.reason) == (OPUS, pt.REASON_AGENT_KEPT)
    assert (await policy.decide(main, SID, sticky, classify=_classify("moderate"))).served_model == SONNET


async def test_an_unlabelled_call_of_a_build_agent_is_not_held_on_sonnet():
    from llm_router.proxy.cache_cost import conversation_key
    policy, sticky = _policy(), Stickiness()
    build, listed = _sub("qa-testing", ("Read", "Write")), _sub("Explore")
    sticky.record(conversation_key(build, SID), SONNET, "simple", "policy")
    d = policy.decide_unclassified(build, SID, sticky)
    assert (d.served_model, d.reason, d.detail) == (OPUS, pt.REASON_AGENT_KEPT, pt.STEP_ERROR)
    assert policy.decide_unclassified(listed, SID, sticky).served_model == SONNET
    assert policy.decide_unclassified(_human_fork(), SID, Stickiness(), agent_thread=True).served_model == OPUS


async def test_the_haiku_arm_never_takes_a_sub_agent_on_a_pinned_model(monkeypatch):
    from llm_router import session_kind
    monkeypatch.setattr(session_kind, "kind_of", lambda sid: "organic")
    policy = _policy(pinned_models=[OPUS], haiku_rewrite=True, haiku_arm_share=1.0)
    body = dict(_human_fork(), messages=[{"role": "user", "content": "what is a mutex?"}],
                tools=_tools("Agent", "Read"))
    async def classify(text):
        return {"task_type": "query", "complexity": "simple", "chain_head": []}
    main = await policy.decide(body, SID, Stickiness(), classify=classify)
    assert main.tier == "haiku"  # the arm is live for the main thread
    fork = await policy.decide(body, SID, Stickiness(), classify=classify, agent_thread=True)
    assert (fork.served_model, fork.reason) == (OPUS, pt.REASON_CONFIG_PINNED)


async def test_rule_off_other_tiers_and_pins():
    d = await _decide(_sub("qa-testing"), _policy(None), "moderate")
    assert (d.served_model, d.reason) == (SONNET, pt.REASON_POLICY)  # no rule: the policy as before
    assert (await _decide(_sub("qa-testing", model=SONNET), complexity="complex")).reason != pt.REASON_AGENT_KEPT
    d = await _decide(_sub("Explore", text="opus: look for the bug"))
    assert (d.served_model, d.reason) == (OPUS, pt.REASON_EXPLICIT_OPUS_PIN)
    assert (await _decide(_sub("Explore"), _policy(pinned_models=[OPUS]))).reason == pt.REASON_CONFIG_PINNED


async def test_an_edited_definition_is_picked_up_and_the_old_text_still_counts(agents):
    policy = _policy()
    assert (await _decide(_sub("Explore"), policy)).reason == pt.REASON_AGENT_TYPE
    new = _definition("Explore") + " Also list the tests."
    (agents / "Explore.md").write_text(f"---\nname: Explore\n---\n{new}\n")
    for text in (new, _definition("Explore")):
        assert (await _decide(_sub("Explore", definition=text), policy)).reason == pt.REASON_AGENT_TYPE


async def test_missing_or_short_definition_is_not_recognised(agents):
    (agents / "Plan.md").unlink()
    (agents / "Explore.md").write_text("---\nname: Explore\n---\nlook\n")
    assert (await _decide(_sub("Plan"))).reason == pt.REASON_AGENT_KEPT
    assert (await _decide(_sub("Explore", definition="look"))).reason == pt.REASON_AGENT_KEPT


@pytest.mark.parametrize("bad", [
    [], {"to": "sonnet"} | {"extra": 1}, {"to": "nope", "from": ["opus"], "types": ["Explore"]},
    {"to": "sonnet", "from": [], "types": ["Explore"]}, {"to": "sonnet", "from": ["haiku"], "types": ["Explore"]},
    {"to": "sonnet", "from": ["opus"], "types": "Explore"}, {"to": "sonnet", "from": ["opus"], "types": ["../x"]},
])
def test_a_bad_rule_is_refused_at_load(bad):
    with pytest.raises(ValueError):
        agent_types.parse(bad, ["haiku", "sonnet", "opus"])


def test_the_bundled_policy_has_the_rule_off():
    assert pt.ClaudeTierPolicy.load().agent_types is None


def test_the_bundled_example_lists_the_research_types_only():
    """What a user gets by uncommenting the block: Explore and Plan, no review or build type."""
    text = (Path(pt.__file__).parent / "claude_tiers.yaml").read_text(encoding="utf-8")
    block = re.search(r"^# agent_types:\n(?:#   .*\n)+", text, re.M).group(0)
    rule = yaml.safe_load(re.sub(r"^# ", "", block, flags=re.M))["agent_types"]
    assert rule == {"to": "sonnet", "from": ["opus"], "types": LISTED}


# ── through the proxy: the bytes sent and the ledger row ─────────────────────

async def test_listed_agent_reaches_sonnet_and_build_agent_reaches_opus_with_costs(tmp_path, moderate):
    up = Upstream()
    app = _app(tmp_path, up, tiers=ps.TIERS_CONVERSATION, policy_overrides={"agent_types": RULE})
    sub, build = _sub("Explore"), _sub("qa-testing", ("Read", "Write", "Bash"))
    for body in (sub, build):
        assert (await _post(app, body)).status_code == 200
    sent = [json.loads(q.content) for q in up.requests]
    assert [b["model"] for b in sent] == ["claude-sonnet-5-6", "claude-opus-5-6"]
    assert {k: v for k, v in sent[0].items() if k != "model"} == {k: v for k, v in sub.items() if k != "model"}
    a, b = _rows(tmp_path)
    assert (a["tier_reason"], a["tier_detail"], a["requested_model"], a["served_model"]) == (
        "agent_type", "Explore", "claude-opus-5-6", "claude-sonnet-5-6")
    assert (b["tier_reason"], b["served_model"], b["agent_thread"]) == ("agent_kept", "claude-opus-5-6", False)
    # usage of the mock: 5 input, 30,000 cache read, 1,000 1h cache write, 40 output
    assert a["anthropic_cost_usd"] == pytest.approx((5 * 2 + 30_000 * .10 + 1_000 * 4 + 40 * 10) / 1e6)
    assert b["anthropic_cost_usd"] == pytest.approx((5 * 4 + 30_000 * .20 + 1_000 * 8 + 40 * 20) / 1e6)


async def test_a_refused_sonnet_call_is_answered_by_opus(tmp_path, moderate):
    err = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}).encode()
    up = Upstream(responses=[(400, err)])
    app = _app(tmp_path, up, tiers=ps.TIERS_CONVERSATION, policy_overrides={"agent_types": RULE})
    assert (await _post(app, _sub("Explore"))).status_code == 200
    assert [json.loads(q.content)["model"] for q in up.requests] == [SONNET, OPUS]


async def test_the_agent_id_header_is_recorded_as_a_flag_only(tmp_path, moderate):
    up = Upstream()
    app = _app(tmp_path, up, tiers=ps.TIERS_CONVERSATION, policy_overrides={"agent_types": RULE})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787") as c:
        r = await c.post("/v1/messages", content=json.dumps(dict(_first(), model=OPUS)),
                         headers={"content-type": "application/json", "x-claude-code-agent-id": "a123secret"})
    assert r.status_code == 200
    row = _rows(tmp_path)[-1]
    assert (row["agent_thread"], row["tier_reason"]) == (True, "agent_kept") and "a123secret" not in json.dumps(row)


# ── the existing tier rules on the 5.6 ids (bundled policy) ──────────────────

@pytest.mark.parametrize("complexity,served", [("simple", SONNET), ("moderate", SONNET), ("complex", OPUS)])
async def test_an_opus_5_6_turn_follows_the_bundled_tier_rules(tmp_path, monkeypatch, complexity, served):
    async def choose(text, pinned, *, anthropic=False):
        return {"task_type": "query", "complexity": complexity, "chain_head": [], "model": None}
    monkeypatch.setattr(pb, "tier_classify", choose)
    up = Upstream()
    app = _app(tmp_path, up, tiers=ps.TIERS_CONVERSATION)
    body = dict(_req("claude-opus-5-6"), messages=[{"role": "user", "content": "what is a mutex?"}])
    assert (await _post(app, body)).status_code == 200
    row = _rows(tmp_path)[-1]
    assert json.loads(up.requests[0].content)["model"] == row["served_model"] == served
    assert row["tier_reason"] != "unknown_model" and row["anthropic_cost_usd"] > 0
