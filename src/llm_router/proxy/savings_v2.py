"""Savings v2: what would a locally served run have cost on Claude, step by step.

A pure function over proxy-ledger rows (:func:`estimate`); no I/O, no environment.

Why it exists. ``ledger._net_avoided_detail`` prices a whole locally served run as ONE Claude call
(the prefix read plus the first step's output). A local sub-agent that works 30 steps is credited
about one step. v2 prices EVERY local step as the Claude call it replaced: the request tokens split
into a cache read and a 5-minute cache write, plus the output the step produced. It then subtracts
the real extra cost the hand-back to Claude incurred. It answers "what would this local work have
cost on Claude", NOT "was the work worth doing": a delegation policy can create local work and still
cost more on Claude overall. Only a paired A/B measures that.

Scope: sub-agent conversations only (2026-12-08)
------------------------------------------------
Only SUB-AGENT local steps are priced: a step whose own row carries ``is_main_thread is False``
(:func:`steps.turn_fields`: the call carries the Agent/Task launcher and no sub-agent marker in system
or tools reads as main thread). A local step whose row says ``True`` (main thread) or has no flag /
``None`` (a thread continue whose parent the proxy never saw, or a row written before the flag) is out
of scope: it contributes nothing to dollars or tokens and is counted in ``out_of_scope_steps``
(``out_of_scope_main_thread`` / ``out_of_scope_unknown_thread``); its row stays cache-state context.
A run (consecutive local steps) with no sub-agent step carries no deduction (takeover / toll / wasted)
either; a run holding at least one sub-agent step keeps its deduction whole.

Why: the one validation the estimate ever had (docs/measurements/savings-v2-validation-20261208.json,
D-OFF1, a PAIRED A/B of whole sub-agent offload, N=20 pairs, window 2026-12-07) measured that
population. Main-thread / mid-conversation local steps were never in it and earlier audits found
them net-harmful, so a 30d v2 sum that prices them (at Opus rates, on the live ledger they dominated
the sum) reports a figure nothing validated covers.

Per conversation (``ledger.conversation_key``), rows in ``ts`` order
-------------------------------------------------------------------
Local step: ``decision == served`` and ``reason != loop_guard``, exactly the predicate of
``ledger._served_runs`` / ``ledger.stats`` (a test pins the equivalence). A ``loop_guard`` row is
always written as a *fallback* (a Claude call; the local candidate was discarded as a repeat or the
streak cap forced the step to Claude), so it is a Claude row here: it can be a prefix, a takeover
or a next call, and it is never priced as a local step. A ``served`` row carrying ``loop_guard``
(the ledger calls it "never happens", and the live ledger holds none) would be neither: it is
skipped and ends a run, as in the ledger.

* ``T`` = ``k_in`` x the prompt-size estimate (see :func:`_size`; the unmasked estimate is preferred).
  No size: the step is unpriced and counted in ``unpriced_steps``.
* ``R`` (cache read): first step of the conversation, ``f_first * T``. A previous row exists, the
  step's ``appended_only`` is true and the COUNTERFACTUAL gap is at most ``ttl_s``:
  ``min(prefix_tokens, T)`` with ``prefix_tokens`` = the previous local step's ``T``, or the previous
  Claude row's actual context (input + cache read + cache creation; usage unknown: no prefix,
  counted in ``unknown_prefix_steps``). Otherwise 0. Counterfactual gap = ``ts - ts_prev -
  local_service_prev`` where ``local_service_prev`` = queue wait + prompt eval + eval + load of the
  previous LOCAL step (a Claude-served run would not have waited for the local queue); 0 when the
  previous row was Claude. A missing part of the service time counts as 0 seconds.
* ``W = T - R``, priced at the 5-minute cache-write rate. ``O`` = ``k_out`` x the step's local
  ``output_tokens``; missing output counts as 0 tokens and is counted in ``unknown_output_steps``.
* Priced at the row's ``requested_model`` through ``ledger._price_tokens`` (the repo's one pricing
  path; it already carries a 5-minute cache-write term). An unpriced model: unpriced step.

Deductions (per run of consecutive local steps; the Claude row that incurs it must be in ``only``)
--------------------------------------------------------------------------------------------------
* (a) takeover premium, a run with NO Claude prefix context (cold start): the first Claude row after
  it paid a cache write that Claude would have read had it carried the work all along:
  ``min(cache_creation of that row, T of the run's last known-size step) x (write - read)`` at the
  row's served / requested model; 1-hour write rate when the row wrote more 1h than 5m, as
  ``ledger._rewrite_toll`` chooses.
* (b) wasted steps: the takeover row's ``n_msgs`` is strictly less than a local step's ``n_msgs``,
  so Claude continued from before that step and discarded its output: the step's credit is 0 (its
  cost is subtracted back; counted in ``wasted_steps``). Equal ``n_msgs``: the takeover call's context
  contains the step, so the premium (a) already prices its re-write and nothing is wasted. Needs ``n_msgs`` on both rows; the proxy writes it
  only for rows that reached the local backend, so a plain forwarded takeover cannot be checked and
  nothing is deducted (unknown, not zero waste). Applied to the next Claude row of any run.
* (c) a run WITH a Claude prefix (mid-conversation): ``ledger._rewrite_toll(prefix, nxt)``, imported,
  not re-typed.
(a) and (c) are mutually exclusive per run. A run whose next Claude row has no usage (unknown) or
whose deduction cannot be priced is EXCLUDED, not guessed (``excluded_unknown_usage``, as in the
ledger): its in-scope steps leave the gross too.

NOT MODELLED: repair work Claude does after a local step's output (extra Claude calls, re-reads,
re-edits). No per-step signal exists; it shows up only in a paired A/B. So ``net_usd`` is an
upper-bound style estimate and may still be positive for work that cost more overall — within the
sub-agent scope above. Local trajectories also take about twice the steps of Claude ones; not
corrected (would need fitting on the validation population). Net = gross - takeover - toll - wasted,
never clamped.

A run whose conversation ends locally has no next Claude call, so it gets no deduction at all; on live
data a large share of runs end this way, which is one reason ``net_usd`` leans high. Repair work by
Claude after a local step is not modelled. A row with a missing or non-numeric ``ts`` has an unknown
prefix (no cache read claimed, counted in ``unknown_prefix_steps``), never "the same instant".

Day attribution (the rollup stores ``v2_net`` per day and the footer sums days): a local step's gross
belongs to the day of the step's row; a deduction (premium, toll, wasted) to the day of the Claude row
that incurs it. A wasted step's would-be credit is deducted on the takeover row's day, its gross stayed
on the step's day; summed over adjacent days nothing is counted twice or dropped
(tests/test_savings_v2.py::test_day_sums_count_every_deduction_exactly_once).
"""

