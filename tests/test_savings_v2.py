"""savings_v2.estimate: per-step counterfactual savings over hand-built ledger rows.

Rates used in the hand checks (src/llm_router/pricing.py, USD per million tokens):
  claude-sonnet-5-5   input 2.00  output 10.00  cache read 0.10 (explicit)  5m write 2.50 (1.25x)  1h write 4.00 (2x)
  claude-opus-5-5     input 4.00  output 20.00  cache read 0.20 (explicit) 5m write 5.00 (1.25x) 1h write 8.00 (2x)
Every test passes k_in / k_out / f_first explicitly, so the calibration constants can change without
touching them.
"""

from __future__ import annotations

import pytest

from llm_router.proxy import ledger, savings_v2

SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"
T0 = 1_000_000.0


def est(rows, **kw):
    kw.setdefault("k_in", 1.0)
    kw.setdefault("k_out", 1.0)
    kw.setdefault("f_first", 0.0)
    return savings_v2.estimate(rows, **kw)


def local(ts, *, conv="c", size=10_000, out=1_000, n=None, appended=None, model=SONNET, main=False, **kw):
    """A local step of a sub-agent conversation by default (``main=False`` -> ``is_main_thread is
    False``): v2 prices sub-agent conversations only, so a fixture that passes no thread state would be
    out of scope. ``main=True`` / ``main=None`` make it main-thread / unknown-thread."""
    row = {"ts": T0 + ts, "conv": conv, "session_id": "s-" + conv, "decision": "served",
           "requested_model": model, "est_prompt_tokens": size, "n_msgs": n, "is_main_thread": main,
           "appended_only": appended, "backend_usage": {"output_tokens": out}}
    row.update(kw)
    return row


def claude(ts, *, conv="c", read=0, create=0, create_1h=0, inp=2, out=10, model=SONNET,
           decision="forwarded", reason=None, usage="auto", **kw):
    if usage == "auto":
        usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
                 "cache_creation_input_tokens": create, "cache_creation_1h": create_1h,
                 "cache_creation_5m": create - create_1h}
    row = {"ts": T0 + ts, "conv": conv, "session_id": "s-" + conv, "decision": decision,
           "reason": reason, "requested_model": model, "served_model": model, "usage": usage,
           "is_main_thread": False}
    row.update(kw)
    return row


def test_read_write_split_for_appended_steps():
    # step 1: R=0, W=10000, O=1000 -> 10000*2.5e-6 + 1000*10e-6            = 0.025 + 0.010 = 0.035
    # step 2 (appended, gap 20 s): R=10000, W=2000, O=500
    #        -> 10000*0.1e-6 + 2000*2.5e-6 + 500*10e-6 = 0.001 + 0.005 + 0.005 = 0.011
    r = est([local(0), local(20, size=12_000, out=500, appended=True)])
    assert r["steps"] == 2 and r["unpriced_steps"] == 0 and r["convs"] == 1
    assert r["tokens"] == {"cache_read": 10_000, "cache_write": 12_000, "output": 1_500, "total": 23_500}
    assert r["gross_usd"] == pytest.approx(0.046, abs=1e-9)
    assert r["net_usd"] == pytest.approx(0.046, abs=1e-9) and r["takeover_usd"] == r["toll_usd"] == 0.0


def test_not_appended_step_is_a_full_write():
    r = est([local(0), local(20, size=12_000, out=0, appended=False)])
    assert r["tokens"]["cache_read"] == 0 and r["tokens"]["cache_write"] == 22_000
    r = est([local(0), local(20, size=12_000, out=0, appended=None)])   # unknown append state: no read claimed
    assert r["tokens"]["cache_read"] == 0


