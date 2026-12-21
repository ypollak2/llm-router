"""NS1 — the North Star metric: routed-and-used share, per Claude Code session.

Set by the user 2026-09-27 (``~/Projects/rsi-engine/docs/NORTH_STAR.md``):

    In every Claude Code session, at least 50-70% of (all user prompts + all
    LLM calls in the session, including sub-agent/sidechain and tool-driven
    model calls) are ROUTED SUCCESSFULLY.

    Success = a non-Claude model produced the answer/work AND it was used
    as-is (not discarded, not redone by Claude).

This module counts UNITS, judges which were routed and USED, and reports the
per-session share plus the distribution across sessions. It never reports a
mean alone (CLAUDE.md "Measuring anything": a rate without n is not a
measurement; below ~50 units, say "too few to tell").

``report()`` is computed FROM ``units()`` (see bottom of this docstring) —
there is exactly one pass that classifies a call, and both the per-unit view
and the aggregate view read it, so they cannot disagree with each other.
``tests/test_northstar.py::test_report_matches_units`` pins this.

────────────────────────────────────────────────────────────────────────────
COUNTING RULES — read this before changing a number here
────────────────────────────────────────────────────────────────────────────

Model-call and prompt units sum to the denominator. The informational
``routed_apply`` kind (lever ``llm_apply``) carries separate program/local
replacement credits and is excluded from denominators and attempted routing.

  user_prompt     One human-authored prompt in a Claude Code transcript
                  (``~/.claude/projects/<proj>/<session>.jsonl``, ``type ==
                  "user"``). Uses ``llm_router.groundtruth_sources`` verbatim
                  for what counts as "human-authored": ``classify_drop``
                  excludes tool-result echoes, harness/system-reminder
                  injections, bare attachments, pasted tool output, and
                  degenerate (<3 word) turns. Sessions whose id is synthetic
                  (``is_synthetic_session``) or whose workspace is a
                  benchmark sandbox (``^-(private-)?(tmp|var-folders)-``) are
                  dropped entirely, same as the ground-truth corpus.

  claude_main_call
                  One per UNIQUE API message (``message.id``) in a session's
                  own top-level transcript file — every turn Claude itself
                  produced, whether text, a tool call, or both. Claude Code
                  writes one transcript record per content block, all sharing
                  one ``message.id`` (12,368 records for 6,124 ids in one
                  session's sub-agent files, 7 days to 2026-11-03T19:01Z,
                  ``~/.rsi/research/primary-plan/v16/coord/NS-STATUSLINE-
                  ANALYSIS-20261103.md``), so counting records over-counted
                  the main thread about 2x: the unit is the message.
                  A ``<synthetic>`` record (a client-made placeholder, not an
                  API response) is no call. A record with no id cannot be
                  deduped and stays one unit. The unit carries the model that
                  answered (``message.model``), so a reader can split Claude
                  calls by tier. This is an "LLM call" even when Claude routed
                  nothing, because the North Star's denominator is every call,
                  not every routed call.

  sidechain_call  One per unique API message belonging to a SUB-AGENT: either
                  a child folded into its parent session by the heuristic join
                  (see JOIN below), or, with ``subagents=True``, a message in
                  ``<project>/<session>/subagents/**/agent-*.jsonl`` (the
                  layout Claude Code writes today; the parent session is the
                  directory name). These are what the North Star calls
                  "sub-agent ... model calls". Same source: 6,180 of 7,112
                  Claude calls (7 days, organic) were sub-agent calls that a
                  top-level glob never read.

  routed_mcp      One per ``tool_use`` block anywhere in an assistant turn
                  (main or folded sidechain) whose tool name starts with
                  ``mcp__llm_router__``, except ``llm_apply`` (an informational
                  ``routed_apply`` unit). This is a call Claude explicitly
                  routed to a non-Claude backend through the MCP surface. Its
                  ``model`` is the router row that answered it: the
                  ``routing_decisions`` row whose ``tool_use_id`` is this
                  block's id (None when no row names it, e.g. an admin tool
                  that never calls a model).

  draft           One per ``DIRECT SUCCESS`` invocation in
                  ``~/.llm-router/auto-route-debug.log`` for the session: the
                  UserPromptSubmit hook produced a local/free-tier answer
                  BEFORE Claude's turn (a "draft" Claude may relay or
                  discard). Matched to a session by the debug log's 8-hex
                  ``session_id=`` prefix (the log only ever carries the
                  prefix; ``session_id[:8]`` is the join key back to the
                  full transcript UUID).

  direct          One per ``DIRECT SUCCESS`` invocation that ran with
                  zero-Claude replacement active (``LLM_ROUTER_ZERO_CLAUDE``)
                  — the routed answer stood in for Claude's turn entirely,
                  detected ONLY from a ``ZERO_CLAUDE REPLACED:`` line in the
                  same invocation (``_REPLACED_MARKERS``); decline and
                  failure ZERO_CLAUDE* lines leave the unit a ``draft``. Rare: zero-Claude is off
                  by default and the 2026-09 workload study found it firing on
                  well under 1% of days. Expect this bucket to be 0 on most
                  machines, honestly.

  routed_edit     Lever ``llm_edit`` (#181). One unit per ROW in
                  ``~/.llm-router/edit_outcomes.jsonl``
                  (``llm_router.edit_ledger.record_edit_outcome``) — i.e. one
                  per FILE an ``llm_edit`` call touched, not one per call: the
                  ledger is written per file (a 3-file call writes 3 rows) and
                  survival is judged per file, so that is the natural grain.
                  See OUTCOME below and the DEDUP section for how this avoids
                  double-counting the transcript's own ``routed_mcp`` unit for
                  the same call.

  agent_route_codex
                  Lever ``agent_route_codex`` (#184). One unit per ROW in
                  ``~/.llm-router/north_star_units.jsonl``
                  (``hooks/agent-route.py``'s ``_record_north_star_unit``)
                  whose recorded ``outcome`` reflects an actual Codex
                  invocation: ``delegated`` (Codex ran and its output stood in
                  for the sub-agent's result; outcome ``unknown``, because
                  dispatch is not evidence the result was kept, and the
                  used/redone verdict is left to the release-time outcome
                  audit) or ``codex_failed`` (Codex was invoked but produced
                  nothing usable). Rows recording a
                  decision NOT to invoke Codex at all — ``unsuitable``,
                  ``budget_exhausted``, ``codex_unavailable`` — are not
                  attempts and produce no unit, the same way "the router chose
                  not to draft" produces no ``draft`` unit above.

PROXY-SERVED TURNS (lever ``proxy``). With the opt-in per-call proxy
(``llm_router.proxy``), Claude Code still writes every assistant turn to its
transcript, including the ones a non-Claude model served. Those turns stay
``claude_main_call`` (or ``sidechain_call``) units, so the denominator does not
change, but the unit whose ``message.id`` matches a
``decision == "served"`` row of ``~/.llm-router/proxy_calls.jsonl`` gets
``lever = "proxy"``, counts as attempted, carries the SERVED model, and is judged
(a message is one unit however many records Claude Code wrote for its content blocks,
so one served call is one attempted unit) (confidence HIGH, the ids are exact):
``used`` when every tool call it made got a non-error tool_result (or, for a
text-only turn, the next human prompt is not an explicit ``claude:`` redo);
``redo`` when a tool call errored or was rejected/interrupted, or the next
human prompt is a ``claude:`` redo; ``unknown`` when a tool call has no
result in the transcript.

``routed_mcp``, ``draft``, ``direct``, ``routed_edit`` and ``agent_route_codex``
are **attempted routing** whether or not they were used.
``claude_main_call``/``sidechain_call``/``user_prompt`` are never "attempted"
by definition, and their per-unit ``outcome`` is always ``not_routed`` — they
are the rest of the denominator the North Star insists on counting.

────────────────────────────────────────────────────────────────────────────
DEDUP: routed_edit vs. the transcript's own routed_mcp unit
────────────────────────────────────────────────────────────────────────────

An ``llm_edit`` call is BOTH a ``mcp__llm_router__llm_edit`` tool_use in the
transcript (which ``routed_mcp`` construction, above, would otherwise count
generically like any other MCP tool call) AND one-or-more rows in
``edit_outcomes.jsonl`` (richer: ``applied``/``survived`` ground truth instead
of the shingle-overlap heuristic). Counting both would double-count the same
call.

JOIN KEY: a ledger row is attributed to the LATEST ``mcp__llm_router__llm_edit``
tool_use in the same (raw, pre-fold) session whose transcript timestamp is
``<= row["ts"]`` and within ``EDIT_LEDGER_JOIN_WINDOW_S`` (300s) of it.
``edit_ledger.record_edit_outcome`` writes ``ts = time.time()`` from inside
the MCP call handler, strictly AFTER the tool_use block was already appended
to the transcript (the assistant turn is written when Claude emits the call,
before the call executes) — so the matching call's ts is always ``<=`` the
row's ts, and "latest such call" is "the call this row's file result belongs
to." When a match is found, the generic ``routed_mcp`` unit for that
tool_use is dropped from the session and replaced by the ledger-backed
``routed_edit`` row(s) — counted ONCE, as the richer unit, per the task's
"same call" rule. A ledger row with no matching call in the window is kept as
a standalone ``routed_edit`` unit (nothing to dedup against).

FALLBACK JOIN: a row with no ``session_id`` (null or ``""`` — see
``edit_ledger.record_edit_outcome``'s docstring for why an unresolved
identity now writes null instead of the empty string that used to sink these
rows silently, unattributable to any session) cannot use the JOIN KEY above,
which is keyed on a session's OWN raw transcript. Such a row is instead
matched, across EVERY loaded session's ``mcp__llm_router__llm_edit``
tool_use calls, to the call whose ts is ``<=`` ``row["ts"]``, within
``EDIT_LEDGER_JOIN_WINDOW_S`` of it, AND whose ``files`` tool input contains
``row["file"]`` — the file-path check is required here because, without a
session to scope the search to, ts alone is not a unique key across the
whole corpus. Ties broken by the latest such call, same rule as the keyed
join. A row matching no call anywhere is dropped as unattributable, never
guessed into the wrong session. See ``_fold_orphan_edit_rows``.

────────────────────────────────────────────────────────────────────────────
JOIN: folding sub-agent sessions into their parent
────────────────────────────────────────────────────────────────────────────

Measured on this machine (2026-09-27, 30-day baseline, n=300 session files):
``isSidechain`` is ``false`` on every one of ~46,000 sampled assistant
records. Sub-agent turns do **not** appear inline in the parent's transcript;
each sub-agent (Agent tool spawn) writes its own top-level session file — one
dispatch prompt followed by dozens of assistant turns — and the transcript
schema carries no ``parentSessionId`` field.

The cross-session record ``_load_agent_calls()`` builds the candidate pool
from is the UNION of two files ``hooks/agent-route.py`` writes from the same
entry at spawn time: ``~/.llm-router/agent_calls.json`` (rolling, capped at
the last 50 calls — the #180 join's only source, and on a real machine that
window turns over within hours of active use, ~24 rows measured 2026-09-27)
and ``~/.llm-router/agent_calls_ledger.jsonl`` (append-only, pruned by AGE not
count — every spawn for the last 30 days). Deduplicated on
``(session_id, timestamp, prompt)`` since both files are written from the
same dict and carry no other id. Each entry: ``{timestamp, subagent_type,
prompt, decision, session_id}`` where ``session_id`` is the PARENT's. It
carries no child id either, so the join is a heuristic, best-effort match
(``find_parent_session``):

  a candidate child session C is the child of a logged spawn S iff
    * C's first user-turn text, normalised (whitespace-collapsed), starts
      with S["prompt"] normalised (the logged prompt is truncated, so this
      is a prefix match, not equality), AND
    * C's first user-turn timestamp is within ``_JOIN_WINDOW_S`` (15 min)
      after ``S["timestamp"]``, AND
    * S["session_id"] != C (a session cannot spawn itself).

When a match is found, C's assistant turns count as ``sidechain_call`` (not
``claude_main_call``) under the PARENT's session, and C's own dispatch
message is excluded from ``user_prompt`` (it is an orchestration instruction,
not something a human typed) — but any FURTHER human turns in C still count.

**When no match is found, the session is reported as its own bucket** — its
dispatch prompt counts as a ``user_prompt`` and its turns as
``claude_main_call``, same as an ordinary top-level session. This is stated
here explicitly per instruction: it is NOT silently double-counted, but it is
also not confidently folded. There is no reliable signal to flag an unjoined
session as "probably a sub-agent anyway" without the join succeeding.

────────────────────────────────────────────────────────────────────────────
OUTCOME signals — each named, each with a stated confidence
────────────────────────────────────────────────────────────────────────────

Every unit gets exactly one ``outcome``:
``used`` | ``redo`` | ``discarded`` | ``unknown`` | ``not_routed``.
Only ``used`` counts toward the North Star's numerator. ``redo`` and
``discarded`` are both confirmed failures (kept distinct for finer-grained
consumers — see ``units()`` — but folded together into the ``report()``
schema's single ``redo`` count, since that schema has no separate
``discarded`` field). ``unknown`` is counted separately and NEVER folded into
either side: "unknown renders as the favourable answer" is a defect this
repo's CLAUDE.md has already caught five times.

(a) draft_verdict (confidence: HIGH — the hook's own recorded verdict).
    ``hooks/draft_usage.py`` already judges every draft at the NEXT
    invocation and writes ``DRAFT USED`` / ``DRAFT UNUSED`` into
    auto-route-debug.log (``routing_report._ANNOTATIONS``). Read directly:
    USED -> ``used``, UNUSED -> ``discarded`` (the hook is confident it was
    not relayed; that is not the same claim as "Claude visibly redid it",
    hence ``discarded`` rather than ``redo``).

(b) attribution_reconstructed (confidence: MEDIUM — used only when (a) has
    no verdict for this invocation, e.g. the debug log rotated past it).
    Reimplements ``draft_usage.draft_was_relayed``: the assistant turn
    immediately following the draft opens (first non-blank line) with
    ``"🎯 LLM Router routed"`` or ``"🎯 llm_router →"``. Same used/discarded
    mapping as (a).

(c) tool_result_reused (confidence: MEDIUM — a lexical-overlap heuristic,
    not a semantic one). For a ``routed_mcp`` call: take the 8-gram word
    shingles of the MCP tool_result text and of Claude's next substantive
    assistant text; call it USED when at least ``TOOL_REUSE_THRESHOLD``
    (0.60) of the tool result's shingles also appear in that next text. 0.60
    was picked, not measured, to demand a clear majority of the routed
    content survive verbatim while tolerating light rewording/formatting —
    lower would credit "used" to answers Claude substantially rewrote
    (closer to a redo), higher would fail on cosmetic edits alone. Below the
    threshold: ``redo`` if the following turn shows Claude doing further
    substantive work (its own text, or an Edit/Write/NotebookEdit call —
    evidence it kept working rather than just moving on), else ``unknown``.

(d) zero_claude_stood (confidence: MEDIUM). A ``direct`` unit is ``used``
    unless the very next user prompt in the transcript is prefixed
    ``claude:``/``native:``/``opus:`` (``_EXPLICIT_CLAUDE_PREFIX_RE`` in
    ``hooks/auto-route.py``) — the user's own escape hatch for "that answer
    was not good enough, ask Claude directly instead". That prefix on the
    following prompt is ``redo``, not ``unknown``: the user has told us, in
    the only channel available under zero-Claude, that the routed answer
    did not stand.

────────────────────────────────────────────────────────────────────────────
Share
────────────────────────────────────────────────────────────────────────────

    share            = used / units                      (the headline)
    attempted_share  = attempted / units                 (routed, used or not)
    unknown          = count, reported separately, never folded into share

Below ``MIN_UNITS`` (50) units in a session, the session is still listed but
its share renders as ``None`` / "too few to tell" per CLAUDE.md.

────────────────────────────────────────────────────────────────────────────
Public surface
────────────────────────────────────────────────────────────────────────────

``units(days=N, session_id=None, root=None, *, backfill=False, verify_records=False, subagents=False) -> Iterator[dict]``
    ``subagents=True`` also reads ``<project>/<session>/subagents/**/agent-*.jsonl`` (the sub-agent
    calls of the NS definition). It is OFF by default because the Stop hook and the quality breaker
    call ``units()`` on hot paths and a busy session holds hundreds of MB of sub-agent transcripts;
    only ``llm-router kpi`` (and so the status line) passes it.

    One dict per unit: ``{"session_id", "ts" (iso8601 or None), "kind", "unit_id",
    "lever", "task_type", "model", "outcome", "signal", "session_kind",
    "session_kind_source"}``. ``session_kind`` is the KPI tag of the unit's
    session (organic / research / harness / headless), or ``None`` when no tag
    can be resolved (never read as organic); ``session_kind_source`` says where
    it came from (``tag`` / ``stamp`` / ``proxy_ledger`` / ``conflict`` / and,
    only with ``backfill=True``, ``backfill``; see
    :class:`llm_router.session_kind.KindIndex`). ``backfill`` is OFF by default:
    ``units()`` is reached from hot paths that never use the kind (the Stop
    hook's ``current_session_line`` and the quality breaker, which the
    UserPromptSubmit and Agent hooks call), and the sidecar is read from disk. Only
    ``llm-router kpi`` passes ``backfill=True``. A unit is stamped when it is
    built: transcript units have no writer of their own, and the one ledger
    that does write units (``north_star_units.jsonl``) already stamps each row,
    which is carried through as the unit's own stamp. ``lever`` is
    "drafts" | "mcp_llm" | "direct" | "agent_route" | "llm_edit" |
    "agent_route_codex" | "none" (the mechanism that produced the unit, for
    NS3/NS4 to slice by — NS4's quality breaker keys on ``(lever,
    task_type)``, so every unit of every lever, including these two, carries
    both fields).

    ``unit_id`` is ``unit_id(session_id, kind, ts)``: ``"u_"`` + 16 hex of a sha256 over
    session id, kind and the unit's timestamp (None when the unit has no session or no
    timestamp). It is derived, not stored, so it never moves when an outcome is revised;
    two kinds in one session at one timestamp get different ids. It is the key a verify
    record joins on. ``verify_records=True`` (SHADOW, opt-in, default off) attaches the
    ledger's verify record for that id as an optional ``verify`` dict; the strict-used rule
    (NS, D1, D2) reads ``verify`` and is only ever fed units from a call without the flag.

``unit_id(session_id, kind, ts) -> str | None``
    The id above. Pure.

``load_verify_records(rows=None) -> dict[str, dict]``
    ``unit_id -> verify dict`` from the ledger (``north_star_units.jsonl``), last record
    wins. A row with a ``lever`` is a unit row and is never a verify record; a malformed
    row or an unknown status is ignored; an orphan id creates no unit. ``record_verify`` /
    ``verify_row`` write and shape one (reason codes and counts only, no free text).

``report(days=N, session_id=None, root=None) -> dict``
    Computed by aggregating ``units()`` — see the schema in its own
    docstring below.
"""

