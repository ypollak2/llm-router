"""Per-call ledger for the proxy, and the metrics computed from it.

One row per ``POST /v1/messages`` that reached the proxy, written to
``<state>/proxy_calls.jsonl``. A row never holds a header value, a prompt, a
tool result or a reply; only shape, decision, timing and token counts. The
optional ``detail`` string (a fallback reason) is passed through
``secret_scrubber.scrub_text`` and cut to 200 chars.

Row fields:
  ts, session_id, msg_id, stream, requested_model
  task_id, trace_id
                  P1.10 (``call_identity``): the human request (the session's current
                  turn, the same id the hooks and MCP calls of that turn carry) and this
                  call's own uuid4 hex. Absent on rows written before P1.10.
  step_class      the kind of call (``proxy.steps.step_kind``): continuation |
                  turn_first | subagent_first | subagent_turn | harness_turn |
                  side_call. Rows written before GE1 hold continuation or null
                  (null = any other kind); rows written before TURNFIRST-1 hold
                  turn_first for every later sub-agent call and notification
                  turn too (docs/bugs/TURNFIRST-1.md). Whether a call may be
                  served is decided apart (``steps.step_class``). ``unknown``
                  when labelling raised (``step_error`` true; prev_tools,
                  prev_tool_class and step_ineligible are then empty); such a
                  call is forwarded without classification.
  step_error      true when the step labels could not be computed (fail-open)
  thread          STEP-SIDECALL-1: the Message Threads type the request carried
                  (create | continue), else null. A continue holds only the
                  messages after its anchor reply and no tools, so its labels
                  come from the parent reply (``is_main_thread`` is null when
                  the proxy never saw the parent). Absent on older rows.
  is_main_thread, is_first_call, turn_origin, tier_text_len
                  TURNFIRST-1 (``steps.turn_fields``), text-free: the call
                  carries the Agent/Task launcher and no sub-agent marker in
                  its system prompt or tools (TURNFIRST-2; rows written before
                  it count a general-purpose sub-agent as main thread); it is the conversation's
                  first call; where the newest user turn came from (typed |
                  subagent_brief | task_notification | command | other_tag,
                  null for a continuation or side call); the character length
                  of the text the tier classifier reads. Null on a failure and
                  absent on rows written before the fix.
  prev_tool_error true when a tool result in the newest user turn carries ``is_error``, false when none
                  does, null when the call is not a continuation (flag only, D-626)
  prev_tier_rewritten  true/false: the session's previous tier-decided Claude call was / was not a
                  rewrite (served != requested); null for its first call or after a proxy restart
                  (D-626: lets ``rewrite_quality`` compare what follows rewritten and other steps)
  prev_tools      names of the tool calls the newest tool results answer
  prev_tool_class ``proxy.tool_classes`` class of those calls (technical_op |
                  edit | exec | agent | web | other), null when not a
                  continuation. A Bash command is classified in memory and
                  never stored.
  prev_tool_targets list (at most 8) of ``{name, h}`` per tool call the newest
                  tool results answer: h is the first 12 hex of HMAC-SHA256
                  (per-install salt, normalised file path or Bash command),
                  null for other tools or an absent input. No raw path or
                  command is stored (``proxy.prev_targets``; D3 redo signal).
  step_ineligible a label, not a gate: what in a continuation the serving model
                  could not honour faithfully: media | server_tool |
                  forced_tool_choice; null otherwise. media and
                  forced_tool_choice also stop serving; server_tool does not
                  (``steps.step_ineligible``)
  decision        served | forwarded | fallback
  reason          why not served: routing_off | not_eligible | policy_kept |
                  budget_exceeded | memory_budget | local_queue_timeout (the
                  local queue wait used the budget; LLM_ROUTER_LOCAL_QUEUE) | local_busy (a run start's slot wait hit
                  LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S; goes to Claude at once, no pin; fields
                  queue_max_wait_s, queue_waited_ms) | backend_error | validation |
                  backend_unhealthy (skipped, no attempt: see backend_health) |
                  edit_to_claude (an Edit/Write reply from the raw tool-call
                  loop, never served) and, with ``--local-agent``,
                  task_type_unsuitable | multi_file_write | breaker_open |
                  edit_protocol_failed                      (None if served)
  backend_health  the backend-health breaker (``proxy.backend_health``), only
                  when it acted: {state: tripped|open|recovered|trial, trigger,
                  retry_in_s, probe_ok, probe_detail, probe_s}
  backend_error_kind  why the backend attempt failed, fixed vocabulary only (never runner text): runner_oom |
                  runner_compute_error | xml_parse | http_500 | empty_body | step_budget_exceeded | hedge_timeout |
                  truncated | unknown_tool | tool_args_invalid; absent when it did not fail or the
                  kind is ``other`` (the breaker info still says other).
                  backend_health.error_kind is the same kind on the breaker's trip / open info.
  xml_retry       1 only when the first local reply failed as xml_parse (Ollama could not parse the tool-call XML) and
                  the step was retried once within its budget (temperature 0.2, fixed seed; LLM_ROUTER_XML_RETRY=0 disables);
                  the row's outcome is the retry's. Absent otherwise.
  xml_retry_first_s  seconds the failed first attempt took (only with xml_retry).
  detail          short scrubbed error text for a fallback
  mr_summary.map_error  only when outcome is map_failed (P9): ``try=N kind=<http_nnn|empty_response|truncated|
                  ollama_error|other|no_reply>`` when the backend returned an error, or ``try=N exc=<ClassName>
                  [http=nnn]`` when the map call raised (status from the message or the exception's response.status_code). Fixed vocabulary, class name and status digits only,
                  <= 120 chars, never prompt or reply text. The background map (P18) does not write it.
  mr_summary.map_truncated  P9, only when > 0: map tries whose reply was cut off at num_predict (kind truncated). A truncated try
                  is treated like an invalid reply (it spends a try; two in a row give the extractive chunk), so it no longer ends the
                  move with map_failed and writes no map_error. Number only.
  mr_summary.map_output_tokens_max / map_output_tokens_sum  P9, when the backend reported them: the largest and the total
                  backend output token count over this move's map calls (truncated ones included). Numbers only.
  task_type, complexity, model      the policy's view and the serving model
  route_latency_s     time spent on the non-Claude attempt (served or not)
  upstream_latency_s  Anthropic time for a forwarded / fallback call
  added_latency_s     time the proxy added before Anthropic saw the call
                      (classification + a failed attempt); 0 when not tried
  upstream_status, usage (Anthropic usage, cache split), backend_usage
  usage            null (with ``usage_unknown`` = no_usage | truncated) on a 2xx
                   reply whose usage never arrived or whose stream ended before
                   the terminal message_delta: UNKNOWN, not zero
  served_blocks   e.g. ["tool_use:Read"] for a served reply
  mixed_history   history contains a proxy-served turn
  thinking_retry  Anthropic rejected the mixed history over thinking and the
                  proxy retried once with thinking off
  auth            oauth | api_key | none   (kind only; never the value)
  local_agent     with ``--local-agent``: the capability decision
                  ({route, reason, detail}) and, after the local call, the
                  verdict on its reply ({reply: {route, reason}})
  compaction      with ``--local-agent``: tool counts and names kept, the
                  retrieval method, estimated prompt tokens in/out (the real
                  count is backend_usage.prompt_tokens)
  edit_protocol, served_via   an edit-shaped step run through ``edit.py``'s
                  protocol: attempts and rejection kinds; ``edit_protocol``

Claude-tier rewrite fields (only when the proxy runs with ``--tiers on`` or
``--tiers conversation``; ``tier_mode`` -- ``off`` / ``on`` / ``conversation``
-- is written on every row, tiers on or off):
  served_model          the model the call was sent to (== requested_model
                        unless rewritten; the requested one again after a
                        rejected rewrite was retried)
  response_model        the model Anthropic's reply names: the rewrite checked
  tier, tier_reason     the tier chosen and why (``proxy.tiers`` REASON_*)
  tier_task_type, tier_complexity   the classifier's view of the newest prompt
                        (``tier_complexity`` after the complexity_knn move, when on)
  tier_complexity_score complexity_knn P(needs frontier); null unless the
                        policy sets ``complexity_knn: true`` and it scored
  tier_switch           the conversation moved to a different model
  tier_switch_cost_usd  estimated cache re-write that move cost (``cache_cost``)
  tier_body_rewrite     "haiku" when the body was rewritten for Haiku (thinking and
                        effort stripped, ``translate.for_haiku``); absent otherwise
  session_kind          organic | research | harness | headless, from the tag the
                        SessionStart hook persisted (llm_router.session_kind);
                        null = the session was never tagged. Tag only, never a filter.
  num_predict           output-token cap sent for a locally attempted step (local-agent mode only; absent
                        otherwise): 4096 for an organic, main-thread continuation whose pre-send estimate
                        is above 60,000 tokens, else 2048 (``local_mode.num_predict_for_step``)
  tier_proposed         the policy table's tier for (task_type, complexity) BEFORE
                        the no-upgrade clamp, thinking floor, escalation, stickiness
                        and quota pressure; null where the classifier did not run
  tier_policy_version   12-hex hash of claude_tiers.yaml + router version
                        (proxy.tiers.policy_version); null when tiers are off
  (session_kind, tier_proposed, tier_policy_version and tier_retry are present on
   EVERY row, null when not computed, so a missing key never has to be read as 0.)
  tier_retry            {status, detail}: Anthropic refused the rewritten call
                        and it was resent unchanged
  tier_phases_ms        {name: ms} for the phases that ran (PLAN v16 P0.9-e):
                        the decision (``classify``, ``quota_read``, ``stickiness``,
                        ``haiku_checks``; their sum is held to the PRD's 50 ms
                        heuristic bar) and context building beside it
                        (``trim`` and ``okf_attach`` on the local path, ``fold``
                        for the Haiku body rewrite). Names and numbers only;
                        absent = not run
  tier_detail           scrubbed error text when the decision itself failed, or
                        which signal/keep a fixed-reason decision came from
                        (escalation.REASON_*, or first_call /
                        long_first_prompt_floor under ``quota_pressure``)
  tier_quota_pressure   max(session, weekly) 0-1 the decision read from the
                        cached usage.json (``proxy.quota_pressure``); null
                        when unreadable or switched off
  tier_quota_state      ok / stale / unknown / off -- only ``ok`` drives the
                        ``quota_pressure`` step; the others change nothing
  tier_decision_s       time the decision added (wall time, classifier-shadow scheduling included)
  tier_shadow_schedule_ms
                        ms spent scheduling the classifier shadow call (``llm_shadow``); present
                        only on a row where one was scheduled; no request content (P09-13)
  tier_arm, tier_arm_assignment, tier_arm_reason, tier_arm_bucket, tier_arm_turn
                        D-31 Haiku experiment arm (``proxy.haiku_arm``); present only on a
                        turn whose hash fell inside ``haiku_arm_share``. ``tier_arm`` is the
                        arm name; ``tier_arm_assignment`` is ``treatment`` (served on Haiku
                        despite ``pinned_models``; ``tier_reason`` is ``haiku_rewrite``, so
                        GE4 shadow pairs and the Haiku watch pick it up) or ``ineligible``
                        (stayed ``config_pinned``), or ``treatment_retried_original`` (Haiku
                        4xx'd and the pinned model answered: NOT a Haiku row);
                        ``tier_arm_reason`` says why; ``tier_arm_turn`` is the turn id and
                        ``tier_arm_bucket`` is bucket(session_id, turn) = sha256(session|turn|salt)
                        as a full-precision fraction, so anyone can recompute the assignment. Absent = not in the arm

  lane_a_reason, lane_a_conf
                        Lane A (``proxy.lane_a``, D-285; default off). On EVERY continuation row, even
                        with the lane off: ``lane_a_reason`` is one of ``lane_a.REASONS`` (a closed set;
                        null if the value is not in it) and ``lane_a_conf`` is the engine's confidence on
                        the newest human prompt, or null when the engine did not run or gave none. Never
                        invented. ``eligible`` = every gate passed and a switch was off; ``served`` = the
                        Haiku tier answered. Turn-first / sub-agent rows from a pinned model carry them too.
  lane_a_body_sha       Lane A served rows only (PR3 repair): the sha256 of the client's original bytes, which the
                        Frontier replay must send unchanged; a pair whose replay sha differs is void (prereg section 3).

Cost fields, on EVERY row (``proxy.cost_accounting``; for rows written since #261,
null = unknown, never 0; rows written before #261 carry zeros for unknown usage):
  served_by, anthropic_usage, anthropic_cost_usd, counterfactual_cost_usd
                        which side answered, the REAL Anthropic usage (zeros
                        when local), its price, and the step's cost on the
                        requested model. Claude Code's own ``total_cost_usd``
                        is phantom on a proxied session: the ledger is the
                        source of truth.

``northstar`` joins ``msg_id`` of served rows to transcript assistant records
(``message.id``) to count those turns as routed.

The metrics are kept separate on purpose (spike, 2026-09-28: half the calls
routed saved about a fifth of the Anthropic cost, because cached re-reads are
already cheap). A routed share is never reported as a saving.

NET AVOIDED (redefined 2026-09-28, twice)
------------------------------------------
The previous ``est_avoided_usd`` priced every served step at the *median full
forwarded continuation call* of its session — i.e. it repriced the whole
cached prefix, once per served step, as if Anthropic would have re-read (or
re-written) it fresh each time. Reconciling against Claude Code's own
``total_cost_usd`` for real sessions showed this overstates avoided cost by
roughly an order of magnitude: a served step is a cheap cache *read* away from
a real call, not a whole new call. Renamed to ``net_avoided_usd`` and
redefined: the counterfactual, per served step, became the cached prefix it
would have read (from the last real Anthropic call *before* it in the
session, at the cache-read rate) plus its own reply length (from
``backend_usage``, priced as output), at whatever model the request named.

A same-day interleaved A/B (6 fixture tasks, routing off vs on, ``docs/proxy-
ab-2026-09-28.md``) found THIS formula still overstated: summed over the
on-arm sessions it predicted $0.2564 avoided against a realized (real
Anthropic-dollar) saving of $0.0799 — about 3x. Per-session decomposition
against the paired off-arm session showed the overstatement tracked one
thing: whether a served RUN (consecutive served steps between two real
Anthropic calls) was longer than one step. The two sessions where every run
was exactly one step already tracked the realized saving reasonably; every
session with a run of 2+ steps overstated it, worse the longer the run. The
mechanism: routing to a local model does not just avoid calls, it can also
CHANGE the trajectory — the on-arm sessions made 53 real+served calls against
32 on the paired off-arm runs of the same tasks. A run of N consecutive
served steps is one point where a real Anthropic call was deferred, not N:
the local model's own extra internal round trips inside that run exist
*because* it needed more turns than one Claude call would have there, not
because there were N separate opportunities to avoid a call. Pricing every
step in the run (the fix above) summed those internal turns as if each were
its own avoided call.

The counterfactual is now priced ONCE per run — the run's first priceable
step only — not once per served step in it; see :func:`_net_avoided`. That
structural fix (no fitted parameter; it follows from "a run is one deferred
call") cut the same A/B's overstatement from ~3.2x to ~1.9x ($0.1512 predicted
vs $0.0799 realized), confirmed on 2 pairs held out of the 4 used to find the
mechanism. The run's cost is then reduced by the extra cache-write the *next*
real Anthropic call paid to re-establish its cache across the served gap —
the toll the proxied session, not the counterfactual, actually incurred.

Toll method (owner decision D-B, 2026-12-06; replaces the D-612 control-call baseline). Source:
``llm-router-audits/anchor-2026-12-06/PHASE3.md``. The baseline method overcounted: grouped per
``session_id`` it paired a run with ANOTHER sub-agent conversation's next call, and it charged every
cache write above a mean, including the first call of a conversation that never had a cached prefix and
new tool-result content (7d to 2026-12-06 20:51Z, N=210 conversation runs: ledger-style toll $13.10 vs
$6.09 real re-write, of which cold conversations $4.40 and new content $1.86). The toll is now only the
re-write of previously cached context, per conversation (:func:`_rewrite_toll`).

Even after that fix, ``net_avoided_usd`` is an UPPER BOUND, not a realized
saving, and callers must render it as one: it prices only the local run's own
immediate cache-write toll, not any *other* extra real Anthropic calls the
changed trajectory induced elsewhere in the same session — a cost only a
paired A/B run on the same task, off vs on, can actually measure. The result
may also be negative: see :func:`_net_avoided`. :func:`paired_realized_saving`
computes that measured figure from two row sets (off, on) for the same task;
there is no single-arm substitute for it.
"""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Iterable
from pathlib import Path

