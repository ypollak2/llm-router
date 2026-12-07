"""savings_v2.estimate: per-step counterfactual savings over hand-built ledger rows.

Rates used in the hand checks (src/llm_router/pricing.py, USD per million tokens):
  claude-sonnet-5-5   input 2.00  output 10.00  cache read 0.20 (0.1x)  5m write 2.50 (1.25x)  1h write 4.00 (2x)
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


def local(ts, *, conv="c", size=10_000, out=1_000, n=None, appended=None, model=SONNET, **kw):
    row = {"ts": T0 + ts, "conv": conv, "session_id": "s-" + conv, "decision": "served",
           "requested_model": model, "est_prompt_tokens": size, "n_msgs": n,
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
           "reason": reason, "requested_model": model, "served_model": model, "usage": usage}
    row.update(kw)
    return row


def test_read_write_split_for_appended_steps():
    # step 1: R=0, W=10000, O=1000 -> 10000*2.5e-6 + 1000*10e-6            = 0.025 + 0.010 = 0.035
    # step 2 (appended, gap 20 s): R=10000, W=2000, O=500
    #        -> 10000*0.2e-6 + 2000*2.5e-6 + 500*10e-6 = 0.002 + 0.005 + 0.005 = 0.012
    r = est([local(0), local(20, size=12_000, out=500, appended=True)])
    assert r["steps"] == 2 and r["unpriced_steps"] == 0 and r["convs"] == 1
    assert r["tokens"] == {"cache_read": 10_000, "cache_write": 12_000, "output": 1_500, "total": 23_500}
    assert r["gross_usd"] == pytest.approx(0.047, abs=1e-9)
    assert r["net_usd"] == pytest.approx(0.047, abs=1e-9) and r["takeover_usd"] == r["toll_usd"] == 0.0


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
    # f_first=0.5: R=5000, W=5000, O=1000 -> 5000*0.2e-6 + 5000*2.5e-6 + 1000*10e-6 = 0.001 + 0.0125 + 0.010
    r = est([local(0)], f_first=0.5)
    assert r["tokens"]["cache_read"] == 5_000 and r["tokens"]["cache_write"] == 5_000
    assert r["gross_usd"] == pytest.approx(0.0235, abs=1e-9)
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
    # premium = min(30000, 20000) * (2.50 - 0.20)e-6 = 0.046
    rows = [local(0), local(20, size=20_000, appended=True), claude(40, create=30_000)]
    r = est(rows)
    assert r["takeover_usd"] == pytest.approx(0.046, abs=1e-9) and r["toll_usd"] == 0.0
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - 0.046, abs=1e-9)
    assert r["per_conv"][0]["fell_back"] is True
    # a smaller write is the limit: min(5000, 20000) * 2.3e-6 = 0.0115
    assert est([*rows[:2], claude(40, create=5_000)])["takeover_usd"] == pytest.approx(0.0115, abs=1e-9)
    # a 1h write is priced at the 1h rate: 20000 * (4.00 - 0.20)e-6 = 0.076
    one_h = est([*rows[:2], claude(40, create=30_000, create_1h=30_000)])
    assert one_h["takeover_usd"] == pytest.approx(0.076, abs=1e-9)
    # no takeover at all (the conversation ends locally): nothing deducted
    assert est(rows[:2])["takeover_usd"] == 0.0 and est(rows[:2])["per_conv"][0]["fell_back"] is False


def test_wasted_steps_credit_zero_when_claude_continues_from_before_them():
    steps = [local(0, n=10), local(20, n=12, appended=True), local(40, n=14, appended=True)]
    take = claude(60, create=0, n_msgs=13)                   # 13 <= 14 only: the last step was discarded
    r = est([*steps, take])
    assert r["wasted_steps"] == 1
    last = est(steps)["per_conv"][0]["gross_usd"] - est(steps[:2])["per_conv"][0]["gross_usd"]
    assert r["wasted_usd"] == pytest.approx(last, abs=1e-12) and last > 0
    assert r["net_usd"] == pytest.approx(r["gross_usd"] - last, abs=1e-12)
    # 11 <= 12 and 11 <= 14: two steps wasted
    assert est([*steps, claude(60, n_msgs=11)])["wasted_steps"] == 2
    # a takeover row with no n_msgs cannot be checked: unknown, nothing deducted
    assert est([*steps, claude(60)])["wasted_steps"] == 0


def test_mid_conversation_run_reuses_rewrite_toll():
    prefix = claude(0, read=40_000, create=1_000)            # cached context 41000
    nxt = claude(60, read=0, create=41_000)                  # whole context re-written
    rows = [prefix, local(10), local(30, appended=True), nxt]
    expected, kind = ledger._rewrite_toll(prefix, nxt)
    assert kind == "miss"
    assert expected == pytest.approx(41_000 * 2.3e-6, abs=1e-9)         # 0.0943
    r = est(rows)
    assert r["toll_usd"] == expected and r["takeover_usd"] == 0.0       # (a) and (c) are exclusive
    # prefix context fully re-read by the next call: no_miss, toll 0
    r = est([prefix, local(10), claude(60, read=41_000, create=0)])
    assert r["toll_usd"] == 0.0 and r["steps"] == 1


def test_negative_net_is_not_clamped():
    prefix = claude(0, read=190_000, create=10_000)          # 200k cached, lost across the local run
    nxt = claude(60, read=0, create=200_000)
    r = est([prefix, local(10, size=1_000, out=10), nxt])
    assert r["toll_usd"] == pytest.approx(200_000 * 2.3e-6, abs=1e-9)   # 0.46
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
    # the cache read card differs in form too: opus 5.5 reads at 0.20 (explicit), sonnet 5.5 at 0.20 (0.1x of 2.00)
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
    assert adjacent["steps"] == 1 and adjacent["takeover_usd"] == pytest.approx(10_000 * 2.3e-6, abs=1e-9)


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