from __future__ import annotations

from collections.abc import Iterable

from llm_router import pricing
from llm_router.proxy import ledger
from llm_router.proxy.loop_guard import REASON_LOOP_GUARD

# Calibrated 2026-12-07 on ORGANIC proxy rows and sub-agent transcripts only; every session of the two
# validation A/Bs (offload 2026-12-07: 42 sessions; mainthread 2026-12-07: 67 sessions) and research /
# overridden sessions excluded. Source: calib/calib.py + calib/CALIB.md in the savings-v2 audit directory.
# Ratio of sums over Claude-served sub-agent rows carrying a size estimate; N=751 rows (about 10 sessions:
# selection bias possible), window 2026-12-01..12-07, row IQR 1.31-1.46.
K_IN = 1.41    # Claude request tokens per estimated local prompt token
# qwen chars/token 2.67 over Claude chars/token 2.01; N=2,586 local and 2,133 Claude sub-agent messages,
# window 2026-11-24..12-07 (12-01..12-07 alone: 1.29).
K_OUT = 1.33   # Claude output tokens per local output token
# Token-weighted cache_read share of Claude-served first sub-agent calls; N=156 calls / 30 sessions, window
# 2026-11-24..12-07 (64% of first calls read nothing; the share comes from a few large rows).
F_FIRST = 0.15  # share of a conversation's first step the Claude cache would already hold

# Tied to docs/measurements/savings-v2-validation-20261208.json by tests/test_savings_v2_validation_artifact.py:
# the constant must equal that file's verdict, so it can become "PASS" only by a new artifact that says so.
VALIDATION = "FAIL"  # docs/measurements/savings-v2-validation-20261208.json (D-OFF1: 1.47x the measured saving)