from llm_router import paths, state_files
from llm_router.proxy.loop_guard import REASON_LOOP_GUARD

LEDGER_NAME = "proxy_calls.jsonl"

DECISION_SERVED = "served"
DECISION_FORWARDED = "forwarded"
DECISION_FALLBACK = "fallback"


def ledger_path() -> Path:
    return paths.state_path(LEDGER_NAME)


def auth_kind(headers) -> str:
    auth = headers.get("authorization") or ""
    if auth:
        value = auth[7:].strip() if auth.lower().startswith("bearer ") else auth.strip()
        return "oauth" if value.startswith("sk-ant-oat") else "bearer"
    if headers.get("x-api-key"):
        return "api_key"
    return "none"


_NORMALIZED_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens", "cache_creation_1h", "cache_creation_5m")


def normalize_usage(usage: dict | None) -> dict:
    """Anthropic usage -> flat ints, with the 5m/1h cache-write split.

    Idempotent, on purpose: a row's ``usage`` is stored ALREADY normalized
    (``_record_usage`` in ``server.py`` calls this once, before ``write_row``),
    so every reader that gets a row back — from a fresh request or from
    ``proxy_calls.jsonl`` — sees the flat shape, not Anthropic's raw one with
    its nested ``cache_creation`` dict. Re-deriving the 1h/5m split from a
    flat dict's (absent) ``cache_creation`` key used to silently zero
    ``cache_creation_1h`` and fold every 1h write into ``cache_creation_5m``
    at the cheaper rate — on every row read from disk, not a corner case,
    because that is the only way any caller ever sees a row. Found
    2026-09-28 reconciling the ledger against Claude Code's own
    ``total_cost_usd``: the flat rate alone (see ``pricing.py``) accounted
    for only part of the gap on a routing-off session with real 1h writes.
    """
    u = usage or {}
    if any(k in u for k in ("cache_creation_1h", "cache_creation_5m")):
        return {k: int(u.get(k) or 0) for k in _NORMALIZED_KEYS}
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    out = {
        "input_tokens": int(u.get("input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "cache_read_input_tokens": int(u.get("cache_read_input_tokens") or 0),
        "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens") or 0),
        "cache_creation_1h": int(cc.get("ephemeral_1h_input_tokens") or 0),
    }
    out["cache_creation_5m"] = max(0, out["cache_creation_input_tokens"] - out["cache_creation_1h"])
    return out


