"""run_tests validator: a delegate line ``error: none`` means "no error lines", not a quoted error line (R5 analysis
bug 4: 4 of 9 QW run_tests calls were rejected for it at n=72). No model is called."""

from __future__ import annotations

from llm_router.scout.validate import parse, validate_tests


def test_run_tests_report_with_error_none_is_valid():
    out = "Ran 2 tests in 0.001s\n\nOK\n"
    p = parse("ANSWER: all pass\nGROUNDING:\nexit_code: 0\nfailing: none\nerror: none\n", "run_tests")
    assert p.errors == [] and p.failing == []
    assert validate_tests(p, 0, out).valid


def test_run_tests_report_with_a_made_up_error_line_is_still_invalid():
    p = parse("GROUNDING:\nexit_code: 0\nerror: KeyError: 'x'\n", "run_tests")
    v = validate_tests(p, 0, "OK\n")
    assert not v.valid and "reported error line not in real output" in v.reason
