"""`llm-router routing-report` — count what actually happened, once per prompt.

This exists because the ad-hoc greps used to measure routing were wrong twice, in
opposite directions, and both times the wrong number was reported as fact.

  * `grep -E "^(FAILED|ERROR)"` silently matched nothing once pytest colourised its
    output, so a real test failure read as a green suite.
  * counting `OUTPUT COMPLETE` as "prompts" undercounted the denominator, because a
    DIRECT SUCCESS invocation never emits one — it answers and stops. Success and
    prompts were disjoint sets, which is how a report claimed 34 successes out of
    33 prompts.

The fix is structural rather than a better regex: parse the log into one record per
invocation and give each exactly one outcome. A count that cannot exceed its own
denominator is a count that cannot produce that headline again.

Excluded from the denominator: invocations with no session id (the test suite runs
the hook, and 227 such rows once polluted a production log) and `session_id=unknown`
(the hook ran but could not resolve a session, so it is not a user prompt either).
"""
from __future__ import annotations

import pytest

from llm_router.routing_report import Outcome, parse_log, summarise


def _log(*lines: str) -> list[str]:
    return [ln + "\n" for ln in lines]


REAL = _log(
    "[2026-09-10 20:15:00] [INVOCATION START] ID=1.0",
    "[2026-09-10 20:15:00] [INVOCATION 1.0] prompt_len=12 session_id=da8c385a",
    "[2026-09-10 20:15:00] [INVOCATION 1.0] DIRECT: zone=green chain=['ollama/x']",
    "[2026-09-10 20:15:06] [INVOCATION 1.0] DIRECT SUCCESS: model=ollama/x latency=6294ms",
)


def test_a_direct_success_counts_as_one_prompt_and_one_success():
    """The bug that produced 34 successes from 33 prompts.

    A successful DIRECT invocation answers and stops, so it never reaches
    OUTPUT COMPLETE. Counting that line as "a prompt" made success and prompts
    disjoint.
    """
    days = summarise(parse_log(REAL))
    d = days["2026-09-10"]
    assert d["prompts"] == 1
    assert d["success"] == 1