def scrub_detail(text: str | None) -> str | None:
    if not text:
        return None
    from llm_router.secret_scrubber import scrub_text

    return scrub_text(str(text))[:200]


#: PLAN v16 P1.7 tasks 1 and 7: present on EVERY row. ``cls_*`` are the engine Decision's
#: layer, confidence and reason (null = the engine did not decide this call); the policy
#: fields are the string "none" when no dynamic policy applied, never null (MUST P1.7-e).
ENGINE_FIELD_DEFAULTS = {"cls_layer": None, "cls_confidence": None, "cls_reason": None,
                         "policy_id": "none", "policy_stage": "none", "grade_basis": "none",
                         "inventory_sig": None}


def write_row(row: dict, path: Path | None = None) -> None:
    target = path or ledger_path()
    # Event rows (lifecycle, health, alarms) must not get ENGINE_FIELD_DEFAULTS:
    # cls_layer/policy fields are only meaningful for decision rows; inventory_sig
    # is a routing-decision stamp. Without this guard, event rows get
    # served_by=anthropic (via annotate) + ENGINE_FIELD_DEFAULTS, making them look
    # like Claude calls to readers that count by served_by.
    if not row.get("event"):
        for k, v in ENGINE_FIELD_DEFAULTS.items():
            if row.get(k) is None:
                row[k] = v
        # W0-1: the proxy ledger stamps inventory_sig HERE, at write time, not at decision time; the
        # signature is keyed on the map token so it lags the decision only if the map changed in between.
        if row.get("inventory_sig") is None:
            from llm_router import decision_stamp

            row["inventory_sig"] = decision_stamp.inventory_sig()
    try:
        state_files.private_dir(target.parent)
        with state_files.open_private(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str) + "\n")
    except OSError as exc:
        from llm_router import failopen

        failopen.record("LR-FO-PROXY-LEDGER-WRITE", exc)