def test_counterfactual_gap_subtracts_local_service_time():
    # observed gap 400 s > ttl 300 s, but 350 s of it was the previous step's local queue + eval, which a
    # Claude-served run would not have spent: counterfactual gap 50 s -> still a cache read.
    busy = {"output_tokens": 1_000, "queue_wait_ms": 50_000, "prompt_eval_s": 0.0, "eval_s": 300.0}
    a = est([local(0, backend_usage=busy), local(400, size=12_000, appended=True)])
    assert a["tokens"]["cache_read"] == 10_000
    # the same 400 s gap with no local service time is a real expiry -> write
    b = est([local(0), local(400, size=12_000, appended=True)])
    assert b["tokens"]["cache_read"] == 0 and b["tokens"]["cache_write"] == 22_000
    # a custom ttl moves the line
    c = est([local(0), local(400, size=12_000, appended=True)], ttl_s=500.0)
    assert c["tokens"]["cache_read"] == 10_000


def test_first_step_uses_f_first():
    # f_first=0.5: R=5000, W=5000, O=1000 -> 5000*0.1e-6 + 5000*2.5e-6 + 1000*10e-6 = 0.0005 + 0.0125 + 0.010
    r = est([local(0)], f_first=0.5)
    assert r["tokens"]["cache_read"] == 5_000 and r["tokens"]["cache_write"] == 5_000
    assert r["gross_usd"] == pytest.approx(0.023, abs=1e-9)
    assert est([local(0)], k_in=2.0)["tokens"]["cache_write"] == 20_000   # k_in scales the request tokens
    assert est([local(0)], k_out=0.5)["tokens"]["output"] == 500          # k_out scales the output


def test_step_after_a_claude_row_reads_its_actual_context():
    prev = claude(0, read=7_000, create=998, inp=2)          # context 8000
    r = est([prev, local(10, size=10_000, appended=True)])
    assert r["tokens"]["cache_read"] == 8_000 and r["tokens"]["cache_write"] == 2_000
    unknown = claude(0, usage=None)                          # usage unknown: no prefix, and it is counted
    r = est([unknown, local(10, size=10_000, appended=True)])
    assert r["tokens"]["cache_read"] == 0 and r["unknown_prefix_steps"] == 1


def test_takeover_premium_on_a_cold_run():
    # cold run (no Claude prefix), last local T=20000; first Claude row after it wrote 30000 tokens (5m):
    # premium = min(30000, 20000) * (2.50 - 0.10)e-6 = 0.048
    rows = [local(0), local(20, size=20_000, appended=True), claude(40, create=30_000)]
    r = est(rows)
    assert r["takeover_usd"] == pytest.approx(0.048, abs=1e-9) and r["toll_usd"] == 0.0
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - 0.048, abs=1e-9)
    assert r["per_conv"][0]["fell_back"] is True
    # a smaller write is the limit: min(5000, 20000) * 2.4e-6 = 0.012
    assert est([*rows[:2], claude(40, create=5_000)])["takeover_usd"] == pytest.approx(0.012, abs=1e-9)
    # a 1h write is priced at the 1h rate: 20000 * (4.00 - 0.10)e-6 = 0.078
    one_h = est([*rows[:2], claude(40, create=30_000, create_1h=30_000)])
    assert one_h["takeover_usd"] == pytest.approx(0.078, abs=1e-9)
    # no takeover at all (the conversation ends locally): nothing deducted
    assert est(rows[:2])["takeover_usd"] == 0.0 and est(rows[:2])["per_conv"][0]["fell_back"] is False


