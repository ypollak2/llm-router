"""Off-the-hot-path computation of the FULL status line's segments (PLAN v16 P0.9-c).

``hooks/statusline-command.sh`` is the status line Claude Code runs about once a
second, and its bar is p95 <= 100 ms (NFR-LAT, R-VAL-1). Measured on 2026-10-09
(30 runs, 11 MB transcript, load1 3-4) it spent ~540 ms in sixteen sequential
subprocesses: twelve ``python3 -c`` one-liners (~20 ms start-up each), a scan of
the whole transcript for the context figure (~65 ms and growing with the
session), an ``import llm_router`` plus the ``dashboard_data`` union for the
money figure (~170 ms), a ``sqlite3`` process, an interpreter probe loop, and a
ledger tail for the last route. Nothing in them needs to be fresh to the second.

This file does all of that work in ONE process, started detached by the script
when its cache is older than :data:`CACHE_TTL_S` (or, for the context figure, when
the transcript is newer than the cache), and writes a small flat ``key=value``
file the script reads with the shell's own ``read`` (no process, no JSON, no
``eval``). The script's hot path is then: parse the session JSON with bash regexes,
read that file, print.

STDLIB ONLY at import time; ``llm_router`` is imported lazily for the one figure
that needs it (money) and its absence just omits that figure, as before.

CACHE FILE ``<state>/statusline_seg_<session>.kv``, one ``key=value`` per line,
values stripped of control characters (a value is data to print, never to run)::

    v=1  written=<epoch s>
    usage=none|fallback|ok  session_pct  weekly_pct  usage_stale=0|1  reset
    ctx_human  ctx_pct
    money  money_n  money_win              (today's v2 upper bound "up to $X.XX (upper bound)", only when v2 priced
                                           a step; n is local STEPS, ``money_unit=steps``. No floor, net or
                                           "saved" figure is ever written: UX-MONEY-1)
    helper_n                               (today's helper/MCP call count, printed "not counted as savings")
    tier_saving  tier_n  tier_at           (#1096, owner 2026-12-22: the proxy's Claude-tier rewrite ESTIMATE,
                                           ``tiers.est_saving_usd`` / ``tiers.calls`` of ``proxy stats --days 1``;
                                           printed as its own "est. tier saving" segment, never added to ``money``.
                                           Absent unless the saving is > 0. ``tier_at`` is the epoch the figure was
                                           computed; the script hides it past :data:`TIER_HIDE_S`)
    snap_line  snap_at                     (the five-field snapshot line and its data time; the script
                                           prints it as a second row, "n/a" past 15 min)
    route_line                             (the session routing row, "routed X% (n/N calls, session) · local accepted
                                           Y% (a/b attempts, session)", pre-rendered by the refresher; the script prints
                                           it as a third row under the same 15 min rule as snap_line)
    mix_local  mix_sub  mix_paid  mix_unc  mix_n  mix_win  ledger_as_of
                                           (this session's executed calls, from ONE
                                           ``ledger_view.window_summary``; D-218)
    mix_claude  mix_other  mix_cover       (W8: ``mix_sub`` split by seat, the Claude Code seat vs Codex and
                                           the other seats, so Opus and Codex never share a bucket; and the
                                           calls the session made, for "ledger rows N of ~M". Each is
                                           absent when unknown, and the script then prints the old line)
    proxy_down
    health=ok|degraded|idle|down
    wt=on:<delegates>|on:none|off:switch|off:none
                                           (whole-task delegation, ``whole_task.statusline_value``: file reads only)
    last  last_stale=0|1  last_tok

A key that is absent or empty is a segment that is not shown, exactly as before;
nothing is ever written as 0 for "unknown". STALENESS: the script compares
``written`` with the clock and, past :data:`STALE_MARK_S`, appends a visible
``cached <age>`` marker to the line, so a refresher that has died cannot pass its
last answer off as live.

    python3 llm_router_statusline_segments.py --state DIR --session ID \\
        [--transcript PATH] [--model ID]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import signal
import sys
import time

SCHEMA = 1
#: Seconds before the script starts a refresh; also the staleness unit below.
CACHE_TTL_S = 30
#: A cache older than this is rendered with an explicit "cached <age>" marker.
STALE_MARK_S = 90
#: The tier-saving figure is recomputed (a 24 h pass over the proxy ledger) at most this often (#1096).
TIER_TTL_S = 600
#: The script hides the tier-saving segment once its ``tier_at`` is older than this (two TTLs: one missed
#: refresh is tolerated, a dead refresher is not passed off as live).
TIER_HIDE_S = 2 * TIER_TTL_S
TIER_CACHE_NAME = "statusline_tier_saving.json"
#: Hard stop for a stuck refresh (SIGALRM): the lock is freed, the line keeps drawing.
RUN_TIMEOUT_S = 30
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")   # C0, DEL and C1 (U+009B is CSI on some terminals)


def _clean(value: object) -> str:
    """One line, no C0/C1 control characters: a cache value can never carry an escape or a newline."""
    return _CTRL.sub(" ", str(value)).strip()


# ── segments (each a port of the script's former inline ``python3 -c``) ──────


def _age_s(now: float, stamp: object) -> float:
    """Seconds since ``stamp``; a missing or unreadable stamp is 99999 (unknown, so stale)."""
    try:
        return now - float(stamp) if stamp is not None else 99999.0  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 99999.0


def _refresh_script() -> str:
    # AUD1218-CLAUDE-CONFIG-DIR: Claude Code reads $CLAUDE_CONFIG_DIR instead of ~/.claude when it is set.
    base = os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "hooks", "llm_router-usage-refresh.py")


def usage_segment(state: str, now: float, env: dict[str, str]) -> dict[str, str]:
    path = os.path.join(state, "usage.json")
    if not os.path.isfile(path):
        return {"usage": "none"}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError
    except Exception:  # noqa: BLE001 -- unreadable is not measured either
        return {"usage": "fallback"}
    # is_fallback: a snapshot session-start wrote when the OAuth fetch FAILED
    # (three invented 50s). Absence of the key means measured.
    if data.get("is_fallback"):
        return {"usage": "fallback"}
    out = {"usage": "ok"}
    try:
        out["session_pct"] = "%.0f" % float(data.get("session_pct", 0))
        out["weekly_pct"] = "%.0f" % float(data.get("weekly_pct", 0))
    except (TypeError, ValueError):
        return {"usage": "fallback"}
    try:
        ttl = float(env.get("LLM_ROUTER_USAGE_TTL_SEC", "300"))
    except ValueError:
        ttl = 300.0
    # An absent or unreadable updated_at is "age unknown", which reads as stale (never fresh).
    age = _age_s(now, data.get("updated_at"))
    # Byte-for-byte with the shell it replaces (test_statusline_default_full): the
    # old script computed the age only when the refresh script exists, so the
    # degree sign never rendered without it. Kept; changing it is its own change.
    out["usage_stale"] = "1" if (age > ttl and os.access(_refresh_script(), os.X_OK)) else "0"
    out["usage_age"] = str(int(age))
    try:
        import datetime

        raw = str(data.get("session_resets_at", "") or "")
        if raw:
            dt = datetime.datetime.fromisoformat((raw[:-1] + "+00:00" if raw.endswith("Z") else raw)).astimezone()
            if dt >= datetime.datetime.now(datetime.timezone.utc).astimezone():
                out["reset"] = dt.strftime("%-I:%M%p").lower()
    except Exception:  # noqa: BLE001
        pass
    return out


def maybe_refresh_usage(state: str, now: float, env: dict[str, str]) -> None:
    """Start the quota refresher (detached) when usage.json is older than the TTL.

    Throttled by a timestamp file, not flock (absent on macOS): at most one launch
    per ``LLM_ROUTER_REFRESH_THROTTLE_SEC`` (default 60 s). Moved here from the
    script so the hot path never reads usage.json's age.
    """
    script = _refresh_script()
    path = os.path.join(state, "usage.json")
    if not (os.path.isfile(path) and os.access(script, os.X_OK)):
        return
    try:
        ttl = float(env.get("LLM_ROUTER_USAGE_TTL_SEC", "300"))
        throttle = float(env.get("LLM_ROUTER_REFRESH_THROTTLE_SEC", "60"))
    except ValueError:
        ttl, throttle = 300.0, 60.0
    try:
        with open(path, encoding="utf-8") as fh:
            age = _age_s(now, json.load(fh).get("updated_at"))
    except Exception:  # noqa: BLE001
        age = 99999.0
    if age <= ttl:
        return
    last_try = os.path.join(state, ".usage-refresh.last")
    try:
        if now - os.path.getmtime(last_try) < throttle:
            return
    except OSError:
        pass
    try:
        open(last_try, "w").close()
        _spawn_detached(script)
    except Exception:  # noqa: BLE001 -- a refresh failure never reaches the line
        pass


def _spawn_detached(script: str) -> None:
    """fork + setsid + execv, the POSIX path of ``statusline_tick._spawn_detached``:
    no new ``subprocess`` site (tests/test_r4_subprocess_env_allowlist counts them)."""
    if not hasattr(os, "fork"):
        return
    pid = os.fork()
    if pid:
        os.waitpid(pid, 0)  # the first child exits at once; the grandchild runs on, parentless
        return
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        os.execv(script, [script])
    finally:
        os._exit(127)


def _pos_int(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _canon_model(mid: str) -> str:
    """``claude-opus-5-5[1m]`` / ``claude-opus-5-5-20261001`` -> ``claude-opus-5-5`` (the docs'
    canonical modelSettings key). Aliases (``opus``) are not resolved: they match only a key spelled the same."""
    return re.sub(r"-\d{8}$", "", re.sub(r"\[[^\]]*\]$", "", mid.strip().lower()))


def _auto_compact_window(env: dict[str, str], model_id: str = "") -> int:
    """The auto-compact window Claude Code would use; 0 when none is set or the file is unusable.

    Precedence (model-config docs, "Set the auto-compact window"): env
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, then ``modelSettings.<canonical model>.autoCompactWindow``,
    then the top-level ``autoCompactWindow``, both read from ``$HOME/.claude/settings.json`` only
    (project and managed settings files are not read; ``--autocompact`` is not visible here).
    """
    try:
        v = _pos_int(int(env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "")))
    except ValueError:
        v = 0
    if v:
        return v
    home = env.get("HOME") or os.path.expanduser("~")
    try:
        # AUD1218-CLAUDE-CONFIG-DIR: the user settings file is inside $CLAUDE_CONFIG_DIR when that is set.
        base = (env.get("CLAUDE_CONFIG_DIR") or "").strip() or os.path.join(home, ".claude")
        with open(os.path.join(base, "settings.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        ms = cfg.get("modelSettings")
        want = _canon_model(model_id)
        if want and isinstance(ms, dict):
            for key, ent in ms.items():
                if isinstance(ent, dict) and _canon_model(str(key)) == want and _pos_int(ent.get("autoCompactWindow")):
                    return ent["autoCompactWindow"]
        return _pos_int(cfg.get("autoCompactWindow"))
    except Exception:  # noqa: BLE001 -- missing, unreadable or malformed settings: no override
        return 0


def effective_context_limit(model_id: str, env: dict[str, str], window: int = 0, used: int = 0) -> int:
    """The token count at which this session compacts, i.e. the bar's 100%.

    1. ``window``: Claude Code's own ``context_window.context_window_size`` from the status line
       stdin JSON, the model's window when present.
    2. Otherwise the explicit window: 1,000,000 for a ``[1m]``/``1m`` model id, else a valid
       ``CC_CONTEXT_LIMIT``. A window is never guessed from a model name beyond that rule.
    3. The auto-compact window (``_auto_compact_window``) lowers the limit when it is below the
       window, and sets it when no explicit window is known (250k used of 300k shows 83%).
    4. With neither, 200000.
    5. Never pin because of a clamp: if ``used`` exceeds that limit, the larger of the known
       window and compact values is the limit (a payload that says 200000 while the session
       demonstrably holds more, e.g. 274,845 tokens seen on claude-opus-5-5, is wrong about it).
    """
    base = window if window > 0 else 0
    if not base:
        if "1m" in model_id:
            base = 1_000_000
        else:
            try:
                base = max(0, int(env.get("CC_CONTEXT_LIMIT", "0")))
            except ValueError:
                base = 0
    compact = _auto_compact_window(env, model_id)
    limit = (min(base, compact) if base else compact) if compact else (base or 200000)
    if used > limit:
        limit = max(limit, base, compact)
    return limit


def context_segment(transcript: str, model_id: str, env: dict[str, str], window: int = 0) -> dict[str, str]:
    """Tokens of the LAST message with a ``usage`` block, read from the tail.

    The old one-liner parsed the whole file on every render (cost grows with the
    session: 65 ms at 11 MB, hundreds of ms at 50 MB). The answer is the last
    qualifying line, so reading backwards from the end gives the same value; the
    window doubles from 256 KiB until a qualifying line is found or the file is
    covered. The percentage is used / ``effective_context_limit`` (see there).
    """
    if not transcript or not os.path.isfile(transcript):
        return {}
    total = _last_usage_tokens(transcript)
    if not total:
        return {}
    limit = effective_context_limit(model_id, env, window, total)
    pct = min(100, total * 100 // limit)
    if total >= 1_000_000:
        human = "%.1fM" % (total / 1_000_000)
    elif total >= 1_000:
        human = "%.1fk" % (total / 1_000)
    else:
        human = str(total)
    return {"ctx_human": human, "ctx_pct": str(pct)}


def _tokens_of(line: bytes) -> int:
    try:
        d = json.loads(line)
    except Exception:  # noqa: BLE001
        return 0
    msg = d.get("message") if isinstance(d, dict) else None
    u = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(u, dict):
        return 0
    try:
        return int(u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                   + u.get("cache_read_input_tokens", 0))
    except (TypeError, ValueError):
        return 0


def _last_usage_tokens(path: str) -> int:
    try:
        size = os.path.getsize(path)
        window = 256 * 1024
        with open(path, "rb") as fh:
            while True:
                start = max(0, size - window)
                fh.seek(start)
                blob = fh.read(size - start)
                lines = blob.split(b"\n")
                if start > 0:
                    lines = lines[1:]  # first line is cut mid-way
                for line in reversed(lines):
                    if line.strip():
                        t = _tokens_of(line)
                        if t > 0:
                            return t
                if start == 0:
                    return 0
                window *= 2
    except OSError:
        return 0


def _ledger(state: str, scope: str, now: float, session: str = ""):
    """ONE ``ledger_view.window_summary`` call for the refresh (P3.4-B2, D-218).

    ``now`` is passed in, never read from the clock: the figure for a frozen ``now`` is the same
    figure whatever time the refresher runs. Imports lazily (stdlib-only module otherwise); a
    copy without the package, or no ledger at all, is ``None`` and the segment stays absent."""
    import pathlib

    from llm_router import ledger_view as lv

    root = pathlib.Path(state)
    db = root / "usage.db"
    proxy = root / "proxy_calls.jsonl"
    if not db.is_file() and not proxy.is_file():
        return None
    if scope == "session":
        sid = (session if session not in ("", "default") else None) or lv.read_session_id(root)
        return lv.window_summary("session", now=now, session_id=sid, db_path=db, proxy_path=proxy,
                                 session_start=lv.read_session_start(root))
    return lv.window_summary("today", now=now, db_path=db, proxy_path=proxy)


def money_segment(state: str, now: float | None = None) -> dict[str, str]:
    """Today's money segment: ``money`` = ``up to $X.XX (upper bound)`` (the v2 upper bound, with
    ``money_n`` steps, ``money_unit`` and ``money_win``) and ``helper_n`` (helper-call count). It
    is printed whenever v2 priced a step; with no bound there is NO money key (UX-MONEY-1, owner
    decision 2026-12-08: a floor, a net estimate or a "verified saved" figure never reaches the
    status line, and the ``LLM_ROUTER_FOOTER_LEGACY`` flag that restored them is gone).
    ``money_floor`` stays in the dict as the ledger floor text only for a JSON reader of the
    cache; the shell script never prints it."""
    now = time.time() if now is None else now
    if not os.path.isfile(os.path.join(state, "usage.db")):
        return {}
    try:
        import pathlib

        from llm_router import ledger_view as lv

        root = pathlib.Path(state)
        sv = lv.savings_line(now=now, db_path=root / "usage.db", proxy_path=root / "proxy_calls.jsonl",
                             rollup_path=root / "savings_rollup.json")
        foot = lv.honest_footer(sv["today_parts"])
        out: dict[str, str] = {}
        if foot is not None:
            # Owner decisions 2026-12-07 / D-SV2-1 / 2026-12-08: the one money figure is the v2 UPPER
            # BOUND, never as a "saved" figure; helper calls (A) are a count, never money; the tier
            # estimate (C) is not printed. The figures come from the rollup's stored per-day v2_net, so
            # this path never re-reads proxy rows.
            ub = foot.get("local_upper_usd")
            if ub is not None and foot["local_steps"]:
                out["money"] = f"{lv._upper_text(float(ub))} (upper bound)"
                floor = foot.get("ledger_floor_usd")
                out["money_floor"] = lv._money_text(float(floor)) if floor is not None else "n/a"
                out["money_n"], out["money_unit"] = str(foot["local_steps"]), "steps"
            if foot["helper_calls"]:
                out["helper_n"] = str(foot["helper_calls"])
            if out:
                out["money_win"] = foot["window"]
        return out
    except Exception:  # noqa: BLE001 -- never break the line over a reporting figure
        return {}


def tier_saving_segment(state: str, now: float | None = None) -> dict[str, str]:
    """The Claude-tier rewrite saving ESTIMATE as its own segment (#1096, owner 2026-12-22, Telegram 2a).

    Same numbers as ``llm-router proxy stats --days 1 --json`` -> ``tiers.est_saving_usd`` and
    ``tiers.calls``: it calls the in-process ``proxy.ledger.stats(read_rows(days=1))`` (read-only, the
    ledger is only opened for reading). The pass reads the 24 h of ledger rows, so the result is cached in
    ``<state>/statusline_tier_saving.json`` and recomputed only when that is older than
    :data:`TIER_TTL_S` (10 min); a fresh cache is served without touching the ledger. This runs only in the
    detached refresher, never on the render path. Keys (``tier_saving``, ``tier_n``, ``tier_at``) are
    emitted only when the saving is > 0; zero, negative, missing or unparsable is no key (hidden)."""
    now = time.time() if now is None else now
    path = os.path.join(state, TIER_CACHE_NAME)
    data: dict | None = None
    try:
        with open(path, encoding="utf-8") as fh:
            cached = json.load(fh)
        at = float(cached["at"])
        if 0 <= now - at < TIER_TTL_S:
            data = cached
    except (OSError, ValueError, KeyError, TypeError):
        data = None
    if data is None:
        from llm_router import paths

        # Same guard as snap_segment: the figure is `proxy stats`' (paths.state_path), so only the router's own
        # home is read; any other state dir (a copy, a test fixture pointing elsewhere) has no segment.
        if os.path.realpath(state) != os.path.realpath(str(paths.llm_router_home())):
            return {}
        data = {"at": now, "saving": None, "calls": None}
        ledger_file = os.path.join(state, "proxy_calls.jsonl")
        if os.path.isfile(ledger_file):
            try:
                import pathlib

                from llm_router.proxy import ledger

                tiers = ledger.stats(ledger.read_rows(pathlib.Path(ledger_file), days=1)).get("tiers")
                if isinstance(tiers, dict):
                    data["saving"], data["calls"] = tiers.get("est_saving_usd"), tiers.get("calls")
            except Exception:  # noqa: BLE001 -- reporting only: unknown, never 0
                return {}  # a failed pass is not cached (a "None" would hide the segment for 10 min): next refresh retries
        try:
            tmp = f"{path}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        except OSError:
            pass  # not cached: the next refresh recomputes
    return _tier_keys(data)


def _tier_keys(data: dict) -> dict[str, str]:
    try:
        saving, calls = float(data["saving"]), int(data["calls"])
        if not (saving > 0) or saving == float("inf") or calls <= 0 or f"{saving:.2f}" == "0.00":
            return {}
        return {"tier_saving": f"{saving:.2f}", "tier_n": str(calls), "tier_at": str(int(float(data["at"])))}
    except (KeyError, TypeError, ValueError):
        return {}


def mix_segment(state: str, now: float | None = None, session: str = "") -> dict[str, str]:
    """Executed calls of THIS SESSION by class: local / subscription / paid / unclassified.

    Keys ``mix_local mix_sub mix_paid mix_unc mix_n mix_win ledger_as_of``. Proxy rows included,
    classes by evidence (``ledger_view.provider_class``), the window by session id. An unknown
    figure is absent, never 0; an empty session is a real ``0`` with ``mix_n=0``.

    ``mix_sub`` stays EVERY subscription seat (an older script reads only it). W8 adds the split the
    new script prints so Opus and Codex never share a bucket: ``mix_claude`` (the Claude Code seat) and
    ``mix_other`` (Codex, Gemini CLI), written only when both are known. ``mix_cover`` is how many calls
    the session made (unique API messages in its transcripts, 7 days), when the NS refresher has counted
    them: the ledger sees only the calls that went through the router, so ``n`` is printed against it."""
    now = time.time() if now is None else now
    try:
        from llm_router import ledger_view as lv

        lw = _ledger(state, "session", now, session)
        if lw is None:
            return {}
        figs = lw.figures()
        shown = {k: lv.show(figs[f], "{:.0f}") for k, f in (
            ("mix_local", "mix_local"), ("mix_sub", "mix_subscription"), ("mix_paid", "mix_paid"),
            ("mix_unc", "mix_unclassified"), ("mix_n", "executed"))}
        # the split is optional: a package older than this script has no such figure, and the segment then
        # degrades to the old L/S/P line (mix_sub) instead of disappearing with the KeyError
        seats = {k: (lv.show(figs[f], "{:.0f}") if f in figs else None) for k, f in (
            ("mix_claude", "mix_subscription_claude"), ("mix_other", "mix_subscription_other"))}
    except Exception:  # noqa: BLE001
        return {}
    if any(v is None for v in shown.values()):
        return {}
    out: dict[str, str] = {k: str(v) for k, v in shown.items()}
    if all(v is not None for v in seats.values()):
        out.update({k: str(v) for k, v in seats.items()})
    out["mix_win"] = "session" if lw.scope == "session_id" else "session~"   # ~ = by timestamp
    out["ledger_as_of"] = lw.as_of
    if lw.scope == "session_id":
        cover = _session_calls(state, session, now)
        if cover:
            out["mix_cover"] = str(cover)
    return out


def _session_calls(state: str, session: str, now: float) -> int | None:
    """Calls this session made, from ``statusline_cache.json``'s ``call_mix.sessions`` (the NS
    refresher counts them in the same pass as NS: unique API messages in the session's main and
    sub-agent transcripts, 7 days, organic). None when there is no fresh cache (it is only written
    by the fast tick's refresher), the session is not in it, or the figure is not a whole number."""
    sid = session if session not in ("", "default") else ""
    if not sid:
        return None
    try:
        with open(os.path.join(state, "statusline_cache.json"), encoding="utf-8") as fh:
            cache = json.load(fh)
        written = float(cache["written_at"])
        n = cache["call_mix"]["sessions"][sid]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not 0 <= now - written <= 15 * 60.0:           # the tick's STALE_AFTER_S: an old count is not a count
        return None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


SNAP_HOST = "claude_code"
#: A snapshot younger than this is reused by the next refresher run instead of recomputed.
SNAP_REUSE_S = 10.0


def snap_segment(state: str, session: str, now: float | None = None, *, refresh: bool = True,
                 reuse_s: float = 0.0) -> dict[str, str]:
    """``snap_line`` (the pre-rendered five-field line) and ``snap_at`` (its data time) for the shell.

    The per-session snapshot has ONE writer, ``statusline_snapshot.refresh``; this process is already
    the detached refresher of the default layout, so it calls it directly (no second refresher).
    ``refresh=False`` only republishes the snapshot already on disk. Absent when there is no session
    id, when ``state`` is not the router's own home (the snapshot reads that home), or on failure."""
    from llm_router import ledger_view as lv
    from llm_router import paths, statusline_snapshot as snap

    now = time.time() if now is None else now
    if os.path.realpath(state) != os.path.realpath(str(paths.llm_router_home())):
        return {}
    sid = (session if session not in ("", "default") else None) or lv.read_session_id(paths.llm_router_home())
    if not sid:
        return {}
    data = snap.read(SNAP_HOST, sid)
    if refresh and not (reuse_s and data and 0 <= now - data["written_at"] < reuse_s):
        data = snap.refresh(host=SNAP_HOST, session_id=sid, now=now)
    if not data:
        return {}
    seg = {"snap_line": data["line"], "snap_at": str(int(data["written_at"]))}
    if isinstance(data.get("routing_line"), str):                    # the session routing row (an older snapshot has none)
        seg["route_line"] = data["routing_line"]
    return seg


def append_history(state: str, now: float) -> bool:
    """One ``quota_history.jsonl`` row per 5-minute slot from this refresher too (rv-632): the fast tick
    was its only writer, so in the default layout the history stayed empty and ``saved`` (whose rate is
    the median pp per active hour of that history) could never print a value. Same function, same
    slot lock and stamp as the tick (``statusline_tick.maybe_append_history``), so the two layouts never
    write a slot twice. Only into the router's own home (the file quota_rate reads); a copy without the
    package writes nothing. True when a row was written."""
    try:
        from llm_router import paths, statusline_tick as tick
    except ImportError:
        return False                              # a hooks copy without the package: the tick stays the writer
    if os.path.realpath(state) != os.path.realpath(str(paths.llm_router_home())):
        return False
    try:
        with open(os.path.join(state, "usage.json"), encoding="utf-8") as fh:
            usage = json.load(fh)
    except (OSError, ValueError):
        usage = None                              # the row is written as source=stale, as the tick does
    wrote = tick.maybe_append_history(state, usage if isinstance(usage, dict) else None, now)
    try:
        tick.prune_history(state, now)            # F107: once a day, here in the background, never in the tick
    except OSError as exc:
        from llm_router import failopen
        failopen.record("F107-HISTORY-PRUNE", exc)
    return wrote


#: The snapshot may take this long inside the refresher; past it the cache is written without it.
SNAP_BUDGET_S = 10


class SnapshotBudgetExceeded(BaseException):
    """The snapshot ran past its budget. A BaseException on purpose (rv-632 must-fix 2): every snapshot
    field runs under ``except Exception`` (one failing field prints n/a), and a TimeoutError there was
    swallowed, the snapshot went on, and no alarm was left armed for whatever hung next."""


def _hard_exit(*_):
    os._exit(1)


def _arm_hard_stop(started: float) -> None:
    """The refresher's hard stop: handler ``os._exit(1)``, timer = what is left of :data:`RUN_TIMEOUT_S`
    counted from ``started`` (at or past it, it fires at once)."""
    signal.signal(signal.SIGALRM, _hard_exit)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, RUN_TIMEOUT_S - (time.time() - started)))