#: The evidence behind the ``VALIDATION == "FAIL"`` verdict (owner decision D-SV2-1, 2026-12-07T22:30:45Z:
#: show v2 as an UPPER BOUND, never as "saved"; since 2026-12-08 the text surfaces print only
#: ``up to $X (upper bound)`` and no longer quote these numbers inline). Every number here is read out of the artifact below, and
#: ``tests/test_savings_v2_validation_artifact.py`` ties each one to its JSON field: nothing about the
#: over-estimate can drift here without failing that test.
VALIDATION_SOURCE = {
    "ratio_pred_over_measured": 1.47,   # check1_aggregate.ratio_pred_over_measured, rounded to 2 dp
    "n_pairs": 20,                      # ground_truth.n_pairs
    "window": "2026-12-07",             # ground_truth.window
    "artifact": "docs/measurements/savings-v2-validation-20261208.json",
}

#: First local calendar day the v2 UPPER BOUND is shown over (owner decision 2026-12-08). It is the day W1
#: (sub-agent offload to local) went live (2026-12-07 10:09Z), the population the D-OFF1 validation measured
#: (VALIDATION_SOURCE above); the 30-day sum before it was dominated by November runs of a different,
#: unvalidated population. THE one place the date is written: the status-line slot, the footer and the
#: savings history read it through ``ledger_view.v2_bound_bounds`` (tests/test_v2_bound_since.py pins that).
V2_BOUND_SINCE = "2026-12-07"

NOT_MODELLED = ("claude_repair_work_after_local_output",)