def test_wasted_steps_credit_zero_when_claude_continues_from_before_them():
    # Strictly greater: the takeover premium already prices the re-write of the context the takeover
    # call CONTAINS, so only a step whose messages are beyond it (Claude discarded the output) wastes.
    steps = [local(0, n=10), local(20, n=12, appended=True), local(40, n=14, appended=True)]
    take = claude(60, create=0, n_msgs=13)                   # 14 > 13 only: the last step was discarded
    r = est([*steps, take])
    assert r["wasted_steps"] == 1
    last = est(steps)["per_conv"][0]["gross_usd"] - est(steps[:2])["per_conv"][0]["gross_usd"]
    assert r["wasted_usd"] == pytest.approx(last, abs=1e-12) and last > 0
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - last, abs=1e-12)
    # 11 < 12 and 11 < 14: two steps wasted
    assert est([*steps, claude(60, n_msgs=11)])["wasted_steps"] == 2
    # equal n_msgs: the takeover call's context contains that step, so the premium prices it, nothing wasted
    assert est([*steps, claude(60, n_msgs=14)])["wasted_steps"] == 0
    # a takeover row with no n_msgs cannot be checked: unknown, nothing deducted
    assert est([*steps, claude(60)])["wasted_steps"] == 0


def test_mid_conversation_run_reuses_rewrite_toll():
    prefix = claude(0, read=40_000, create=1_000)            # cached context 41000
    nxt = claude(60, read=0, create=41_000)                  # whole context re-written
    rows = [prefix, local(10), local(30, appended=True), nxt]
    expected, kind = ledger._rewrite_toll(prefix, nxt)
    assert kind == "miss"
    assert expected == pytest.approx(41_000 * 2.4e-6, abs=1e-9)         # 0.0984
    r = est(rows)
    assert r["toll_usd"] == expected and r["takeover_usd"] == 0.0       # (a) and (c) are exclusive
    # prefix context fully re-read by the next call: no_miss, toll 0
    r = est([prefix, local(10), claude(60, read=41_000, create=0)])
    assert r["toll_usd"] == 0.0 and r["steps"] == 1


def test_negative_net_is_not_clamped():
    prefix = claude(0, read=190_000, create=10_000)          # 200k cached, lost across the local run
    nxt = claude(60, read=0, create=200_000)
    r = est([prefix, local(10, size=1_000, out=10), nxt])
    assert r["toll_usd"] == pytest.approx(200_000 * 2.4e-6, abs=1e-9)   # 0.48
    assert r["net_usd"] < 0
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - r["toll_usd"], abs=1e-12)


def test_unknown_usage_on_the_next_call_excludes_the_run_and_counts_it():
    r = est([local(0), local(20, appended=True), claude(40, usage=None)])
    assert r["excluded_unknown_usage"] == 1 and r["excluded_unknown_usage_steps"] == 2
    assert r["steps"] == 0 and r["gross_usd"] == 0.0 and r["convs"] == 0
    # an unpriced next-call model is excluded the same way
    r = est([local(0), claude(40, create=5_000, model="vendor-without-a-price")])
    assert r["excluded_unknown_usage"] == 1 and r["steps"] == 0


def test_unpriced_and_unknown_steps_are_counted_not_zeroed():
    rows = [local(0, size=None), local(1, conv="m", model="vendor-without-a-price"),
            local(2, conv="o", backend_usage={})]
    r = est(rows)
    assert r["unpriced_steps"] == 2 and r["steps"] == 1 and r["unknown_output_steps"] == 1
    assert est([local(0, model="")])["unpriced_steps"] == 1


def test_only_boundary():
    l1, l2 = local(0), local(20, appended=True)
    take = claude(40, create=30_000)
    rows = [l1, l2, take]
    full = est(rows)
    steps_only = est(rows, only={id(l1), id(l2)})
    take_only = est(rows, only={id(take)})
    assert steps_only["steps"] == 2 and steps_only["takeover_usd"] == 0.0
    assert steps_only["gross_usd"] == pytest.approx(full["gross_usd"], abs=1e-12)
    assert take_only["steps"] == 0 and take_only["gross_usd"] == 0.0
    assert take_only["takeover_usd"] == pytest.approx(full["takeover_usd"], abs=1e-12)
    assert full["takeover_usd"] > 0
    assert steps_only["net_usd"] + take_only["net_usd"] == pytest.approx(full["net_usd"], abs=1e-12)
    # a step outside `only` is context for its successor's cache split, not priced itself
    only_l2 = est(rows, only={id(l2)})
    assert only_l2["steps"] == 1 and only_l2["tokens"]["cache_read"] == 10_000
    assert est(rows, only=set())["convs"] == 0