def read_rows(path: Path | None = None, days: float | None = None, *,
              slim_before: float | None = None,
              slim_keep: Iterable[str] = (), include_events: bool = False) -> list[dict]:
    """The ledger rows, read one line at a time (never the whole file as one string).

    A lifecycle row (truthy ``event``, e.g. ``backend_recycle``) is not a call, so it is dropped unless
    ``include_events``. Ledgers written before this fix hold such rows with ``served_by="anthropic"``;
    dropping them here, once, keeps every counting reader (``stats``, ``proxy_session_cost``, the
    receipt, the liveness checks) from counting them as Claude calls. No production reader needs them.

    ``days`` drops rows older than the window. ``slim_before`` keeps every row but reduces one whose
    numeric ``ts`` is older than it to the keys in ``slim_keep`` (value copied, key present only when
    the row had it): a caller that needs only a few fields of old history (a session's kind, the first
    ``ts`` a key appeared) does not hold 100 MB of dicts. A row with no numeric ``ts`` is never slimmed."""
    target = path or ledger_path()
    cutoff = time.time() - days * 86400 if days else None
    keep = tuple(slim_keep)
    rows: list[dict] = []
    try:
        fh = target.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return rows
    with fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("event") and not include_events:
                continue
            ts = row.get("ts")
            # A row without a timestamp cannot be placed in a window: it is kept
            # only when no window was asked for, never read as "time zero".
            if cutoff is not None and not (isinstance(ts, (int, float)) and ts >= cutoff):
                continue
            if (slim_before is not None and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                    and ts < slim_before):
                row = {k: row[k] for k in keep if k in row}
            rows.append(row)
    return rows


# ── metrics ──────────────────────────────────────────────────────────────────


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def _price_tokens(model: str, *, input_tokens: int = 0, output_tokens: int = 0,
                   cache_read_input_tokens: int = 0, cache_creation_5m: int = 0,
                   cache_creation_1h: int = 0) -> float | None:
    """USD for a call priced at ``model``'s rates, or ``None`` when unpriced.

    The one place token counts turn into dollars, so :func:`anthropic_cost`
    and :func:`_net_avoided`'s counterfactual pricing cannot drift apart."""
    from llm_router import pricing

    # Prompt length picks the rate card of a prompt-length-priced model (Haiku 5.5).
    prompt = input_tokens + cache_read_input_tokens + cache_creation_5m + cache_creation_1h
    rates = pricing.rates_per_m(model, prompt_tokens=prompt)
    rate_1h = pricing.cache_write_1h_rate(model, prompt_tokens=prompt)
    if rates is None or rate_1h is None:
        return None
    return (input_tokens * rates["input"] + output_tokens * rates["output"]
            + cache_read_input_tokens * rates["cache_read"]
            + cache_creation_5m * rates["cache_write"]
            + cache_creation_1h * rate_1h) / 1_000_000


def usage_unknown(row: dict) -> bool:
    """True for a post-#261 row whose ``usage`` is recorded as null (unknown: a 2xx
    with no usage, or a truncated stream). Rows written before #261, and rows with no
    ``usage`` key at all, carry zeros or nothing and are NOT unknown by this test."""
    return "usage" in row and row["usage"] is None


def anthropic_cost(row: dict) -> float | None:
    """Estimated USD of the Anthropic side of one row, or None when unpriced.
    Priced at the model the call was actually sent to. A row whose usage is
    recorded as null (unknown, see the module docstring) is unpriced."""
    if "usage" in row and row["usage"] is None:
        return None
    u = normalize_usage(row.get("usage"))
    return _price_tokens(row.get("served_model") or row.get("requested_model") or "",
                         input_tokens=u["input_tokens"],
                         output_tokens=u["output_tokens"],
                         cache_read_input_tokens=u["cache_read_input_tokens"],
                         cache_creation_5m=u["cache_creation_5m"], cache_creation_1h=u["cache_creation_1h"])


def conversation_key(row: dict) -> str:
    """The key a row's run is grouped under: the ledger ``conv`` field (session + first user turn
    hash, so one sub-agent conversation) and, for a row without it, the ``session_id``.

    Grouping by session alone interleaves the parallel sub-agents of one session: a run is chopped
    into fragments and its toll is paired with another conversation's next call. Source:
    ``llm-router-audits/anchor-2026-12-06/PHASE3.md`` (today 2026-12-06 00:00Z..20:51Z: 73 session
    "runs" = 38 per-conversation runs, credit $1.56 vs $0.66; ``conv`` present on 99.9% of rows
    since 2026-11-28)."""
    return row.get("conv") or row.get("session_id") or ""