def _num(v) -> float | None:
    """``v`` as a float, or ``None`` when absent / not a plain number (bool is not a number)."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _size(row: dict) -> float | None:
    """The prompt-size estimate of a local row, preferring the UNMASKED one.

    The proxy writes ``est_prompt_tokens`` flat; with history masking on, the pre-mask estimate is
    ``local_mode.raw_est_prompt_tokens`` (server.py copies it there; ``history_mask`` holds both).
    What Claude would have been sent is the unmasked body, so any raw estimate wins over any reduced
    one, flat before nested within each tier. Non-positive or non-numeric values are absent."""
    lm = row.get("local_mode") if isinstance(row.get("local_mode"), dict) else {}
    hm = row.get("history_mask") if isinstance(row.get("history_mask"), dict) else {}
    for v in (row.get("raw_est_prompt_tokens"), lm.get("raw_est_prompt_tokens"),
              hm.get("raw_est_prompt_tokens"), row.get("est_prompt_tokens"),
              lm.get("est_prompt_tokens"), hm.get("est_prompt_tokens")):
        n = _num(v)
        if n is not None and n > 0:
            return n
    return None


def _service_s(row: dict) -> float:
    """Seconds a local step occupied the local backend (queue + prompt eval + eval + load); a missing
    part is 0 s. A Claude-served run would not have spent this time, so it is taken out of the gap."""
    bu = row.get("backend_usage") if isinstance(row.get("backend_usage"), dict) else {}
    qw = _num(bu.get("queue_wait_ms"))
    parts = [qw / 1000.0 if qw is not None else None, _num(bu.get("prompt_eval_s")),
             _num(bu.get("eval_s")), _num(bu.get("load_s"))]
    return sum(p for p in parts if p is not None)


def _claude_ctx(row: dict) -> float | None:
    """A Claude row's actual context (input + cache read + cache creation); ``None`` = usage unknown."""
    if row.get("usage") is None:
        return None
    u = ledger.normalize_usage(row.get("usage"))
    return float(u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"])


def _is_local(r: dict) -> bool:
    return r.get("decision") == ledger.DECISION_SERVED and r.get("reason") != REASON_LOOP_GUARD


def _is_claude(r: dict) -> bool:
    return r.get("decision") in (ledger.DECISION_FORWARDED, ledger.DECISION_FALLBACK)


def _ts(r: dict) -> float | None:
    return _num(r.get("ts"))


class _Step:
    """One local step: its Claude-equivalent tokens and cost (``cost`` None = unpriced)."""

    __slots__ = ("row", "T", "R", "W", "O", "cost", "scoped", "unknown_output", "unknown_prefix")

    def __init__(self, row: dict, scoped: bool) -> None:
        self.row, self.scoped = row, scoped
        self.T = self.R = self.W = self.O = self.cost = None
        self.unknown_output = self.unknown_prefix = False


def _price_step(row: dict, prev: dict | None, prev_step: "_Step | None", scoped: bool,
                k_in: float, k_out: float, f_first: float, ttl_s: float) -> _Step:
    st = _Step(row, scoped)
    size = _size(row)
    if size is None:
        return st
    st.T = k_in * size
    if prev is None:
        read = min(f_first * st.T, st.T)
    elif row.get("appended_only") is True:
        t_now, t_prev = _ts(row), _ts(prev)
        if t_now is None or t_prev is None:
            prefix, gap = None, None
        else:
            gap = t_now - t_prev - (_service_s(prev) if prev_step is not None else 0.0)
            prefix = prev_step.T if prev_step is not None else _claude_ctx(prev)
        if prefix is None or gap is None:
            st.unknown_prefix = True
            read = 0.0
        else:
            read = min(prefix, st.T) if gap <= ttl_s else 0.0
    else:
        read = 0.0
    st.R, st.W = read, st.T - read
    bu = row.get("backend_usage") if isinstance(row.get("backend_usage"), dict) else {}
    out = _num(bu.get("output_tokens"))
    if out is None:
        st.unknown_output = True
        st.O = 0.0
    else:
        st.O = k_out * out
    model = row.get("requested_model")
    if not model or pricing.is_local(model):
        return st
    st.cost = ledger._price_tokens(model, cache_read_input_tokens=st.R,
                                   cache_creation_5m=st.W, output_tokens=st.O)
    return st


def _takeover_premium(nxt: dict, t_last: float | None) -> float | None:
    """Deduction (a): the cache write the first Claude row paid over what a read would have cost.
    ``None``: cannot be priced (unknown model). 1h vs 5m write rate chosen as ``_rewrite_toll`` does."""
    u = ledger.normalize_usage(nxt.get("usage"))
    written = min(float(u["cache_creation_input_tokens"]), t_last if t_last is not None else 0.0)
    if written <= 0:
        return 0.0
    model = nxt.get("served_model") or nxt.get("requested_model") or ""
    ctx = u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"]
    rates = pricing.rates_per_m(model, prompt_tokens=ctx)
    rate_1h = pricing.cache_write_1h_rate(model, prompt_tokens=ctx)
    if rates is None or rate_1h is None:
        return None
    write = rate_1h if u["cache_creation_1h"] > u["cache_creation_5m"] else rates["cache_write"]
    return written * (write - rates["cache_read"]) / 1_000_000


def _blank_conv(conv: str, sid) -> dict:
    return {"conv": conv, "session_id": sid, "first_ts": None, "steps": 0,
            "tokens": {"cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "total": 0.0},
            "gross_usd": 0.0, "takeover_usd": 0.0, "toll_usd": 0.0, "wasted_steps": 0,
            "net_usd": 0.0, "fell_back": False, "requested_model": None, "_wasted_usd": 0.0}


def estimate(rows: Iterable[dict], *, only: "set[int] | None" = None, k_in: float = K_IN,
             k_out: float = K_OUT, f_first: float = F_FIRST, ttl_s: float = 300.0) -> dict:
    """Per-step counterfactual estimate over ledger ``rows`` (see the module docstring, incl. its
    "Scope" section: only sub-agent conversations are priced; main-thread / unknown-thread local steps
    land in ``out_of_scope_steps`` and price nothing).

    ``only``: ``id()`` of rows. A local step is priced iff its row is in ``only``; a deduction is
    counted iff the Claude row that incurs it is in ``only``; every other row is context only.
    Returns the totals, the unknown / exclusion counts and a ``per_conv`` list."""
    by_conv: dict[str, list[dict]] = {}
    for r in rows:
        by_conv.setdefault(ledger.conversation_key(r), []).append(r)

    def scope(r: dict) -> bool:
        return only is None or id(r) in only

    # Scope (module docstring, "Scope"): a local step is priced only when its own row says
    # ``is_main_thread is False``; main-thread and thread-unknown steps are counted, never priced, and a
    # run with no sub-agent step carries no deduction either.
    def sub(r: dict) -> bool:
        return r.get("is_main_thread") is False

    tot = {"unpriced_steps": 0, "excluded_unknown_usage": 0, "excluded_unknown_usage_steps": 0,
           "unknown_output_steps": 0, "unknown_prefix_steps": 0, "out_of_scope_steps": 0,
           "out_of_scope_main_thread": 0, "out_of_scope_unknown_thread": 0}
    per_conv: list[dict] = []

    for conv, crows in by_conv.items():
        ordered = sorted(crows, key=lambda r: _ts(r) if _ts(r) is not None else 0.0)
        c = _blank_conv(conv, ordered[0].get("session_id"))
        touched = False
        last_claude: dict | None = None   # the run's prefix row
        prev: dict | None = None          # previous local-or-Claude row (cache-state predecessor)
        prev_step: _Step | None = None    # its _Step when it was local
        i, n = 0, len(ordered)
        while i < n:
            r = ordered[i]
            if _is_claude(r):
                last_claude, prev, prev_step = r, r, None
                i += 1
                continue
            if not _is_local(r):
                i += 1
                continue
            run: list[_Step] = []
            j = i
            while j < n and _is_local(ordered[j]):
                if scope(ordered[j]) and not sub(ordered[j]):
                    tot["out_of_scope_steps"] += 1
                    tot["out_of_scope_main_thread" if ordered[j].get("is_main_thread") is True
                        else "out_of_scope_unknown_thread"] += 1
                st = _price_step(ordered[j], prev, prev_step, scope(ordered[j]) and sub(ordered[j]),
                                 k_in, k_out, f_first, ttl_s)
                run.append(st)
                prev, prev_step = ordered[j], st
                j += 1
            nxt = ordered[j] if j < n and _is_claude(ordered[j]) else None
            i = j
            in_scope = [s for s in run if s.scoped]
            run_sub = any(sub(s.row) for s in run)   # a run with no sub-agent step has no deduction in scope

            takeover = toll = None
            excluded = False
            prefix_ctx = ledger._row_context_tokens(last_claude)
            if nxt is not None:
                c["fell_back"] = True
                if nxt.get("usage") is None:
                    excluded = True   # the hand-back's cost is unknown: never read as zero
                elif prefix_ctx > 0:
                    toll, _kind = ledger._rewrite_toll(last_claude, nxt)
                    excluded = toll is None
                else:
                    known = [s.T for s in run if s.T is not None]
                    takeover = _takeover_premium(nxt, known[-1] if known else None)
                    excluded = takeover is None
            if excluded:
                if in_scope:
                    tot["excluded_unknown_usage"] += 1
                    tot["excluded_unknown_usage_steps"] += len(in_scope)
                continue

            if in_scope or (run_sub and nxt is not None and scope(nxt)):
                touched = True   # an excluded run (above) leaves its conversation out of per_conv
            for s in in_scope:
                if s.cost is None:
                    tot["unpriced_steps"] += 1
                    continue
                c["steps"] += 1
                c["gross_usd"] += s.cost
                for k, v in (("cache_read", s.R), ("cache_write", s.W), ("output", s.O)):
                    c["tokens"][k] += v
                    c["tokens"]["total"] += v
                tot["unknown_output_steps"] += s.unknown_output
                tot["unknown_prefix_steps"] += s.unknown_prefix
                t = _ts(s.row)
                if t is not None and (c["first_ts"] is None or t < c["first_ts"]):
                    c["first_ts"] = t
                if c["requested_model"] is None:
                    c["requested_model"] = s.row.get("requested_model")
            if run_sub and nxt is not None and scope(nxt):
                c["takeover_usd"] += takeover if takeover is not None else 0.0
                c["toll_usd"] += toll if toll is not None else 0.0
                nm = _num(nxt.get("n_msgs"))
                if nm is not None:
                    for s in run:
                        sm = _num(s.row.get("n_msgs"))
                        # out-of-scope (main / unknown thread) steps are never priced, never wasted
                        if sub(s.row) and s.cost is not None and sm is not None and sm > nm:
                            c["wasted_steps"] += 1
                            c["_wasted_usd"] += s.cost
        if touched:
            c["net_usd"] = c["gross_usd"] - c["takeover_usd"] - c["toll_usd"] - c["_wasted_usd"]
            c["wasted_usd"] = c.pop("_wasted_usd")
            per_conv.append(c)

    out = {"convs": len(per_conv), "steps": sum(c["steps"] for c in per_conv), **tot,
           "tokens": {k: sum(c["tokens"][k] for c in per_conv)
                      for k in ("cache_read", "cache_write", "output", "total")},
           "gross_usd": sum(c["gross_usd"] for c in per_conv),
           "takeover_usd": sum(c["takeover_usd"] for c in per_conv),
           "toll_usd": sum(c["toll_usd"] for c in per_conv),
           "wasted_steps": sum(c["wasted_steps"] for c in per_conv),
           "wasted_usd": sum(c["wasted_usd"] for c in per_conv)}
    out["net_usd"] = out["gross_usd"] - out["takeover_usd"] - out["toll_usd"] - out["wasted_usd"]
    out.update(per_conv=per_conv, validation=VALIDATION, not_modelled=list(NOT_MODELLED),
               constants={"k_in": k_in, "k_out": k_out, "f_first": f_first, "ttl_s": ttl_s})
    return out
