"""PREREG-v4.1 scout changes: ORACLE without oracle_hint (item 1), seeded injected failures (item 2), the ORACLE-DELAY
sleep (item 4) and the env config that carries them. No model is called."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from llm_router.scout import oracle
from llm_router.scout import server as srv
from llm_router.scout.server import Config, Scout, inject_draw, injected


@pytest.fixture
def wd(tmp_path: Path) -> Path:
    w = tmp_path / "w"
    (w / "pkg").mkdir(parents=True)
    (w / "pkg" / "ledger.py").write_text("def apply_fee(amount):\n    return amount * FEE_RATE\n\nFEE_RATE = 2\n")
    (w / "pkg" / "report.py").write_text("from pkg.ledger import apply_fee\n\nprint(apply_fee(3))\n")
    (w / "secret_hint.json").write_text('{"oracle_hint": "pkg/ledger.py:2"}')
    return w.resolve()


def _rows(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text().splitlines()]


# ----------------------------------------------------------------------------------------------- item 1: no hint

def test_identifier_terms_follow_the_v41_rule():
    assert oracle.identifier_terms("Where is apply_fee implemented and how is FEE_RATE used?") == ["apply_fee",
                                                                                                    "FEE_RATE"]
    assert oracle.identifier_terms("where is it") == []
    assert oracle.identifier_terms("x1 ab _ab a_b") == ["_ab", "a_b"]   # >= 3 chars


def test_literal_terms_prefer_quoted_spans_then_a_single_token():
    assert oracle.literal_terms("find `apply_fee(` calls") == ["apply_fee("]
    assert oracle.literal_terms("apply_fee()") == ["apply_fee"]
    assert oracle.literal_terms("where is apply_fee used") == ["apply_fee"]


def test_oracle_answer_has_no_hint_parameter_and_reads_no_task_file(wd, tmp_path, monkeypatch):
    import inspect

    assert "hint" not in inspect.signature(oracle.answer).parameters
    assert not hasattr(oracle, "load_hint") and not hasattr(oracle, "hint_entries")
    monkeypatch.setenv("LLM_ROUTER_SCOUT", "on")
    monkeypatch.setenv("SCOUT_ARM", "oracle")
    monkeypatch.setenv("SCOUT_WORKDIR", str(wd))
    monkeypatch.setenv("SCOUT_TASKS_JSON", str(tmp_path / "tasks.json"))   # ignored: there is no field for it
    cfg = Config.from_env()
    assert not hasattr(cfg, "tasks_json")
    opened = []
    real_open = open

    def spy(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", spy)
    Scout(cfg).call("locate", "where is apply_fee?")
    assert not [p for p in opened if "tasks" in p or "hint" in p]


def test_oracle_locate_cites_only_literal_case_sensitive_matches(wd):
    out = Scout(Config(arm="oracle", workdir=wd)).call("locate", "Where is apply_fee defined?")
    assert out.splitlines()[0] == "Text matches for 'apply_fee': 3 shown."
    assert out.split("GROUNDING:\n")[1].splitlines() == [
        "pkg/ledger.py:1: def apply_fee(amount):",
        "pkg/report.py:1: from pkg.ledger import apply_fee",
        "pkg/report.py:3: print(apply_fee(3))"]
    # case-sensitive (ripgrep default): APPLY_FEE matches nothing -> the validator discards the empty answer
    miss = Scout(Config(arm="oracle", workdir=wd)).call("locate", "where is APPLY_FEE?")
    assert miss.startswith("SCOUT FAILED (")


def test_oracle_search_caps_at_40_and_question_without_terms_fails(wd):
    (wd / "big.txt").write_text("".join(f"needle {i}\n" for i in range(100)))
    out = Scout(Config(arm="oracle", workdir=wd)).call("search", "`needle`")
    assert out.splitlines()[0] == "Text matches for 'needle': 40 shown of 100."
    assert len([ln for ln in out.split("GROUNDING:\n")[1].splitlines() if ln.startswith("big.txt:")]) == 40
    assert Scout(Config(arm="oracle", workdir=wd)).call("locate", "where is it?") == (
        "SCOUT FAILED (no search terms in the question). Do this sub-task yourself.")


# ----------------------------------------------------------------------------------------------- item 2: injection

def test_injection_draw_is_deterministic_and_seeded_by_run_id_and_call_index():
    a = [inject_draw("run-A", i) for i in range(50)]
    assert a == [inject_draw("run-A", i) for i in range(50)]
    assert a != [inject_draw("run-B", i) for i in range(50)]
    assert all(0.0 <= x < 1.0 for x in a)
    assert not any(injected("run-A", i, 1.0) for i in range(200))
    assert all(injected("run-A", i, 0.0) for i in range(200))
    share = sum(injected("run-A", i, 0.5) for i in range(2000)) / 2000
    assert 0.45 < share < 0.55


def test_p50_scout_injects_the_same_calls_on_a_replay_and_logs_them(wd, tmp_path):
    def session(log):
        s = Scout(Config(arm="oracle", workdir=wd, log_path=str(log), run_id="r5-run-1", inject_p=0.5))
        return [s.call("locate", "where is apply_fee?") for _ in range(12)]

    l1, l2 = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    out1, out2 = session(l1), session(l2)
    assert out1 == out2
    exp = [injected("r5-run-1", i, 0.5) for i in range(12)]
    assert [o == "SCOUT FAILED (injected). Do this sub-task yourself." for o in out1] == exp
    assert 0 < sum(exp) < 12
    rows = _rows(l1)
    assert [r["call_index"] for r in rows] == list(range(12))
    assert [r["injected"] for r in rows] == exp
    assert all(r["reason"] == "injected" and not r["valid"] for r in rows if r["injected"])
    assert all(r["valid"] and r["inject_p"] == 0.5 and r["run_id"] == "r5-run-1" for r in rows if not r["injected"])


def test_p0_fails_every_call_but_a_real_failure_is_not_marked_injected(wd, tmp_path):
    log = tmp_path / "l.jsonl"
    s = Scout(Config(arm="oracle", workdir=wd, log_path=str(log), run_id="x", inject_p=0.0))
    assert s.call("run_tests", "run") == "SCOUT FAILED (injected). Do this sub-task yourself."
    s1 = Scout(Config(arm="oracle", workdir=wd, log_path=str(log), run_id="x", inject_p=1.0))
    assert s1.call("run_tests", "run").startswith("SCOUT FAILED (no test command")
    rows = _rows(log)
    assert [(r["injected"], r["valid"]) for r in rows] == [(True, False), (False, False)]


# ----------------------------------------------------------------------------------------------- item 4: delay

def test_delay_sleeps_before_each_result_and_logs_work_and_delay(wd, tmp_path):
    log = tmp_path / "l.jsonl"
    s = Scout(Config(arm="oracle", workdir=wd, log_path=str(log), delay_s=0.4))
    t0 = time.monotonic()
    out = s.call("locate", "where is apply_fee?")
    assert time.monotonic() - t0 >= 0.4 and not out.startswith("SCOUT FAILED")
    r = _rows(log)[0]
    assert r["delay_s"] == 0.4 and r["dur_s"] >= 0.4 and r["work_s"] < r["dur_s"]


# ----------------------------------------------------------------------------------------------- env config

@pytest.mark.parametrize("env, why", [
    ({"SCOUT_INJECT_P": "1.5"}, "SCOUT_INJECT_P must be in [0, 1]"),
    ({"SCOUT_INJECT_P": "abc"}, "must be numbers"),
    ({"SCOUT_INJECT_P": "0.5"}, "needs SCOUT_RUN_ID"),
    ({"SCOUT_DELAY_S": "-1"}, "SCOUT_DELAY_S >= 0"),
])
def test_config_rejects_bad_injection_settings(wd, monkeypatch, env, why):
    monkeypatch.setenv("LLM_ROUTER_SCOUT", "on")
    monkeypatch.setenv("SCOUT_ARM", "oracle")
    monkeypatch.setenv("SCOUT_WORKDIR", str(wd))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(srv.ConfigError, match=why.replace("[", r"\[").replace("]", r"\]")):
        Config.from_env()


def test_codex_end_requires_the_broker_queue(wd, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_SCOUT", "on")
    monkeypatch.setenv("SCOUT_ARM", "codex-end")
    monkeypatch.setenv("SCOUT_WORKDIR", str(wd))
    monkeypatch.delenv("SCOUT_CX_QUEUE", raising=False)
    with pytest.raises(srv.ConfigError, match="SCOUT_CX_QUEUE"):
        Config.from_env()
    monkeypatch.setenv("SCOUT_CX_QUEUE", str(wd))
    monkeypatch.setenv("SCOUT_RUN_ID", "r")
    monkeypatch.setenv("SCOUT_INJECT_P", "0.5")
    cfg = Config.from_env()
    assert (cfg.cx_queue, cfg.run_id, cfg.inject_p, cfg.delay_s) == (str(wd), "r", 0.5, 0.0)