def _within(seconds: float, fn, started: float):
    """``fn()`` under a SIGALRM budget of ``min(seconds, what is left of the hard stop)``: past it
    :class:`SnapshotBudgetExceeded` unwinds the whole snapshot (no ``except Exception`` stops it).

    The previous handler (the refresher's hard stop, ``os._exit``) is restored and re-armed with the
    time the hard stop has left on every way out, so the run as a whole never goes past
    :data:`RUN_TIMEOUT_S`. SIGALRM is blocked while the handler and timer are swapped (rv-632 r2): a
    signal that lands mid-swap waits instead of finding the wrong handler or skipping the restore, and
    a budget signal still pending once ``fn`` has returned is discarded, not handed to ``os._exit``.
    The mask is per thread, so this holds in a single-threaded process like the refresher; elsewhere
    the swap is as before. The one window left (the budget firing after ``fn`` returns, before the
    block) raises out of here with no timer armed; :func:`main` re-arms the hard stop on that path."""
    if not hasattr(signal, "SIGALRM"):
        return fn()
    alrm = {signal.SIGALRM}
    left = RUN_TIMEOUT_S - (time.time() - started)

    def _timeout(*_):
        raise SnapshotBudgetExceeded(f"statusline snapshot over its {min(seconds, left):.1f} s budget")

    signal.pthread_sigmask(signal.SIG_BLOCK, alrm)
    hard = signal.signal(signal.SIGALRM, _timeout)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, min(seconds, left)))
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, alrm)   # a signal that came mid-swap fires here
        return fn()
    finally:
        signal.pthread_sigmask(signal.SIG_BLOCK, alrm)
        signal.setitimer(signal.ITIMER_REAL, 0)
        if signal.SIGALRM in signal.sigpending():
            signal.sigwait(alrm)                            # the budget's own signal: fn is done, drop it
        signal.signal(signal.SIGALRM, hard)
        # what remains of the hard stop; at or past it, fire the restored handler at once
        signal.setitimer(signal.ITIMER_REAL, max(0.001, RUN_TIMEOUT_S - (time.time() - started)))
        signal.pthread_sigmask(signal.SIG_UNBLOCK, alrm)