def test_opus_and_sonnet_use_their_own_rate_cards():
    # T=10000 write, O=1000: sonnet 0.025 + 0.010 = 0.035 ; opus 10000*5.00e-6 + 1000*20e-6 = 0.05 + 0.02 = 0.070
    s = est([local(0, model=SONNET)])
    o = est([local(0, model=OPUS)])
    assert s["gross_usd"] == pytest.approx(0.035, abs=1e-9)
    assert o["gross_usd"] == pytest.approx(0.070, abs=1e-9)
    assert o["per_conv"][0]["requested_model"] == OPUS
    # the cache read card differs by model too: opus 5.5 reads at 0.20 (explicit), sonnet 5.5 at 0.10 (SAVEFIX-A1)
    two = [local(0, model=OPUS, out=0), local(10, model=OPUS, out=0, appended=True)]
    assert est(two)["gross_usd"] == pytest.approx(10_000 * 5.0e-6 + 10_000 * 0.2e-6, abs=1e-9)


def test_raw_estimate_is_preferred_over_the_reduced_one():
    flat_only = local(0, size=4_000)
    assert est([flat_only])["tokens"]["cache_write"] == 4_000
    nested_raw = local(0, size=4_000, local_mode={"est_prompt_tokens": 4_000, "raw_est_prompt_tokens": 9_000})
    assert est([nested_raw])["tokens"]["cache_write"] == 9_000
    flat_raw = local(0, size=4_000, raw_est_prompt_tokens=7_000,
                     local_mode={"raw_est_prompt_tokens": 9_000})
    assert est([flat_raw])["tokens"]["cache_write"] == 7_000
    masked = local(0, size=None, history_mask={"raw_est_prompt_tokens": 6_000, "est_prompt_tokens": 2_000})
    assert est([masked])["tokens"]["cache_write"] == 6_000
    flat_absent = local(0, size=None, local_mode={"est_prompt_tokens": 3_000})
    assert est([flat_absent])["tokens"]["cache_write"] == 3_000
    assert est([local(0, size=True)])["unpriced_steps"] == 1             # a bool is not a size


def test_loop_guard_rows():
    # served + loop_guard is not a local step (the ledger's predicate); a loop_guard FALLBACK is a Claude row
    weird = local(5, reason="loop_guard")
    guard = claude(40, decision="fallback", reason="loop_guard", create=30_000)
    r = est([local(0), weird, guard])
    assert r["steps"] == 1
    assert r["takeover_usd"] == 0.0   # the weird row ends the run, so the guard row is not its next call
    adjacent = est([local(0), guard])
    assert adjacent["steps"] == 1 and adjacent["takeover_usd"] == pytest.approx(10_000 * 2.4e-6, abs=1e-9)


def test_runs_match_the_ledger_run_definition():
    rows = [local(0), local(10, appended=True), claude(20), local(30), local(31, reason="loop_guard"),
            claude(40, decision="fallback", reason="loop_guard"), local(50, conv="d"), local(60, conv="d"),
            claude(70, conv="d")]
    n_ledger = sum(len(run) for run, _p, _n in ledger._served_runs(rows))
    r = est(rows)
    assert r["steps"] + r["unpriced_steps"] + r["excluded_unknown_usage_steps"] == n_ledger == 5


