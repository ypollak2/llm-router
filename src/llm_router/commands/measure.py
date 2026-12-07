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
    context, ``rows`` are the day's). ``validation`` is the verdict the line carries."""
    from llm_router.proxy import savings_v2

    est = savings_v2.estimate(ctx, only={id(r) for r in rows})
    return dict(est, validation=savings_v2.VALIDATION)


def _v2_label(validation: str) -> str:
    if validation == "PASS":
        return "validated"
    if validation == "FAIL":  # docs/measurements/savings-v2-validation-20261208.json
        return UNVALIDATED_LABEL + " (validation FAIL: over-states the measured A/B saving)"
    return UNVALIDATED_LABEL


def _v2_line(day: str, est: dict) -> str:
    tk = est["tokens"]
    line = (f"{day} v2: Claude-equivalent tokens {int(tk['total']):,} (read {int(tk['cache_read']):,} / "
            f"write {int(tk['cache_write']):,} / out {int(tk['output']):,}) over {est['steps']} local steps "
            f"in {est['convs']} convs; gross ${est['gross_usd']:.3f} − takeover ${est['takeover_usd']:.3f} "
            f"− toll ${est['toll_usd']:.3f} − wasted ${est['wasted_usd']:.3f} = "
            f"net ${est['net_usd']:.3f} [{_v2_label(est['validation'])}]")
    extra = [f"{k} {est[k]}" for k in ("unpriced_steps", "unknown_output_steps", "unknown_prefix_steps",
                                       "excluded_unknown_usage", "excluded_unknown_usage_steps") if est.get(k)]
    return line + (f" ({', '.join(extra)} unknown/excluded)" if extra else "")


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
        out.append(_v2_line(rec["day"], rec["v2"]))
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