def proxy_segment(state: str) -> dict[str, str]:
    sentinel = os.path.join(state, "proxy_default.json")
    if not os.path.isfile(sentinel):
        return {}
    try:
        with open(sentinel, encoding="utf-8") as fh:
            d = json.load(fh)
        port = int(d.get("port", 8787))
        up = d.get("upstream_port")
        up = int(up) if up is not None else None
    except Exception:  # noqa: BLE001 -- unreadable sentinel is not evidence of a dead proxy
        return {}
    import socket

    def answers(p: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=0.3):
                return True
        except OSError:
            return False

    if not answers(port):
        return {"proxy_down": str(port)}
    if up is not None and not answers(up):
        return {"proxy_down": f"{up} (bypassed)"}
    return {}


def health_segment(state: str, now: float, env: dict[str, str]) -> str:
    """ok / degraded / idle / down -- the former inline health one-liner, unchanged."""
    savings = os.path.join(state, "savings_log.jsonl")
    keys = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "GROQ_API_KEY")
    from llm_router import claude_subscription

    subscription_on = claude_subscription.is_enabled(env)
    providers = any(env.get(k) for k in keys) or subscription_on
    ollama_recent = False
    try:
        from datetime import datetime

        with open(savings, encoding="utf-8") as fh:
            lines = fh.readlines()[-200:]
        for line in reversed(lines):
            r = json.loads(line)
            m = r.get("model", "")
            if isinstance(m, str) and m.startswith("ollama/"):
                if now - datetime.fromisoformat(r["timestamp"]).timestamp() <= 1800:
                    ollama_recent = True
                    break
    except Exception:  # noqa: BLE001
        pass
    stale, fallback = True, False
    try:
        p = os.path.join(state, "usage.json")
        with open(p, encoding="utf-8") as fh:
            u = json.load(fh)
        fallback = bool(u.get("is_fallback"))
        ts = u.get("updated_at")
        age = (now - float(ts)) if ts else (now - os.path.getmtime(p))
        stale = age > 1800
    except Exception:  # noqa: BLE001
        pass
    if providers or ollama_recent:
        return "degraded" if (stale or fallback) else "ok"
    reachable = False
    try:
        import urllib.request

        url = env.get("OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/tags"
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=0.3):
            reachable = True
    except Exception:  # noqa: BLE001
        reachable = False
    return "idle" if reachable else "down"