def test_per_conv_totals_sum_to_totals():
    rows = [local(0, conv="a"), local(20, conv="a", appended=True), claude(40, conv="a", create=9_000),
            local(1, conv="b", model=OPUS, out=300), claude(2, conv="b", read=50_000, create=1_000),
            local(3, conv="b", model=OPUS), claude(90, conv="b", create=51_000),
            local(5, conv="c", size=None)]
    r = est(rows)
    assert r["convs"] == len(r["per_conv"]) == 3
    for k in ("gross_usd", "takeover_usd", "toll_usd", "net_usd", "wasted_usd"):
        assert sum(c.get(k, 0.0) for c in r["per_conv"]) == pytest.approx(r[k], abs=1e-12)
    for k in ("cache_read", "cache_write", "output", "total"):
        assert sum(c["tokens"][k] for c in r["per_conv"]) == pytest.approx(r["tokens"][k], abs=1e-9)
    assert sum(c["steps"] for c in r["per_conv"]) == r["steps"]
    for c in r["per_conv"]:
        assert c["net_usd"] == pytest.approx(c["gross_usd"] - c["takeover_usd"] - c["toll_usd"]
                                             - c.get("wasted_usd", 0.0), abs=1e-12)
        assert c["tokens"]["total"] == pytest.approx(sum(c["tokens"][k] for k in ("cache_read", "cache_write", "output")))
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - r["takeover_usd"] - r["toll_usd"] - r["wasted_usd"], abs=1e-12)
    keys = {"conv", "session_id", "first_ts", "steps", "tokens", "gross_usd", "takeover_usd", "toll_usd",
            "wasted_steps", "net_usd", "fell_back", "requested_model"}
    assert keys <= set(r["per_conv"][0])
    assert {c["conv"]: c["session_id"] for c in r["per_conv"]}["a"] == "s-a"


def test_empty_input_and_unvalidated_label():
    r = est([])
    assert (r["convs"], r["steps"], r["net_usd"]) == (0, 0, 0.0)
    assert r["validation"] == savings_v2.VALIDATION == "FAIL"  # tied to the artifact by test_savings_v2_validation_artifact
    assert "claude_repair_work_after_local_output" in r["not_modelled"]
    # calibrated values (savings-v2 audit calib/CALIB.md, organic rows, A/B sessions excluded)
    assert (savings_v2.K_IN, savings_v2.K_OUT, savings_v2.F_FIRST) == (1.41, 1.33, 0.15)



def _raw_local(ts, conv, n, **kw):
    row = {"ts": ts, "conv": conv, "session_id": "s-" + conv, "decision": "served", "requested_model": SONNET,
           "est_prompt_tokens": 10_000, "n_msgs": n, "backend_usage": {"output_tokens": 100},
           "is_main_thread": False}
    row.update(kw)
    return row


def test_day_sums_count_every_deduction_exactly_once():
    # savings_rollup.summarize stores v2_net per day and the footer sums days. A deduction belongs to the
    # day of the Claude row that incurs it, a step's gross to the step's day, so the day estimates must add
    # up to one estimate over both days: nothing counted twice, nothing dropped.
    from datetime import datetime, timezone

    from llm_router import savings_rollup as sr

    d1 = datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
    mid = datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp()
    rows = [
        # conv a: cold run of two steps on day 1, takeover on day 2 that wrote 30000 and sits at n_msgs=11,
        # so step 2 (n_msgs 12) is wasted: premium + wasted both land on day 2, gross on day 1
        _raw_local(d1, "a", 10),
        _raw_local(d1 + 30, "a", 12, appended_only=True),
        claude(mid + 60 - T0, conv="a", create=30_000, n_msgs=11),
        # conv b: the run straddles midnight (step on each side), takeover on day 2
        _raw_local(mid - 30, "b", 5),
        _raw_local(mid + 30, "b", 7, appended_only=True),
        claude(mid + 120 - T0, conv="b", create=10_000, n_msgs=6),
        # conv c: mid-conversation run, prefix + step on day 1, re-write toll on day 2
        claude(d1 + 5 - T0, conv="c", read=40_000, create=1_000),
        _raw_local(d1 + 10, "c", 4),
        claude(mid + 200 - T0, conv="c", create=41_000),
    ]
    rows1 = [r for r in rows if r["ts"] < mid]
    rows2 = [r for r in rows if r["ts"] >= mid]
    whole = savings_v2.estimate(rows, k_in=1.0, k_out=1.0, f_first=0.0)  # test constants, as above
    assert whole["takeover_usd"] > 0 and whole["toll_usd"] > 0 and whole["wasted_usd"] > 0
    kw = dict(k_in=1.0, k_out=1.0, f_first=0.0)
    s1 = savings_v2.estimate(rows, only={id(r) for r in rows1}, **kw)
    s2 = savings_v2.estimate(rows, only={id(r) for r in rows2}, **kw)
    for k in ("gross_usd", "takeover_usd", "toll_usd", "wasted_usd", "net_usd", "steps", "wasted_steps"):
        assert s1[k] + s2[k] == pytest.approx(whole[k], abs=1e-12), k
    # the rollup's per-day figure is the same estimate over the day's rows with its neighbour as context
    # (the rollup uses the production constants, so the sum is compared against a same-constant whole)
    r1, r2 = sr.summarize(rows1, (), (), rows2), sr.summarize(rows2, (), rows1, ())
    prod = savings_v2.estimate(rows)
    assert r1["v2_net"] + r2["v2_net"] == pytest.approx(prod["net_usd"], abs=1e-5)
    assert r1["v2_steps"] + r2["v2_steps"] == prod["steps"]


