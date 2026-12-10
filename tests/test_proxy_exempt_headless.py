"""SAVEFIX-A2: a sub-agent thread of a headless session (``claude -p`` / Agent SDK, session kind ``headless``)
is not served locally by default, whatever ``LLM_ROUTER_LOCAL_EXEMPT`` says. ``LLM_ROUTER_LOCAL_EXEMPT_HEADLESS=off``
is the opt-out. Main threads, organic, harness and overridden sessions are unchanged. No Ollama, no network.
"""

from __future__ import annotations

import pytest

from llm_router import session_kind
from llm_router.proxy import local_mode
from tests.test_proxy_local_exempt_policy import _body  # noqa: F401
from tests.test_proxy_local_with_tiers import (  # noqa: F401  (autouse fixtures and helpers)
    SID, SUBAGENT_SYSTEM, Rig, _moderate, clean_overrides, opus, turn_body, write_overrides,
)

ENV = local_mode.EXEMPT_POLICY_ENV
HEADLESS_ENV = "LLM_ROUTER_LOCAL_EXEMPT_HEADLESS"
DETAIL = "headless_session"
LIVE = "main,coordinator"   # the value the live launchd plist sets


@pytest.fixture
def overrides(clean_overrides):  # noqa: F811
    return clean_overrides


@pytest.fixture(autouse=True)
def _fresh_tags(monkeypatch):
    monkeypatch.setattr(session_kind, "_FOUND", {})
    monkeypatch.delenv(HEADLESS_ENV, raising=False)
    monkeypatch.delenv(ENV, raising=False)


def _tag(sid, *, entrypoint="sdk-cli", cwd="/Users/someone/Projects/app", forced=None):
    env = {"CLAUDE_CODE_ENTRYPOINT": entrypoint}
    if forced:
        env["LLM_ROUTER_SESSION_KIND"] = forced
    return session_kind.tag_session(sid, cwd, env=env)


def _restricted_main():
    """A ``claude -p --tools Read,Edit`` main thread: no Agent launcher, no sub-agent marker."""
    return opus(turn_body(["look into the failing test"]))


def test_tags_are_what_the_tests_assume():
    assert _tag("h1") == "headless"
    assert _tag("o1", entrypoint="cli") == "organic"
    assert _tag("t1", cwd="/private/tmp/bench") == "harness"
    assert _tag("f1", forced="organic") == "organic"   # REALWORK smoke: LLM_ROUTER_SESSION_KIND=organic claude -p


@pytest.mark.parametrize("policy", [LIVE, "main", "coordinator", "coordinator_main", "none"])
def test_a_headless_sub_agent_is_refused_by_default(monkeypatch, overrides, policy):
    monkeypatch.setenv(ENV, policy)
    _tag(SID)
    assert local_mode.exempt_reason(_body("subagent"), SID) == (DETAIL, None)


def test_with_the_subagent_token_the_old_detail_is_kept(monkeypatch, overrides):
    _tag(SID)
    assert local_mode.exempt_reason(_body("subagent"), SID)[0] == "subagent_thread"   # default policy
    monkeypatch.setenv(ENV, "main,subagent")
    assert local_mode.exempt_reason(_body("subagent"), SID)[0] == "subagent_thread"


@pytest.mark.parametrize("raw", ["off", "OFF", " false ", "0", "no"])
def test_the_opt_out_serves_it_locally_again(monkeypatch, overrides, raw):
    monkeypatch.setenv(ENV, LIVE)
    monkeypatch.setenv(HEADLESS_ENV, raw)
    _tag(SID)
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


