"""Q6 (2026-12-13): with LLM_ROUTER_LOCAL_TEXT_JOBS unset, ``llm_text_job`` is listed only when a passed
local-check lane is usable now, not when a lane is merely switched on.

Audit evidence: a pass invalidated by a model re-pull (digest changed) kept the tool listed, and every call
fell back. Tmp LLM_ROUTER_HOME with fake ``local_routing.json``, ``local_eligibility.json`` and
``discovery.json``; the router's ctx/think settings are fixed. No Ollama, no network, no model call.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from llm_router import eligibility_routing as er
from llm_router.local_check import routing as lr
from llm_router.resolver import eligibility_store as store
from llm_router.tools import text as T
from tests.test_lc8_routing import BARE, CTX, DIGEST, FAIL70, JOB, PASS70, PROV

FLAG = "LLM_ROUTER_LOCAL_TEXT_JOBS"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_ROUTER_IGNORE_ELIGIBILITY", raising=False)
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(er, "_route_time_ctx", lambda m: CTX)
    monkeypatch.setattr(er, "_route_time_think", lambda: False)
    er.reset_cache()
    yield tmp_path
    er.reset_cache()


def model_cache(home, digest: str = DIGEST) -> None:
    """The discovery cache the inventory reads: the installed model and its current digest."""
    data = {"cached_at": time.time(), "models": {f"ollama/{BARE}": {"digest": digest}}}
    (home / "discovery.json").write_text(json.dumps(data), encoding="utf-8")


def pass_record(home, result=PASS70) -> None:
    store.record_local_check(BARE, {JOB: result}, PROV, path=home / "local_eligibility.json")


def lane_on() -> None:
    lr.enable(BARE, JOB, "local_check")


def listed() -> bool:
    names: list[str] = []
    mcp = SimpleNamespace(tool=lambda: (lambda fn: names.append(fn.__name__) or fn))
    T.register(mcp)
    return "llm_text_job" in names


def test_passed_lane_with_matching_digest_is_listed(home):
    model_cache(home)
    pass_record(home)
    lane_on()
    assert listed() is True


def test_changed_digest_after_a_repull_is_not_listed(home):
    model_cache(home, digest="sha256:" + "c" * 16)
    pass_record(home)
    lane_on()
    assert listed() is False


def test_failed_grade_is_not_listed(home):
    model_cache(home)
    pass_record(home, result=FAIL70)
    lane_on()
    assert listed() is False


def test_lane_on_but_no_pass_is_not_listed(home):
    model_cache(home)
    lane_on()
    assert listed() is False


@pytest.mark.parametrize("value", ["0", "off", "disable"])
def test_flag_off_or_unrecognised_hides_a_passed_lane(home, monkeypatch, value):
    model_cache(home)
    pass_record(home)
    lane_on()
    monkeypatch.setenv(FLAG, value)
    assert listed() is False


def test_flag_one_lists_with_no_pass(home, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    assert listed() is True