def _served_runs(rows: list[dict]) -> list[tuple[list[dict], dict | None, dict | None]]:
    """Group each CONVERSATION's rows (:func:`conversation_key`), in ``ts`` order, into
    ``(served_run, prefix_row, next_row)``.

    ``served_run`` is a maximal run of consecutive served steps (a served row
    whose ``reason`` is defensively not ``loop_guard`` — see :func:`stats`).
    ``prefix_row`` is the last forwarded/fallback row *before* the run in this
    conversation: the cache state its calls would have read. ``next_row`` is the
    first forwarded/fallback row *after* it: the call that paid to
    re-establish the cache across the served gap. Either is ``None`` at a
    conversation's edge; rows without a ``ts`` sort first but keep their relative
    (list) order, since a synthetic row set has no wall-clock time."""
    by_conv: dict[str, list[dict]] = {}
    for r in rows:
        by_conv.setdefault(conversation_key(r), []).append(r)
    runs: list[tuple[list[dict], dict | None, dict | None]] = []
    for srows in by_conv.values():
        ordered = sorted(srows, key=lambda r: r.get("ts") or 0)
        prefix: dict | None = None
        i, n = 0, len(ordered)
        while i < n:
            r = ordered[i]
            is_to_anthropic = r.get("decision") in (DECISION_FORWARDED, DECISION_FALLBACK)
            is_served = r.get("decision") == DECISION_SERVED and r.get("reason") != REASON_LOOP_GUARD
            if is_to_anthropic:
                prefix = r
                i += 1
            elif is_served:
                run = [r]
                j = i + 1
                while (j < n and ordered[j].get("decision") == DECISION_SERVED
                       and ordered[j].get("reason") != REASON_LOOP_GUARD):
                    run.append(ordered[j])
                    j += 1
                nxt = ordered[j] if j < n and ordered[j].get("decision") in (
                    DECISION_FORWARDED, DECISION_FALLBACK) else None
                runs.append((run, prefix, nxt))
                i = j
            else:
                i += 1
    return runs


#: A re-write counts as a toll only when the next call failed to read more than this share of the
#: prefix context (PHASE3.md method notes: "the miss is >10% of context"); a smaller gap is
#: new-content noise, not a lost cache.
TOLL_MIN_MISS_SHARE = 0.10


def _row_context_tokens(row: dict | None) -> int:
    """Cached context a forwarded/fallback row held: cache read + cache creation. 0 when absent/unknown."""
    if row is None or usage_unknown(row):
        return 0
    u = normalize_usage(row.get("usage"))
    return u["cache_read_input_tokens"] + u["cache_creation_input_tokens"]


def _rewrite_toll(prefix: dict | None, nxt: dict) -> tuple[float | None, str]:
    """``(toll_usd, kind)`` of the re-write the next call paid after a served run.

    Only previously cached context that had to be written again counts: the prefix row and the next
    row are in the same conversation, ``rewritten = max(0, prefix_context - next.cache_read)``, priced
    at (write rate of the next row's TTL class - read rate) for the next row's model. ``kind`` is
    ``"cold"`` (no prefix context in the conversation: nothing cached to lose, toll 0, counted
    separately), ``"no_miss"`` (rewritten share <= :data:`TOLL_MIN_MISS_SHARE`: new content that would
    be written anyway, toll 0), ``"miss"`` (priced) or ``"unpriced"`` (toll ``None``: model unpriced).
    Method and numbers: ``llm-router-audits/anchor-2026-12-06/PHASE3.md`` (7d to 2026-12-06 20:51Z:
    ledger-style toll $13.10 vs $6.09 real re-write; $4.40 of the rest charged cold conversations,
    $1.86 new tool-result content)."""
    from llm_router import pricing

    prefix_ctx = _row_context_tokens(prefix)
    if prefix_ctx <= 0:
        return 0.0, "cold"
    u = normalize_usage(nxt.get("usage"))
    rewritten = max(0, prefix_ctx - u["cache_read_input_tokens"])
    if rewritten <= TOLL_MIN_MISS_SHARE * prefix_ctx:
        return 0.0, "no_miss"
    model = nxt.get("served_model") or nxt.get("requested_model") or ""
    rates = pricing.rates_per_m(model, prompt_tokens=prefix_ctx)
    rate_1h = pricing.cache_write_1h_rate(model, prompt_tokens=prefix_ctx)
    if rates is None or rate_1h is None:
        return None, "unpriced"
    write = rate_1h if u["cache_creation_1h"] > u["cache_creation_5m"] else rates["cache_write"]
    return rewritten * max(0.0, write - rates["cache_read"]) / 1_000_000, "miss"


def _net_avoided_detail(rows: list[dict], only: "set[int] | None" = None) -> dict:
    """The work of :func:`_net_avoided`, with the exclusion counts. Keys: ``total``, ``n``,
    ``excluded_unknown_usage`` (runs whose next real call has usage recorded as null, or is
    unpriced: excluded, never guessed), ``cold_runs`` (counted runs whose conversation had no cached
    prefix before the run: toll 0, reported separately), ``no_miss_runs`` (counted runs whose next
    call re-wrote at most :data:`TOLL_MIN_MISS_SHARE` of the prefix: toll 0), ``toll_total`` (sum of
    the tolls charged). ``excluded_no_baseline`` and ``fallback_baseline_runs`` are always 0: the
    toll no longer needs a control-call baseline; the keys stay for readers of the old shape.

    ``only``: ``id()`` of rows; when given, only runs whose FIRST row is one of them are priced
    (rows outside still pair runs with prefix/next). The savings rollup uses it to give a run, and the
    toll of its next call, to the day the run starts in (D-627)."""
    total = toll_total = 0.0
    n = excl_unknown = cold = no_miss = 0
    for run, prefix, nxt in _served_runs(rows):
        if only is not None and id(run[0]) not in only:
            continue
        prefix_ctx = _row_context_tokens(prefix)
        run_would_have = None
        for r in run:
            model = r.get("requested_model")
            if not model:
                continue
            out_tokens = (r.get("backend_usage") or {}).get("output_tokens") or 0
            c = _price_tokens(model, cache_read_input_tokens=prefix_ctx, output_tokens=out_tokens)
            if c is None:
                continue
            run_would_have = c
            break  # the run's first priceable step is the one deferred call.
        if run_would_have is None:
            continue
        toll = 0.0
        if nxt is not None:
            if usage_unknown(nxt) or nxt.get("usage") is None:  # null or absent usage: unknown, never read as zeros
                excl_unknown += 1
                continue
            t, kind = _rewrite_toll(prefix, nxt)
            if t is None:  # unpriced next call: excluded and counted, never read as 0
                excl_unknown += 1
                continue
            toll = t
            cold += kind == "cold"
            no_miss += kind == "no_miss"
        total += run_would_have - toll
        toll_total += toll
        n += 1
    return {"total": total, "n": n, "excluded_unknown_usage": excl_unknown,
            "excluded_no_baseline": 0, "fallback_baseline_runs": 0,
            "cold_runs": cold, "no_miss_runs": no_miss, "toll_total": toll_total}