def last_route_segment(state: str, now: float) -> dict[str, str]:
    out: dict[str, str] = {}
    files = glob.glob(os.path.join(state, "last_route_*.json"))
    if files:
        try:
            newest = max(files, key=os.path.getmtime)
            with open(newest, encoding="utf-8") as fh:
                d = json.load(fh)
            tool = str(d.get("tool", "?")).replace("llm_", "")
            task = d.get("task_type", tool)
            out["last"] = (task + ">" + tool) if task != tool else tool
            out["last_stale"] = "1" if _age_s(now, d.get("saved_at")) >= 300 else "0"
        except Exception:  # noqa: BLE001
            out.pop("last", None)
    if out.get("last"):
        try:
            with open(os.path.join(state, "savings_log.jsonl"), encoding="utf-8") as fh:
                lines = fh.readlines()[-200:]
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                n = sum(v for v in (d.get("input_tokens"), d.get("output_tokens"))
                        if isinstance(v, (int, float)))
                if n > 0:
                    out["last_tok"] = ("%.1fk tok" % (n / 1000)) if n >= 1000 else ("%d tok" % n)
                break
        except Exception:  # noqa: BLE001
            pass
    return out


_WT_VALUE = re.compile(r"^(on|off):[a-z,]{1,40}$")


def whole_task_segment() -> dict[str, str]:
    """Whole-task delegation ON/OFF and the delegate(s). Needs ``llm_router``; absent, the segment is not shown."""
    from llm_router import whole_task
    from llm_router.env_loader import load_dotenv_files

    load_dotenv_files()  # the switch may live in ~/.llm-router/.env, as for the CLI and the MCP server
    value = whole_task.statusline_value()
    return {"wt": value} if _WT_VALUE.match(value) else {}