from __future__ import annotations

from llm_router.provider_classes import real_decision_sql

import glob
import hashlib
import json
import os
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from llm_router import paths, session_kind
from llm_router.call_identity import is_unknown_session

# Ground-truth exclusion rules, reused rather than re-implemented.
# ``groundtruth_sources`` owns what counts as a human prompt and which sessions
# are dropped (CLAUDE.md: "Do not re-implement them"); ``edit_survival`` owns
# the applied-row -> survived/redone/unknown git-history judgement. Both used
# to live in scripts/ and were loaded by path relative to this file, which the
# wheel does not ship: an installed northstar silently ran with no exclusions
# (Phase 0.2d, 653 sessions against 295). They are package modules now, so a
# missing one is an ImportError, never a quiet None.
from llm_router import edit_survival as _edit_survival
from llm_router import groundtruth_sources as _sources

MIN_UNITS = 50
TOOL_REUSE_THRESHOLD = 0.60
_JOIN_WINDOW_S = 900.0  # 15 minutes: spawn -> child's first turn
EDIT_LEDGER_JOIN_WINDOW_S = 300.0  # 5 minutes: llm_edit tool_use -> its ledger row(s)

UNIT_USER_PROMPT = "user_prompt"
UNIT_CLAUDE_MAIN = "claude_main_call"
UNIT_SIDECHAIN = "sidechain_call"
UNIT_ROUTED_MCP = "routed_mcp"
# L7 (D-386): informational kind for llm_apply program/local credits. Like local_shadow it is NOT in
# ALL_KINDS / ATTEMPTED_KINDS and ``units()`` yields it only with ``include_apply=True``: about fifteen
# modules consume ``units()`` without filtering by kind, so a default row would change their denominators.
UNIT_ROUTED_APPLY = "routed_apply"
UNIT_DRAFT = "draft"
UNIT_DIRECT = "direct"
UNIT_ROUTED_EDIT = "routed_edit"
UNIT_AGENT_ROUTE_CODEX = "agent_route_codex"
# P2 (local-usage plan): informational kind for local work. Deliberately NOT in
# ALL_KINDS / ATTEMPTED_KINDS and never yielded by ``units()``: report(), the
# quality breaker and kpi NS/D1/D2 all consume ``units()``, so a row there would
# change their denominators. Read it via ``local_shadow_units()``.
UNIT_LOCAL_SHADOW = "local_shadow"
ALL_KINDS = (
    UNIT_USER_PROMPT, UNIT_CLAUDE_MAIN, UNIT_SIDECHAIN,
    UNIT_ROUTED_MCP, UNIT_DRAFT, UNIT_DIRECT,
    UNIT_ROUTED_EDIT, UNIT_AGENT_ROUTE_CODEX,
)
ATTEMPTED_KINDS = frozenset({
    UNIT_ROUTED_MCP, UNIT_DRAFT, UNIT_DIRECT, UNIT_ROUTED_EDIT, UNIT_AGENT_ROUTE_CODEX,
})

_LEVER_OF_KIND = {
    UNIT_USER_PROMPT: "none",
    UNIT_CLAUDE_MAIN: "none",
    UNIT_SIDECHAIN: "agent_route",
    UNIT_ROUTED_MCP: "mcp_llm",
    UNIT_ROUTED_APPLY: "llm_apply",
    UNIT_DRAFT: "drafts",
    UNIT_DIRECT: "direct",
    UNIT_ROUTED_EDIT: "llm_edit",
    UNIT_AGENT_ROUTE_CODEX: "agent_route_codex",
    UNIT_LOCAL_SHADOW: "local_shadow",
}

# The MCP tool name llm_edit is registered under (server.py / tool_surface.py) —
# the one routed_mcp tool_use name that the edit ledger can dedup against.
_LLM_EDIT_TOOL_NAME = "mcp__llm_router__llm_edit"

OUTCOME_USED = "used"
OUTCOME_REDO = "redo"
OUTCOME_DISCARDED = "discarded"
OUTCOME_UNKNOWN = "unknown"
OUTCOME_NOT_ROUTED = "not_routed"
# report()'s per-session/per-kind "redo" count folds both confirmed-failure
# outcomes together (that schema has no separate "discarded" field).
_REDO_LIKE_OUTCOMES = frozenset({OUTCOME_REDO, OUTCOME_DISCARDED})