def _net_avoided(rows: list[dict]) -> tuple[float, int]:
    """``(net_avoided_usd, n)``, an UPPER BOUND over realized saving — see the
    module docstring ("NET AVOIDED"). May be negative. ``n`` counts served
    RUNS that were priceable (a known model on at least one step), not served
    steps: a run of N consecutive served steps is priced ONCE, at its first
    priceable step, because it is one point where a real Anthropic call was
    deferred, not N — see the module docstring for why summing every step in
    the run double/triple-counted the local model's own extra internal turns.

    Re-cache toll (method: ``llm-router-audits/anchor-2026-12-06/PHASE3.md``, owner decision D-B
    2026-12-06, replacing the D-612 baseline method): runs are grouped per conversation, and the next
    real call is charged only the re-write of context the conversation had cached before the run, see
    :func:`_rewrite_toll`. A cold conversation (no cached prefix) and new tool-result content pay 0.
    A run whose next call has null usage or an unpriced model is EXCLUDED, not guessed; use
    :func:`_net_avoided_detail` for those counts. An unknown ``prefix`` row still gives a zero prefix
    context (prices the counterfactual low)."""
    d = _net_avoided_detail(rows)
    return d["total"], d["n"]


def tier_counterfactual_cost(row: dict) -> float | None:
    """What one tier-routed row would have cost on the model it REQUESTED:
    the same tokens at the requested model's rates. On a row where the
    conversation switched tier, the cache writes are priced as cache reads,
    since the requested model already held that cache; that also prices any
    genuinely new content as a read, so the counterfactual leans low and the
    estimated saving leans small. An ESTIMATE: a switched tier can change the
    trajectory (more or fewer calls), which only a paired A/B measures."""
    u = normalize_usage(row.get("usage"))
    write_5m, write_1h, read = u["cache_creation_5m"], u["cache_creation_1h"], u["cache_read_input_tokens"]
    if row.get("tier_switch"):
        read, write_5m, write_1h = read + write_5m + write_1h, 0, 0
    return _price_tokens(row.get("requested_model") or "", input_tokens=u["input_tokens"],
                         output_tokens=u["output_tokens"], cache_read_input_tokens=read,
                         cache_creation_5m=write_5m, cache_creation_1h=write_1h)


def tier_stats(rows: list[dict]) -> dict | None:
    """Tier mix, switch rate and the Anthropic cost of tier-routed calls
    against the all-requested-model counterfactual. ``None`` when no row
    carries a tier decision. Every dollar figure is an ESTIMATE; the
    validated number is a paired A/B (:func:`paired_realized_saving`)."""
    tiered = [r for r in rows if r.get("tier_reason")
              and r.get("decision") in (DECISION_FORWARDED, DECISION_FALLBACK)]
    if not tiered:
        return None
    mix: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for r in tiered:
        served = r.get("served_model") or r.get("requested_model") or "unknown"
        mix[served] = mix.get(served, 0) + 1
        reasons[r["tier_reason"]] = reasons.get(r["tier_reason"], 0) + 1
    rewritten = [r for r in tiered if (r.get("served_model") or r.get("requested_model"))
                 != r.get("requested_model")]
    switches = [r for r in tiered if r.get("tier_switch")]
    mismatched = [r for r in rewritten if r.get("response_model")
                  and not str(r["response_model"]).startswith(str(r.get("served_model")))]
    actual = counterfactual = 0.0
    priced = 0
    # The same C figure split by what earned it (owner D-626): a rewrite (served != requested) is a model
    # swap; any other priced tier row (a tier_switch on the requested model) is a cache cost, not a swap.
    rw_n = rw_neg_n = 0
    rw_neg_usd = rw_usd = 0.0
    other_n, other_usd = 0, 0.0
    pairs: dict[tuple[str, str], list] = {}
    rw_unpriced = {"rewritten": 0, "usage_unknown": 0, "unknown_model": 0}
    other_unpriced = {"usage_unknown": 0, "unknown_model": 0}
    for r in tiered:
        is_rw = (r.get("served_model") or r.get("requested_model")) != r.get("requested_model")
        a, c = anthropic_cost(r), tier_counterfactual_cost(r)
        if a is None or c is None:
            if is_rw:
                rw_unpriced["rewritten"] += 1
            bucket = rw_unpriced if is_rw else other_unpriced
            bucket["usage_unknown" if usage_unknown(r) else "unknown_model"] += 1
            continue
        actual += a
        counterfactual += c
        priced += 1
        d = c - a
        if is_rw:
            rw_n += 1
            rw_usd += d
            if d < 0:
                rw_neg_n += 1
                rw_neg_usd += d
            pr = pairs.setdefault((str(r.get("requested_model")), str(r.get("served_model"))), [0, 0.0])
            pr[0] += 1
            pr[1] += d
        else:
            other_n += 1
            other_usd += d
    switch_cost = [r["tier_switch_cost_usd"] for r in switches if isinstance(r.get("tier_switch_cost_usd"), (int, float))]
    # What the switched calls actually paid in cache writes (from Anthropic's
    # own usage), next to the estimate: the estimate assumes the whole prefix
    # is re-written, while a prefix another conversation already cached on the
    # target tier (Claude Code's shared system prompt and tools) is only read.
    observed_write = 0.0
    usage_unknown_n = 0
    for r in switches:
        if usage_unknown(r):  # unknown, not zero tokens: leave it out and count it
            usage_unknown_n += 1
            continue
        u = normalize_usage(r.get("usage"))
        observed_write += _price_tokens(r.get("served_model") or r.get("requested_model") or "",
                                        cache_creation_5m=u["cache_creation_5m"],
                                        cache_creation_1h=u["cache_creation_1h"]) or 0.0
    return {
        "calls": len(tiered),
        "served_model_mix": dict(sorted(mix.items(), key=lambda kv: -kv[1])),
        "reasons": dict(sorted(reasons.items())),
        "rewritten": len(rewritten),
        "rewrite_retried_unchanged": sum(1 for r in tiered if r.get("tier_retry")),
        "response_model_mismatch": len(mismatched),
        "switches": len(switches),
        "switch_rate": round(len(switches) / len(tiered), 4),
        "est_switch_cost_usd": round(sum(switch_cost), 4), "est_switch_cost_n": len(switch_cost),
        "switch_calls_cache_write_usd": round(observed_write, 4),
        "switch_calls_usage_unknown": usage_unknown_n,
        "est_cost_usd": round(actual, 4),
        "est_counterfactual_requested_usd": round(counterfactual, 4),
        "est_saving_usd": round(counterfactual - actual, 4),
        "priced_n": priced,
        # C by part: rewrites (model swaps) gross, every other priced tier row, and what stayed unpriced.
        "rewrites_priced_n": rw_n, "rewrites_gross_usd": round(rw_usd, 4),
        "rewrites_negative_n": rw_neg_n, "rewrites_negative_usd": round(rw_neg_usd, 4),
        "nonrewrite_priced_n": other_n, "nonrewrite_usd": round(other_usd, 4),
        "rewritten_unpriced": rw_unpriced["rewritten"],
        "rewritten_unpriced_usage_unknown": rw_unpriced["usage_unknown"],
        "rewritten_unpriced_unknown_model": rw_unpriced["unknown_model"],
        "nonrewrite_unpriced_usage_unknown": other_unpriced["usage_unknown"],
        "nonrewrite_unpriced_unknown_model": other_unpriced["unknown_model"],
        "nonrewrite_unpriced": other_unpriced["usage_unknown"] + other_unpriced["unknown_model"],
        "rewrite_pairs": [[f, t, v[0], round(v[1], 4)] for (f, t), v in
                          sorted(pairs.items(), key=lambda kv: -kv[1][0])],
    }