# ── assembly ─────────────────────────────────────────────────────────────────


def compute(state: str, transcript: str, model_id: str, env: dict[str, str] | None = None,
            now: float | None = None, session: str = "", ctx_window: int = 0) -> dict[str, str]:
    env = dict(os.environ) if env is None else env
    now = time.time() if now is None else now
    seg: dict[str, str] = {"v": str(SCHEMA)}
    parts = (
        lambda: usage_segment(state, now, env),
        lambda: context_segment(transcript, model_id, env, ctx_window),
        lambda: money_segment(state, now),
        lambda: tier_saving_segment(state, now),
        lambda: mix_segment(state, now, session),
        lambda: proxy_segment(state),
        lambda: {"health": health_segment(state, now, env)},
        lambda: last_route_segment(state, now),
        whole_task_segment,
    )
    for part in parts:
        try:
            seg.update(part())
        except Exception:  # noqa: BLE001 -- a part that fails is simply absent (unknown), never 0
            continue
    seg["written"] = str(int(time.time()))
    return {k: _clean(v) for k, v in seg.items()}


def refresh_rollup(state: str, now: float) -> None:
    """Bring ``savings_rollup.json`` (closed days of the proxy ledger, ``savings_rollup``) up to date.
    The ONLY writer of that file besides tests: the render path never builds it. Time-boxed, so a
    first build of a long ledger spreads over several refreshes (newest days first); any failure leaves
    the history ``n/a`` and the line otherwise intact."""
    try:
        import pathlib

        from llm_router import savings_rollup

        root = pathlib.Path(state)
        if (root / "proxy_calls.jsonl").is_file():
            savings_rollup.refresh(ledger=root / "proxy_calls.jsonl", rollup=root / "savings_rollup.json",
                                   db_path=root / "usage.db", now=now, budget_s=3.0)
    except Exception:  # noqa: BLE001 -- reporting only
        return


