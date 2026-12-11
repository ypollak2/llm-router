"""Scout validator (PREREG-v4 R5): deterministic finish-or-discard checks on grounding entries and test reports."""

from __future__ import annotations

from pathlib import Path

import pytest

from llm_router.scout import validate as v


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("def total(x):\n    return x * 2\n\n# end\n")
    (tmp_path / "outside.txt").write_text("secret\n")
    wd = tmp_path / "wd"
    wd.mkdir()
    (wd / "pkg").mkdir()
    (wd / "pkg" / "mod.py").write_text("def total(x):\n    return x * 2\n\n# end\n")
    return wd


def _paths(text: str, root: Path) -> v.Verdict:
    p = v.parse(text, "locate")
    return v.validate_paths(p.answer, p.entries, root)


def test_good_entry_is_valid_and_rendered_in_the_frozen_format(root):
    out = _paths("ANSWER: total doubles.\nGROUNDING:\npkg/mod.py:2:     return x * 2\n", root)
    assert out.valid, out.reason
    assert out.text == "total doubles.\n\nGROUNDING:\npkg/mod.py:2:     return x * 2"


def test_whitespace_normalised_quote_and_bullets_and_absolute_path_are_accepted(root):
    text = f"Answer\nGROUNDING:\n- {root}/pkg/mod.py:1: def   total(x):\n* pkg/mod.py:3: \n"
    out = _paths(text, root)
    assert out.valid, out.reason
    assert "pkg/mod.py:1: def total(x):" in out.text and "pkg/mod.py:3: " in out.text


@pytest.mark.parametrize("entry, reason", [
    ("../outside.txt:1: secret", "path not in workdir"),
    ("/etc/hosts:1: x", "path not in workdir"),
    ("pkg/missing.py:1: x", "no such file"),
    ("pkg/mod.py:0: def total(x):", "line 0 does not exist"),
    ("pkg/mod.py:99: def total(x):", "line 99 does not exist"),
    ("pkg/mod.py:2:     return x * 3", "quote mismatch"),
])
def test_bad_entries_fail_with_the_exact_failure_text(root, entry, reason):
    out = _paths(f"a\nGROUNDING:\npkg/mod.py:1: def total(x):\n{entry}\n", root)
    assert not out.valid and reason in out.reason
    assert out.text.startswith("SCOUT FAILED (") and out.text.endswith("). Do this sub-task yourself.")


def test_no_grounding_entries_is_invalid(root):
    for text in ("just prose", "ANSWER: x\nGROUNDING:\n(nothing)\n", ""):
        out = _paths(text, root)
        assert not out.valid and out.text == "SCOUT FAILED (no grounding entries). Do this sub-task yourself."


def test_cap_drops_trailing_entries_and_stays_within_2000_tokens(root):
    big = root / "big.py"
    big.write_text("".join(f"line_{i} = {'x' * 60}\n" for i in range(1, 401)))
    text = "ok\nGROUNDING:\n" + "".join(f"big.py:{i}: line_{i} = {'x' * 60}\n" for i in range(1, 401))
    out = _paths(text, root)
    assert out.valid
    assert v.est_tokens(out.text) <= v.MAX_TOKENS
    assert "more entries not shown" in out.text


OUT = """test_a (t.T) ... ok
test_b (t.T) ... FAIL
test_c (t.T) ... ERROR

======================================================================
ERROR: test_c (t.T)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "t.py", line 9, in test_c
ValueError: bad line: '# x'

======================================================================
FAIL: test_b (t.T)
----------------------------------------------------------------------
AssertionError: 1 != 2

FAILED (failures=1, errors=1)
"""


def _tests(report: str, rc: int = 1) -> v.Verdict:
    return v.validate_tests(v.parse(report, "run_tests"), rc, OUT)


GOOD = ("ANSWER: two fail\nGROUNDING:\nexit_code: 1\nfailing: FAIL: test_b (t.T)\nfailing: test_c (t.T)\n"
        "error: AssertionError: 1 != 2\n")


def test_run_tests_good_report_is_valid():
    out = _tests(GOOD)
    assert out.valid, out.reason
    assert out.text.splitlines()[2:] == ["GROUNDING:", "exit_code: 1", "failing: FAIL: test_b (t.T)",
                                         "failing: test_c (t.T)", "error: AssertionError: 1 != 2"]


def test_run_tests_wrong_exit_code_is_invalid():
    out = _tests(GOOD.replace("exit_code: 1", "exit_code: 0"))
    assert not out.valid and out.reason == "wrong exit code: reported 0, real 1"
    assert out.text == "SCOUT FAILED (wrong exit code: reported 0, real 1). Do this sub-task yourself."


def test_run_tests_missing_exit_code_is_invalid():
    assert _tests(GOOD.replace("exit_code: 1\n", "")).reason == "no exit_code reported"


def test_run_tests_missing_failing_id_is_invalid():
    out = _tests(GOOD.replace("failing: test_c (t.T)\n", ""))
    assert not out.valid and out.reason.startswith("failing test missing from report: test_c (t.T)")


def test_run_tests_invented_failing_id_is_invalid():
    out = _tests(GOOD + "failing: test_zzz (t.T)\n")
    assert not out.valid and "reported test id not in real output" in out.reason


def test_run_tests_invented_error_line_is_invalid():
    out = _tests(GOOD + "error: KeyError: nope\n")
    assert not out.valid and "reported error line not in real output" in out.reason


def test_failing_ids_cover_unittest_tap_and_pytest():
    tap = "TAP version 13\n# Subtest: x\n    not ok 1 - rejects zero\nnot ok 2 - tests/a.test.js\nok 3 - fine\n"
    assert v.failing_ids(OUT) == ["test_c (t.T)", "test_b (t.T)"]
    assert v.failing_ids(tap) == ["rejects zero", "tests/a.test.js"]
    assert v.failing_ids("FAILED tests/test_x.py::test_y - assert 1\n") == ["tests/test_x.py::test_y"]
    assert v.core_id("not ok 4 - rejects zero") == "rejects zero"
    assert v.core_id("ERROR: test_c (t.T)") == "test_c (t.T)"
