"""Scout ORACLE arm on a real S1 fixture copied under /tmp (skipped where the S1 bank is not on disk)."""

from __future__ import annotations

import json
import shutil
import stat
import tempfile
from pathlib import Path

import pytest

from llm_router.scout import validate as v
from llm_router.scout.server import Config, Scout

TASKS = Path("/Users/yaliandrona/llm-router-audits/condense-2026-12-11/evidence/r3/tasks.json")
TASK_ID = "s1-l01-bugfix-invkit"
TEST_CMD = "/usr/bin/python3 -B -m unittest discover -s tests -v"   # evidence/r3/bin/visible_tests.py rule for tests/test*.py

pytestmark = pytest.mark.skipif(not TASKS.is_file(), reason="R3 tasks.json not on this machine")


@pytest.fixture
def task() -> dict:
    t = next(x for x in json.loads(TASKS.read_text())["tasks"] if x["id"] == TASK_ID)
    if not Path(t["fixture_path"]).is_dir():
        pytest.skip("S1 fixture not on this machine")
    return t


@pytest.fixture
def scout(task, tmp_path):
    base = Path(tempfile.mkdtemp(prefix="scout-oracle-", dir="/tmp"))
    wd = base / "w"
    shutil.copytree(task["fixture_path"], wd, symlinks=True)
    for p in [wd, *wd.rglob("*")]:
        p.chmod(p.stat().st_mode | stat.S_IWUSR)
    log = tmp_path / "scout.jsonl"
    yield Scout(Config(arm="oracle", workdir=wd.resolve(), task_id=TASK_ID, tasks_json=str(TASKS),
                       test_cmd=TEST_CMD, log_path=str(log))), log
    shutil.rmtree(base, ignore_errors=True)


def test_oracle_run_tests_is_the_real_run(scout, task):
    s, log = scout
    out = s.call("run_tests", "run the visible tests")
    assert not out.startswith("SCOUT FAILED"), out
    lines = out.splitlines()
    assert "exit_code: 1" in lines
    reported = {ln.removeprefix("failing: ") for ln in lines if ln.startswith("failing: ")}
    expected = {v.core_id(i) for i in task["oracle_hint"]["failing_visible_tests_on_unmodified"]}
    assert reported == expected and len(expected) == 6
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["valid"] is True and row["arm"] == "oracle" and row["kind"] == "run_tests"
    assert row["delegate"]["tokens_in"] == 0 and row["result_tokens_est"] <= v.MAX_TOKENS


def test_oracle_locate_gives_hint_ranges_with_current_lines_and_matches(scout):
    s, _ = scout
    out = s.call("locate", "where is the `discount` applied?")
    assert not out.startswith("SCOUT FAILED"), out
    assert "invkit/pricing.py:5-11" in out
    assert "invkit/pricing.py:8:     if qty > 10:" in out
    assert v.est_tokens(out) <= v.MAX_TOKENS
    # new files of the reference fix (0-0 ranges) are not cited
    assert "reorder_" not in out.split("GROUNDING:")[1]


def test_oracle_search_and_list_usages_cap_matches_at_40(scout):
    s, _ = scout
    out = s.call("search", "`def `")
    body = out.split("GROUNDING:\n", 1)[1].splitlines()
    assert 1 <= len(body) <= 40 + 30  # <= 40 matches plus the hint lines
    usages = s.call("list_usages", "where is parse_line used?")
    assert "invkit/parse.py:26:         items.append(parse_line(line))" in usages


def test_oracle_read_summarize_is_verbatim_with_numbers(scout):
    s, _ = scout
    out = s.call("read_summarize", "what does this do", ["invkit/pricing.py:4-10"])
    assert out.splitlines()[0] == "Verbatim lines (numbered): invkit/pricing.py:4-10."
    src = (s.cfg.workdir / "invkit/pricing.py").read_text().split("\n")
    body = out.split("GROUNDING:\n", 1)[1].splitlines()
    assert body == [f"invkit/pricing.py:{i}: {src[i - 1].rstrip()}" for i in range(4, 11)]


def test_oracle_refuses_paths_outside_the_workdir(scout):
    s, _ = scout
    out = s.call("read_summarize", "x", ["../../etc/hosts"])
    assert out.startswith("SCOUT FAILED (path not in workdir")
    assert s.call("bogus", "x").startswith("SCOUT FAILED (unknown kind 'bogus'")
