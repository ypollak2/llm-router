"""``llm-router measure --daily``: one UTC day's organic local-offload line from the proxy ledger.

Organic = that day's proxy-ledger rows, minus sessions the owner reclassified as non-organic in
``session_kind_overrides.json``, minus ``session_kind == "research"`` rows, minus any session id
listed in ``--exclude-sessions FILE``. Not ``kpi --daily`` (that schedules/prints the KPI scorecard row).
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

from llm_router import paths, session_kind, state_files

RECORDS_FILENAME = "measure_daily.jsonl"
_USAGE = ("usage: llm-router measure --daily [YYYY-MM-DD] [--append] "
          "[--exclude-sessions FILE] [--json]")
#: The v2 label of a day's line / record. Saved as the constant's value at call time, so a record written
#: while the estimate is unvalidated still says so after the constant moves to "PASS".
UNVALIDATED_LABEL = "UNVALIDATED estimate — not a measured saving"


def _v2(ctx: list[dict], rows: list[dict]) -> dict:
    """The savings-v2 estimate of the day's rows, over the same ``ctx`` and the same ``only`` as the
    ledger call above it (research / overridden sessions are already out of ``ctx``; the ±1 day margin is
    context, ``rows`` are the day's). ``validation`` is the verdict the line carries; ``upper_bound`` is
    set (True) only for a FAIL verdict with a positive net, so a JSON reader never has to re-derive it."""
    from llm_router.proxy import savings_v2

    est = savings_v2.estimate(ctx, only={id(r) for r in rows})
    out = dict(est, validation=savings_v2.VALIDATION)
    out["upper_bound"] = _upper_bound_shown(out)
    return out


def _is_positive(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _upper_bound_shown(est: dict) -> bool:
    """True when the line / record may print the v2 net as an upper bound: a FAIL verdict and a real
    positive net over steps v2 priced. Otherwise there is no bound to state and the line keeps the net
    with the UNVALIDATED label."""
    return est["validation"] == "FAIL" and _is_positive(est["net_usd"]) and est["steps"] > 0


def _money(v: float) -> str:
    """A signed dollar figure: ``-$0.312`` or ``$1.090`` (never ``$-1.090``)."""
    return f"{'-' if v < 0 else ''}${abs(v):.3f}"


def _upper_bound(net_usd: float, floor_usd: float | None) -> str:
    """The upper-bound bracket of a FAIL verdict, with the evidence the number rests on: the ratio the
    validation measured (``savings_v2.VALIDATION_SOURCE``, tied to the artifact by
    tests/test_savings_v2_validation_artifact.py), its N and window, and the day's ledger net printed
    beside it as the floor. The figure is never labelled "saved": the only nearby wording is the label's
    "over-states the measured saving", which says the estimate is too high. A caller states the bracket;
    this only formats the evidence."""
    from llm_router.proxy import savings_v2

    s = savings_v2.VALIDATION_SOURCE
    return (f"up to {_money(net_usd)} (upper bound: v2 over-states the measured saving "
            f"{float(s['ratio_pred_over_measured']):.2f}x, D-OFF1 N={s['n_pairs']} pairs {s['window']}, "
            f"{s['artifact']}; ledger floor {'n/a' if floor_usd is None else _money(floor_usd)})")


def _v2_label(validation: str, net_usd=None, floor_usd=None, *, steps: int | None = None) -> str:
    """The bracket the v2 line ends with. PASS: ``validated``. FAIL: the upper bound of
    :func:`_upper_bound` when the v2 net is a real positive figure (``floor_usd`` None = the ledger priced
    no run, printed ``n/a``); with a zero or negative net (or nothing v2 priced) there is no bound to state,
    so the line keeps the net and the UNVALIDATED label. Any other verdict keeps the UNVALIDATED label."""
    if validation == "PASS":
        return "validated"
    if validation == "FAIL":
        if _is_positive(net_usd) and steps:
            return _upper_bound(float(net_usd), floor_usd)
        return UNVALIDATED_LABEL + " (validation FAIL; no upper-bound figure: v2 net is not positive)"
    return UNVALIDATED_LABEL


def _v2_line(day: str, est: dict, floor_usd: float | None = None) -> str:
    tk = est["tokens"]
    tail = _v2_label(est["validation"], est["net_usd"], floor_usd, steps=est["steps"])
    money = tail if _upper_bound_shown(est) else f"net ${est['net_usd']:.3f} [{tail}]"
    line = (f"{day} v2: Claude-equivalent tokens {int(tk['total']):,} (read {int(tk['cache_read']):,} / "
            f"write {int(tk['cache_write']):,} / out {int(tk['output']):,}) over {est['steps']} local steps "
            f"in {est['convs']} convs; gross ${est['gross_usd']:.3f} − takeover ${est['takeover_usd']:.3f} "
            f"− toll ${est['toll_usd']:.3f} − wasted ${est['wasted_usd']:.3f} = {money}")
    extra = [f"{k} {est[k]}" for k in ("unpriced_steps", "unknown_output_steps", "unknown_prefix_steps",
                                       "excluded_unknown_usage", "excluded_unknown_usage_steps") if est.get(k)]
    if extra:
        line += f" ({', '.join(extra)} unknown/excluded)"
    oos = est.get("out_of_scope_steps", 0)
    if oos:
        line += f"; main-thread local steps not priced: {oos}"
    return line


def _parse(args: list[str]) -> dict | str:
    opts: dict = {"day": None, "append": False, "json": False, "exclude": None}
    seen_daily = False
    it = iter(args)
    for a in it:
        if a == "--daily":
            seen_daily = True
        elif a == "--append":
            opts["append"] = True
        elif a == "--json":
            opts["json"] = True
        elif a == "--exclude-sessions":
            opts["exclude"] = next(it, None)
            if not opts["exclude"]:
                return "--exclude-sessions needs a FILE"
        elif a.startswith("-"):
            return f"unknown option {a}"
        elif opts["day"] is None:
            try:
                opts["day"] = date.fromisoformat(a)
            except ValueError:
                return f"bad date {a!r} (want YYYY-MM-DD)"
        else:
            return f"unexpected argument {a!r}"
    if not seen_daily:
        return "only --daily is supported"
    return opts


def _excluded_sessions(exclude_file: str | None) -> set[str]:
    out = {sid for sid, v in session_kind.overrides().items() if v.get("kind") != session_kind.KIND_ORGANIC}
    if exclude_file:
        out.update(x.strip() for x in Path(exclude_file).read_text(encoding="utf-8").splitlines() if x.strip())
    return out


def _pct(a: int, b: int) -> float | None:
    return round(a / b * 100, 1) if b else None


def compute(day: date, *, exclude_file: str | None = None, proxy_path=None, now: float | None = None) -> dict:
    """The day's record. ``rows`` is 0 for an empty day, and then no share is stated."""
    from llm_router import ledger_view
    from llm_router.proxy import ledger

    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
    end = start + 86400
    now_ts = time.time() if now is None else now
    # D-627: a run is priced in the day it starts in, with its prefix and its next (re-cache) call read from
    # the neighbouring day: load a day of margin each side; the counts below use the day's rows alone.
    bounds = ledger_view.Bounds(str(day), str(day), start - 86400, end + 86400)
    excl = _excluded_sessions(exclude_file)
    ctx = [r for r in ledger_view._proxy_rows(bounds, proxy_path)
           if r.get("session_id") not in excl and r.get("session_kind") != "research"]
    rows = [r for r in ctx if start <= r["ts"] < end]
    local = [r for r in rows if r.get("served_by") == "local"]
    sub = [r for r in rows if r.get("is_main_thread") is False]
    sub_local = [r for r in sub if r.get("served_by") == "local"]
    convs: dict = {}
    for r in sub:
        convs.setdefault(r.get("conv"), []).append(r)
    fallbacks: dict[str, int] = {}
    for r in sub:
        if r.get("decision") == "fallback":
            key = str(r.get("reason"))
            fallbacks[key] = fallbacks.get(key, 0) + 1
    own = {id(r) for r in rows}
    detail = (ledger._net_avoided_detail(ctx, only=own) if rows
              else {"total": 0.0, "n": 0, "toll_total": 0.0, "excluded_unknown_usage": 0})
    upto = min(end, now_ts)
    return {
        "day": str(day),
        "complete": now_ts >= end,
        "through": datetime.fromtimestamp(upto, timezone.utc).strftime("%H:%MZ"),
        "rows": len(rows),
        "local": len(local),
        "local_pct": _pct(len(local), len(rows)),
        "sub_calls": len(sub),
        "sub_local": len(sub_local),
        "sub_local_pct": _pct(len(sub_local), len(sub)),
        "sub_convs": len(convs),
        "sub_convs_any_local": sum(any(x.get("served_by") == "local" for x in v) for v in convs.values()),
        "sub_fallbacks": fallbacks,
        "claude_cost_usd": round(sum(r.get("anthropic_cost_usd") or 0 for r in rows), 4),
        "net_saving_usd": round(detail["total"], 4),
        "runs": detail["n"],
        "toll_usd": round(detail["toll_total"], 4),
        "excluded_unknown_usage": detail["excluded_unknown_usage"],
        "v2": _v2(ctx, rows) if rows else None,
    }


def render(rec: dict) -> str:
    """The day's line, and for a day with rows one more line after it: the savings-v2 estimate
    (``proxy.savings_v2``), the per-step counterfactual printed next to the ledger's one-call credit."""
    if not rec["rows"]:
        span = "full day" if rec["complete"] else f"rows to {rec['through']}"
        return f"{rec['day']} (UTC, {span}): no rows"
    out = [_day_line(rec)]
    if rec.get("v2") is not None:
        out.append(_v2_line(rec["day"], rec["v2"], rec["net_saving_usd"] if rec["runs"] else None))
    return "\n".join(out)


def _day_line(rec: dict) -> str:
    span = "full day" if rec["complete"] else f"rows to {rec['through']}"

    def pct(v):
        return "n/a" if v is None else f"{v:.1f}%"

    return (f"{rec['day']} (UTC, {span}): real traffic {rec['rows']} proxy calls, local {rec['local']} "
            f"({pct(rec['local_pct'])}); sub-agent calls {rec['sub_calls']}, local {rec['sub_local']} "
            f"({pct(rec['sub_local_pct'])}), sub-agent convs {rec['sub_convs']} with any local "
            f"{rec['sub_convs_any_local']}; sub-agent fallbacks {rec['sub_fallbacks'] or 0}; "
            f"Claude cost ${rec['claude_cost_usd']:.2f}; ledger net saving ${rec['net_saving_usd']:.3f} "
            f"(runs n={rec['runs']}, toll ${rec['toll_usd']:.3f}, excluded {rec['excluded_unknown_usage']}) "
            "[estimate: ledger prices each local run as ONE deferred call]")


def _recorded_days(path: Path) -> set[str]:
    out: set[str] = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.add(json.loads(line).get("day"))
            except (ValueError, AttributeError):
                continue
    except OSError:
        pass
    return out


def _append(rec: dict) -> str:
    path = paths.state_path(RECORDS_FILENAME)
    if rec["day"] in _recorded_days(path):
        return f"already recorded {rec['day']} in {path}"
    stored = {k: v for k, v in rec.items() if k != "v2"}
    if rec.get("v2") is not None:      # the v2 totals only: per_conv stays in --json, not in the record
        stored["v2"] = {k: v for k, v in rec["v2"].items() if k != "per_conv"}
    with state_files.open_private(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(stored, sort_keys=True) + "\n")
    return f"recorded {rec['day']} in {path}"


def cmd_measure(args: list[str]) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(_USAGE)
        return 0
    opts = _parse(args)
    if isinstance(opts, str):
        print(f"llm-router measure: {opts}\n{_USAGE}", file=sys.stderr)
        return 2
    day = opts["day"] or datetime.now(timezone.utc).date()
    try:
        rec = compute(day, exclude_file=opts["exclude"])
    except (OSError, UnicodeDecodeError) as exc:
        print(f"llm-router measure: cannot read exclude file: {exc}", file=sys.stderr)
        return 2
    note = None
    code = 0
    if opts["append"]:
        if not rec["rows"]:
            note = "nothing appended: no rows"
        elif not rec["complete"]:
            note, code = f"nothing appended: {rec['day']} is not over yet (UTC)", 2
        else:
            try:
                note = _append(rec)
            except OSError as exc:
                print(f"llm-router measure: cannot write {RECORDS_FILENAME}: {exc}", file=sys.stderr)
                return 2
    if opts["json"]:
        print(json.dumps(dict(rec, **({"append": note} if note else {})), sort_keys=True))
    else:
        print(render(rec))
        if note:
            print(note)
    return code