def test_every_outcome_sums_to_the_prompt_count():
    """The structural guarantee: one invocation, one outcome."""
    lines = REAL + _log(
        "[2026-09-10 20:16:00] [INVOCATION START] ID=2.0",
        "[2026-09-10 20:16:00] [INVOCATION 2.0] prompt_len=9 session_id=da8c385a",
        "[2026-09-10 20:16:00] [INVOCATION 2.0] DIRECT SKIP: context-dependent prompt",
        "[2026-09-10 20:16:00] [INVOCATION 2.0] OUTPUT COMPLETE",
        "[2026-09-10 20:17:00] [INVOCATION START] ID=3.0",
        "[2026-09-10 20:17:00] [INVOCATION 3.0] prompt_len=9 session_id=da8c385a",
        "[2026-09-10 20:17:04] [INVOCATION 3.0] DIRECT FAILED: falling through to Claude",
        "[2026-09-10 20:17:04] [INVOCATION 3.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["prompts"] == 3
    assert d["success"] + d["failed"] + d["skipped"] + d["other"] == d["prompts"]


def test_test_suite_invocations_are_excluded():
    """227 rows with an empty session id once polluted the production log."""
    lines = REAL + _log(
        "[2026-09-10 20:18:00] [INVOCATION START] ID=4.0",
        "[2026-09-10 20:18:00] [INVOCATION 4.0] prompt_len=5 session_id=",
        "[2026-09-10 20:18:00] [INVOCATION 4.0] DIRECT SUCCESS: model=ollama/fake-model",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["prompts"] == 1, "a test-suite invocation was counted as a user prompt"


def test_unknown_sessions_are_excluded():
    """The hook ran but could not resolve a session — not a user prompt either."""
    lines = REAL + _log(
        "[2026-09-10 20:19:00] [INVOCATION START] ID=5.0",
        "[2026-09-10 20:19:00] [INVOCATION 5.0] prompt_len=7 session_id=unknown",
        "[2026-09-10 20:19:00] [INVOCATION 5.0] DIRECT SUCCESS: model=ollama/x",
    )
    assert summarise(parse_log(lines))["2026-09-10"]["prompts"] == 1


def test_rescues_are_reported_but_are_not_outcomes():
    """A rescue changes WHY something routed, not whether it did. Counting it as an
    outcome would double-count the invocation it belongs to."""
    lines = _log(
        "[2026-09-10 21:00:00] [INVOCATION START] ID=9.0",
        "[2026-09-10 21:00:00] [INVOCATION 9.0] prompt_len=30 session_id=abc",
        "[2026-09-10 21:00:00] [INVOCATION 9.0] SESSION RESCUE: 900 chars of conversation",
        "[2026-09-10 21:00:05] [INVOCATION 9.0] DIRECT SUCCESS: model=ollama/x",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["prompts"] == 1
    assert d["success"] == 1
    assert d["session_rescue"] == 1
    assert d["success"] + d["failed"] + d["skipped"] + d["other"] == d["prompts"]


def test_a_rejected_draft_is_not_a_success():
    """S2-6 discards an ungrounded draft and falls through — that is not routing."""
    lines = _log(
        "[2026-09-10 22:00:00] [INVOCATION START] ID=11.0",
        "[2026-09-10 22:00:00] [INVOCATION 11.0] prompt_len=30 session_id=abc",
        "[2026-09-10 22:00:03] [INVOCATION 11.0] DRAFT REJECTED (ungrounded): cites x.py",
        "[2026-09-10 22:00:03] [INVOCATION 11.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["success"] == 0
    assert d["rejected"] == 1


def test_the_routed_rate_is_successes_over_prompts():
    lines = REAL + _log(
        "[2026-09-10 20:20:00] [INVOCATION START] ID=6.0",
        "[2026-09-10 20:20:00] [INVOCATION 6.0] prompt_len=9 session_id=abc",
        "[2026-09-10 20:20:00] [INVOCATION 6.0] DIRECT SKIP: context-dependent prompt",
        "[2026-09-10 20:20:00] [INVOCATION 6.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["rate"] == pytest.approx(0.5)


def test_days_are_reported_separately():
    lines = REAL + _log(
        "[2026-09-11 09:00:00] [INVOCATION START] ID=7.0",
        "[2026-09-11 09:00:00] [INVOCATION 7.0] prompt_len=9 session_id=abc",
        "[2026-09-11 09:00:00] [INVOCATION 7.0] DIRECT SKIP: context-dependent prompt",
        "[2026-09-11 09:00:00] [INVOCATION 7.0] OUTPUT COMPLETE",
    )
    days = summarise(parse_log(lines))
    assert set(days) == {"2026-09-10", "2026-09-11"}
    assert days["2026-09-11"]["success"] == 0


def test_an_invocation_with_no_terminal_line_is_counted_as_other():
    """A crashed or truncated invocation must still appear in the denominator,
    or the rate flatters itself by dropping the cases that went wrong."""
    lines = _log(
        "[2026-09-10 23:00:00] [INVOCATION START] ID=12.0",
        "[2026-09-10 23:00:00] [INVOCATION 12.0] prompt_len=9 session_id=abc",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["prompts"] == 1
    assert d["other"] == 1


def test_a_truncated_or_garbled_line_does_not_crash():
    assert parse_log(_log("not a log line at all", "", "[bad")) == {}


def test_outcome_is_assigned_once_even_if_lines_repeat():
    """Log lines can repeat on retry; the outcome must not."""
    lines = _log(
        "[2026-09-10 20:30:00] [INVOCATION START] ID=8.0",
        "[2026-09-10 20:30:00] [INVOCATION 8.0] prompt_len=9 session_id=abc",
        "[2026-09-10 20:30:00] [INVOCATION 8.0] DIRECT SUCCESS: model=ollama/x",
        "[2026-09-10 20:30:00] [INVOCATION 8.0] DIRECT SUCCESS: model=ollama/x",
    )
    d = summarise(parse_log(lines))["2026-09-10"]
    assert d["prompts"] == 1
    assert d["success"] == 1


def test_outcome_enum_covers_what_the_hook_emits():
    assert {o.value for o in Outcome} >= {"success", "failed", "skipped", "other"}


def test_a_produced_draft_and_a_used_draft_are_counted_separately():
    """`rate` counts drafts PRODUCED; `effective_rate` counts drafts actually
    relayed as the answer. Conflating them is how a fully-routed-looking session
    drove quota from 49% to 79%."""
    lines = _log(
        "[2026-09-12 10:00:00] [INVOCATION START] ID=20.0",
        "[2026-09-12 10:00:00] [INVOCATION 20.0] prompt_len=12 session_id=s1",
        "[2026-09-12 10:00:05] [INVOCATION 20.0] DIRECT SUCCESS: model=ollama/x",
        "[2026-09-12 10:01:00] [INVOCATION START] ID=21.0",
        "[2026-09-12 10:01:00] [INVOCATION 21.0] prompt_len=9 session_id=s1",
        "[2026-09-12 10:01:00] [INVOCATION 21.0] DRAFT UNUSED: the draft from invocation 20.0 was discarded",
        "[2026-09-12 10:01:05] [INVOCATION 21.0] DIRECT SUCCESS: model=ollama/x",
        "[2026-09-12 10:02:00] [INVOCATION START] ID=22.0",
        "[2026-09-12 10:02:00] [INVOCATION 22.0] prompt_len=9 session_id=s1",
        "[2026-09-12 10:02:00] [INVOCATION 22.0] DRAFT USED: the draft from invocation 21.0 was relayed",
        "[2026-09-12 10:02:01] [INVOCATION 22.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-12"]
    assert d["prompts"] == 3
    assert d["success"] == 2, "two drafts were produced"
    assert d["rate"] == pytest.approx(2 / 3)
    assert d["used"] == 1 and d["unused"] == 1
    assert d["use_rate"] == pytest.approx(0.5)
    assert d["effective_rate"] == pytest.approx(1 / 3), "only one draft was the answer"


def test_a_usage_verdict_is_not_an_outcome():
    """The verdict lands on the invocation AFTER the draft, so counting it as an
    outcome would give that invocation two."""
    lines = _log(
        "[2026-09-12 11:00:00] [INVOCATION START] ID=30.0",
        "[2026-09-12 11:00:00] [INVOCATION 30.0] prompt_len=9 session_id=s1",
        "[2026-09-12 11:00:00] [INVOCATION 30.0] DRAFT USED: relayed",
        "[2026-09-12 11:00:00] [INVOCATION 30.0] DIRECT SKIP: context-dependent prompt",
        "[2026-09-12 11:00:01] [INVOCATION 30.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-12"]
    assert d["prompts"] == 1
    assert d["success"] + d["failed"] + d["skipped"] + d["other"] == d["prompts"]
    assert d["used"] == 1


def test_a_day_with_no_verdicts_reports_none_not_zero():
    """"We did not measure" and "nothing was used" are different claims."""
    d = summarise(parse_log(REAL))["2026-09-10"]
    assert d["use_rate"] is None
    assert d["effective_rate"] == 0.0, "a prompt count exists, so the rate is real"


def test_a_rejected_draft_is_not_also_counted_as_unused():
    """DRAFT REJECTED and DRAFT UNUSED are different events: the first is the
    grounding check discarding a draft before Claude saw it, the second is
    Claude discarding one it did see."""
    lines = _log(
        "[2026-09-12 12:00:00] [INVOCATION START] ID=40.0",
        "[2026-09-12 12:00:00] [INVOCATION 40.0] prompt_len=9 session_id=s1",
        "[2026-09-12 12:00:03] [INVOCATION 40.0] DRAFT REJECTED (ungrounded): cites x.py",
        "[2026-09-12 12:00:03] [INVOCATION 40.0] OUTPUT COMPLETE",
    )
    d = summarise(parse_log(lines))["2026-09-12"]
    assert d["rejected"] == 1
    assert d["unused"] == 0


# ── exits the hook takes before the DIRECT gate (2026-12-03) ─────────────────
# Before these markers were terminal, every deliberate exit read as "unterminated" in
# `doctor`. Lines below are copied verbatim from a production auto-route-debug.log, except
# the lines that log had never emitted, which are copied from hooks/auto-route.py.

def _one(line: str) -> dict:
    lines = _log(
        "[2026-12-02 10:00:00] [INVOCATION START] ID=90.0",
        "[2026-12-02 10:00:00] [INVOCATION 90.0] prompt_len=389 session_id=5b0ff2da",
        f"[2026-12-02 10:00:00] [INVOCATION 90.0] {line}",
    )
    return summarise(parse_log(lines))["2026-12-02"]


@pytest.mark.parametrize("line", [
    "SYSTEM_NOTIFICATION_BYPASS — background-task notification, not a user prompt",
    "SUBAGENT_REPORT_BYPASS — a sub-agent's report, not a user prompt",
    "SELF_REFERENCE_BYPASS — llm_router-debug prompt, skipping routing",
    "CONTINUATION: bypass to host agent (strict ack)",
    "SIDECAR PREEXEC: handler=routing_distribution duration=2ms",
    "EXPLICIT_NATIVE claude",
    "CRITICAL PRESSURE: routing to Opus",
])
def test_a_deliberate_hook_exit_is_bypassed_not_unterminated(line):
    d = _one(line)
    assert (d["prompts"], d["bypassed"], d["other"]) == (1, 1, 0)
    assert d["success"] == d["failed"] == d["skipped"] == 0  # no rate or draft count moves


@pytest.mark.parametrize("line", [
    "ZERO_CLAUDE_EDIT APPLIED: model=qwen3.8-uncensored:latest files=['shopcart/catalog.py']",
    "ZERO_CLAUDE_EDIT BLOCKED: attempt 1: the edits change nothing; attempt 2: the edits change nothing",
    "ZERO_CLAUDE BLOCKED_EXTERNAL_FAILURE",
])
def test_a_zero_claude_edit_decision_is_its_own_outcome(line):
    d = _one(line)
    assert (d["prompts"], d["zero_claude"], d["other"]) == (1, 1, 0)
    assert d["success"] == d["failed"] == 0


def test_a_failed_local_edit_that_fell_through_is_a_failed_outcome():
    """PARITY-ZC-FALLTHROUGH: tried, failed, turn went to Claude with a note: not zero_claude, not other."""
    d = _one("ZERO_CLAUDE_EDIT FAILED_FALLTHROUGH: attempt 1: no edit instructions in response")
    assert (d["prompts"], d["failed"], d["zero_claude"], d["other"]) == (1, 1, 0, 0)


@pytest.mark.parametrize("line", [
    # These continue routing; when one is the LAST line, the hook really ended silently.
    "SELF_REFERENCE_BYPASS_REFUSED — llm_router-debug prompt under enterprise profile",
    "CONTINUATION: bypass disabled via env, routing instead",
    "DIRECT ERROR: boom",
    # A marker inside another line's payload must not match: exits match at line start only.
    "OKF RESCUE: context-dependent but 3 doc(s) retrieved ] SUBAGENT_REPORT_BYPASS",
    "ZERO_CLAUDE_EDIT: not edit-class — no named file, and the prompt is too long (1025 chars) "
    "to infer a target from identifiers (max 300)",
])
def test_a_line_after_which_routing_continues_is_not_an_outcome(line):
    d = _one(line)
    assert (d["prompts"], d["other"], d["bypassed"], d["zero_claude"]) == (1, 1, 0, 0)


def test_every_outcome_including_new_ones_sums_to_the_prompt_count():
    d = _one("SUBAGENT_REPORT_BYPASS — a sub-agent's report, not a user prompt")
    assert sum(d[o.value] for o in Outcome) == d["prompts"]


def test_the_bypass_markers_are_still_what_the_hook_logs():
    """Drift guard: a renamed log line would silently turn every exit back into 'other'."""
    from pathlib import Path

    from llm_router.routing_report import _EXITS

    src = Path(__file__).resolve().parents[1] / "src" / "llm_router"
    emitted = (src / "hooks" / "auto-route.py").read_text() + (src / "zero_claude_edit.py").read_text()
    for marker, _outcome in _EXITS:
        assert marker in emitted, f"{marker!r} is no longer logged by the hook"


def test_a_sidecar_error_after_preexec_leaves_the_outcome_to_the_direct_gate():
    """The sidecar line is logged before its output is written; an error falls through."""
    lines = _log(
        "[2026-12-02 10:00:00] [INVOCATION START] ID=91.0",
        "[2026-12-02 10:00:00] [INVOCATION 91.0] prompt_len=40 session_id=5b0ff2da",
        "[2026-12-02 10:00:00] [INVOCATION 91.0] SIDECAR PREEXEC: handler=git_status duration=3ms",
        "[2026-12-02 10:00:00] [INVOCATION 91.0] SIDECAR ERROR: write failed",
        "[2026-12-02 10:00:01] [INVOCATION 91.0] DIRECT SUCCESS: model=ollama/x latency=900ms",
    )
    d = summarise(parse_log(lines))["2026-12-02"]
    assert (d["success"], d["bypassed"], d["other"]) == (1, 0, 0)


def test_a_repeated_bypass_line_counts_once():
    """A line repeated on retry does not double-count, as for the DIRECT markers."""
    lines = _log(
        "[2026-12-02 10:00:00] [INVOCATION START] ID=92.0",
        "[2026-12-02 10:00:00] [INVOCATION 92.0] prompt_len=40 session_id=5b0ff2da",
        "[2026-12-02 10:00:00] [INVOCATION 92.0] SUBAGENT_REPORT_BYPASS — a sub-agent's report, not a user prompt",
        "[2026-12-02 10:00:00] [INVOCATION 92.0] SUBAGENT_REPORT_BYPASS — a sub-agent's report, not a user prompt",
    )
    d = summarise(parse_log(lines))["2026-12-02"]
    assert (d["prompts"], d["bypassed"]) == (1, 1)


def test_a_sidecar_error_with_no_later_outcome_is_unterminated():
    lines = _log(
        "[2026-12-02 10:00:00] [INVOCATION START] ID=93.0",
        "[2026-12-02 10:00:00] [INVOCATION 93.0] prompt_len=40 session_id=5b0ff2da",
        "[2026-12-02 10:00:00] [INVOCATION 93.0] SIDECAR PREEXEC: handler=git_status duration=3ms",
        "[2026-12-02 10:00:00] [INVOCATION 93.0] SIDECAR ERROR: write failed",
    )
    d = summarise(parse_log(lines))["2026-12-02"]
    assert (d["other"], d["bypassed"]) == (1, 0)