def cache_file(state: str, session: str) -> str:
    return os.path.join(state, f"statusline_seg_{session}.kv")


def write_cache(state: str, session: str, seg: dict[str, str]) -> str:
    path = cache_file(state, session)
    tmp = f"{path}.{os.getpid()}.tmp"
    body = "".join(f"{k}={v}\n" for k, v in seg.items() if v != "")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, path)
    return path


def _prune(state: str, keep_s: float = 2 * 86400) -> None:
    """Drop session caches nobody has read for two days (one file per session)."""
    cutoff = time.time() - keep_s
    names = ("statusline_seg_*.kv", ".statusline-seg-*.lock", ".statusline_seg_spawn_*",
             ".statusline_seg_sync_*", "statusline_tier_saving.json.*.tmp")
    for p in (q for pat in names for q in glob.glob(os.path.join(state, pat))):
        try:
            if os.path.getmtime(p) < cutoff:
                os.unlink(p)
        except OSError:
            continue  # raced with another refresher, or not ours to remove: leave it


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", required=True)
    ap.add_argument("--session", default="default")
    ap.add_argument("--transcript", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--ctx-window", default="0")  # context_window.context_window_size from the stdin JSON
    ns = ap.parse_args(argv)
    session = re.sub(r"[^A-Za-z0-9._-]", "_", ns.session) or "default"
    state = ns.state
    os.makedirs(state, exist_ok=True)
    # One refresher per session at a time; a second exits at once.
    try:
        import fcntl

        lock = open(os.path.join(state, f".statusline-seg-{session}.lock"), "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        return 0
    now = time.time()
    if hasattr(signal, "SIGALRM"):
        _arm_hard_stop(now)
    maybe_refresh_usage(state, now, dict(os.environ))
    refresh_rollup(state, now)
    seg = compute(state, ns.transcript, ns.model, dict(os.environ), now, session,
                  int(ns.ctx_window) if ns.ctx_window.isdigit() else 0)
    append_history(state, now)
    try:
        seg.update({k: _clean(v) for k, v in _within(SNAP_BUDGET_S, lambda: snap_segment(
            state, session, now, reuse_s=SNAP_REUSE_S), started=now).items()})
    except (Exception, SnapshotBudgetExceeded) as exc:  # noqa: BLE001 -- slow or broken: no row, line goes out
        if hasattr(signal, "SIGALRM"):
            _arm_hard_stop(now)                   # the budget may have fired mid-restore: hard stop back on
        try:
            from llm_router import failopen

            failopen.record("CHZ-FO-STATUSLINE-SNAPSHOT", exc)
        except ImportError:
            pass  # a copy without the package cannot account for it; the row is simply absent
    write_cache(state, session, seg)
    _prune(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
