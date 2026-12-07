"""Toll-aware local routing (``LLM_ROUTER_LOCAL_TOLL_GATE`` = off | shadow | enforce, default off).

When a step is served by the local model, the next Claude call of that conversation may have to re-write the
prompt cache (the "toll", ``ledger._rewrite_toll``). The ledger prices both sides after the fact
(``ledger._net_avoided_detail``); this module prices them BEFORE the run starts, from the request alone, and
says whether the local run is worth starting. Both sides come from the ledger's own helpers
(``ledger._price_tokens``, ``ledger._rewrite_toll``); there is no second price table.

Inputs (all from the request, nothing read from disk, no ledger scan): the requested model, the prompt size in
tokens (the local estimate, used as the cached-prefix size), the output cap of the local step (used as the output
the deferred Claude call would have produced), and ``miss_probability`` (default 1.0: the next Claude call is
assumed to re-write the whole prefix; 0.0 for a conversation's first call).

Known blind spots, so the estimate is an upper bound on the toll and an upper bound on the saving:
- no per-session history is wired in this version: a conversation's first call is told apart by the request
  (``is_first_call``, passed as ``miss_probability=0.0``, reason "cold"); every later run is charged the full toll,
  so "no_miss" runs (block cap, cache anchor) are not told apart. Sources that exist but are not read here:
  ``cache_cost.Stickiness`` (``served_warm`` / ``prefix_tokens``, only when a tier policy is set) and
  ``cache_anchor.Tracker``;
- the prompt size is the local tokenizer's estimate of the whole request, not Anthropic's cached-prefix count;
- the output cap is not the output the Claude call would really have produced;
- a run of several local steps defers several Claude calls but pays one toll; this prices one step.

A decision is ``"skip"`` only when both sides are known and the toll is strictly larger than the saving. Any
unknown input gives ``"local"`` with reason ``"unknown"``: never guess against the local run.
"""

from __future__ import annotations

import os

ENV = "LLM_ROUTER_LOCAL_TOLL_GATE"
MODES = ("off", "shadow", "enforce")
REASON_TOLL_GATE = "toll_gate"
ROW_KEY = "toll_gate"

DECISION_LOCAL = "local"
DECISION_SKIP = "skip"
R_UNKNOWN = "unknown"
R_TOLL_EXCEEDS = "toll_exceeds_saving"
R_SAVING_COVERS = "saving_covers_toll"
R_COLD = "cold"


def mode() -> str:
    """Read per request. Anything but ``shadow`` / ``enforce`` (unset, empty, garbage) is ``off``."""
    raw = os.environ.get("LLM_ROUTER_LOCAL_TOLL_GATE", "").strip().lower()
    return raw if raw in ("shadow", "enforce") else "off"


def _count(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def decide(model, prefix_tokens, output_tokens, miss_probability: float = 1.0
           ) -> tuple[str, float | None, float | None, str]:
    """``(decision, expected_saving_usd, expected_toll_usd, reason)``. Pure: no I/O, no environment."""
    from llm_router.proxy import ledger

    prefix, out = _count(prefix_tokens), _count(output_tokens)
    if (not isinstance(model, str) or not model or prefix is None or out is None or prefix == 0
            or not isinstance(miss_probability, (int, float)) or isinstance(miss_probability, bool)
            or not 0.0 <= miss_probability <= 1.0):
        return DECISION_LOCAL, None, None, R_UNKNOWN
    saving = ledger._price_tokens(model, cache_read_input_tokens=prefix, output_tokens=out)  # noqa: SLF001
    toll, _kind = ledger._rewrite_toll(  # noqa: SLF001
        {"usage": {"cache_read_input_tokens": prefix}},
        {"requested_model": model, "usage": {"cache_creation_input_tokens": prefix}})
    if saving is None or toll is None:
        return DECISION_LOCAL, None, None, R_UNKNOWN
    toll *= miss_probability
    if miss_probability == 0.0:
        return DECISION_LOCAL, saving, toll, R_COLD
    if toll > saving:
        return DECISION_SKIP, saving, toll, R_TOLL_EXCEEDS
    return DECISION_LOCAL, saving, toll, R_SAVING_COVERS