def paired_realized_saving(off_rows: list[dict], on_rows: list[dict]) -> dict:
    """The measured A/B figure: real Anthropic dollars actually spent with
    routing off minus a paired routing-on arm, for the SAME task. This is the
    only number ``net_avoided_usd`` is an upper bound *for* — see the module
    docstring ("NET AVOIDED"). There is no single-arm substitute: it requires
    an actual paired run, off and on, of the same task.

    Both arms' real spend come from :func:`stats`'s ``anthropic.est_cost_usd``
    (forwarded/fallback rows only — a served row costs Anthropic nothing),
    which is reconciled against Claude Code's own ``total_cost_usd`` (see
    ``normalize_usage`` and the #200 fix)."""
    off_cost = stats(off_rows)["anthropic"]["est_cost_usd"]
    on_cost = stats(on_rows)["anthropic"]["est_cost_usd"]
    return {
        "off_cost_usd": off_cost,
        "on_cost_usd": on_cost,
        "realized_saving_usd": round(off_cost - on_cost, 4),
    }


#: Upper bounds (est. prompt tokens, inclusive) of the prompt-size buckets; the 25k edge is
#: ``local_mode.PROMPT_CAP_TOKENS`` (a prompt of exactly that size is not refused), and the 32k/64k/128k
#: edges are the local window sizes (32768/65536/131072), so a bucket answers "fits that window".
SIZE_BUCKETS: tuple[tuple[str, int | None], ...] = (
    ("<=8k", 8_000), ("8-25k", 25_000), ("25-32k", 32_768),
    ("32-64k", 65_536), ("64-128k", 131_072), (">128k", None),
)
SIZE_BUCKET_UNKNOWN = "unknown"


def size_bucket(est_tokens: int | None) -> str:
    """The bucket label for an estimated prompt size (the proxy's own ``estimate_prompt_tokens``)."""
    if est_tokens is None:
        return SIZE_BUCKET_UNKNOWN
    for label, upper in SIZE_BUCKETS:
        if upper is None or est_tokens <= upper:
            return label
    return SIZE_BUCKET_UNKNOWN  # unreachable: the last bucket is unbounded


def size_bucket_stats(rows: list[dict]) -> dict:
    """Per prompt-size bucket: calls, served, fallbacks and routed share. A row without
    ``size_bucket`` (written before this field, or that never reached a local decision) is ``unknown``."""
    order = [label for label, _ in SIZE_BUCKETS] + [SIZE_BUCKET_UNKNOWN]
    out = {label: {"calls": 0, "served": 0, "fallbacks": 0, "routed_share": None} for label in order}
    for r in rows:
        label = r.get("size_bucket")
        b = out[label if label in out else SIZE_BUCKET_UNKNOWN]
        b["calls"] += 1
        if r.get("decision") == DECISION_SERVED and r.get("reason") != REASON_LOOP_GUARD:
            b["served"] += 1
        elif r.get("decision") == DECISION_FALLBACK:
            b["fallbacks"] += 1
    for b in out.values():
        b["routed_share"] = round(b["served"] / b["calls"], 4) if b["calls"] else None
    return out