# Strict "used" (PLAN M0.2, owner decision D-2). NS and D2 count a unit only when a
# non-Claude model served it AND its verify record shows a test that fails before the change
# and passes after it AND it is not Q&A AND it was not redone. The heuristic outcome
# "used" is neither required nor enough: a keep press adds nothing, pass-to-pass never counts.
# The set itself lives in ``qa_policy`` (one copy; the hook path imports it without northstar).
from llm_router.qa_policy import QA_TASK_TYPES  # noqa: E402
STRICT_VERIFY = frozenset({"pass_f2p", "pass_f2p_model"})

# BLIND (owner decision D-364, 2026-11-03: NS stays STRICT and reads "blind" while no verifier is
# connected). The strict numerator reads a unit's ``verify`` record. A rate whose numerator cannot be
# observed is not 0%: it is blind. A VERDICT is a record the verifier actually decided on (a test ran:
# the V1 statuses ``_clean_verify`` gives ``verify_level == "V1"``); ``unavailable`` and
# ``not_applicable`` are the verifier saying it could not judge, so they are no verdict.
VERDICT_STATUSES = frozenset({"pass_f2p", "pass_f2p_model", "pass_p2p", "fail"})
#: THE SEAM for wiring a verifier into NS. ``commands.kpi._ns_units`` builds the NS, D1 and D2 unit list with
#: ``units(verify_records=NS_ATTACH_VERIFY_RECORDS)``. False today, so no unit carries a ``verify``
#: record and NS and D2 read blind. The PR that connects a verifier sets it True (and gives the
#: verifier a path to write ``record_verify`` rows for every attempted unit it can judge); nothing
#: else changes: with verdicts present the same rate is measured, with none it is blind again.
#: ``tests/test_w8_ns_blind.py`` pins both states.
NS_ATTACH_VERIFY_RECORDS = False
BLIND_REASON = (
    "blind: no verifier verdict reaches the strict numerator (a unit counts only when a non-Claude model "
    "served it AND a verifier passed it), so it cannot be observed; a number here would be a structural "
    "zero, not a measurement (D-364)"
)
#: The Stop-line item while a session's strict NS is blind (D-364). No n: the Stop path reads main-file units
#: only (sub-agent transcripts are never scanned on a hot path), so an n here would not be the n the status
#: line prints for the same NS. The pooled figure, with its unit and window, is on the status line.
STOP_LINE_BLIND = "north star (strict): blind (no verifier connected)"
STRICT_RULE_TEXT = (
    "strict-used: served by a non-Claude model AND verify_status in {pass_f2p, pass_f2p_model} "
    "AND task_type not Q&A AND outcome not redo (a unit with no verify record never counts; "
    "keep presses and the heuristic outcome add nothing)"
)

RELAY_MARKER_A = "🎯 LLM Router routed"
RELAY_MARKER_B = "🎯 llm_router →"
_EXPLICIT_CLAUDE_PREFIX_RE = re.compile(r"^\s*(?:claude|native|opus)\s*:\s*", re.IGNORECASE)
_TASK_RE = re.compile(r"\btask=([A-Za-z_]+)")
_MODEL_RE = re.compile(r"\bmodel=(\S+)")


def claude_projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_PROJECTS_DIR", "").strip()
                or paths.claude_config_dir() / "projects")  # AUD1218-CLAUDE-CONFIG-DIR



@dataclass
class Unit:
    kind: str
    session_id: str
    ts: float | None = None
    outcome: str = OUTCOME_NOT_ROUTED
    signal: str | None = None
    confidence: str | None = None
    task_type: str | None = None
    model: str | None = None
    lever: str | None = None  # overrides the kind's lever (proxy-served turns)
    kind_stamp: str | None = None  # session kind the unit's own ledger row was written with
    session_kind: str | None = None  # resolved by build_sessions; None = no tag resolvable
    session_kind_source: str | None = None
    # Verify record for strict-used (M0.2): {"verify_status": ...}. None until a verifier
    # (M3) attaches one, so no unit counts as strict-used before then.
    verify: dict | None = None

    program_replaced: int | None = None
    local_replaced: int | None = None

    def to_dict(self) -> dict:
        out = {
            "unit_id": unit_id(self.session_id, self.kind, self.ts),
            "session_id": self.session_id,
            "ts": (datetime.fromtimestamp(self.ts, tz=timezone.utc).isoformat()
                   if self.ts is not None else None),
            "kind": self.kind,
            "lever": self.lever or _LEVER_OF_KIND.get(self.kind, "none"),
            "task_type": self.task_type,
            "model": self.model,
            "outcome": self.outcome,
            "signal": self.signal,
            "session_kind": self.session_kind,
            "session_kind_source": self.session_kind_source,
        }
        if self.kind == UNIT_ROUTED_APPLY:
            out.update(program_replaced=self.program_replaced or 0, local_replaced=self.local_replaced or 0)
        if self.verify is not None:  # the key appears only when set: other output is unchanged
            out["verify"] = self.verify
        return out


def _unit_field(unit: Any, name: str) -> Any:
    """``name`` of a Unit or of the dict ``Unit.to_dict()`` yields (what kpi reads)."""
    if isinstance(unit, dict):
        return unit.get(name)
    return getattr(unit, name, None)


def is_non_claude(unit: Any) -> bool:
    """The unit's model is set and is not a Claude/Anthropic model, and the unit is not a
    Claude main-loop call (or a Claude sub-agent call)."""
    if _unit_field(unit, "kind") in (UNIT_CLAUDE_MAIN, UNIT_SIDECHAIN):
        return False
    model = _unit_field(unit, "model")
    if not isinstance(model, str) or not model.strip():
        return False
    return not model.strip().lower().startswith(("claude", "anthropic"))


def _verify_status(unit: Any) -> str | None:
    verify = _unit_field(unit, "verify")
    if isinstance(verify, dict):
        status = verify.get("verify_status")
    else:
        status = getattr(verify, "verify_status", None)
    return status if isinstance(status, str) else None


def is_strict_used(unit: Any) -> bool:
    """PLAN M0.2: the one rule behind NS and D2. See ``STRICT_RULE_TEXT``."""
    return (is_non_claude(unit)
            and _verify_status(unit) in STRICT_VERIFY
            and _unit_field(unit, "task_type") not in QA_TASK_TYPES
            and _unit_field(unit, "outcome") != OUTCOME_REDO)


def has_verdict(unit: Any) -> bool:
    """True when the unit carries a verify record the verifier DECIDED (``VERDICT_STATUSES``).
    The blind rule reads this: no verdict among the counted units means the strict numerator is
    unobservable (``BLIND_REASON``)."""
    return _verify_status(unit) in VERDICT_STATUSES


def is_claude_model(model: Any) -> bool:
    """A set model string that names Claude/Anthropic: the rule ``is_non_claude`` applies."""
    return isinstance(model, str) and model.strip().lower().startswith(("claude", "anthropic"))


def claude_family(model: Any) -> str | None:
    """``opus`` | ``sonnet`` | ``haiku`` | ``claude-other`` for a Claude/Anthropic model string, else
    None (not Claude's, unknown, or a placeholder such as ``<synthetic>``). By the tier word in the
    string; a Claude model with no tier word is ``claude-other``, which is neither above nor below
    Opus as far as the string says."""
    if not is_claude_model(model):
        return None
    m = model.strip().lower()  # type: ignore[union-attr]
    for family in ("opus", "sonnet", "haiku"):
        if family in m:
            return family
    return "claude-other"


def unit_id(session_id: str | None, kind: str, ts: float | None) -> str | None:
    """Stable id a verify record joins on. Units had none (a unit is derived, not stored),
    so it is derived too: ``u_`` + the first 16 hex of sha256 over ``session_id``, ``kind``
    and the unit's own timestamp as ``to_dict`` prints it (UTC isoformat, microseconds).
    Outcome, signal and model are left out on purpose: they can be revised later, the id
    must not move. None when the unit has no session or no timestamp (not joinable).
    Known limit: two units of one kind in one session with the identical timestamp share
    an id; a verify record then attaches to both (never to a different session or kind)."""
    if not session_id or ts is None:
        return None
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    raw = f"{session_id}\x1f{kind}\x1f{iso}".encode("utf-8", "replace")
    return "u_" + hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class SessionUnits:
    session_id: str
    units: list = field(default_factory=list)
    folded_children: list = field(default_factory=list)  # child session ids folded in


# ── transcript reading ──────────────────────────────────────────────────────

def _iter_jsonl(path: Path) -> Iterator[dict]:
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue


def _assistant_text(obj: dict) -> str:
    message = obj.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(parts)
    return ""


def _assistant_tool_uses(obj: dict) -> list[dict]:
    message = obj.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def _user_text_and_tool_results(obj: dict) -> tuple[str | None, list[dict]]:
    """(human text or None, list of tool_result blocks) for a type=='user' record."""
    message = obj.get("message")
    if not isinstance(message, dict):
        return None, []
    content = message.get("content")
    if isinstance(content, str):
        return content, []
    if isinstance(content, list):
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        parts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        text = "\n".join(parts) if parts else None
        return text, results
    return None, []


def _ts_of(obj: dict) -> float | None:
    ts = obj.get("timestamp")
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _tool_result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
        )
    return ""


_WORD_RE = re.compile(r"[a-z0-9]+")


def _shingles(text: str, n: int = 8) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall((text or "").lower())
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _reuse_fraction(source_text: str, candidate_text: str) -> float:
    src = _shingles(source_text)
    if not src:
        return 0.0
    cand = _shingles(candidate_text)
    return len(src & cand) / len(src)


def _draft_was_relayed(assistant_text: str) -> bool:
    for line in (assistant_text or "").splitlines():
        if not line.strip():
            continue
        return RELAY_MARKER_A in line or RELAY_MARKER_B in line
    return False


# ── auto-route-debug.log: draft / direct units + their verdicts ────────────

_LINE_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d) [\d:]+\] \[INVOCATION ([\d.]+)\] (.*)$")
_SESSION_RE = re.compile(r"session_id=(\S*)")


def _debug_log_path() -> Path:
    return paths.state_path("auto-route-debug.log")