def test_missing_or_non_numeric_ts_is_an_unknown_prefix_not_the_same_instant():
    # A local step after a local predecessor with no usable ts: the counterfactual gap cannot be
    # computed, so no cache read is claimed and the step is counted in unknown_prefix_steps — never
    # read as "same instant" (which would have claimed a full read).
    no_ts = {"conv": "c", "session_id": "s-c", "decision": "served", "requested_model": SONNET,
             "est_prompt_tokens": 10_000, "n_msgs": 4, "appended_only": True, "is_main_thread": False,
             "backend_usage": {"output_tokens": 100}}
    for ts in ("absent", None, "12345", True):
        if ts == "absent":
            prev = dict(no_ts)
        else:
            prev = dict(no_ts, ts=ts)
        nxt = local(0, size=10_000, out=100, appended=True)
        r = est([prev, nxt])
        assert r["unknown_prefix_steps"] == 1, (ts, r["unknown_prefix_steps"])
        assert r["tokens"]["cache_read"] == 0 and r["tokens"]["cache_write"] == 20_000, ts
    # a no-ts row sorts first; the step after it (appended_only) claims no read from it, while the step
    # after THAT one still reads its predecessor normally
    bad = dict(no_ts, ts="nonsense")
    a = local(0, size=8_000, appended=True)
    b = local(30, size=10_000, out=100, appended=True)
    r = est([a, bad, b])
    assert r["steps"] == 3 and r["unknown_prefix_steps"] == 1
    assert r["tokens"]["cache_read"] == 8_000 and r["tokens"]["cache_write"] == 20_000


def test_main_thread_and_unknown_thread_local_steps_are_out_of_scope():
    """D-SV2-2 (2026-12-08): the validation (D-OFF1) covered whole sub-agent offload only, so a local
    step whose conversation is main-thread (``is_main_thread is True``) or whose thread state is
    unknown (flag missing / ``None``) is counted and priced nothing -- not in dollars, tokens, takeover,
    toll or wasted, even with a next Claude row that would incur a deduction."""
    # main-thread run with a takeover that writes 30000: nothing priced, nothing deducted
    m = [local(0, conv="m", main=True), local(20, conv="m", main=True, size=20_000, appended=True),
         claude(40, conv="m", main=True, create=30_000)]
    r = est(m)
    assert r["steps"] == 0 and r["convs"] == 0 and r["net_usd"] == 0.0 and r["gross_usd"] == 0.0
    assert r["tokens"]["total"] == 0.0 and r["takeover_usd"] == 0.0 and r["toll_usd"] == 0.0
    assert r["out_of_scope_steps"] == 2 and r["out_of_scope_main_thread"] == 2
    assert r["out_of_scope_unknown_thread"] == 0
    # unknown thread: flag None, and the flag absent entirely (rows written before TURNFIRST-1)
    for how in ("none", "absent"):
        rows = [local(0, conv="u", main=None), local(20, conv="u", main=None, size=20_000, appended=True),
                claude(40, conv="u", create=30_000)]
        if how == "absent":
            for row in rows[:2]:
                row.pop("is_main_thread")
        r = est(rows)
        assert r["steps"] == 0 and r["convs"] == 0 and r["takeover_usd"] == 0.0, how
        assert r["out_of_scope_steps"] == 2 and r["out_of_scope_unknown_thread"] == 2, how
        assert r["out_of_scope_main_thread"] == 0, how