def stats(rows: list[dict]) -> dict:
    """The four proxy metrics, each with its own n. See the module docstring.

    A call the loop guard flags (``reason == "loop_guard"``, see
    ``proxy.loop_guard``) is a repeat or a forced-fallback of one, never a
    saving: it is excluded from ``served`` defensively (a served row should
    never carry that reason, but the exclusion is explicit rather than
    assumed) and reported separately so a routed share or an avoided-cost
    total cannot be inflated by a runaway session's repeats.
    """
    calls = len(rows)
    loop_flagged = [r for r in rows if r.get("reason") == REASON_LOOP_GUARD]
    served = [r for r in rows if r.get("decision") == DECISION_SERVED and r.get("reason") != REASON_LOOP_GUARD]
    fallback = [r for r in rows if r.get("decision") == DECISION_FALLBACK]
    to_anthropic = [r for r in rows if r.get("decision") in (DECISION_FORWARDED, DECISION_FALLBACK)]
    attempted = served + fallback

    reasons: dict[str, int] = {}
    for r in rows:
        if r.get("decision") != DECISION_SERVED:
            reasons[r.get("reason") or "unknown"] = reasons.get(r.get("reason") or "unknown", 0) + 1

    calls_excl_repeats = calls - len(loop_flagged)
    sessions: dict[str, int] = {}
    for r in rows:
        sid = r.get("session_id") or "unknown"
        sessions[sid] = sessions.get(sid, 0) + 1
    session_counts = sorted(sessions.values())

    tokens = {k: 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                             "cache_creation_5m", "cache_creation_1h")}
    cost = 0.0
    unpriced = 0
    usage_unknown_n = 0
    for r in to_anthropic:
        if usage_unknown(r):  # unknown, not zero tokens: leave it out and count it
            usage_unknown_n += 1
        else:
            u = normalize_usage(r.get("usage"))
            for k in tokens:
                tokens[k] += u[k]
        c = anthropic_cost(r)
        if c is None:
            unpriced += 1
        else:
            cost += c

    # Net avoided cost: see :func:`_net_avoided` and the module docstring
    # ("NET AVOIDED"). An UPPER BOUND with its n, never a measured saving —
    # paired_realized_saving() is the only measured figure — and it may be
    # negative.
    avoided_d = _net_avoided_detail(rows)
    avoided, avoided_n = avoided_d["total"], avoided_d["n"]

    def _cc(rs: list[dict]) -> list[float]:
        return [normalize_usage(r.get("usage"))["cache_creation_input_tokens"] for r in rs]

    # Known usage only: a null-usage row would enter the medians (and their n) as 0.
    cont_fwd = [r for r in to_anthropic if r.get("step_class") == "continuation" and not usage_unknown(r)]
    mixed = [r for r in cont_fwd if r.get("mixed_history")]
    clean = [r for r in cont_fwd if not r.get("mixed_history")]

    return {
        "calls": calls,
        "tiers": tier_stats(rows),
        "sessions": {"n": len(sessions), "calls_per_session": dict(sorted(sessions.items(),
                                                                            key=lambda kv: -kv[1])),
                     "median_calls_per_session": _median([float(c) for c in session_counts]),
                     "max_calls_per_session": max(session_counts) if session_counts else None},
        "routed_share": {"served": len(served), "calls": calls,
                         "share": round(len(served) / calls, 4) if calls else None},
        "size_buckets": size_bucket_stats(rows),
        "routed_share_excl_repeats": {
            "served": len(served), "calls": calls_excl_repeats, "repeats_excluded": len(loop_flagged),
            "share": round(len(served) / calls_excl_repeats, 4) if calls_excl_repeats else None,
        },
        "fallbacks": {"n": len(fallback), "attempted": len(attempted),
                      "rate": round(len(fallback) / len(attempted), 4) if attempted else None,
                      "not_served_by_reason": dict(sorted(reasons.items()))},
        "latency": {
            "served_median_s": _median([r["route_latency_s"] for r in served if r.get("route_latency_s") is not None]),
            "served_n": len(served),
            "anthropic_median_s": _median([r["upstream_latency_s"] for r in to_anthropic
                                           if r.get("upstream_latency_s") is not None]),
            "anthropic_n": len(to_anthropic),
            "added_total_s": round(sum(r.get("added_latency_s") or 0 for r in rows), 2),
            "added_on_fallback_median_s": _median([r.get("added_latency_s") or 0 for r in fallback]),
            "thinking_retries": sum(1 for r in rows if r.get("thinking_retry")),
        },
        "anthropic": {
            "calls": len(to_anthropic), "tokens": tokens,
            "usage_unknown_calls": usage_unknown_n,
            "est_cost_usd": round(cost, 4), "unpriced_calls": unpriced,
            # UPPER BOUND, not a measured saving; may be negative — see the
            # module docstring ("NET AVOIDED") and paired_realized_saving().
            "net_avoided_usd": round(avoided, 4), "net_avoided_n": avoided_n,
            "net_avoided_excluded_unknown_usage": avoided_d["excluded_unknown_usage"],
            "net_avoided_excluded_no_baseline": avoided_d["excluded_no_baseline"],
            "cache_creation_median_after_served_turn": _median(_cc(mixed)), "after_served_n": len(mixed),
            "cache_creation_median_clean_history": _median(_cc(clean)), "clean_n": len(clean),
        },
    }


def format_stats(s: dict) -> str:
    rs, rsx, fb, lat, an = (s["routed_share"], s["routed_share_excl_repeats"], s["fallbacks"],
                            s["latency"], s["anthropic"])
    sess = s["sessions"]
    share = f"{rs['share'] * 100:.1f}%" if rs["share"] is not None else "n/a"
    share_x = f"{rsx['share'] * 100:.1f}%" if rsx["share"] is not None else "n/a"
    lines = [
        f"calls through proxy: {s['calls']}  across {sess['n']} session(s) "
        f"(median {sess['median_calls_per_session']}/session, max {sess['max_calls_per_session']})",
        f"routed share: {share}  ({rs['served']} served by non-Claude / {rs['calls']} calls)",
        f"routed share excl. loop-guard repeats: {share_x}  "
        f"({rsx['served']} served / {rsx['calls']} calls, {rsx['repeats_excluded']} repeat(s) excluded)",
        f"fallbacks: {fb['n']} of {fb['attempted']} attempts; not served by reason: {fb['not_served_by_reason']}",
        f"latency: served median {lat['served_median_s']}s (n={lat['served_n']}), "
        f"Anthropic median {lat['anthropic_median_s']}s (n={lat['anthropic_n']}), "
        f"added total {lat['added_total_s']}s, thinking retries {lat['thinking_retries']}",
        f"Anthropic tokens: {an['tokens']}  (excludes {an['usage_unknown_calls']} call(s) with "
        "unknown usage: no usage on a 2xx, or a truncated stream)",
        f"Anthropic est. cost: ${an['est_cost_usd']} over {an['calls']} calls "
        f"({an['unpriced_calls']} unpriced); net avoided (upper bound, not realized): "
        f"${an['net_avoided_usd']} (n={an['net_avoided_n']}, may be negative)",
        f"cache_creation median (known-usage rows only): after a served turn {an['cache_creation_median_after_served_turn']} "
        f"(n={an['after_served_n']}) vs clean history {an['cache_creation_median_clean_history']} (n={an['clean_n']})",
    ]
    sb = s.get("size_buckets")
    if sb:
        lines.append("routed share by est. prompt size: " + ("; ".join(
            f"{k} {v['served']}/{v['calls']}"
            + (f" ({v['routed_share'] * 100:.1f}%)" if v["routed_share"] is not None else "")
            + (f" fb {v['fallbacks']}" if v["fallbacks"] else "")
            for k, v in sb.items() if v["calls"]) or "no calls"))
    t = s.get("tiers")
    if t:
        lines += [
            f"claude tiers: {t['calls']} tier-decided calls; served mix {t['served_model_mix']}",
            f"  reasons {t['reasons']}; rewritten {t['rewritten']} "
            f"(retried unchanged {t['rewrite_retried_unchanged']}, reply model mismatch "
            f"{t['response_model_mismatch']}); switches {t['switches']} (rate {t['switch_rate']}), "
            f"est. switch cache cost ${t['est_switch_cost_usd']} (n={t['est_switch_cost_n']}; "
            f"cache writes those calls actually paid ${t['switch_calls_cache_write_usd']}, "
            f"excluding {t['switch_calls_usage_unknown']} switched call(s) with unknown usage)",
            f"  est. Anthropic cost ${t['est_cost_usd']} vs ${t['est_counterfactual_requested_usd']} "
            f"had every call run on its requested model: est. saving ${t['est_saving_usd']} "
            f"(n={t['priced_n']}; an ESTIMATE, the validated number is a paired A/B)",
        ]
    return "\n".join(lines)