@pytest.mark.parametrize("raw", [None, "", "on", "1", "true", "yes", "bogus"])
def test_any_other_value_keeps_it_on(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv(HEADLESS_ENV, raw)
    assert local_mode.headless_exempt() is True


def test_the_flag_is_read_per_call(monkeypatch):
    monkeypatch.setenv(HEADLESS_ENV, "off")
    assert local_mode.headless_exempt() is False
    monkeypatch.setenv(HEADLESS_ENV, "on")
    assert local_mode.headless_exempt() is True


@pytest.mark.parametrize("policy", ["main", "none"])
def test_a_harness_override_is_not_caught(monkeypatch, overrides, policy):
    """An experiment lists its headless sessions as ``harness`` to run their sub-agents local on purpose."""
    monkeypatch.setenv(ENV, policy)
    _tag(SID)
    write_overrides({SID: {"kind": "harness", "reason": "experiment"}})
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


def test_a_harness_override_under_the_live_policy_is_unchanged(monkeypatch, overrides):
    """Under ``coordinator`` any non-organic override was already exempt; that does not change."""
    monkeypatch.setenv(ENV, LIVE)
    _tag(SID)
    write_overrides({SID: {"kind": "harness", "reason": "experiment"}})
    assert local_mode.exempt_reason(_body("subagent"), SID)[0] == "coordinator_session"


@pytest.mark.parametrize("policy", [LIVE, "main", "none"])
def test_an_organic_override_of_a_headless_session_is_not_caught(monkeypatch, overrides, policy):
    monkeypatch.setenv(ENV, policy)
    _tag(SID)
    write_overrides({SID: {"kind": "organic", "reason": "owner"}})
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


@pytest.mark.parametrize("policy", [LIVE, "main", "none"])
def test_a_claude_p_session_forced_organic_is_not_caught(monkeypatch, overrides, policy):
    """The REALWORK smoke ran ``LLM_ROUTER_SESSION_KIND=organic claude -p``: its tag is organic."""
    monkeypatch.setenv(ENV, policy)
    _tag(SID, forced="organic")
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


@pytest.mark.parametrize("policy", [LIVE, "main", "none"])
@pytest.mark.parametrize("kind", ["organic", "harness", "untagged"])
def test_other_sessions_sub_agents_are_unchanged(monkeypatch, overrides, policy, kind):
    monkeypatch.setenv(ENV, policy)
    if kind == "organic":
        _tag(SID, entrypoint="cli")
    elif kind == "harness":
        _tag(SID, cwd="/private/tmp/bench")
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


@pytest.mark.parametrize("policy", ["coordinator", "none"])
@pytest.mark.parametrize("main", ["launcher", "tool_restricted"])
def test_a_headless_main_thread_is_unchanged(monkeypatch, overrides, policy, main):
    monkeypatch.setenv(ENV, policy)
    _tag(SID)
    body = _body("organic") if main == "launcher" else _restricted_main()
    assert local_mode.exempt_reason(body, SID) == (None, None)


def test_a_headless_main_thread_under_the_live_policy_keeps_its_detail(monkeypatch, overrides):
    monkeypatch.setenv(ENV, LIVE)
    _tag(SID)
    assert local_mode.exempt_reason(_body("organic"), SID)[0] == "exempt_main_thread"
    assert local_mode.exempt_reason(_restricted_main(), SID)[0] == "exempt_main_thread"


def test_a_lookup_error_does_not_refuse(monkeypatch, overrides):
    monkeypatch.setenv(ENV, "none")

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(session_kind, "kind_of", boom)
    assert local_mode.exempt_reason(_body("subagent"), SID) == (None, None)


def test_the_refusal_reaches_the_ledger(tmp_path, monkeypatch, overrides):
    monkeypatch.setenv(ENV, LIVE)
    _tag(SID)
    body = opus(turn_body(["look into the failing test"]))
    body["system"] = list(body["system"]) + SUBAGENT_SYSTEM
    rig = Rig(tmp_path)
    rig.post(body)
    (row,) = rig.rows()
    assert rig.backend.calls == [] and len(rig.up.requests) == 1
    assert row["reason"] == "exempt_session" and row["local_mode"]["detail"] == DETAIL
    assert row["session_kind"] == "headless" and row["egress"] is True


def test_the_opt_out_serves_it_through_the_proxy(tmp_path, monkeypatch, overrides):
    monkeypatch.setenv(ENV, LIVE)
    monkeypatch.setenv(HEADLESS_ENV, "off")
    _tag(SID)
    body = opus(turn_body(["look into the failing test"]))
    body["system"] = list(body["system"]) + SUBAGENT_SYSTEM
    rig = Rig(tmp_path)
    rig.post(body)
    (row,) = rig.rows()
    assert row["decision"] == "served" and len(rig.backend.calls) == 1


def test_the_banner_names_the_flag(monkeypatch, tmp_path):
    text = "\n".join(local_mode.banner_lines(model="m", num_ctx=4096, kill_path=tmp_path / "k", killed=False))
    assert HEADLESS_ENV + "): on" in text
    monkeypatch.setenv(HEADLESS_ENV, "off")
    text = "\n".join(local_mode.banner_lines(model="m", num_ctx=4096, kill_path=tmp_path / "k", killed=False))
    assert HEADLESS_ENV + "): off" in text