def test_mixed_conversations_price_only_the_sub_agent_ones():
    """One ledger, three conversations: the sub-agent run is priced (its takeover too), the main-thread
    and unknown-thread runs are counted out of scope, and ``only`` counts a deduction exactly when the
    in-scope Claude row that incurs it is in ``only``."""
    sub = [local(0, conv="s"), local(20, conv="s", appended=True), claude(40, conv="s", create=9_000)]
    main = [local(50, conv="m", main=True), claude(60, conv="m", create=9_000)]
    unk = [local(70, conv="u", main=None), claude(80, conv="u", usage=None)]
    r = est([*main, *unk, *sub])
    assert r["steps"] == 2 and r["convs"] == 1 and r["per_conv"][0]["conv"] == "s"
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - r["takeover_usd"], abs=1e-12)
    assert r["takeover_usd"] == pytest.approx(9_000 * 2.4e-6, abs=1e-9) and r["toll_usd"] == 0.0
    assert r["out_of_scope_steps"] == 2 and r["out_of_scope_main_thread"] == 1
    assert r["out_of_scope_unknown_thread"] == 1   # counted although its next call has unknown usage
    assert r["excluded_unknown_usage"] == 0   # an out-of-scope run is never "excluded", it is not priced
    # only: a main-thread step is context for its conversation, never priced even when `only` names it
    assert est([*main, *sub], only={id(main[0]), id(sub[0])})["out_of_scope_steps"] == 1
    # and a Claude row of a main-thread conversation carries no deduction
    assert est(main, only={id(main[1])})["takeover_usd"] == 0.0


def test_step_after_a_local_without_ts_claims_no_read_even_when_it_precedes_it_in_ts():
    # The no-ts row sorts first (key 0), so ts order alone would price the next step's read from it;
    # the unknown prefix must still hold: no read claimed, counted in unknown_prefix_steps.
    no_ts = {"conv": "c", "session_id": "s-c", "decision": "served", "requested_model": SONNET,
             "est_prompt_tokens": 10_000, "appended_only": True, "is_main_thread": False,
             "backend_usage": {"output_tokens": 100}}
    after = local(100, size=8_000, appended=True)     # sorts after the no-ts row
    r = est([after, no_ts])
    assert r["unknown_prefix_steps"] == 1 and r["tokens"]["cache_read"] == 0


def test_wasted_rule_never_counts_an_out_of_scope_step_of_a_mixed_run():
    """A run mixing a sub-agent step and a main-thread step keeps its deduction, but only in-scope
    (priced) steps can be wasted: an out-of-scope step is never priced, so it is never "wasted"."""
    run = [local(0, conv="x", n=10), local(20, conv="x", n=14, main=True, appended=True),
           claude(40, conv="x", create=9_000, n_msgs=12)]
    r = est(run)
    assert r["steps"] == 1 and r["out_of_scope_steps"] == 1
    assert r["wasted_steps"] == 0 and r["wasted_usd"] == 0.0   # the main step (n=14 > 12) is out of scope