def _parse_debug_log(path: Path | None = None) -> dict[str, dict]:
    """One record per invocation id (which is itself a unix timestamp)."""
    path = path if path is not None else _debug_log_path()
    records: dict[str, dict] = {}
    from llm_router.routing_log import generations

    lines: list[str] = []
    try:
        for gen in generations(path):  # the hook rotates this log: read every generation
            lines.extend(gen.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return records
    for raw in lines:
        m = _LINE_RE.match(raw.rstrip("\n"))
        if not m:
            continue
        _day, iid, rest = m.groups()
        rec = records.setdefault(iid, {"session8": None, "msgs": []})
        rec["msgs"].append(rest)
        s = _SESSION_RE.search(rest)
        if s and s.group(1):
            rec["session8"] = s.group(1)
    return records


# The ONLY debug-log lines that mean the routed answer replaced Claude's turn.
# Every other ZERO_CLAUDE* line is a decline, a fallthrough or a failure:
# ``ZERO_CLAUDE_EDIT: <reason>`` (scoped edit fell through, logged on EVERY
# prompt while LLM_ROUTER_ZERO_CLAUDE_SCOPE=edit is set), ``ZERO_CLAUDE_EDIT
# BLOCKED`` (failure message, no answer), ``ZERO_CLAUDE DIRECT_FAILED`` /
# ``BLOCKED_*`` / ``EXPLICIT_NATIVE``. Matching the bare substring
# "ZERO_CLAUDE" labelled advisory drafts ``direct`` -- all 9 "used" direct
# units in the 2026-09-29 release outcome audit (#212) were such drafts.
#   ZERO_CLAUDE REPLACED   hooks/auto-route.py, block output carrying the answer
#   ZERO_CLAUDE_EDIT APPLIED  zero_claude_edit.maybe_replace, edit applied
# A ZERO_CLAUDE_EDIT APPLIED invocation exits before DIRECT SUCCESS, so it
# never becomes a draft/direct unit here; its edit is already counted as a
# ``routed_edit`` unit via edit_outcomes.jsonl.
_REPLACED_MARKERS = ("ZERO_CLAUDE REPLACED:", "ZERO_CLAUDE_EDIT APPLIED:")


def _invocation_replaced_turn(msgs: list[str]) -> bool:
    """True only when one of this invocation's lines records a replacement."""
    return any(m.startswith(_REPLACED_MARKERS) for m in msgs)


def _debug_units_for_session(session_id: str, debug_records: dict[str, dict]) -> list[Unit]:
    prefix = session_id[:8]
    items = sorted(
        ((float(iid), rec) for iid, rec in debug_records.items() if rec.get("session8") == prefix),
        key=lambda t: t[0],
    )
    units: list[Unit] = []
    for i, (iid, rec) in enumerate(items):
        msgs = rec["msgs"]
        has_success = any("DIRECT SUCCESS" in m for m in msgs)
        if not has_success:
            continue
        kind = UNIT_DIRECT if _invocation_replaced_turn(msgs) else UNIT_DRAFT
        joined = "\n".join(msgs)
        tm = _TASK_RE.search(joined)
        mm = _MODEL_RE.search(joined)
        unit = Unit(kind=kind, session_id=session_id, ts=iid,
                     task_type=tm.group(1) if tm else None,
                     model=mm.group(1) if mm else None)

        if kind == UNIT_DRAFT:
            # Signal (a): the hook's own recorded verdict, on the NEXT
            # invocation for this session (draft_usage.audit runs one
            # invocation late).
            if i + 1 < len(items):
                _next_iid, next_rec = items[i + 1]
                next_msgs = next_rec["msgs"]
                if any("DRAFT USED" in m for m in next_msgs):
                    unit.outcome, unit.signal, unit.confidence = OUTCOME_USED, "draft_verdict", "high"
                elif any("DRAFT UNUSED" in m for m in next_msgs):
                    unit.outcome, unit.signal, unit.confidence = OUTCOME_DISCARDED, "draft_verdict", "high"
        units.append(unit)
    return units


def _fill_unresolved_drafts_from_transcript(units: list[Unit], assistant_turns: list[dict]) -> None:
    """Signal (b): reconstruct from the transcript when (a) gave no verdict."""
    if not assistant_turns:
        return
    turns_by_ts = sorted(
        ((_ts_of(o), o) for o in assistant_turns if _ts_of(o) is not None),
        key=lambda t: t[0],
    )
    for u in units:
        if u.kind != UNIT_DRAFT or u.outcome != OUTCOME_NOT_ROUTED:
            continue
        u.outcome = OUTCOME_UNKNOWN  # attempted; default until resolved below
        if u.ts is None:
            continue
        following = next((o for ts, o in turns_by_ts if ts is not None and ts >= u.ts), None)
        if following is None:
            continue
        text = _assistant_text(following)
        if not text:
            continue
        if _draft_was_relayed(text):
            u.outcome, u.signal, u.confidence = OUTCOME_USED, "attribution_reconstructed", "medium"
        else:
            u.outcome, u.signal, u.confidence = OUTCOME_DISCARDED, "attribution_reconstructed", "medium"


def _judge_direct_units(units: list[Unit], records: list[dict]) -> None:
    """Signal (d): zero-Claude replacement stands unless the user re-asks Claude."""
    user_turns = sorted(
        ((_ts_of(o), o) for o in records if o.get("type") == "user" and _ts_of(o) is not None),
        key=lambda t: t[0],
    )
    for u in units:
        if u.kind != UNIT_DIRECT:
            continue
        following_text = None
        for ts, o in user_turns:
            # Strictly AFTER this invocation's own prompt (which shares its ts):
            # the invocation's triggering prompt must not count as its own re-ask.
            if ts is None or u.ts is None or ts <= u.ts:
                continue
            text, _results = _user_text_and_tool_results(o)
            if text is not None:
                following_text = text
                break
        if following_text and _EXPLICIT_CLAUDE_PREFIX_RE.match(following_text):
            u.outcome, u.signal, u.confidence = OUTCOME_REDO, "zero_claude_stood", "medium"
        else:
            u.outcome, u.signal, u.confidence = OUTCOME_USED, "zero_claude_stood", "medium"


# ── llm_edit ledger (#181): richer routed_edit units ────────────────────────

def _edit_outcomes_path() -> Path:
    # Literal filename, same pattern as _debug_log_path above: LEDGER_FILENAME
    # in edit_ledger.py is this string's own source of truth ("edit_outcomes.jsonl").
    return paths.state_path("edit_outcomes.jsonl")


def _load_edit_outcomes() -> list[dict]:
    """All rows of ``edit_outcomes.jsonl`` (session/day filtering happens by
    the caller, same pattern as ``_parse_debug_log``)."""
    path = _edit_outcomes_path()
    rows: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _judge_edit_row(row: dict) -> tuple[str, str]:
    """(outcome, signal) for one edit_outcomes.jsonl row, using the SAME
    applied/survived logic as ``llm_router.edit_survival`` — not a
    second copy of it."""
    if not row.get("applied"):
        return OUTCOME_DISCARDED, "edit_ledger_not_applied"
    verdict = _edit_survival.judge_row(row)
    if verdict.verdict == "survived":
        return OUTCOME_USED, "edit_ledger_survived"
    if verdict.verdict == "redone":
        return OUTCOME_REDO, "edit_ledger_redone"
    return OUTCOME_UNKNOWN, "edit_ledger_unresolved"  # verdict.verdict == "unknown"


def _fold_edit_ledger(su: SessionUnits, edit_call_units: list[Unit], rows: list[dict]) -> None:
    """Turn this session's edit_outcomes.jsonl rows into routed_edit units,
    and drop the generic routed_mcp unit for any llm_edit tool_use a row
    matched — see the module docstring's DEDUP section for the join key.

    ``edit_call_units`` are the UNIT_ROUTED_MCP Unit objects already appended
    to ``su.units`` for ``mcp__llm_router__llm_edit`` tool_use blocks in this
    (raw, pre-fold) session's own transcript file.
    """
    matched_call_ids: set[int] = set()
    for row in rows:
        row_ts = row.get("ts")
        if not isinstance(row_ts, (int, float)):
            row_ts = None
        best: Unit | None = None
        # A zero-Claude row comes from the UserPromptSubmit hook, not from an llm_edit tool call,
        # so it must neither match nor drop a routed_mcp unit (M0.3c).
        if row_ts is not None and row.get("source") != "zero_claude":
            for call in edit_call_units:
                if call.ts is None or call.ts > row_ts:
                    continue
                if row_ts - call.ts > EDIT_LEDGER_JOIN_WINDOW_S:
                    continue
                if best is None or call.ts > best.ts:  # type: ignore[operator]
                    best = call
        outcome, signal = _judge_edit_row(row)
        su.units.append(Unit(
            kind=UNIT_ROUTED_EDIT, session_id=su.session_id, ts=row_ts,
            outcome=outcome, signal=signal,
            confidence="high" if outcome != OUTCOME_UNKNOWN else "medium",
            task_type="code", model=row.get("model"),
        ))
        if best is not None:
            matched_call_ids.add(id(best))
    if matched_call_ids:
        su.units[:] = [u for u in su.units if id(u) not in matched_call_ids]


def _fold_orphan_edit_rows(
    per_session: dict[str, "SessionUnits"],
    all_edit_calls: list[tuple[str, Unit, list[str]]],
    orphan_rows: list[dict],
) -> None:
    """FALLBACK JOIN (module docstring) for ``routed_edit`` rows with no
    ``session_id`` — the case ``_fold_edit_ledger``'s per-session, ts-only
    join can never reach because it never sees a row outside its own
    session's rows.

    ``all_edit_calls`` is every ``mcp__llm_router__llm_edit`` tool_use call
    across every LOADED session (not just one), each tagged with the
    session it belongs to and the ``files`` list from its tool input. A row
    is attributed to the call whose ts is ``<= row["ts"]``, within
    ``EDIT_LEDGER_JOIN_WINDOW_S`` of it, AND whose ``files`` contains
    ``row["file"]`` — ties broken by the latest such call, matching
    ``_fold_edit_ledger``'s own tie-break. A row matching no call is
    dropped: attributing it to the wrong session would be a worse error
    than not counting it.

    A call already consumed by a same-session, session_id-keyed row is
    still eligible here: one ``llm_edit`` call can touch several files, and
    the rows for those files can differ in whether ``session_id`` resolved
    — they are still rows of the SAME call, so matching it again is
    correct, not a double count of the call itself (each row is its own
    unit, per the module docstring's ``routed_edit`` grain).
    """
    for row in orphan_rows:
        row_ts = row.get("ts")
        row_file = row.get("file")
        if not isinstance(row_ts, (int, float)) or not row_file:
            continue
        if row.get("source") == "zero_claude":
            continue  # no llm_edit call exists for a hook-applied edit: nothing to join (M0.3c)
        best_sid: str | None = None
        best_unit: Unit | None = None
        for sid, call, files in all_edit_calls:
            if call.ts is None or call.ts > row_ts:
                continue
            if row_ts - call.ts > EDIT_LEDGER_JOIN_WINDOW_S:
                continue
            if row_file not in files:
                continue
            if best_unit is None or call.ts > best_unit.ts:  # type: ignore[operator]
                best_sid, best_unit = sid, call
        if best_unit is None or best_sid is None:
            continue
        su = per_session.get(best_sid)
        if su is None:
            continue
        outcome, signal = _judge_edit_row(row)
        su.units.append(Unit(
            kind=UNIT_ROUTED_EDIT, session_id=best_sid, ts=row_ts,
            outcome=outcome, signal=signal,
            confidence="high" if outcome != OUTCOME_UNKNOWN else "medium",
            task_type="code", model=row.get("model"),
        ))
        su.units[:] = [u for u in su.units if u is not best_unit]


# ── agent-route Codex delegation ledger (#184): agent_route_codex units ────

def _north_star_units_path() -> Path:
    return paths.state_path("north_star_units.jsonl")


def _parse_north_star_rows(text: str) -> list[dict]:
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _load_north_star_ledger() -> list[dict]:
    """All rows of ``north_star_units.jsonl`` (``hooks/agent-route.py``'s
    ``_record_north_star_unit``). Same read pattern as ``_load_edit_outcomes``: an unreadable file reads as
    no rows (the unit builders can do without it). A caller that must tell "nothing recorded" from "cannot
    be read" uses :func:`_read_north_star_ledger`."""
    try:
        return _parse_north_star_rows(_north_star_units_path().read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []


def _read_north_star_ledger() -> list[dict]:
    """The rows of ``north_star_units.jsonl``: ``[]`` when the file does not exist (nothing was recorded), and
    the ``OSError`` RAISED when it exists and cannot be read (a directory, a permission error, a disk fault).
    The status line counts Codex calls from these rows, and "unreadable" must reach it as unknown, not as 0."""
    try:
        text = _north_star_units_path().read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return _parse_north_star_rows(text)


# ── verify records (verifier PR B, SHADOW) ──────────────────────────────────
#
# A second append-only row type in north_star_units.jsonl: {"unit_id", "verify": {...}}.
# Same file as the unit rows (one ledger, one chmod 0600, one rotation story). Safe there:
# every existing reader selects unit rows by ``lever == "agent_route_codex"`` or by
# ``session_id``, and a verify row carries neither. SHADOW: ``units(verify_records=True)``
# attaches the dict as an optional ``verify`` key. NS and D2 apply the strict-used rule, which
# reads ``verify``, to ``units()`` called WITHOUT that flag, so no outcome, NS, D1 or D2 sees a
# record (pinned by tests/test_verify_record.py). Only reason codes and counts are stored, never a test tail,
# a command or prompt text.
#
# Duplicates: LAST record for a unit_id wins (append-only; a re-verify supersedes). A row
# that is malformed (bad JSON, no str unit_id, verify not a dict, unknown status) is ignored,
# and so is an orphan (a unit_id no unit has): neither can create or change a unit.

VERIFY_STATUSES = ("pass_f2p", "pass_f2p_model", "pass_p2p", "fail", "unavailable", "not_applicable")
_CODE_RX = re.compile(r"^[a-z0-9][a-z0-9_.:\-]{0,63}$")
_MAX_FLAGS = 16


def _code(value) -> str | None:
    return value if isinstance(value, str) and _CODE_RX.match(value) else None


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _clean_verify(raw) -> dict | None:
    """The stored shape, or None when ``raw`` is not a usable verify dict. Free text cannot
    pass: reason and flags must be short lowercase codes, anything else is replaced or dropped."""
    if not isinstance(raw, dict) or raw.get("verify_status") not in VERIFY_STATUSES:
        return None
    status = raw["verify_status"]
    flags = raw.get("verify_flags")
    flags = [f for f in flags if _code(f)][:_MAX_FLAGS] if isinstance(flags, list) else []
    level = "V1" if status in ("pass_f2p", "pass_f2p_model", "pass_p2p", "fail") else None
    return {
        "verify_level": level,
        "verify_status": status,
        "verify_reason": _code(raw.get("verify_reason")) or "invalid_reason",
        "verify_n_candidates": _count(raw.get("verify_n_candidates")),
        "verify_n_f2p": _count(raw.get("verify_n_f2p")),
        "verify_ms": _count(raw.get("verify_ms")),
        "verify_sandboxed": raw.get("verify_sandboxed") is True,
        "verify_flags": flags,
    }


def verify_row(uid: str, result, *, task_id: str | None = None, trace_id: str | None = None) -> dict:
    """The ledger row for one ``toolkit.verify_unit.UnitResult`` (duck-typed: verify_status,
    reason, n_candidates, n_f2p, ms, sandboxed, flags). Pure; PR C decides who appends it.
    ``task_id`` / ``trace_id`` (P1.10, ids only) are added as extra keys when given."""
    verify = _clean_verify({
        "verify_status": result.verify_status, "verify_reason": result.reason,
        "verify_n_candidates": result.n_candidates, "verify_n_f2p": result.n_f2p,
        "verify_ms": result.ms, "verify_sandboxed": result.sandboxed, "verify_flags": result.flags,
    })
    if verify is None:
        raise ValueError(f"unknown verify_status {result.verify_status!r}")
    row = {"unit_id": uid, "verify": verify}
    from llm_router import call_identity as _ci

    for key, value in (("task_id", task_id), ("trace_id", trace_id)):
        clean = _ci.clean_id(value)
        if clean is not None:
            row[key] = clean
    return row


def record_verify(uid: str, result, *, task_id: str | None = None, trace_id: str | None = None) -> None:
    """Append one verify row (O_APPEND, 0600). The ids are the dispatching call's (the verify
    worker is another process, so ``verify_queue`` carries them in the marker); when none is
    given they come from the current scope, as for every other ledger writer (a ``gen-``
    stand-in when nothing names the task, which G3 counts as missing)."""
    if task_id is None or trace_id is None:
        from llm_router import call_identity as _ci

        _task, _trace = _ci.row_ids(None)
        task_id, trace_id = task_id or _task, trace_id or _trace
    row = verify_row(uid, result, task_id=task_id, trace_id=trace_id)
    path = _north_star_units_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_verify_records(rows: list[dict] | None = None) -> dict[str, dict]:
    """``unit_id -> verify dict`` from the ledger, last record wins."""
    out: dict[str, dict] = {}
    for row in (_load_north_star_ledger() if rows is None else rows):
        uid = row.get("unit_id")
        if row.get("lever") is not None or not isinstance(uid, str):
            continue
        verify = _clean_verify(row.get("verify"))
        if verify is not None:
            out[uid] = verify
    return out


# `delegated` means Codex was dispatched and returned, NOT that its result was
# kept (audit C6: all 16 "used" codex rows were bare dispatch records). The
# used/redone verdict for this kind belongs to the release-time outcome audit
# (PLAN Phase 0.1); at runtime it stays `unknown`, still counted as attempted
# so the dispatch rate remains measurable.
_CODEX_ATTEMPT_OUTCOMES = {
    "delegated": (OUTCOME_UNKNOWN, "agent_route_codex_delegated"),
    "codex_failed": (OUTCOME_DISCARDED, "agent_route_codex_failed"),
    # Codex ran and its reply reported blocked or read-only work, so agent-route did not deliver it and let the
    # Agent call through (BIND F5). An invocation whose output was thrown away: counting it as attempted and
    # discarded keeps those runs in the denominator instead of letting them vanish.
    "codex_blocked": (OUTCOME_DISCARDED, "agent_route_codex_blocked"),
}


def _agent_route_codex_units_for_session(sid: str, rows: list[dict]) -> list[Unit]:
    """One unit per north_star_units.jsonl row for THIS session whose
    recorded outcome reflects an actual Codex invocation (see the module
    docstring's kind description for why decision-only rows — unsuitable,
    budget_exhausted, codex_unavailable — are skipped, not counted)."""
    units: list[Unit] = []
    for row in rows:
        if row.get("session_id") != sid or row.get("lever") != "agent_route_codex":
            continue
        mapped = _CODEX_ATTEMPT_OUTCOMES.get(row.get("outcome"))
        if mapped is None:
            continue
        outcome, signal = mapped
        units.append(Unit(
            kind=UNIT_AGENT_ROUTE_CODEX, session_id=sid, ts=row.get("ts"),
            outcome=outcome, signal=signal, confidence="high",
            task_type=row.get("task_type"), model=row.get("model") or None,
            kind_stamp=row.get("session_kind"),
        ))
    return units


def _scan_proxy_ledger(*, backfill: bool = False) -> tuple[dict[str, dict], "session_kind.KindIndex"]:
    """One pass over the proxy ledger: ``msg_id -> row`` for every served row, and
    the session-kind index built from the kinds those rows were stamped with. One
    pass because the ledger is large (18 MB on a busy machine) and ``build_sessions``
    runs on the Stop hook.

    ``backfill`` says whether the returned index may fall back to the session-kind
    backfill sidecar (``session_kind_backfill.jsonl``) for a session with no live
    evidence. Off by default: this scan runs on hot paths (see ``build_sessions``)
    and only ``llm-router kpi`` consumes the resolved kind."""
    path = paths.state_path("proxy_calls.jsonl")
    served: dict[str, dict] = {}
    kinds = session_kind.KindIndex(backfill=backfill)
    for row in _iter_jsonl(path):
        if not isinstance(row, dict):
            continue
        kinds.add(row.get("session_id"), row.get("session_kind"))
        if row.get("decision") == "served" and isinstance(row.get("msg_id"), str):
            served[row["msg_id"]] = row
    return served, kinds


def _load_proxy_served() -> dict[str, dict]:
    """``msg_id -> row`` for every served row of the proxy ledger."""
    return _scan_proxy_ledger()[0]


_REJECTED_MARKERS = ("doesn't want to proceed", "[Request interrupted")


def _judge_proxy_turn(msg_id: str, records: list[dict]) -> tuple[str, str]:
    """(outcome, signal) for one proxy-served assistant message. See
    PROXY-SERVED TURNS in the module docstring."""
    use_ids: set[str] = set()
    last_idx = -1
    for i, obj in enumerate(records):
        if obj.get("type") == "assistant" and (obj.get("message") or {}).get("id") == msg_id:
            last_idx = i
            use_ids |= {tu.get("id") for tu in _assistant_tool_uses(obj) if tu.get("id")}
    results: dict[str, dict] = {}
    next_human: str | None = None
    for obj in records[last_idx + 1:]:
        if obj.get("type") != "user":
            continue
        text, tool_results = _user_text_and_tool_results(obj)
        for r in tool_results:
            if r.get("tool_use_id") in use_ids:
                results[r["tool_use_id"]] = r
        if not tool_results and text is not None and next_human is None:
            next_human = text
            break
    if next_human is not None and _EXPLICIT_CLAUDE_PREFIX_RE.match(next_human):
        return OUTCOME_REDO, "proxy_explicit_claude_redo"
    if not use_ids:
        return OUTCOME_USED, "proxy_served_text"
    if set(results) != use_ids:
        return OUTCOME_UNKNOWN, "proxy_tool_result_missing"
    for r in results.values():
        text = _tool_result_text(r)
        if any(m in text for m in _REJECTED_MARKERS):
            return OUTCOME_REDO, "proxy_tool_rejected"
        if r.get("is_error"):
            return OUTCOME_REDO, "proxy_tool_error"
    return OUTCOME_USED, "proxy_tool_result_ok"


# ── sub-agent join ──────────────────────────────────────────────────────────

def _load_agent_calls() -> list[dict]:
    """Union of ``agent_calls.json`` (50-cap) and ``agent_calls_ledger.jsonl``
    (30-day append-only) — see the module docstring's JOIN section for why
    the ledger is unioned in. Deduplicated on ``(session_id, timestamp,
    prompt)``: both files are appended from the identical entry dict at spawn
    time (``hooks/agent-route.py``'s ``_log_agent_call``), and neither carries
    any other id.
    """
    calls: list[dict] = []
    seen: set[tuple] = set()

    def _add_all(entries) -> None:
        for c in entries:
            if not isinstance(c, dict):
                continue
            key = (c.get("session_id"), c.get("timestamp"), c.get("prompt"))
            if key in seen:
                continue
            seen.add(key)
            calls.append(c)

    p = paths.state_path("agent_calls.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        _add_all(data.get("calls") if isinstance(data, dict) else [])
    except (OSError, ValueError):
        pass

    lp = paths.state_path("agent_calls_ledger.jsonl")
    try:
        lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        _add_all([row])

    return calls


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def find_parent_session(child_first_text: str, child_first_ts: float | None,
                         child_session_id: str, agent_calls: list[dict]) -> str | None:
    """Best-effort join: child -> the parent that spawned it, or None.

    See the module docstring's JOIN section for the exact rule and its known
    limitation (no child id is ever logged, so this is a heuristic).
    """
    if child_first_ts is None or not child_first_text:
        return None
    child_norm = _norm(child_first_text)
    best: tuple[float, str] | None = None
    for call in agent_calls:
        sid = call.get("session_id")
        prompt = call.get("prompt")
        ts = call.get("timestamp")
        if not sid or sid == child_session_id or not isinstance(prompt, str):
            continue
        if not isinstance(ts, (int, float)):
            continue
        delta = child_first_ts - ts
        if not (0 <= delta <= _JOIN_WINDOW_S):
            continue
        prompt_norm = _norm(prompt)
        if not prompt_norm or not child_norm.startswith(prompt_norm[:min(len(prompt_norm), 120)]):
            continue
        if best is None or delta < best[0]:
            best = (delta, sid)
    return best[1] if best else None


# ── per-session assembly ─────────────────────────────────────────────────────

def _session_files(root: Path | None = None) -> list[Path]:
    root = root if root is not None else claude_projects_dir()
    return sorted(Path(p) for p in glob.glob(str(root / "*" / "*.jsonl")))


def _subagent_files(root: Path | None = None) -> list[tuple[Path, str, str]]:
    """``(transcript, parent session id, project dir name)`` for every sub-agent transcript Claude Code
    writes today: ``<project>/<session>/subagents/**/agent-*.jsonl`` (workflow agents sit one level
    deeper, under ``subagents/workflows/wf_*``). The parent session is the directory name, so no
    heuristic join is needed (the legacy layout, a top-level file per sub-agent, still uses one)."""
    root = root if root is not None else claude_projects_dir()
    out: list[tuple[Path, str, str]] = []
    for p in sorted(glob.glob(str(root / "*" / "*" / "subagents" / "**" / "agent-*.jsonl"), recursive=True)):
        path = Path(p)
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            continue
        out.append((path, parts[1], parts[0]))
    return out


# ── the sub-agent index: a steady-state scan re-reads only the files that changed ─────────────────
#
# Decoding every record of every sub-agent transcript is what the opt-in scan costs (a week of a busy
# session holds hundreds of files; ``statusline --refresh`` measured +3 s per run for it). The unit
# builder needs three facts of a plain message (id, model, time), so they are kept per file, keyed by
# the file's state ``(size, mtime_ns)``: an unchanged file is never decoded again. A file with an MCP
# call is always read in full (its units take a model from the routing table, a verdict from the
# records that follow, and a fold against the edit ledger: all state outside the file), and so is a
# file that holds a message a proxy served (its verdict is read from the records).

SUBAGENT_INDEX_NAME = "northstar_subagent_index.json"
_SUBAGENT_INDEX_VERSION = 1


def _subagent_extract(records: list[dict]) -> dict:
    """What the unit builder needs of one sub-agent file, in record order: ``msgs`` is ``[id, model,
    ts]`` of the FIRST record of each message (later records of a message add no unit), ``mcp`` is
    whether any record holds an ``mcp__llm_router__`` tool call."""
    msgs: list[list] = []
    seen: set[str] = set()
    mcp = False
    for obj in records:
        if obj.get("type") != "assistant":
            continue
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        msg_id = message.get("id") if isinstance(message.get("id"), str) else ""
        model = message.get("model") if isinstance(message.get("model"), str) else None
        if not mcp:
            mcp = any((tu.get("name") or "").startswith("mcp__llm_router__") for tu in _assistant_tool_uses(obj))
        if msg_id:
            if msg_id in seen:
                continue
            seen.add(msg_id)
        msgs.append([msg_id, model, _ts_of(obj)])
    return {"mcp": mcp, "msgs": msgs}


def _load_subagent_index() -> dict[str, dict]:
    """``path -> {"sig", "mcp", "msgs"}`` from the index file; ``{}`` when it is absent, unreadable or
    written by another version (a derived file: the scan rebuilds it)."""
    try:
        data = json.loads(paths.state_path(SUBAGENT_INDEX_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("v") != _SUBAGENT_INDEX_VERSION or not isinstance(data.get("files"), dict):
        return {}
    return data["files"]


def _indexed_messages(entry: Any, sig: tuple[int, int]) -> list[list] | None:
    """The indexed messages of a file whose state is ``sig``, or None: no entry, another file state, an
    MCP-bearing file, or an entry that is not shaped as :func:`_subagent_extract` writes it."""
    if not isinstance(entry, dict) or entry.get("sig") != list(sig) or entry.get("mcp") is not False:
        return None
    msgs = entry.get("msgs")
    if not isinstance(msgs, list):
        return None
    for m in msgs:
        if not (isinstance(m, list) and len(m) == 3 and isinstance(m[0], str)
                and (m[1] is None or isinstance(m[1], str))
                and (m[2] is None or (isinstance(m[2], (int, float)) and not isinstance(m[2], bool)))):
            return None
    return msgs


def _save_subagent_index(files: dict[str, dict]) -> None:
    """Replace the index atomically. A failed write costs the next scan its speed, never a number."""
    path = paths.state_path(SUBAGENT_INDEX_NAME)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", opener=paths.private_opener) as fh:
            json.dump({"v": _SUBAGENT_INDEX_VERSION, "files": files}, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            return


def _load_mcp_models(db_path: Path | None = None, days: int | None = None) -> dict[str, str]:
    """``tool_use_id -> model`` of the router row that answered that MCP call.

    ``routing_decisions.tool_use_id`` is the ``tool_use`` block id Claude Code sends the MCP server
    (``_meta["claudecode/toolUseId"]``), so it joins to the transcript block exactly. Several rows can
    name one id (an ``llm_edit`` retry, an ``llm_act`` planner step): they are one call, and the last
    SERVED row's model wins (``real_decision_sql``: not an error, cache hit, breaker or refusal).
    Read-only; ``{}`` when there is no database or no such column (nothing to join against is not a
    failure of the count). ``days`` bounds the read to rows a window of that many days can name (plus a
    day of slack), so a hot-path caller never reads the whole table."""
    import sqlite3

    path = db_path or paths.state_path("usage.db")
    if not Path(path).is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return {}
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_decisions)")}
        if not {"tool_use_id", "final_model"} <= cols:
            return {}
        where = "COALESCE(tool_use_id, '') != '' AND COALESCE(final_model, '') != ''"
        if "provenance" in cols:
            where += " AND provenance = 'runtime'"
        where += f" AND {real_decision_sql(conn)}"
        args: tuple = ()
        if days:
            where += " AND datetime(timestamp) >= datetime('now', ?)"
            args = (f"-{int(days) + 1} days",)
        rows = conn.execute(
            f"SELECT tool_use_id, final_model FROM routing_decisions WHERE {where} ORDER BY timestamp, id", args
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {str(tid): str(model) for tid, model in rows}


def _first_user_turn(records: list[dict]) -> tuple[str | None, float | None]:
    for obj in records:
        if obj.get("type") != "user":
            continue
        text, _results = _user_text_and_tool_results(obj)
        if text is None:
            continue
        return text, _ts_of(obj)
    return None, None


def build_sessions(days: int | None, root: Path | None = None,
                    session_id: str | None = None, *,
                    backfill: bool = False, subagents: bool = False,
                    tool_sessions: dict[str, str] | None = None) -> dict[str, SessionUnits]:
    """Assemble every real, non-synthetic session in the last `days` days.

    Sub-agent sessions that join to a parent are folded in (their turns
    become sidechain_call units under the parent, their dispatch prompt is
    NOT counted as a user_prompt). Unjoined sessions are reported standalone.

    ``backfill`` lets a unit's ``session_kind`` fall back to the backfill sidecar
    when its session has no tag file, stamp or agreeing proxy-row stamp. It is OFF
    by default because this function is reached from hot paths that never use the
    kind: the Stop hook (``current_session_line`` -> ``report``) and the quality
    breaker (``units()`` from the UserPromptSubmit, Agent and Stop hooks). Only
    ``llm-router kpi`` passes ``backfill=True``.

    ``subagents`` also reads the sub-agent transcripts under
    ``<project>/<session>/subagents/**/agent-*.jsonl`` into their parent session
    (parent = the directory name). Off by default for the same hot-path reason as
    ``backfill``: a busy session holds hundreds of MB of them. ``llm-router kpi`` passes it.

    A unit is one API MESSAGE: records sharing a ``message.id`` are one unit
    (deduped per session across its main and sub-agent files), a ``<synthetic>``
    record is none, and a record with no id stays one unit.

    ``tool_sessions``, when given, is filled with ``tool_use id -> session`` for every
    ``mcp__llm_router__*`` call the scan reads (the status line's 7-day local-OK figure joins a router row
    logged under ``unknown:mcp`` to the session that made the call). A file the sub-agent index
    serves holds no such call by construction, so nothing is missed. Nothing else changes.
    """
    root = root if root is not None else claude_projects_dir()
    cutoff = None
    if days:
        cutoff = datetime.now(timezone.utc).timestamp() - days * 86400

    files = _session_files(root)
    agent_calls = _load_agent_calls()
    debug_records = _parse_debug_log()
    edit_outcome_rows = _load_edit_outcomes()
    codex_ledger_rows = _load_north_star_ledger()
    proxy_served, kind_index = _scan_proxy_ledger(backfill=backfill)
    mcp_models: dict[str, str] | None = None   # read lazily: most windows hold no MCP call

    def _mcp_model(use_id: Any) -> str | None:
        nonlocal mcp_models
        if not use_id:
            return None
        if mcp_models is None:
            mcp_models = _load_mcp_models(days=days)
        return mcp_models.get(str(use_id))

    per_session: dict[str, SessionUnits] = {}
    parent_of: dict[str, str] = {}  # child session_id -> parent session_id
    # FALLBACK JOIN (module docstring): every llm_edit tool_use call across
    # every loaded session, tagged (owning target_sid, the Unit, its `files`
    # tool input) so a session_id-less ledger row can be matched by ts+file
    # against the WHOLE corpus, not just one session's calls.
    all_edit_calls: list[tuple[str, Unit, list[str]]] = []

    loaded: dict[str, list[dict]] = {}
    sandbox_of: dict[str, bool] = {}
    for path in files:
        sid = path.stem
        sandbox = bool(_sources._SANDBOX_PROJECT.match(path.parent.name))
        sandbox_of[sid] = sandbox
        if _sources.is_synthetic_session(sid):
            continue
        if sandbox:
            continue
        # Cheap pre-filter only. A file's mtime is its LAST write, so an
        # mtime before the cutoff proves every record in it is older too, and
        # skipping it can never drop an in-window unit. The converse does not
        # hold (a file touched today can hold units from last month), so the
        # authoritative window is the per-unit ts filter at the end.
        mtime = path.stat().st_mtime if path.exists() else None
        if cutoff is not None and mtime is not None and mtime < cutoff:
            continue
        loaded[sid] = list(_iter_jsonl(path))

    for sid, records in loaded.items():
        first_text, first_ts = _first_user_turn(records)
        parent = find_parent_session(first_text or "", first_ts, sid, agent_calls)
        if parent and parent in loaded:
            parent_of[sid] = parent

    def _root_of(s: str) -> str:
        seen = set()
        while s in parent_of and s not in seen:
            seen.add(s)
            s = parent_of[s]
        return s

    for sid in loaded:
        per_session.setdefault(_root_of(sid), SessionUnits(session_id=_root_of(sid)))

    # One unit per API message, per session: the ids already counted, across the session's main file,
    # its legacy children and its sub-agent files.
    seen_msg: dict[str, set[str]] = {}

    def _count_message(su: SessionUnits, target_sid: str, msg_id: str, model: str | None, ts: float | None,
                       kind: str, records: list[dict] | None) -> None:
        """The unit of one transcript record's message, once per ``message.id`` per session. ``records``
        (the file's) is read only for a message a proxy served; the sub-agent index passes None for a
        file that holds none."""
        # Claude Code writes one record per content block, all sharing message.id: the FIRST record
        # is the call, the rest add nothing (their tool_use blocks are still read by the caller).
        first_of_message = True
        if msg_id:
            ids = seen_msg.setdefault(target_sid, set())
            first_of_message = msg_id not in ids
            ids.add(msg_id)
        if first_of_message and not (model or "").startswith("<"):   # "<synthetic>": not an API call
            turn = Unit(kind=kind, session_id=target_sid, ts=ts, model=model)
            served = proxy_served.get(msg_id) if msg_id else None
            if served is not None:
                # A local backend answered this message: it carries the SERVED model, not the one
                # Claude Code asked for. One served call is one attempted unit.
                turn.lever = "proxy"
                turn.outcome, turn.signal = _judge_proxy_turn(served["msg_id"], records or [])
                turn.confidence = "high"
                turn.task_type = served.get("task_type")
                turn.model = served.get("model") or "proxy-served"
            su.units.append(turn)

    from llm_router import apply_credit
    apply_units_by_id: dict[str, tuple[Unit, dict]] = {}   # one unit per llm_apply tool_use id, every transcript

    def _set_apply(unit: Unit, call: dict) -> None:
        unit.program_replaced, unit.local_replaced = apply_credit.counts(call)
        # A conflict (one tool id, two different results) outranks a redo: neither copy is trusted, and the
        # label must not depend on which copy was read first.
        unit.outcome = (OUTCOME_UNKNOWN if call.get("conflict") else OUTCOME_REDO if call.get("redo")
                        else OUTCOME_USED if unit.program_replaced or unit.local_replaced else OUTCOME_UNKNOWN)
        unit.signal = ("apply_conflict" if call.get("conflict") else "claude_finished" if call.get("redo")
                       else "apply_credit" if "credit" in call else None)

    def _add_assistant(su: SessionUnits, target_sid: str, obj: dict, records: list[dict], kind: str,
                       edit_call_units: list[Unit], file_mcp_units: list[Unit], apply_calls: dict) -> None:
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        msg_id = message.get("id") if isinstance(message.get("id"), str) else ""
        model = message.get("model") if isinstance(message.get("model"), str) else None
        _count_message(su, target_sid, msg_id, model, _ts_of(obj), kind, records)
        for tu in _assistant_tool_uses(obj):
            name = tu.get("name") or ""
            if not name.startswith("mcp__llm_router__"):
                continue
            if tool_sessions is not None and isinstance(tu.get("id"), str):
                tool_sessions[tu["id"]] = target_sid
            tool_input = tu.get("input") if isinstance(tu.get("input"), dict) else {}
            if name == apply_credit.TOOL_NAME:
                cid = tu.get("id") if isinstance(tu.get("id"), str) else None
                call = apply_calls.get(cid, {}) if cid else {}
                if cid and cid in apply_units_by_id:   # a replayed record: one unit, merged like the status line
                    unit, merged = apply_units_by_id[cid]
                    folded = {cid: merged}
                    apply_credit.merge(folded, {cid: call})
                    apply_units_by_id[cid] = (unit, folded[cid])
                    _set_apply(unit, folded[cid])
                    continue
                unit = Unit(kind=UNIT_ROUTED_APPLY, session_id=target_sid, ts=_ts_of(obj))
                _set_apply(unit, call)
                su.units.append(unit)
                if cid:
                    apply_units_by_id[cid] = (unit, dict(call))
                continue
            mcp_unit = Unit(
                kind=UNIT_ROUTED_MCP, session_id=target_sid, ts=_ts_of(obj),
                outcome=OUTCOME_UNKNOWN, model=_mcp_model(tu.get("id")),
                task_type=tool_input.get("task") if isinstance(tool_input, dict) else None,
            )
            su.units.append(mcp_unit)
            file_mcp_units.append(mcp_unit)
            if name == _LLM_EDIT_TOOL_NAME:
                edit_call_units.append(mcp_unit)
                raw_files = tool_input.get("files") if isinstance(tool_input, dict) else None
                files_list = [f for f in raw_files if isinstance(f, str)] if isinstance(raw_files, list) else []
                all_edit_calls.append((target_sid, mcp_unit, files_list))

    # The sub-agent transcripts of the current layout (opt-in, see the docstring), read BEFORE the per-file
    # ledger folds below so an llm_edit made inside a sub-agent is deduped against its ledger row like the
    # main thread's. Each belongs to the session whose directory holds it, however that session itself
    # folded (it may be a legacy child). ONE file is in memory at a time: a busy session holds hundreds of
    # MB of them, and only the units (and the llm_edit calls the fold needs) outlive a file.
    sub_edit_calls: dict[str, list[Unit]] = {}
    if subagents:
        # An unchanged file is not decoded again (the sub-agent index above): a file whose state matches its
        # entry, with no MCP call and no message a proxy served, yields its units from the entry alone.
        index = _load_subagent_index()
        index_changed = False
        listing = _subagent_files(root)
        for path, parent, project in listing:
            if _sources.is_synthetic_session(parent) or _sources._SANDBOX_PROJECT.match(project):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if cutoff is not None and st.st_mtime < cutoff:
                continue  # the same cheap pre-filter as the top-level files above
            target_sid = _root_of(parent)
            if session_id and target_sid != session_id:
                continue  # one session asked for: another session's sub-agents are never read
            su = per_session.setdefault(target_sid, SessionUnits(session_id=target_sid))
            sig = (st.st_size, st.st_mtime_ns)
            indexed = _indexed_messages(index.get(str(path)), sig)
            if indexed is not None and not (proxy_served and any(m[0] in proxy_served for m in indexed)):
                for msg_id, model, ts in indexed:
                    _count_message(su, target_sid, msg_id, model, ts, UNIT_SIDECHAIN, None)
                continue  # no MCP call in it, so there is nothing for the folds below to add
            records = list(_iter_jsonl(path))
            apply_calls = apply_credit.transcript(records)
            edit_call_units: list[Unit] = []
            file_mcp_units: list[Unit] = []
            for obj in records:
                if obj.get("type") == "assistant":   # a sub-agent's user records are its brief and tool results
                    _add_assistant(su, target_sid, obj, records, UNIT_SIDECHAIN, edit_call_units, file_mcp_units, apply_calls)
            sub_edit_calls.setdefault(target_sid, []).extend(edit_call_units)
            _judge_routed_mcp(su, records, file_mcp_units)
            index[str(path)] = {"sig": list(sig), **_subagent_extract(records)}
            index_changed = True
        # forget the files of this root that are gone; another root's entries (another project dir) stay
        prefix = str(root) + os.sep
        live = {str(p) for p, _parent, _project in listing}
        for key in [k for k in index if k.startswith(prefix) and k not in live]:
            del index[key]
            index_changed = True
        if index_changed:
            _save_subagent_index(index)

    for sid, records in loaded.items():
        target_sid = _root_of(sid)
        is_child = sid != target_sid
        su = per_session[target_sid]
        if is_child:
            su.folded_children.append(sid)

        apply_calls = apply_credit.transcript(records)
        assistant_turns = [o for o in records if o.get("type") == "assistant"]
        skip_first_user = is_child  # dispatch prompt is not a human user_prompt

        first_user_seen = False
        edit_call_units: list[Unit] = []
        file_mcp_units: list[Unit] = []
        for obj in records:
            if obj.get("type") == "user":
                text, _results = _user_text_and_tool_results(obj)
                if text is None:
                    continue
                is_dispatch = skip_first_user and not first_user_seen
                first_user_seen = True
                if is_dispatch:
                    continue
                if _sources.classify_drop(text, sid, sandbox_of.get(sid, False)):
                    continue
                su.units.append(Unit(kind=UNIT_USER_PROMPT, session_id=target_sid, ts=_ts_of(obj)))
            elif obj.get("type") == "assistant":
                kind = UNIT_SIDECHAIN if is_child else UNIT_CLAUDE_MAIN
                _add_assistant(su, target_sid, obj, records, kind, edit_call_units, file_mcp_units, apply_calls)

        _judge_routed_mcp(su, records, file_mcp_units)

        draft_units = _debug_units_for_session(sid, debug_records)
        _fill_unresolved_drafts_from_transcript(draft_units, assistant_turns)
        _judge_direct_units(draft_units, records)
        su.units.extend(draft_units)

        su.units.extend(_agent_route_codex_units_for_session(sid, codex_ledger_rows))

        edit_rows_for_sid = [r for r in edit_outcome_rows if r.get("session_id") == sid]
        if edit_rows_for_sid:
            # the session's own llm_edit calls, plus its sub-agents' (the ledger row carries the session
            # id the MCP server saw, which is the parent's): one call is one routed_edit row, not two units
            _fold_edit_ledger(su, edit_call_units + sub_edit_calls.get(sid, []), edit_rows_for_sid)

    # FALLBACK JOIN: rows no session_id-keyed pass above could ever claim,
    # because `r.get("session_id") == sid` is false for every real sid when
    # the row's session_id is None or "" (edit_ledger.record_edit_outcome
    # writes null when session_store.resolve_session_id() can't resolve one).
    orphan_rows = [r for r in edit_outcome_rows if not r.get("session_id")]
    if orphan_rows:
        _fold_orphan_edit_rows(per_session, all_edit_calls, orphan_rows)

    if cutoff is not None:
        # The window is per UNIT, on its own ts (audit C7: filtering by file
        # mtime alone let every unit of any recently-touched file through, so
        # the 1-, 7- and 30-day "used" counts were identical). A unit with no
        # ts cannot be shown to fall inside the window, so it is left out.
        for sid in list(per_session):
            su = per_session[sid]
            su.units = [u for u in su.units if u.ts is not None and u.ts >= cutoff]
            if not su.units:
                del per_session[sid]

    if session_id:
        per_session = {k: v for k, v in per_session.items() if k == session_id}

    # Stamp each unit with its session's kind (see the session_kind module for the
    # precedence). The tag file is read once per session.
    for su in per_session.values():
        for u in su.units:
            res = kind_index.resolve(su.session_id, stamp=u.kind_stamp)
            u.session_kind, u.session_kind_source = res.kind, res.source
    return per_session


def _judge_routed_mcp(su: SessionUnits, records: list[dict], units: list[Unit] | None = None) -> None:
    """Signal (c): shingle-overlap reuse for each routed_mcp unit of ``records``' file.

    ``units`` are that file's routed_mcp units in record order (the pairing below is by position).
    Without them the session's own routed_mcp units are used, which is right only while one file feeds
    the session: with sub-agent files folded in, another file's units would shift every pair."""
    tool_use_ids = set()
    for obj in records:
        if obj.get("type") != "assistant":
            continue
        for tu in _assistant_tool_uses(obj):
            name = tu.get("name") or ""
            if name.startswith("mcp__llm_router__") and name != "mcp__llm_router__llm_apply" and tu.get("id"):
                tool_use_ids.add(tu["id"])

    result_text_by_use_id: dict[str, str] = {}
    for obj in records:
        if obj.get("type") != "user":
            continue
        _text, results = _user_text_and_tool_results(obj)
        for r in results:
            use_id = r.get("tool_use_id")
            if use_id in tool_use_ids:
                result_text_by_use_id[use_id] = _tool_result_text(r)

    assistant_by_ts = sorted(
        ((_ts_of(o), o) for o in records if o.get("type") == "assistant" and _ts_of(o) is not None),
        key=lambda t: t[0],
    )

    routed_units = units if units is not None else [u for u in su.units if u.kind == UNIT_ROUTED_MCP]
    idx = 0
    for obj in records:
        if obj.get("type") != "assistant":
            continue
        for tu in _assistant_tool_uses(obj):
            name = tu.get("name") or ""
            if not name.startswith("mcp__llm_router__") or name == "mcp__llm_router__llm_apply":
                continue
            if idx >= len(routed_units):
                break
            unit = routed_units[idx]
            idx += 1
            use_id = tu.get("id")
            result_text = result_text_by_use_id.get(use_id, "")
            call_ts = _ts_of(obj)
            following = next(
                (o for ts, o in assistant_by_ts if ts is not None and call_ts is not None and ts > call_ts),
                None,
            )
            if not result_text or following is None:
                continue  # leave as unknown: no evidence either way
            next_text = _assistant_text(following)
            has_further_work = bool(next_text.strip()) or any(
                (b.get("name") or "") in ("Edit", "Write", "NotebookEdit")
                for b in _assistant_tool_uses(following)
            )
            frac = _reuse_fraction(result_text, next_text)
            if frac >= TOOL_REUSE_THRESHOLD:
                unit.outcome, unit.signal, unit.confidence = OUTCOME_USED, "tool_result_reused", "medium"
            elif has_further_work:
                unit.outcome, unit.signal, unit.confidence = OUTCOME_REDO, "tool_result_reused", "medium"
            # else: leave OUTCOME_UNKNOWN


# ── public surface ───────────────────────────────────────────────────────────

def units(days: int | None = 30, session_id: str | None = None,
          root: Path | None = None, *, backfill: bool = False,
          verify_records: bool = False, subagents: bool = False,
          tool_sessions: dict[str, str] | None = None, include_apply: bool = False) -> Iterator[dict]:
    """One dict per classified unit. ``include_apply=True`` also yields the informational
    ``routed_apply`` units (llm_apply credits); every other caller never sees them. See the module docstring for the shape.
    ``backfill=True`` lets ``session_kind`` resolve from the backfill sidecar as a
    last resort (``session_kind_source == "backfill"``); see ``build_sessions``.
    ``verify_records=True`` attaches the ledger's verify records as ``verify`` (SHADOW,
    opt-in: the strict-used rule reads ``verify``, so NS and D2 never see a record until the
    verifier is wired in on purpose: ``llm-router kpi`` passes ``NS_ATTACH_VERIFY_RECORDS``).
    ``subagents=True`` also reads the sub-agent transcripts (see ``build_sessions``);
    ``tool_sessions`` is filled as there."""
    sessions = build_sessions(days=days, root=root, session_id=session_id, backfill=backfill,
                              subagents=subagents, tool_sessions=tool_sessions)
    verify = load_verify_records() if verify_records else {}
    for sid in sorted(sessions):
        su = sessions[sid]
        ordered = sorted(su.units, key=lambda u: (u.ts is None, u.ts if u.ts is not None else 0.0))
        for u in ordered:
            if u.kind == UNIT_ROUTED_APPLY and not include_apply:
                continue
            d = u.to_dict()
            if d["unit_id"] in verify:
                d["verify"] = dict(verify[d["unit_id"]])
            yield d


def local_shadow_units(days: int | None = 30, db_path: Path | None = None, *,
                       all_providers: bool = False) -> Iterator[dict]:
    """Local work as ``local_shadow`` rows, derived from ``usage.db``.

    Source: ``routing_decisions`` rows with ``provenance='runtime'`` (the MCP
    ``llm()`` / ``llm_edit`` path, written by ``router.py``'s finalizer, and the hook's
    DIRECT / agent-route rows written by ``log_direct_to_db``) served by
    ``final_provider='ollama'``. Derived rather than emitted: the rows already exist,
    so there is no new write path to fail, drift or double-count. Read-only.

    Never part of ``units()``, so never part of NS, D1, D2 or ``report()``. Each
    dict: session_id, ts (iso8601), kind, lever, task_type, complexity, model,
    latency_ms, outcome (always ``unknown`` here; ``offload_share`` judges it),
    provenance ("runtime"), shadow_tier, tool_use_id (the MCP call's ``tool_use`` id,
    None on rows written before ``call_identity`` or with no MCP call), success (the
    router's own 0/1 verdict on the answer, None when the column is absent), provider
    (``final_provider``), reason_code (``direct`` marks the hook's DIRECT rows).

    ``all_providers`` (P1.9 offload per action) drops the ``final_provider = 'ollama'`` filter: the same
    runtime rows served by any provider (Gemini, Codex, ...). Default False: every existing caller is unchanged.
    """
    import sqlite3

    path = db_path or paths.state_path("usage.db")
    if not Path(path).is_file():
        return
    where = "provenance = 'runtime'" + ("" if all_providers else " AND final_provider = 'ollama'")
    args: tuple = ()
    if days:
        where += " AND timestamp >= datetime('now', ?)"
        args = (f"-{int(days)} days",)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_decisions)")}
        where += f" AND {real_decision_sql(conn)}"
        sid = "session_id" if "session_id" in cols else "NULL"
        tier = "shadow_tier" if "shadow_tier" in cols else "NULL"
        tool = "tool_use_id" if "tool_use_id" in cols else "NULL"
        ok = "success" if "success" in cols else "NULL"
        prov = "final_provider" if "final_provider" in cols else "NULL"
        reason = "reason_code" if "reason_code" in cols else "NULL"
        rows = conn.execute(
            f"SELECT {sid}, timestamp, task_type, complexity, final_model, latency_ms, {tier}, {tool}, {ok}, "
            f"{prov}, {reason} "
            f"FROM routing_decisions WHERE {where} ORDER BY timestamp, id", args,
        ).fetchall()
    except sqlite3.Error:
        return
    finally:
        conn.close()
    for session, ts, task_type, complexity, model, latency, shadow, tool_use, success, provider, reason_code in rows:
        try:
            iso = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
        except (TypeError, ValueError):
            iso = None
        yield {
            "session_id": None if is_unknown_session(session) else session,  # sentinel = no session (P0.8)
            "ts": iso, "kind": UNIT_LOCAL_SHADOW,
            "lever": _LEVER_OF_KIND[UNIT_LOCAL_SHADOW], "task_type": task_type,
            "complexity": complexity, "model": model, "latency_ms": latency,
            "outcome": OUTCOME_UNKNOWN, "provenance": "runtime", "shadow_tier": shadow,
            "tool_use_id": tool_use, "success": success, "provider": provider, "reason_code": reason_code,
        }


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    k = (len(vals) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def report(days: int | None = 30, session_id: str | None = None, root: Path | None = None, *,
           subagents: bool = False) -> dict:
    """The northstar report, computed from ``units()`` so the two cannot disagree.

    {"window_days": N, "generated_at": iso8601,
     "aggregate": {"n_sessions": int, "median": float|null, "p25": float|null,
                   "max": float|null, "too_few": bool,
                   "strict_median": float|null, "strict_p25": float|null,
                   "strict_max": float|null, "strict_blind": bool},
     "sessions": [{"session_id", "units", "used", "attempted", "unknown",
                   "redo", "share", "strict_used", "strict_share",
                   "strict_blind"}, ...],
     "by_kind": {"<kind>": {"units", "attempted", "used", "redo", "unknown"}}}

    ``redo`` here folds both ``redo`` and ``discarded`` unit outcomes
    together (this schema carries no separate "discarded" field; ``units()``
    exposes the finer distinction for consumers that want it).

    BLIND (owner decision D-364). A session whose units carry no verifier VERDICT
    (``has_verdict``) has an unobservable strict numerator: its row says
    ``strict_blind: true`` and ``strict_share: null`` (not ``0.0``), and the
    ``strict_*`` aggregate leaves it out. ``aggregate.strict_blind`` is true when
    sessions with enough units exist and every one of them is blind. ``strict_used``
    stays the COUNT of units that passed the strict rule (0 is a true count; it is
    the share that cannot be stated). ``units()`` is called with the seam
    ``NS_ATTACH_VERIFY_RECORDS``. ``subagents`` is False by default because
    ``report()`` serves the Stop line, a hot path, which counts main-file units only;
    ``llm-router northstar`` (not a hot path) passes True so its n is the n of
    ``llm-router kpi`` and the status line: sub-agent calls included.
    """
    per_session_counts: dict[str, dict[str, int]] = {}
    by_kind: dict[str, dict[str, int]] = {
        k: {"units": 0, "attempted": 0, "used": 0, "redo": 0, "unknown": 0} for k in ALL_KINDS
    }

    for u in units(days=days, session_id=session_id, root=root, verify_records=NS_ATTACH_VERIFY_RECORDS,
                   subagents=subagents):
        sid = u["session_id"]
        c = per_session_counts.setdefault(
            sid, {"units": 0, "used": 0, "attempted": 0, "unknown": 0, "redo": 0,
                  "strict_used": 0, "verdicts": 0},
        )
        c["units"] += 1
        if has_verdict(u):
            c["verdicts"] += 1
        kind = u["kind"]
        bk = by_kind[kind]
        bk["units"] += 1
        if kind in ATTEMPTED_KINDS or u["lever"] == "proxy":
            c["attempted"] += 1
            bk["attempted"] += 1
            if is_strict_used(u):  # the kpi NS numerator (PLAN M0.2)
                c["strict_used"] += 1
            outcome = u["outcome"]
            if outcome == OUTCOME_USED:
                c["used"] += 1
                bk["used"] += 1
            elif outcome in _REDO_LIKE_OUTCOMES:
                c["redo"] += 1
                bk["redo"] += 1
            elif outcome == OUTCOME_UNKNOWN:
                c["unknown"] += 1
                bk["unknown"] += 1

    session_rows = []
    shares = []
    strict_shares = []
    for sid, c in sorted(per_session_counts.items()):
        share = (c["used"] / c["units"]) if c["units"] >= MIN_UNITS and c["units"] else None
        blind = c["verdicts"] == 0          # D-364: no verdict, so the strict numerator cannot be observed
        strict_share = (c["strict_used"] / c["units"]) if share is not None and not blind else None
        session_rows.append({
            "session_id": sid,
            "units": c["units"],
            "used": c["used"],
            "attempted": c["attempted"],
            "unknown": c["unknown"],
            "redo": c["redo"],
            "share": share,
            "strict_used": c["strict_used"],
            "strict_share": strict_share,
            "strict_blind": blind,
        })
        if share is not None:
            shares.append(share)
            if strict_share is not None:
                strict_shares.append(strict_share)

    # median/p25/max are the heuristic ``outcome == used`` share, kept for the JSON
    # report and kpi diagnostics. The strict_* keys are the NS that user surfaces
    # show (P0.8-b, plan §1.2): same sessions, strict numerator.
    aggregate = {
        "n_sessions": len(session_rows),
        "median": statistics.median(shares) if shares else None,
        "p25": _percentile(shares, 25) if shares else None,
        "max": max(shares) if shares else None,
        "too_few": len(shares) < 1,
        "strict_median": statistics.median(strict_shares) if strict_shares else None,
        "strict_p25": _percentile(strict_shares, 25) if strict_shares else None,
        "strict_max": max(strict_shares) if strict_shares else None,
        # sessions with enough units exist, and none of them has a verdict behind its strict share
        "strict_blind": bool(shares) and not strict_shares,
    }
    return {
        "window_days": days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "aggregate": aggregate,
        "sessions": session_rows,
        "by_kind": by_kind,
    }


def current_session_line(session_id: str, root: Path | None = None) -> str:
    """The Stop-line's compact item: 'north star (strict) 12% (n=87)', 'too few to tell', or the blind item.

    P0.8 (NFR-NUM): the share is the strict rule (``is_strict_used``), the same
    numerator ``llm-router kpi`` reports as NS. It was the heuristic ``outcome ==
    used``, so this line and kpi could show two different north stars for one
    session. The heuristic stays a kpi diagnostic only.

    Bounded to a 2-day window: this runs on every Stop event (every turn), and
    an unbounded ``days=None`` scan walks the ENTIRE ~/.claude/projects history
    (2.76s over 30 days / 310 sessions on this machine, measured 2026-09-27,
    and only grows). The current session's own file was just written to, so
    it always clears a 2-day cutoff; the same window also bounds the sub-agent
    join search to recent activity, which is the only activity a live Stop
    hook could plausibly need to fold in.

    Never reads the session-kind backfill sidecar: this line shows a share, not a
    kind, and ``report()`` -> ``units()`` leaves ``backfill`` off (its default).
    ``tests/test_session_kind_backfill.py`` pins zero ``load_sidecar`` calls here.

    BLIND (owner decision D-364): with no verifier verdict among the session's units the strict
    share cannot be observed, so the item is ``STOP_LINE_BLIND`` (no n), never ``0%``. It keeps
    reading main-file units only: no sub-agent transcript is scanned on this path.
    """
    try:
        data = report(days=2, session_id=session_id, root=root)
        rows = data["sessions"]
        row = rows[0] if rows else None
        if row is None:
            return "north star: no data"
        n = row["units"]
        if n < MIN_UNITS:
            return f"north star: too few to tell (n={n})"
        if row["strict_blind"]:
            return STOP_LINE_BLIND
        pct = row["strict_share"] * 100
        return f"north star (strict) {pct:.0f}% (n={n})"
    except Exception:  # noqa: BLE001 — never break a caller that renders a line
        return "north star: unavailable"
