"""One definition per ledger metric (PLAN v16 P3.4-A, D-194).

Evidence: the P3.4 survey of 2026-10-17 found one question ("what did the router do today?")
answered by up to twenty code paths with different windows (UTC day / local day / rolling 6 h /
24 h / 7 d / since-Monday), different provenance filters (``production_only`` / ``is_simulated=0`` /
``provenance='runtime'`` / none), different row exclusions, different sources (``usage``,
``routing_decisions``, ``lineage.db`` capped at 5000 rows, ``proxy_calls.jsonl`` only in kpi) and
two session filters. Surfaces that print the same words disagreed on the same rows.

This module is the only place a surface module reads the ``usage`` and ``routing_decisions``
tables (``tests/test_p34a_ledger_view_lint.py`` greps for it). It is stdlib-only (``sqlite3``,
``json``, ``datetime``) and imports no pydantic, so a hook may import it later (part B).

NAMED WINDOWS (``WINDOWS``), all bounds computed once in LOCAL time and compared as UTC instants:

=========  ====================================================================================
session    rows of one session id; with none, since ``session_start.txt`` (label says so)
today      since local midnight
6h         rolling 6 hours (declared, no longer the statusline's private window)
24h        rolling 24 hours
7d         rolling 7 days (what the dashboard called ``week``)
14d        rolling 14 days
month      since local midnight of the 1st
lifetime   no lower bound
=========  ====================================================================================

Every window is closed at both ends: ``since <= timestamp <= as_of`` (as_of = the call's ``now``).

EXECUTED BY PROVIDER counts, per window, exactly these rows once each:

* ``routing_decisions`` rows with ``provenance = 'runtime'`` (when the column exists) that are a
  served call (``provider_classes.real_decision_sql``: not error / cache_hit / breaker_open /
  refused). ``final_provider`` is the label.
* ``proxy_calls.jsonl`` rows (one per ``POST /v1/messages``): ``decision = served`` is a local
  backend answer (label ``ollama``); ``forwarded`` / ``fallback`` is a Claude call (label
  ``anthropic``). A refused ``local:`` prefix (``prefix_outcome`` ``refused:*``) and an upstream
  HTTP error (>= 400) are not served calls and are left out, like an error row.
* DEDUPE KEY: ``trace_id`` (the call's own uuid4 hex, ``call_identity``). A proxy row whose
  ``trace_id`` is already a ``routing_decisions`` row in the window is counted once, as the
  ``routing_decisions`` row. A proxy row without a ``trace_id`` (written before P1.10) cannot be
  proven a duplicate and is counted; that is the documented over-count risk, bounded by the
  pre-P1.10 rows in the window.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from llm_router import paths
from llm_router.provider_classes import not_error_row_sql, real_decision_sql

#: ``types.LOCAL_PROVIDERS`` copy (that module is not stdlib-only); a test pins equality.
LOCAL_PROVIDERS = frozenset({"ollama", "lm_studio", "vllm", "llamacpp"})
#: Router provider name -> the attribute of ``seats.Seats`` that would make it a subscription
#: call (D-205: the seat is discovered on this machine; no plan or model name is written here).
SEAT_ALIASES = {"anthropic": "claude", "claude": "claude", "codex": "codex", "gemini_cli": "gemini"}
#: Row evidence words (a proxy row's ``auth`` kind; a ``usage`` row's provider / reason).
AUTH_SUBSCRIPTION, AUTH_PAID = "oauth", "api_key"
PROVIDER_SUBSCRIPTION = "subscription"
REASON_SUBSCRIPTION = "claude_code_subscription"


def _is_subscription_reason(reason: str | None) -> bool:
    """``claude_code_subscription``, or that code plus a ``:<cause>`` suffix (cc-usage-track writes
    ``claude_code_subscription:unknown_model:<why>`` for a sub-agent whose model it could not name:
    still a subscription call, with no price)."""
    return reason == REASON_SUBSCRIPTION or (
        isinstance(reason, str) and reason.startswith(REASON_SUBSCRIPTION + ":"))
CLASSES = ("local", "subscription", "paid", "unclassified")
PROXY_LOCAL_LABEL = "ollama"
PROXY_CLAUDE_LABEL = "anthropic"

#: The one window table; :func:`resolve` holds the arithmetic.
WINDOWS = ("session", "today", "6h", "24h", "7d", "14d", "month", "lifetime")
_ROLLING_HOURS = {"6h": 6.0, "24h": 24.0, "7d": 168.0, "14d": 336.0}
#: Spellings older callers use.
ALIASES = {"day": "today", "week": "7d", "all": "lifetime", "all_time": "lifetime"}

_FMT = "%Y-%m-%d %H:%M:%S"


def _utc_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime(_FMT)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Bounds:
    """A resolved window. ``since_ts`` None = unbounded below. ``session_id`` narrows rows to
    one session (``scope`` ``session_id``); ``scope`` ``timestamp`` marks the fallback."""

    name: str
    label: str
    since_ts: float | None
    until_ts: float
    scope: str = "all"          # all | session_id | timestamp
    session_id: str | None = None

    @property
    def since_sql(self) -> str | None:
        return None if self.since_ts is None else _utc_str(self.since_ts)

    @property
    def until_sql(self) -> str:
        return _utc_str(self.until_ts)

    def sql(self, cols: set[str], column: str = "timestamp") -> tuple[str, list]:
        """``(predicate, params)`` over ``column`` (UTC text, ``T`` or space separated:
        ``datetime()`` normalises both) plus the session predicate when the table carries it."""
        parts = [f"datetime({column}) <= ?"]
        params: list = [self.until_sql]
        if self.since_ts is not None:
            parts.append(f"datetime({column}) >= ?")
            params.append(self.since_sql)
        if self.session_id is not None and "session_id" in cols:
            parts.append("session_id = ?")
            params.append(self.session_id)
        return " AND ".join(parts), params

    def covers(self, ts: float) -> bool:
        return (self.since_ts is None or ts >= self.since_ts) and ts <= self.until_ts


def _now_ts(now) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def read_session_start(state_dir: Path | None = None) -> float | None:
    """Epoch in ``session_start.txt`` (what the SessionStart hook wrote), or None."""
    try:
        return float((state_dir or paths.llm_router_home()).joinpath("session_start.txt")
                     .read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def read_session_id(state_dir: Path | None = None) -> str | None:
    try:
        sid = (state_dir or paths.llm_router_home()).joinpath("session_id.txt") \
            .read_text(encoding="utf-8").strip()
        return sid or None
    except OSError:
        return None


def resolve(window: str, *, now=None, session_start: float | None = None,
            session_id: str | None = None) -> Bounds:
    """Bounds of a named window. ``session`` prefers ``session_id`` (every row of that id, any
    time); with none it falls back to ``timestamp >= session_start`` and the label says so."""
    window = ALIASES.get(window, window)
    if window not in WINDOWS:
        raise ValueError(f"unknown window: {window!r}")
    until = _now_ts(now)
    if window == "session":
        return session_scope(session_id=session_id, session_start=session_start, now=until)
    if window == "lifetime":
        return Bounds(window, "lifetime", None, until)
    if window in _ROLLING_HOURS:
        return Bounds(window, window, until - _ROLLING_HOURS[window] * 3600.0, until)
    local = datetime.fromtimestamp(until)          # naive local wall clock (honours TZ)
    if window == "today":
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    else:  # month
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return Bounds(window, window, start.timestamp(), until)


def rolling(hours: float, *, now=None) -> Bounds:
    """A caller-chosen rolling window (``llm-router summary --since 6``). A size the table
    holds keeps its table name, so its label matches the named window."""
    until = _now_ts(now)
    for name, h in _ROLLING_HOURS.items():
        if abs(h - hours) < 1e-9:
            return Bounds(name, name, until - h * 3600.0, until)
    return Bounds(f"{hours:g}h", f"{hours:g}h", until - hours * 3600.0, until)


def session_scope(*, session_id: str | None = None, session_start: float | None = None,
                  now=None) -> Bounds:
    """The session window. With a ``session_id``: that id's rows, any time (hooks and
    ``llm()`` stamp it on ``usage``, ``routing_decisions`` and proxy rows). Without one: rows
    since ``session_start`` (a file's epoch), labelled ``session (by timestamp: no session_id)``
    so a reader can tell the weaker filter. With neither: the last hour, labelled likewise."""
    until = _now_ts(now)
    if session_id:
        return Bounds("session", f"session {session_id[:8]}", None, until, "session_id", session_id)
    if session_start is None:
        session_start = until - 3600.0
    return Bounds("session", "session (by timestamp: no session_id)", session_start, until,
                  "timestamp")


# ── connections ───────────────────────────────────────────────────────────────

def _db_path(db_path) -> Path:
    if db_path is not None:
        return Path(db_path)
    override = os.environ.get("LLM_ROUTER_DB_PATH", "").strip()
    return Path(override) if override else paths.state_path("usage.db")


def _connect(db_path, timeout_s: float = 1.0):
    """Read-only connection or None. Never creates the database."""
    p = _db_path(db_path)
    if not p.is_file():
        return None
    try:
        return sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout_s)
    except sqlite3.Error:
        return None


def _columns(con, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


# ── executed by provider ──────────────────────────────────────────────────────

def _proxy_ledger_path(proxy_path) -> Path:
    if proxy_path is not None:
        return Path(proxy_path)
    return paths.state_path("proxy_calls.jsonl")


def _proxy_label(row: dict) -> str | None:
    """Provider label of a proxy ledger row that is an executed call, else None."""
    if str(row.get("prefix_outcome") or "").startswith("refused"):
        return None
    status = row.get("upstream_status")
    if isinstance(status, (int, float)) and not isinstance(status, bool) and status >= 400:
        return None
    decision = row.get("decision")
    if decision == "served":
        return PROXY_LOCAL_LABEL
    if decision in ("forwarded", "fallback"):
        return PROXY_CLAUDE_LABEL
    return None


def _proxy_rows(bounds: Bounds, proxy_path) -> list[dict]:
    out: list[dict] = []
    try:
        fh = _proxy_ledger_path(proxy_path).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:   # one line at a time: the ledger is 100+ MB and only the window's rows are kept
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            ts = row.get("ts")
            # A row without a usable timestamp cannot be placed in a window: it is out.
            if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not bounds.covers(ts):
                continue
            if bounds.session_id is not None and row.get("session_id") != bounds.session_id:
                continue
            out.append(row)
    return out


_SCAN_CACHE: dict | None = None


@contextlib.contextmanager
def scan_cache():
    """Within this block the proxy ledger is parsed once per file state, however many windows ask.

    ``llm-router status`` asks for four windows and each used to re-parse the whole ledger (100+ MB:
    about 3 s of its 4 s on a 40k-row ledger). Outside the block nothing is retained, so a
    long-running server never holds the ledger's rows."""
    global _SCAN_CACHE
    previous, _SCAN_CACHE = _SCAN_CACHE, {}
    try:
        yield
    finally:
        _SCAN_CACHE = previous


def _proxy_executed(proxy_path) -> list[tuple]:
    """``(ts, session_id, label, trace_id, auth)`` of every executed proxy row with a usable
    timestamp, in file order. The window and session filters are the caller's."""
    path = _proxy_ledger_path(proxy_path)
    key = None
    if _SCAN_CACHE is not None:
        try:
            st = path.stat()
            key = (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is not None and key in _SCAN_CACHE:
            return _SCAN_CACHE[key]
    out: list[tuple] = []
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:   # one line at a time; only five fields of an executed row are kept
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            ts = row.get("ts")
            # A row without a usable timestamp cannot be placed in a window: it is out.
            if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                continue
            label = _proxy_label(row)
            if label is None:
                continue
            # the client's auth kind says who pays for a forwarded call; a locally served call
            # is local whatever header the client sent
            auth = row.get("auth") if label == PROXY_CLAUDE_LABEL else None
            out.append((ts, row.get("session_id"), label, row.get("trace_id"),
                        auth if isinstance(auth, str) else None))
    if key is not None:
        _SCAN_CACHE[key] = out
    return out


def executed_rows(bounds: Bounds, *, db_path=None, proxy_path=None,
                  timeout_s: float = 0.25) -> list[tuple] | None:
    """The executed calls in the window, once each: ``(provider, auth, reason)``. ``auth`` is a
    forwarded proxy row's auth kind (``oauth`` / ``api_key``), ``reason`` a decision row's
    ``reason_code``; both None when the row carries no such evidence. ``None`` only when neither
    source exists, so "no data" is not "0 calls". See the module docstring for the rows and the
    dedupe key."""
    rows: list[tuple] = []
    seen_trace: set[str] = set()
    have_data = False
    con = _connect(db_path, timeout_s)
    if con is not None:
        try:
            cols = _columns(con, "routing_decisions")
            if cols:
                have_data = True
                where, params = bounds.sql(cols)
                prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
                trace = ", trace_id" if "trace_id" in cols else ", NULL"
                reason = ", reason_code" if "reason_code" in cols else ", NULL"
                for provider, tid, why in con.execute(
                    f"SELECT COALESCE(NULLIF(final_provider, ''), 'unknown'){trace}{reason} "
                    f"FROM routing_decisions WHERE {where} {prov}"
                    f"AND ({real_decision_sql(con)})", params):
                    rows.append((provider, None, why))
                    if tid:
                        seen_trace.add(tid)
        except sqlite3.Error:
            return None
        finally:
            con.close()
    if _proxy_ledger_path(proxy_path).is_file():
        have_data = True
        for ts, sid, label, tid, auth in _proxy_executed(proxy_path):
            if not bounds.covers(ts):
                continue
            if bounds.session_id is not None and sid != bounds.session_id:
                continue
            if tid and tid in seen_trace:
                continue                      # already counted as a routing_decisions row
            rows.append((label, auth, None))
    return rows if have_data else None


def executed_by_provider(bounds: Bounds, *, db_path=None, proxy_path=None,
                         timeout_s: float = 0.25) -> dict[str, int] | None:
    """``{provider: executed calls}`` in the window (:func:`executed_rows`); ``None`` = no data."""
    rows = executed_rows(bounds, db_path=db_path, proxy_path=proxy_path, timeout_s=timeout_s)
    if rows is None:
        return None
    counts: dict[str, int] = {}
    for provider, _auth, _why in rows:
        counts[provider] = counts.get(provider, 0) + 1
    return counts


def router_executed_models(bounds: Bounds, *, db_path=None,
                           timeout_s: float = 0.25) -> list[tuple[str, str]] | None:
    """The router-executed calls in the window as ``(provider, model)``: the ``routing_decisions``
    half of :func:`executed_rows` (same window, provenance and real-decision filter) with the model
    kept. Proxy rows are left out: a ``prefer`` cap counts router-executed calls (D-125), and a
    forwarded proxy row is the host session's own call. ``None`` when there is no database or no
    ``routing_decisions`` table, so "no data" is not "0 calls". Unlike the other readers here, a
    database that exists but cannot be read raises ``sqlite3.Error``: the P2.13 cap reader fails
    open on it and records it (``CHZ-FO-USER-RULES-READ``)."""
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(routing_decisions)")}
        if not cols:
            return None
        where, params = bounds.sql(cols)
        if bounds.since_ts is not None:
            # A raw text bound the timestamp index can range-seek on (``datetime(timestamp)``
            # cannot use it). It is the DATE one day before the window starts, so no row inside
            # the window is dropped whatever its spelling (``T`` or space separator, a UTC offset
            # within a day); ``where`` still decides the exact window.
            where = f"timestamp >= ? AND {where}"
            params = [_utc_str(bounds.since_ts - 86400.0)[:10], *params]
        prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
        return [(str(p), str(m)) for p, m in con.execute(
            "SELECT COALESCE(NULLIF(final_provider, ''), 'unknown'), COALESCE(final_model, '') "
            f"FROM routing_decisions WHERE {where} {prov}AND ({real_decision_sql(con)})", params)]
    finally:
        con.close()


#: ``qa_policy.QA_STRIP_PROVIDERS`` copy (that module is not stdlib-only); a test pins equality.
LOCAL_BY_CAUSE_PROVIDERS = LOCAL_PROVIDERS | {"openai_compat"}


_ANY_REASON = '"reason":"'
_BYPASS_REASON = '"reason":"eligibility_bypassed"'


def local_by_cause(bounds: Bounds, *, db_path=None, timeout_s: float = 0.25) -> dict[str, int] | None:
    """F23: the served-local count split by why local served (``floor`` (F26, wins over the
    others) / ``bench`` / ``last_resort`` / ``other_skip`` / ``policy`` / ``unknown``; one cause per row, first match wins in that order).
    Same window, provenance and real-decision filter as :func:`executed_by_provider`'s
    ``routing_decisions`` half (proxy rows carry no skip list). ``None`` without a database."""
    from llm_router import skip_causes as sc

    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    out = {c: 0 for c in sc.CAUSES}
    try:
        cols = _columns(con, "routing_decisions")
        if not cols:
            return out
        where, params = bounds.sql(cols)
        prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
        local = sorted(LOCAL_BY_CAUSE_PROVIDERS)
        marks = ",".join("?" for _ in local)
        if "skipped_json" in cols and "served_by_last_resort" in cols:
            case = ("CASE WHEN skipped_json IS NULL THEN 'unknown' "
                    "WHEN skipped_json LIKE '%\"reason\":\"floor\"%' THEN 'floor' "
                    "WHEN skipped_json LIKE '%\"reason\":\"bench\"%' THEN 'bench' "
                    "WHEN served_by_last_resort = 1 THEN 'last_resort' "
                    # F112: an eligibility_bypassed note is not a skip; only other entries count.
                    # Occurrence counts: (len - len(REPLACE(s, pat, ''))) / len(pat).
                    f"WHEN (LENGTH(skipped_json) - LENGTH(REPLACE(skipped_json, '{_ANY_REASON}', '')))"
                    f" / {len(_ANY_REASON)} > "
                    f"(LENGTH(skipped_json) - LENGTH(REPLACE(skipped_json, '{_BYPASS_REASON}', '')))"
                    f" / {len(_BYPASS_REASON)} THEN 'other_skip' ELSE 'policy' END")
        else:
            case = "'unknown'"
        for cause, n in con.execute(
            f"SELECT {case}, COUNT(*) FROM routing_decisions WHERE {where} {prov}"
            f"AND ({real_decision_sql(con)}) AND COALESCE(final_provider, '') IN ({marks}) "
            "GROUP BY 1", [*params, *local]):
            out[cause] = int(n)
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return out


def _alias_seat(seats, provider: str):
    attr = SEAT_ALIASES.get(provider)
    return getattr(seats, attr, None) if attr else None


def seats_stale(seats, now: float | None = None) -> bool:
    """True when the discovered seats are too old to classify a call by (F99). The age rule is
    ``seats.Seats.is_stale`` (``seats.STALE_AFTER_SECONDS``): the same judgement ``sources_map``
    reports as ``seats.json`` ``stale`` and the session-start / rescan paths use to re-detect. A
    seats object with no ``is_stale`` (a bare stand-in) carries no age and is not judged."""
    judge = getattr(seats, "is_stale", None)
    return bool(judge(now)) if callable(judge) else False


def provider_class(provider: str, *, auth: str | None = None, reason: str | None = None,
                   seats=None, now: float | None = None) -> str:
    """``local`` | ``subscription`` | ``paid`` | ``unclassified`` (D-205: first match wins, and
    no plan or model name is written in this module).

    1. Row evidence: a proxy row's ``auth`` (``oauth`` = subscription, ``api_key`` = paid), or a
       ``usage`` row's provider ``subscription`` / reason ``claude_code_subscription``.
    2. The router's ``LOCAL_PROVIDERS`` vocabulary.
    3. Discovered seats (``seats.Seats``): a present seat for the provider (``SEAT_ALIASES``) =
       subscription; an API-key login, or ``<PROVIDER>_API_KEY`` set = paid. Seats older than
       ``seats.STALE_AFTER_SECONDS`` at ``now`` (default: the clock) are ignored (F99): a lapsed
       seat must not class a call as subscription.
       A caller that omits ``now=`` gets wall-clock staleness (the live clock), not the time of
       the row it is classing; pass ``now=`` to classify a past session as it was then.
    4. Otherwise ``unclassified``: shown on its own, never folded into paid or subscription."""
    if auth == AUTH_SUBSCRIPTION:
        return "subscription"
    if auth == AUTH_PAID:
        return "paid"
    if provider == PROVIDER_SUBSCRIPTION or _is_subscription_reason(reason):
        return "subscription"
    if provider in LOCAL_PROVIDERS:
        return "local"
    if seats is not None and not seats_stale(seats, now):
        seat = _alias_seat(seats, provider)
        if seat is not None and seat.present:
            return "subscription"
        if seat is not None and seat.kind == "api-key":
            return "paid"
        if (getattr(seats, "api_keys", None) or {}).get(f"{provider.upper()}_API_KEY"):
            return "paid"
    return "unclassified"


def classify_rows(rows: "list[tuple] | None", seats=None, now: float | None = None) -> dict[str, int] | None:
    """``{local, subscription, paid, unclassified}`` from :func:`executed_rows`; None = no data."""
    if rows is None:
        return None
    mix = dict.fromkeys(CLASSES, 0)
    for provider, auth, why in rows:
        mix[provider_class(provider, auth=auth, reason=why, seats=seats, now=now)] += 1
    return mix


SEAT_CLAUDE, SEAT_OTHER = "claude", "other"


def subscription_seat(provider: str, *, auth: str | None = None, reason: str | None = None) -> str:
    """Which seat a call classed ``subscription`` ran on: ``claude`` (the Claude Code seat: a proxy row's
    oauth auth, the usage table's ``subscription`` provider or ``claude_code_subscription`` reason, or a
    router row for ``anthropic`` / ``claude``) or ``other`` (Codex, Gemini CLI: the seats the router
    delegates to). The Claude seat is the one the router tries to spend LESS of and the others the ones
    it wants to spend MORE of, so a surface that prints a mix never lets them share a bucket (W8, D-364)."""
    if auth == AUTH_SUBSCRIPTION or provider == PROVIDER_SUBSCRIPTION or _is_subscription_reason(reason):
        return SEAT_CLAUDE
    return SEAT_CLAUDE if SEAT_ALIASES.get(provider) == "claude" else SEAT_OTHER


def split_subscription(rows: "list[tuple] | None", seats=None, now: float | None = None) -> dict[str, int] | None:
    """``{claude, other}``: the ``subscription`` rows of :func:`classify_rows` by seat; None = no data.
    ``claude + other`` equals the mix's ``subscription`` by construction (the same rows, the same class)."""
    if rows is None:
        return None
    split = {SEAT_CLAUDE: 0, SEAT_OTHER: 0}
    for provider, auth, why in rows:
        if provider_class(provider, auth=auth, reason=why, seats=seats, now=now) == "subscription":
            split[subscription_seat(provider, auth=auth, reason=why)] += 1
    return split


def local_paid_mix(executed: dict[str, int] | None, seats=None, now: float | None = None) -> dict[str, int]:
    """The four-class mix from per-provider counts (no row evidence: use :func:`classify_rows`
    for that). ``unclassified`` is its own bucket."""
    mix = dict.fromkeys(CLASSES, 0)
    for provider, n in (executed or {}).items():
        mix[provider_class(provider, seats=seats, now=now)] += int(n)
    return mix


# ── saved dollars ─────────────────────────────────────────────────────────────

_PLATFORM_TABLES = ("claude_usage", "codex_usage", "gemini_usage")
_LEGACY_TABLE = "usage"
_JSONL_TABLE = "savings_stats"


@dataclass
class MoneyWindow:
    calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    verified_usd: float = 0.0
    verified_calls: int = 0
    unverified_usd: float = 0.0       # the ESTIMATE, one call once (see ``duplicate_calls``)
    unverified_calls: int = 0         # CALLS behind ``unverified_usd``, not rows over three overlapping tables
    by_source: dict = field(default_factory=dict)
    uncosted: list = field(default_factory=list)
    # W8 / D-364: rows of ``claude_usage``, ``codex_usage``, ``gemini_usage`` and ``savings_stats`` that
    # repeat a call an earlier table already holds, and the dollars they carried. They are taken OUT of
    # ``unverified_usd`` and ``unverified_calls`` (``by_source`` still shows every table's raw rows).
    duplicate_calls: int = 0
    duplicate_usd: float = 0.0

    @property
    def saved_usd(self) -> float:
        """DEPRECATED (F121 / D-247): the merged verified + estimated sum. Kept only to fill the
        serialised ``LedgerWindow.saved_usd`` field. No surface may print it; use
        ``verified_usd`` and ``unverified_usd`` with their own n."""
        return self.verified_usd + self.unverified_usd

    @property
    def saved_n(self) -> int:
        """DEPRECATED (F121 / D-247): ``verified_calls + unverified_calls``; see :attr:`saved_usd`."""
        return self.verified_calls + self.unverified_calls


def _table_exists(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _sum_if_present(cols: set[str], col: str) -> str:
    return f"COALESCE(SUM({col}),0)" if col in cols else "0"


def _production_pred(cols: set[str]) -> str:
    """ACC-01: ``savings.production_only`` (fail-closed ``is_simulated = 0``), or constant false
    when the table has no provenance column. The one caller of it for every money table."""
    if "is_simulated" not in cols:
        return "0"
    from llm_router.savings import production_only
    return production_only(prefix="")


def _sum_where(cols: set[str], col: str, pred: str) -> str:
    return f"COALESCE(SUM(CASE WHEN {pred} THEN {col} ELSE 0 END),0)" if col in cols else "0"


#: Two rows of different tables are the SAME call when they name the same model and token counts and their
#: timestamps are within this many seconds (the tables are written at slightly different moments: measured
#: 2026-11-03, 13 of 800 usage/savings_stats pairs sharing an id differed by exactly 1 s, ``usage.db``).
CALL_MATCH_WINDOW_S = 2.0
#: Priority when one call sits in several tables: its row in the first table here is the one that counts.
#: ``usage`` is the per-call ledger; ``savings_stats`` the savings log; the platform tables come last.
_CALL_PRIORITY = ("usage", "savings_stats", "claude_usage", "codex_usage", "gemini_usage")


class CallRow(NamedTuple):
    """One production row that counts toward the saved-money ESTIMATE, reduced to what identifies the call."""

    table: str
    ts: float | None             # epoch seconds (UTC); None = unreadable stamp: cannot be matched by time
    model: str
    tin: int
    tout: int
    ident: str | None            # the call's own id where the table carries one (usage.correlation_id,
    usd: float                   # savings_stats.session_id: the router writes the call id there)


def duplicate_calls(rows: "list[CallRow]") -> "list[CallRow]":
    """The rows that repeat a call an earlier-priority table already holds (the one call is counted once).

    KEY, in order: (1) an ID both rows carry (``usage.correlation_id`` = ``savings_stats.session_id``: the
    router stamps the call's id into both) together with the same model and token counts, so a writer that
    reuses one id for many calls cannot merge different calls, and the two clocks may disagree by any amount;
    (2) otherwise model + input tokens + output tokens + a timestamp within :data:`CALL_MATCH_WINDOW_S`. Matching is one-to-one and only ACROSS tables: a call recorded
    twice in the SAME table is two calls (a retry with identical tokens), and one row of a table can absorb
    at most one row of each other table, so three identical calls in ``usage`` and one in ``claude_usage``
    drop one row, not three. Tables are taken in priority order (``_CALL_PRIORITY``): each table's rows
    are matched against the rows the HIGHER tables kept, and the ones that match nothing are kept in turn.
    Sorted pools and bisect keep it O(n log n): the 50,000-row tables of a long-lived ledger must not make
    a status line refresh quadratic."""
    from bisect import bisect_left

    rank = {t: i for i, t in enumerate(_CALL_PRIORITY)}
    by_table: dict[str, list[CallRow]] = {}
    for row in rows:
        by_table.setdefault(row.table, []).append(row)
    kept: list[CallRow] = []
    dropped: list[CallRow] = []
    for table in sorted(by_table, key=lambda t: rank.get(t, len(rank))):
        # what this table may still match: the rows higher tables kept, none of them matched by it yet
        ids: dict[tuple, list[int]] = {}
        pools: dict[tuple, list[tuple[float, int]]] = {}
        for i, other in enumerate(kept):
            if other.ident:
                ids.setdefault((other.ident, other.model, other.tin, other.tout), []).append(i)
            if other.ts is not None:
                pools.setdefault((other.model, other.tin, other.tout), []).append((other.ts, i))
        for pool in pools.values():
            pool.sort()

        def take(i: int) -> None:                      # a kept row matched by this table leaves its pools
            other = kept[i]
            if other.ident and i in ids.get((other.ident, other.model, other.tin, other.tout), ()):
                ids[(other.ident, other.model, other.tin, other.tout)].remove(i)
            if other.ts is not None:
                pool = pools[(other.model, other.tin, other.tout)]
                del pool[bisect_left(pool, (other.ts, i))]

        mine = by_table[table]
        survivors: list[CallRow] = []
        unmatched: list[CallRow] = []
        for row in mine:                                # (1) by id
            hit = ids.get((row.ident, row.model, row.tin, row.tout)) if row.ident else None
            if hit:
                take(hit[-1])
                dropped.append(row)
            else:
                unmatched.append(row)
        for row in sorted(unmatched, key=lambda r: (r.ts is None, r.ts or 0.0)):    # (2) by model, tokens, time
            pool = pools.get((row.model, row.tin, row.tout)) if row.ts is not None else None
            best: tuple[float, int] | None = None
            if pool:
                pos = bisect_left(pool, (row.ts, -1))
                for cand in pool[max(0, pos - 1):pos + 1]:      # the pool is sorted: the nearest is a neighbour
                    gap = abs(cand[0] - row.ts)
                    if gap <= CALL_MATCH_WINDOW_S and (best is None or gap < abs(best[0] - row.ts)):
                        best = cand
            if best is not None:
                take(best[1])
                dropped.append(row)
            else:
                survivors.append(row)
        kept.extend(survivors)
    return dropped


def _estimate_call_rows(con, bounds: Bounds) -> "list[CallRow]":
    """Every production row behind the unverified estimate, per table, as :class:`CallRow` (the same
    window, provenance and eligibility predicates ``money_window``'s sums use). The epoch is computed in
    SQL (``strftime('%s')`` reads both spellings of the stamp, with or without a UTC offset), so no row
    pays a Python date parse."""
    from llm_router.savings import savings_split_sql

    rows: list[CallRow] = []
    epoch = "CAST(strftime('%s', timestamp) AS INTEGER)"

    def add(table, sql, params):
        for r in con.execute(sql, params):  # nosec B608 -- module constants, checked column names, bound params
            rows.append(CallRow(table, r[0], str(r[1] or ""), int(r[2] or 0), int(r[3] or 0),
                                str(r[4]) if r[4] else None, float(r[5] or 0.0)))

    def col(cols, name, default="NULL"):
        return name if name in cols else default

    if _table_exists(con, _LEGACY_TABLE):
        cols = _columns(con, _LEGACY_TABLE)
        where, params = bounds.sql(cols)
        # first in priority: its rows are never the dropped ones, so they carry no dollars here
        add(_LEGACY_TABLE,
            f"SELECT {epoch}, {col(cols, 'model')}, {col(cols, 'input_tokens', '0')}, {col(cols, 'output_tokens', '0')}, "
            f"{col(cols, 'correlation_id')}, 0 FROM {_LEGACY_TABLE} "
            f"WHERE success=1 AND (provider IS NULL OR provider NOT IN ('subscription', 'cache')) "
            f"AND {not_error_row_sql(con)} AND {_production_pred(cols)} AND {where}", params)
    if _table_exists(con, _JSONL_TABLE):
        cols = _columns(con, _JSONL_TABLE)
        _verified, unverified_sql, unverified_n_sql = savings_split_sql(cols)
        where, params = bounds.sql(cols)
        add(_JSONL_TABLE,
            f"SELECT {epoch}, {col(cols, 'model_used')}, {col(cols, 'input_tokens', '0')}, {col(cols, 'output_tokens', '0')}, "
            f"{col(cols, 'session_id')}, ({unverified_sql}) FROM {_JSONL_TABLE} "
            f"WHERE ({unverified_n_sql}) = 1 AND {_production_pred(cols)} AND {where}", params)
    for table in _PLATFORM_TABLES:
        if not _table_exists(con, table):
            continue
        cols = _columns(con, table)
        where, params = bounds.sql(cols)
        add(table,
            f"SELECT {epoch}, {col(cols, 'model')}, {col(cols, 'input_tokens', '0')}, {col(cols, 'output_tokens', '0')}, "
            f"NULL, cost_saved_usd FROM {table} WHERE {_production_pred(cols)} AND {where}", params)
    return rows


def repeated_calls(con, bounds: Bounds) -> "list[CallRow]":
    """The rows of ``bounds`` that repeat a call an earlier-priority table holds: what ``money_window`` takes
    out of its estimate, for a reader (``dashboard_data.query_daily``) that sums the same rows by day."""
    return duplicate_calls(_estimate_call_rows(con, bounds))


def money_window(bounds: Bounds, *, db_path=None, timeout_s: float = 1.0) -> MoneyWindow:
    """Calls / tokens / saved dollars across ``usage``, the platform tables and ``savings_stats``
    (the body ``dashboard_data.query_window`` had), over ``bounds``. A missing database or table
    contributes zero. ``usage`` rows leave out failures, ``subscription`` provider, error rows
    and cache rows (provider ``cache``: 0 tokens, $0, not a call anyone made).

    The estimate counts a CALL once (W8): the router records one local call in ``usage``,
    ``claude_usage`` and ``savings_stats`` (one dated copy of ``usage.db``, newest row 2026-11-03 19:16:36Z:
    the local day's 53 rows were 43 calls, the 10 repeats carrying 38% of the dollars; ``docs/bugs/MONEY3X-1.md``).
    :func:`duplicate_calls` names the repeats; they leave ``unverified_usd`` and ``unverified_calls`` and are reported in
    ``duplicate_calls`` / ``duplicate_usd``. ``calls``, ``tokens`` and ``by_source`` stay the raw per-table
    sums."""
    from llm_router import pricing
    from llm_router.savings import VERIFIED_CALLS_SQL, savings_split_sql

    out = MoneyWindow()
    con = _connect(db_path, timeout_s)
    if con is None:
        return out
    try:
        baseline = pricing.savings_baseline_model()
        in_rate, out_rate = pricing.input_rate(baseline), pricing.output_rate(baseline)
        if _table_exists(con, _LEGACY_TABLE):
            cols = _columns(con, _LEGACY_TABLE)
            prod = _production_pred(cols)
            where, params = bounds.sql(cols)
            row = con.execute(  # nosec B608 -- table/where are module constants and bound params
                f"SELECT COUNT(*), {_sum_if_present(cols, 'input_tokens')}, "
                f"{_sum_if_present(cols, 'output_tokens')}, {_sum_if_present(cols, 'cost_usd')}, "
                f"{_sum_where(cols, 'input_tokens', prod)}, {_sum_where(cols, 'output_tokens', prod)}, "
                f"{_sum_where(cols, 'cost_usd', prod)}, "
                f"COALESCE(SUM(CASE WHEN {prod} THEN 1 ELSE 0 END),0) "
                f"FROM {_LEGACY_TABLE} WHERE success=1 "
                f"AND (provider IS NULL OR provider NOT IN ('subscription', 'cache')) "
                f"AND {not_error_row_sql(con)} AND {where}", params).fetchone()
            in_tok, out_tok, cost = int(row[1]), int(row[2]), float(row[3])
            saved = (int(row[4]) * in_rate + int(row[5]) * out_rate) / 1_000_000 - float(row[6])
            out.unverified_usd += saved
            out.unverified_calls += int(row[7])
            out.by_source[_LEGACY_TABLE] = {
                "calls": int(row[0]), "tokens": in_tok + out_tok, "cost_usd": cost,
                "saved_usd": 0.0,
                # the production-provenance rows behind the unverified figure
                "production_calls": int(row[7]), "production_saved_usd": saved}
            out.calls += int(row[0])
            out.tokens += in_tok + out_tok
            out.cost_usd += cost
        for table in _PLATFORM_TABLES:
            if not _table_exists(con, table):
                continue
            cols = _columns(con, table)
            prod = _production_pred(cols)
            where, params = bounds.sql(cols)
            row = con.execute(  # nosec B608
                f"SELECT COUNT(*), COALESCE(SUM(tokens_used),0), "
                f"COALESCE(SUM(CASE WHEN {prod} THEN cost_saved_usd ELSE 0 END),0), "
                f"COALESCE(SUM(CASE WHEN {prod} THEN 1 ELSE 0 END),0) "
                f"FROM {table} WHERE {where}", params).fetchone()
            out.unverified_usd += float(row[2])
            out.unverified_calls += int(row[3])
            out.by_source[table] = {"calls": int(row[0]), "tokens": int(row[1]), "saved_usd": 0.0}
            out.calls += int(row[0])
            out.tokens += int(row[1])
            if int(row[0]):
                out.uncosted.append(table)
        if _table_exists(con, _JSONL_TABLE):
            cols = _columns(con, _JSONL_TABLE)
            verified_sql, unverified_sql, unverified_n_sql = savings_split_sql(cols)
            verified_n_sql = (VERIFIED_CALLS_SQL
                              if {"host", "model_used", "timestamp", "mode"} <= cols else "0")
            prod = _production_pred(cols)
            verified_sql = f"(CASE WHEN {prod} THEN ({verified_sql}) ELSE 0 END)"
            unverified_sql = f"(CASE WHEN {prod} THEN ({unverified_sql}) ELSE 0 END)"
            unverified_n_sql = f"(CASE WHEN {prod} THEN ({unverified_n_sql}) ELSE 0 END)"
            verified_n_sql = f"(CASE WHEN {prod} THEN ({verified_n_sql}) ELSE 0 END)"
            where, params = bounds.sql(cols)
            row = con.execute(  # nosec B608
                f"SELECT COUNT(*), COALESCE(SUM({verified_sql}),0), "
                f"{_sum_if_present(cols, 'input_tokens')}, {_sum_if_present(cols, 'output_tokens')}, "
                f"COALESCE(SUM({unverified_sql}),0), COALESCE(SUM({unverified_n_sql}),0), "
                f"COALESCE(SUM({verified_n_sql}),0) FROM {_JSONL_TABLE} WHERE {where}",
                params).fetchone()
            tokens = int(row[2]) + int(row[3])
            out.unverified_usd += float(row[4])
            out.unverified_calls += int(row[5])
            out.verified_calls += int(row[6])
            out.verified_usd += float(row[1])
            out.by_source[_JSONL_TABLE] = {
                "calls": int(row[0]), "tokens": tokens, "saved_usd": float(row[1]),
                "unverified_saved_usd": float(row[4]), "unverified_calls": int(row[5]),
                "verified_calls": int(row[6])}
            out.calls += int(row[0])
            out.tokens += tokens
        try:                                       # one call, once: a failure here leaves the raw sums
            gone = repeated_calls(con, bounds)
        except sqlite3.Error:
            gone = []
        out.duplicate_calls = len(gone)
        out.duplicate_usd = sum(r.usd for r in gone)
        out.unverified_calls -= out.duplicate_calls
        out.unverified_usd -= out.duplicate_usd
    except sqlite3.Error:
        return MoneyWindow()
    finally:
        con.close()
    return out


def usage_period_rows(bounds: Bounds, *, db_path=None,
                      include_simulated: bool = False) -> list[tuple] | None:
    """Served ``usage`` rows ``(provider, input_tokens, output_tokens, cost_usd)`` for
    ``cost.get_savings_by_period``: production provenance, success only, error and cache rows
    out (subscription rows stay: that caller counts them apart). ``include_simulated`` is the
    named test hatch (pytest stamps its own rows synthetic). ``None`` without a database."""
    con = _connect(db_path)
    if con is None:
        return None
    try:
        cols = _columns(con, _LEGACY_TABLE)
        if not cols:
            return []
        where, params = bounds.sql(cols)
        return con.execute(  # nosec B608
            f"SELECT provider, input_tokens, output_tokens, cost_usd FROM {_LEGACY_TABLE} "
            f"WHERE success = 1 AND COALESCE(provider, '') != 'cache' AND {not_error_row_sql(con)} "
            f"AND {'1' if include_simulated else _production_pred(cols)} AND {where}",
            params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()


def ns_strict(days: int = 7, *, include_research: bool = False) -> dict:
    """NS (strict-used share) over the last ``days``: the kpi strict unit stream, not a second
    definition. Delegates to ``commands.kpi._ns_d1_d2`` (northstar units joined to session kind)."""
    from llm_router import session_kind as sk
    from llm_router.commands import kpi
    from llm_router.proxy import ledger as pl

    index = sk.KindIndex(pl.read_rows())
    return kpi._ns_d1_d2(days, kpi._allowed_kinds(include_research), index)[0]


# ── Figure: a number with its n, window and source ────────────────────────────

@dataclass(frozen=True)
class Figure:
    """One printed number. ``value`` None = unknown (never 0); ``n`` = rows behind it."""

    value: float | None
    n: int | None
    window: str
    as_of: str
    source: str
    kind: str = "measured"             # measured | estimated
    na_reason: str | None = None
    n_basis: int | None = None         # estimates only: rows behind the conversion rate (the 2nd n)

    def to_dict(self) -> dict:
        d = {"value": self.value, "n": self.n, "window": self.window, "as_of": self.as_of,
             "source": self.source, "kind": self.kind, "na_reason": self.na_reason}
        if self.n_basis is not None:
            d["n_basis"] = self.n_basis
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Figure":
        return cls(d.get("value"), d.get("n"), str(d.get("window") or ""),
                   str(d.get("as_of") or ""), str(d.get("source") or ""),
                   str(d.get("kind") or "measured"), d.get("na_reason"), d.get("n_basis"))


def show(fig: "Figure | None", fmt: str = "{}", *, unit: str | None = None,
         quantity: str | None = None, with_n: bool = False) -> str | None:
    """The one formatter. None (print ``n/a`` or nothing) when the value or n is unknown or the
    window is empty: a number without its n and window is not shown (strict NS rule).

    ``unit`` (``subscription`` | ``api`` | ``estimate``) and ``quantity`` (``pct`` | ``work_hours`` |
    ``usd``) render through the units table (:mod:`llm_router.units`, P35-1); ``with_n`` appends the
    figure's n(s) and window. Without ``unit`` the legacy ``fmt`` path is unchanged."""
    if fig is None or fig.value is None or fig.n is None or not fig.window:
        return None
    if unit is None:
        return fmt.format(fig.value)
    from llm_router import units

    return units.render(fig.value, fig.n, fig.window, kind=fig.kind, unit=unit,
                        quantity=quantity, n_basis=fig.n_basis, with_n=with_n)


def money_fragment(measured_usd: float | None, estimated_usd: float | None) -> str:
    """The savings fragment every surface prints (UX-MONEY-1, owner decision 2026-12-08): the ONE
    ``up to $X.XX (upper bound)`` cap, or ``""`` when no bound is known.

    The two figures this used to render (the verified counterfactual and the unverified estimate)
    are ledger arithmetic, not a saving, and the owner rule forbids them in text: a floor, an exact
    figure and a "verified saved" label each read as money the user got back. ``savings_stats`` and
    ``Summary`` keep both numbers in their dicts and in ``--json``; only this text changed.
    ``measured_usd`` / ``estimated_usd`` are kept so the many callers that pass a cached pair keep
    working — neither is rendered, because a bound is a property of the window (v2 priced its
    steps), not of a pair of totals; use :func:`upper_bound` when the window is known."""
    return ""


def upper_bound(*, window: str = "today", now=None, db_path=None, proxy_path=None,
                rollup_path=None, long: bool = False) -> str:
    """THE money line of every text surface: ``up to $X.XX (upper bound) · <window>``, or ``""``
    when no bound exists (v2 priced no step in the window, the proxy rollup is still building, or
    there is no ledger). The one number is savings_v2's upper bound, read through
    :func:`honest_footer` / :func:`render_honest` — never a floor, never a sum of the ledger's
    A+B+C, never a projection. A window that predates W1 (``lifetime``, ``month``, ``week`` …) has
    no bound of its own; it reports the bound of the window the bound covers (``since MM-DD``,
    :func:`v2_bound_bounds`) under that window's own label, so the text says what it covers.
    ``long=True`` returns the long form of the same footer (``Local today: 12 steps served, 9 runs
    priced · up to $7.77 (upper bound) · helper calls 4 (not savings)``) that ``llm-router savings``
    prints, so ``status`` and ``savings`` carry the same n and the same bound.
    Callers that need counts or a quota build them beside this string; nothing else formats money."""
    kw = dict(db_path=db_path, proxy_path=proxy_path, rollup_path=rollup_path)
    try:
        windows = [resolve(window, now=now)] if window not in ("lifetime", "all") else []
    except ValueError:
        windows = []
    windows.append(v2_bound_bounds(now=now))
    for bounds in windows:
        try:
            foot = honest_footer(combined_saved(bounds, **kw)[1])
        except Exception:  # noqa: BLE001 -- a money line never breaks the surface that carries it
            continue
        if foot is not None and foot.get("local_upper_usd") is not None:
            return render_honest(foot, short=not long)
    return ""


# ── combined saving: usage.db + proxy local net + proxy tier (D-611, D-613, D-614) ──────────────

def a_trace_ids(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> frozenset:
    """``trace_id`` / ``correlation_id`` values of the ``routing_decisions`` and ``usage`` rows in
    ``bounds``: the calls ``usage.db`` already counts (the dedupe key against proxy rows, see the
    module docstring). Empty without a database or the columns."""
    out: set[str] = set()
    con = _connect(db_path, timeout_s)
    if con is None:
        return frozenset()
    try:
        for table, names in (("routing_decisions", ("trace_id",)), ("usage", ("trace_id", "correlation_id"))):
            cols = _columns(con, table)
            if not cols:
                continue
            where, params = bounds.sql(cols)
            for name in names:
                if name in cols:
                    out.update(r[0] for r in con.execute(  # nosec B608 -- table/column are constants above
                        f"SELECT DISTINCT {name} FROM {table} WHERE {where} AND {name} IS NOT NULL "
                        f"AND {name} != ''", params))
    except sqlite3.Error:
        return frozenset(out)
    finally:
        con.close()
    return frozenset(out)


def calendar_bounds(days: int, *, now=None) -> Bounds:
    """The last ``days`` local calendar days including today: since local midnight ``days - 1`` days ago."""
    from datetime import timedelta

    until = _now_ts(now)
    start = datetime.fromtimestamp(until).replace(hour=0, minute=0, second=0, microsecond=0)
    start -= timedelta(days=days - 1)
    return Bounds(f"{days}d", f"{days}d", start.timestamp(), until)


def v2_bound_bounds(*, now=None) -> Bounds:
    """The window the v2 upper bound covers: from local midnight of
    ``savings_v2.V2_BOUND_SINCE`` to now, labelled ``since MM-DD``. The date lives in that one constant."""
    from llm_router import savings_rollup
    from llm_router.proxy import savings_v2

    since = savings_v2.V2_BOUND_SINCE
    until = _now_ts(now)
    return Bounds("since_w1", f"since {since[5:]}", min(savings_rollup.day_start(since), until), until)


def _bound_window_ok(bounds: Bounds) -> bool:
    """False for a multi-day window that reaches back before ``savings_v2.V2_BOUND_SINCE`` (7d, lifetime on
    the history): its v2 sum would include the unvalidated population, so no upper bound is printed for it.
    A window of a day or less (today) and any window starting on or after the constant are unaffected."""
    from llm_router import savings_rollup
    from llm_router.proxy import savings_v2

    if bounds.since_ts is not None and bounds.until_ts - bounds.since_ts <= 86400.0:
        return True
    return bounds.since_ts is not None and bounds.since_ts >= savings_rollup.day_start(savings_v2.V2_BOUND_SINCE)


def combined_saved(bounds: Bounds, *, db_path=None, proxy_path=None, rollup_path=None,
                   timeout_s: float = 1.0) -> "tuple[Figure, dict]":
    """THE saving figure: ``usage.db`` money (A, :func:`money_window` ``unverified_usd``) plus the
    proxy's local-served net (B, ``proxy.ledger._net_avoided`` per served run, may be negative) plus
    its tier-rewrite saving (C, ``tier_stats``), each from its own source and deduped by
    ``trace_id`` (a proxy row whose ``trace_id`` is a ``usage.db`` row is dropped from B and C).

    Returns ``(Figure, parts)``. ``Figure.value`` is the total, ``n`` = A calls + B local steps + C
    rewritten calls, kind ``estimated``; ``value`` None (never a partial total) when the proxy part
    is not available (``na_reason``, e.g. the rollup of closed days is still building). ``parts`` is
    JSON-ready: ``A`` / ``B`` / ``C`` each with its dollars, its n, its ``excluded`` (rows it could
    not price, counted and left out) and its ``since`` (the source's earliest row day), plus
    ``verified_usd`` (A's measured part, shown apart, never summed)."""
    from llm_router import savings_rollup

    mw = money_window(bounds, db_path=db_path, timeout_s=timeout_s)
    pp = savings_rollup.proxy_parts(bounds, ledger=proxy_path, rollup=rollup_path, db_path=db_path)
    a_excl = _unpriced_rows(bounds, db_path)
    # C by part (D-626), from the same rollup sums as C itself: C = rewrites gross + non-rewrite tier rows.
    c_parts = None
    if pp["available"]:
        c_parts = {
            "rewrites_n": pp["c_rw_priced"], "rewrites_gross": pp["c_rw_usd"],
            "rewrites_negative_n": pp["c_rw_neg_n"], "rewrites_negative_usd": pp["c_rw_neg_usd"],
            "tier_switch_cost": pp["c_other_usd"], "tier_switch_n": pp["c_other_n"],
            "net": pp["c_usd"],
            "rewrite_pairs": sorted(([k.split(">")[0], k.split(">")[1], v[0], round(v[1], 4)]
                                     for k, v in pp["c_pairs"].items()), key=lambda x: -x[2]),
            "unpriced_rewritten": pp["c_unpriced"],
            "unpriced_other_usage_unknown": pp["c_unpriced_usage_unknown"],
            "unpriced_other_unknown_model": pp["c_unpriced_unknown_model"],
        }
    parts = {
        "window": bounds.label,
        "A": {"usd": round(mw.unverified_usd, 6), "n": mw.unverified_calls, "excluded": a_excl,
              "verified_usd": round(mw.verified_usd, 6), "verified_n": mw.verified_calls,
              "duplicates": mw.duplicate_calls, "since": _earliest_day(db_path)},
        "B": {"usd": pp["b_net"], "n": pp["b_steps"], "runs": pp["b_runs"], "excluded": pp["b_unpriced"],
              "late_old_rows": pp.get("late_old_rows", 0),
              "since": pp["first_day"]},
        # savings v2 (per-step estimate) for the same window; printed ONLY while savings_v2.VALIDATION == "PASS"
        "V2": {"usd": pp.get("v2_net"), "n": pp.get("v2_steps"), "excluded": pp.get("v2_unpriced"),
               "bound_ok": _bound_window_ok(bounds)},
        "C": {"usd": pp["c_usd"], "n": pp["c_rewritten"], "excluded": pp["c_unpriced"],
              "since": pp["first_day"]},
        "C_parts": c_parts,
        "dedup_dropped": pp["dropped"],
        "proxy_available": pp["available"], "proxy_na_reason": pp["na_reason"],
    }
    n = mw.unverified_calls + pp["b_steps"] + pp["c_rewritten"]
    if not pp["available"]:
        return Figure(None, n, bounds.label, _iso(bounds.until_ts), "usage.db + proxy ledger", "estimated",
                      pp["na_reason"]), parts
    total = mw.unverified_usd + pp["b_net"] + pp["c_usd"]
    return Figure(round(total, 6), n, bounds.label, _iso(bounds.until_ts), "usage.db + proxy ledger",
                  "estimated"), parts


def _unpriced_rows(bounds: Bounds, db_path) -> int:
    """``savings_stats`` rows of ``bounds`` whose ``cost_state`` is not ``known``: counted in A at the
    saving they recorded (about $0), listed so the history can say how many rows rest on an unknown cost."""
    con = _connect(db_path, 0.5)
    if con is None:
        return 0
    try:
        cols = _columns(con, _JSONL_TABLE)
        if "cost_state" not in cols:
            return 0
        where, params = bounds.sql(cols)
        return int(con.execute(  # nosec B608 -- table is a module constant, where/params are bound
            f"SELECT COUNT(*) FROM {_JSONL_TABLE} WHERE {where} AND cost_state != 'known'", params).fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def _earliest_day(db_path) -> str | None:
    """Earliest ``usage.db`` row day over the tables :func:`money_window` reads (UTC date text)."""
    con = _connect(db_path, 0.5)
    if con is None:
        return None
    best: str | None = None
    try:
        for table in (_LEGACY_TABLE, *_PLATFORM_TABLES, _JSONL_TABLE):
            if _table_exists(con, table) and "timestamp" in _columns(con, table):
                v = con.execute(f"SELECT MIN(timestamp) FROM {table}").fetchone()[0]  # nosec B608
                if v and (best is None or str(v)[:10] < best):
                    best = str(v)[:10]
    except sqlite3.Error:
        return best
    finally:
        con.close()
    return best


def _signed(v: float) -> str:
    return f"{'-' if v < 0 else '+'}${abs(v):,.2f}"


def honest_footer(parts: dict) -> dict | None:
    """The honest reading of :func:`combined_saved`'s ``parts``, never a sum (owner decision 2026-12-07).

    Local work is B (proxy local-served steps/runs). Two keys carry money, and they are never confused:
    ``local_net_usd`` / ``local_money`` are the VALIDATED figure, and only while
    ``proxy.savings_v2.VALIDATION == "PASS"`` (read at call time) do they hold the v2 per-step net of the
    same window (``parts["V2"]``), not B's one-call credit (otherwise None: the step and run counts stay,
    ``local_validated`` False; with PASS, money only when that net is known and > 0, <= 0 is ``net n/a``,
    unknown is None, never 0). ``local_upper_usd`` is the UPPER BOUND (owner decision D-SV2-1,
    2026-12-07T22:30:45Z: "treat v2 as an UPPER BOUND and show it", because the validation says the
    estimate over-states): the same v2 net, but under a FAIL verdict and only when it is known (v2 priced
    a step, so its 0 is not a rollup sum's 0) and > 0. The text renders only the bound —
    ``up to $X.XX (upper bound)``, no floor beside it (owner decision 2026-12-08) — and never as a
    "saved" figure; the dict still carries B's ledger floor as ``ledger_floor_usd`` (which may be
    negative, or 0 when nothing is priced) for every JSON reader. Helper calls are A's count and never
    money. Tier (C) is a counterfactual estimate
    (``proxy.ledger.tier_stats``: "every dollar figure is an ESTIMATE"), so it is carried apart and
    labelled as such, only when > 0. ``None`` when ``parts`` is not a combined_saved dict."""
    try:
        from llm_router.proxy import savings_v2

        a, b, c = parts["A"], parts["B"], parts["C"]
        up = bool(parts.get("proxy_available"))
        validated = savings_v2.VALIDATION == "PASS"
        failed = savings_v2.VALIDATION == "FAIL"
        v2 = parts.get("V2") if isinstance(parts.get("V2"), dict) else {}
        bv = v2.get("usd") if (up and validated) else None
        v2_n = v2.get("n")
        if up and validated and isinstance(v2_n, int) and v2_n == 0 and int(b["n"]) > 0:
            bv = None       # steps served but none priced by v2: the net is unknown (n/a), not 0
        ub = None
        in_window = v2.get("bound_ok", True)
        if up and failed and in_window and isinstance(v2_n, int) and v2_n > 0 \
                and isinstance(v2.get("usd"), (int, float)) and not isinstance(v2.get("usd"), bool) and v2["usd"] > 0:
            ub = float(v2["usd"])   # a bound only when v2 priced a step and its net is a real positive figure
        cv = c.get("usd") if up else None
        return {
            "window": str(parts["window"]),
            "local_steps": int(b["n"]) if up else None,
            "local_runs": int(b["runs"]) if up else None,
            "local_validated": validated,
            "local_net_usd": float(bv) if isinstance(bv, (int, float)) else None,
            "local_money": isinstance(bv, (int, float)) and bv > 0,
            "local_upper_usd": ub,
            "bound_predates_w1": bool(up and failed and not in_window),   # floor only, no "up to" bound
            "ledger_floor_usd": float(b["usd"]) if up and isinstance(b["usd"], (int, float)) else None,
            "helper_calls": int(a["n"]),
            "tier_est_usd": float(cv) if isinstance(cv, (int, float)) and cv > 0 else None,
            "tier_n": int(c["n"]) if up else None,
            "na_reason": None if up else str(parts.get("proxy_na_reason") or "unknown"),
        }
    except Exception:  # noqa: BLE001 -- a footer never breaks the line it sits on
        return None


#: The ``up to $X.XX`` figure of the v2 upper bound on every text surface, a cap (owner decision
#: 2026-12-08) so it never overruns a field.
UPPER_BUDGET = 32


def _upper_text(v: float) -> str:
    """``up to $X.XX``: 2 d.p., no ``~`` (owner decision 2026-12-08); callers add the
    ``(upper bound)`` label. Over :data:`UPPER_BUDGET` characters it falls back to scientific notation,
    never to cut digits (a cut number would be a smaller, wrong bound)."""
    s = f"up to ${v:,.2f}"
    return s if len(s) <= UPPER_BUDGET else f"up to ${v:.3e}"


def _money_text(v: float) -> str:
    """``-$1.09`` / ``~$1.09`` / ``~$0.00``: a floor is printed with its sign (never ``$-1.09``). A loss
    under half a cent keeps its sign as ``-<$0.01`` (never ``~$0.00``, which reads as break-even)."""
    if v < 0:
        return "-<$0.01" if v > -0.005 else f"-${abs(v):,.2f}"
    return "~$0.00" if v < 0.005 else f"~${v:,.2f}"


def render_honest(foot: dict, *, short: bool = False) -> str:
    """Text of :func:`honest_footer`. The only money it ever prints is the v2 upper bound
    (D-SV2-1; owner decisions 2026-12-08 and UX-MONEY-1): a floor, a validated net, a tier estimate
    and a signed figure are all gone from the text (``ledger_floor_usd`` / ``local_net_usd`` /
    ``tier_est_usd`` stay in the dict for every JSON reader).

    Long: ``Local today: 12 steps served, 9 runs priced · up to $7.77 (upper bound) · helper calls 4
    (not savings)``; ``short`` is ``up to $Y.YY (upper bound) · <window>`` (the bound is v2 over
    sub-agent conversations only, savings_v2 "Scope"). With no bound (v2 net <= 0 or unknown, v2
    priced no step, or the window predates W1) the slot says so (``bound n/a``) and never prints a
    number."""
    w = foot["window"]
    ub = foot.get("local_upper_usd")
    if short:
        if ub is not None:
            return f"{_upper_text(float(ub))} (upper bound) · {w}"
        if foot.get("bound_predates_w1"):
            return f"bound n/a (predates W1) · {w}"
        return f"{w} bound n/a" if foot["local_steps"] is not None else f"{w} n/a ({foot['na_reason']})"
    if foot["local_steps"] is None:
        local = f"Local {w}: n/a ({foot['na_reason']})"
    else:
        if ub is not None:
            money = f"{_upper_text(float(ub))} (upper bound)"
        elif foot.get("bound_predates_w1"):
            money = "bound n/a (window predates W1)"
        else:
            money = "bound n/a"
        local = f"Local {w}: {foot['local_steps']:,} steps served, {foot['local_runs']:,} runs priced · {money}"
    return f"{local} · helper calls {foot['helper_calls']:,} (not savings)"


def render_saved(fig: Figure, parts: dict, *, short: bool = False) -> str:
    """The ONE text of a combined figure (the router line and the money segment both call this).

    UX-MONEY-1 (owner decision 2026-12-08): the text is the v2 upper bound or nothing —
    ``up to $X.XX (upper bound) · <window>`` (:func:`upper_bound`), or ``<window> n/a`` when there is
    no bound. The combined figure's own money is ledger arithmetic (A's unverified saving plus B's
    local net plus C's counterfactual tier estimate), and every form of it this function used to
    render — ``saved ~$1.09 est. (n=95: …)``, ``~$X est. 30d``, the signed ``net <= 0`` breakdown —
    is forbidden in text; the figure stays in ``fig`` and in ``--json``.

    ``LLM_ROUTER_FOOTER_LEGACY`` used to restore that combined text. It is gone (UX-MONEY-1): a flag
    that turns the owner's rule off is not a detail flag, and keeping the branch kept the banned
    strings in the source. The window choice it also drove (30 days instead of since W1) now always
    takes the v2 bound's validated population."""
    foot = honest_footer(parts)
    if foot is not None:
        return render_honest(foot, short=short)
    return f"{parts['window']} n/a"


def savings_line(*, now=None, db_path=None, proxy_path=None, rollup_path=None) -> dict:
    """Today and the window since W1 (``v2_bound_bounds``; the v2 bound's validated population), each
    through :func:`combined_saved`, and the one text both status-line surfaces print:
    ``<today> · <since W1 short>`` (D-614). JSON-ready; the figures keep every raw field."""
    now = _now_ts(now)
    kw = dict(db_path=db_path, proxy_path=proxy_path, rollup_path=rollup_path)
    today, tparts = combined_saved(resolve("today", now=now), **kw)
    d30, dparts = combined_saved(v2_bound_bounds(now=now), **kw)
    return {"today": today.to_dict(), "today_parts": tparts, "d30": d30.to_dict(), "d30_parts": dparts,
            "text": render_saved(today, tparts) + " · " + render_saved(d30, dparts, short=True)}


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Nearest-rank percentile of a non-empty sorted list."""
    rank = max(1, -(-int(pct * len(sorted_vals)) // 100))
    return sorted_vals[min(rank, len(sorted_vals)) - 1]


LATENCY_PCTS = (("p50", 50), ("p95", 95), ("p99", 99))


def latency_figures(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> tuple[dict, int | None, int | None]:
    """``({p50, p95, p99: Figure}, n_recorded, n_total)`` over the executed ``routing_decisions``
    rows (the same rows as :func:`executed_by_provider`). ``usage.latency_ms`` is NOT NULL so it
    cannot say "not recorded"; ``routing_decisions.latency_ms`` is nullable. A NULL, or a 0 (the
    writers' ``latency_ms or 0.0`` default for a missing value: no real call takes 0 ms), is not
    recorded and is left out of the percentiles. ``n_total`` = rows that could have had one."""
    as_of, window = _iso(bounds.until_ts), bounds.label
    source = "routing_decisions.latency_ms (recorded rows only)"

    def unknown(why: str, n: int | None) -> dict:
        return {k: Figure(None, n, window, as_of, source, "measured", why) for k, _p in LATENCY_PCTS}

    con = _connect(db_path, timeout_s)
    if con is None:
        return unknown("source missing", None), None, None
    try:
        cols = _columns(con, "routing_decisions")
        if not cols:
            return unknown("source missing", None), None, None
        where, params = bounds.sql(cols)
        prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
        base = (f"FROM routing_decisions WHERE {where} {prov}AND ({real_decision_sql(con)})")
        total = int(con.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0])  # nosec B608
        vals: list[float] = []
        if "latency_ms" in cols:
            vals = sorted(float(r[0]) for r in con.execute(  # nosec B608
                f"SELECT latency_ms {base} AND latency_ms IS NOT NULL AND latency_ms > 0", params))
    except sqlite3.Error:
        return unknown("source unreadable", None), None, None
    finally:
        con.close()
    if not vals:
        return unknown(f"no latency recorded (0 of {total} rows)", 0), 0, total
    return ({k: Figure(_percentile(vals, p), len(vals), window, as_of, source)
             for k, p in LATENCY_PCTS}, len(vals), total)


_LOAD_SEATS = object()          # sentinel: read seats.json (the default)


# ── session-end panels (P3.4-B4b) ─────────────────────────────────────────────
#
# The Stop's box used to scan ``routing_decisions`` / ``usage`` itself, once per panel, each with
# its own window ("today" by local date, "session" by start time, "14 days" by UTC date) and none
# carrying its n. These read the same rows as :func:`executed_rows` (``provenance = 'runtime'``,
# served calls only) over a :class:`Bounds`, and carry ``n`` and the window label. ``None`` = the
# source is missing or unreadable (a surface prints n/a), never an empty tally.

def _routing_base(con, bounds: Bounds) -> tuple[set[str], str, list] | None:
    """``(columns, "FROM routing_decisions WHERE ...", params)``; None when the table is absent or
    the bounds name a session this table cannot filter on (that would be the whole ledger)."""
    cols = _columns(con, "routing_decisions")
    if not cols or (bounds.session_id is not None and "session_id" not in cols):
        return None
    where, params = bounds.sql(cols)
    prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
    return cols, f"FROM routing_decisions WHERE {where} {prov}AND ({real_decision_sql(con)})", params


@dataclass(frozen=True)
class RoutingQuality:
    """Served decisions in the window and how many ended on the recommended model."""

    n: int
    on_target: int
    window: str
    as_of: str

    @property
    def off_target(self) -> int:
        return self.n - self.on_target


def routing_quality(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> RoutingQuality | None:
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        base = _routing_base(con, bounds)
        if base is None or not {"final_model", "recommended_model"} <= base[0]:
            return None
        row = con.execute(  # nosec B608 -- base is built from module constants and bound params
            f"SELECT COUNT(*), COUNT(CASE WHEN final_model = recommended_model THEN 1 END) {base[1]}",
            base[2]).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return RoutingQuality(int(row[0]), int(row[1]), bounds.label, _iso(bounds.until_ts))


@dataclass(frozen=True)
class ClassifierLatency:
    n: int                  # decisions with a recorded classifier latency
    avg_ms: float
    min_ms: float
    max_ms: float
    window: str
    as_of: str


def classifier_latency(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> ClassifierLatency | None:
    """Classifier latency over the decisions that recorded one; None = none recorded (unknown)."""
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        base = _routing_base(con, bounds)
        if base is None or "classifier_latency_ms" not in base[0]:
            return None
        row = con.execute(  # nosec B608
            "SELECT COUNT(classifier_latency_ms), AVG(classifier_latency_ms), "
            f"MIN(classifier_latency_ms), MAX(classifier_latency_ms) {base[1]}", base[2]).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not row[0]:
        return None
    return ClassifierLatency(int(row[0]), float(row[1]), float(row[2]), float(row[3]),
                             bounds.label, _iso(bounds.until_ts))


TIERS = ("simple", "moderate", "complex", "deep_reasoning")


@dataclass(frozen=True)
class SessionRouting:
    """The session's routing figures. ``None`` fields are unknown (no costed row, no start time,
    no baseline days), never 0. Provider classes come from :func:`provider_class` (discovered
    seats), not a list of provider names (D-205)."""

    n: int                              # served decisions in the window
    window: str
    as_of: str
    cost_usd: float | None              # over the rows that recorded a cost
    hours: float | None
    downshift_n: int                    # was_downshifted = 1
    escalation_n: int                   # simple/moderate work that went to a paid provider
    cheap_n: int                        # local + subscription
    unclassified_n: int = 0             # no evidence and no fresh seat: in neither cheap nor escalation
    p95_s: dict = field(default_factory=dict)   # tier -> seconds (timed rows only)
    timed_n: int = 0                    # rows that carry a latency (> 0)
    cost_ratio: float | None = None     # session cost / average earlier local-day cost
    calls_ratio: float | None = None
    typical_days: int = 0               # earlier days behind the two ratios

    @property
    def burn_per_hr(self) -> float | None:
        if self.cost_usd is None or not self.hours:
            return None
        return self.cost_usd / self.hours


def session_routing(bounds: Bounds, *, db_path=None, session_start: float | None = None,
                    seats=_LOAD_SEATS, timeout_s: float = 0.5) -> SessionRouting | None:
    """One pass over the window's served decisions plus the 15 local days before it for the
    "vs typical" ratios. None = no database / table, or a session id the table cannot filter on."""
    seat_obj = _load_seats() if seats is _LOAD_SEATS else seats
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        base = _routing_base(con, bounds)
        if base is None:
            return None
        cols, frm, params = base

        def col(name: str) -> str:
            return name if name in cols else "NULL"

        rows = con.execute(  # nosec B608
            f"SELECT {col('complexity')}, {col('final_provider')}, {col('latency_ms')}, "
            f"{col('cost_usd')}, {col('was_downshifted')}, {col('reason_code')}, timestamp {frm}",
            params).fetchall()
        history = []
        if "cost_usd" in cols:
            hist_where, hist_params = rolling(15 * 24.0, now=bounds.until_ts).sql(cols)
            prov = "AND provenance = 'runtime' " if "provenance" in cols else ""
            history = con.execute(  # nosec B608
                "SELECT date(timestamp, 'localtime'), COUNT(cost_usd), SUM(cost_usd), COUNT(*) "
                f"FROM routing_decisions WHERE {hist_where} {prov}AND ({real_decision_sql(con)}) "
                "GROUP BY 1", hist_params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()

    cost_rows = [r[3] for r in rows if r[3] is not None]
    first_ts = None
    if session_start is None and rows:
        try:
            first_ts = min(datetime.fromisoformat(str(r[6]).replace("Z", "+00:00").replace(" ", "T"))
                           .replace(tzinfo=timezone.utc).timestamp() for r in rows)
        except ValueError:
            first_ts = None
    start = session_start if session_start is not None else first_ts
    hours = None if start is None else max(0.017, (bounds.until_ts - start) / 3600.0)

    downshift = escalations = cheap = unclassified = 0
    tier_lat: dict[str, list[float]] = {t: [] for t in TIERS}
    timed = 0
    for tier, provider, lat, _cost, shifted, why, _ts in rows:
        klass = provider_class(provider or "", reason=why, seats=seat_obj, now=bounds.until_ts)
        if shifted == 1:
            downshift += 1
        if klass in ("local", "subscription"):
            cheap += 1
        if klass == "unclassified":
            unclassified += 1
        if klass == "paid" and tier in ("simple", "moderate"):
            escalations += 1
        if isinstance(lat, (int, float)) and lat > 0 and tier in tier_lat:
            tier_lat[tier].append(float(lat))
            timed += 1
    p95 = {t: _percentile(sorted(v), 95) / 1000.0 for t, v in tier_lat.items() if v}

    today = datetime.fromtimestamp(bounds.until_ts).strftime("%Y-%m-%d")
    earlier = [(day, c, total) for day, costed, c, total in history if day != today and costed]
    cost_ratio = calls_ratio = None
    if earlier and cost_rows:
        avg_cost = sum(c for _d, c, _t in earlier) / len(earlier)
        avg_calls = sum(t for _d, _c, t in earlier) / len(earlier)
        total_cost = sum(cost_rows)
        if avg_cost > 0:
            cost_ratio = total_cost / avg_cost
        if avg_calls > 0:
            calls_ratio = len(rows) / avg_calls
    return SessionRouting(
        n=len(rows), window=bounds.label, as_of=_iso(bounds.until_ts),
        cost_usd=sum(cost_rows) if cost_rows else None, hours=hours,
        downshift_n=downshift, escalation_n=escalations, cheap_n=cheap, unclassified_n=unclassified, p95_s=p95, timed_n=timed,
        cost_ratio=cost_ratio, calls_ratio=calls_ratio, typical_days=len(earlier))


@dataclass(frozen=True)
class CacheTrend:
    """Cache-hit share per local day: ``days`` = ((day, rows, hits), ...) oldest first."""

    days: tuple
    window: str
    as_of: str

    @property
    def n(self) -> int:
        return sum(d[1] for d in self.days)

    def rates(self) -> list[float]:
        return [d[2] / d[1] * 100 for d in self.days if d[1]]


def cache_trend(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> CacheTrend | None:
    """``usage`` rows that recorded ``cache_hit``, per local day (production provenance)."""
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        cols = _columns(con, _LEGACY_TABLE)
        if "cache_hit" not in cols:
            return None
        where, params = bounds.sql(cols)
        days = con.execute(  # nosec B608
            "SELECT date(timestamp, 'localtime'), COUNT(*), SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) "
            f"FROM {_LEGACY_TABLE} WHERE cache_hit IS NOT NULL AND {_production_pred(cols)} AND {where} "
            "GROUP BY 1 ORDER BY 1", params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return CacheTrend(tuple((d, int(n), int(h or 0)) for d, n, h in days),
                      bounds.label, _iso(bounds.until_ts))


@dataclass(frozen=True)
class CacheHitStats:
    """Semantic-cache lookups in a window (``semantic_cache_lookups``: one row per lookup, hit or
    miss). ``saved_usd`` None = the table records no saving (unknown), never 0."""

    lookups: int
    hits: int
    saved_usd: float | None
    window: str
    as_of: str

    @property
    def n(self) -> int:
        return self.lookups


def cache_hit_stats(bounds: Bounds, *, db_path=None, timeout_s: float = 0.5) -> CacheHitStats | None:
    """Lookups, hits and the hits' recorded saving over ``bounds`` (``ts`` is epoch seconds, closed
    bounds; a session-id scope narrows to that session). None = no database, no table, no
    ``session_id`` column for a session scope, or no lookup in the window."""
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        cols = _columns(con, "semantic_cache_lookups")
        if not {"ts", "hit"} <= cols:
            return None
        saved = ("COALESCE(SUM(CASE WHEN hit = 1 THEN saved_usd END), 0)"
                 if "saved_usd" in cols else "NULL")
        parts, params = ["ts <= ?"], [bounds.until_ts]
        if bounds.since_ts is not None:
            parts.append("ts >= ?")
            params.append(bounds.since_ts)
        if bounds.session_id is not None:       # a session scope: that session's lookups only (P35-4)
            if "session_id" not in cols:
                return None
            parts.append("session_id = ?")
            params.append(bounds.session_id)
        row = con.execute(  # nosec B608
            f"SELECT COUNT(*), COALESCE(SUM(hit), 0), {saved} FROM semantic_cache_lookups "
            f"WHERE {' AND '.join(parts)}", params).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not row or not row[0]:
        return None
    return CacheHitStats(int(row[0]), int(row[1]), None if row[2] is None else float(row[2]),
                         bounds.label, _iso(bounds.until_ts))


def session_usage_rows(bounds: Bounds, *, db_path=None, timeout_s: float = 1.0) -> list[dict] | None:
    """The session's successful ``usage`` rows in insertion order, as dicts with ``task_type``,
    ``model``, ``provider``, ``complexity``, ``input_tokens``, ``output_tokens``, ``cost_usd``.
    The bounds' own filter: a session id selects that session's rows, none falls back to
    ``timestamp >= session start``. None = no database, no table, or a session id the table has
    no column for."""
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        cols = _columns(con, _LEGACY_TABLE)
        if not cols or (bounds.session_id is not None and "session_id" not in cols):
            return None
        names = ("task_type", "model", "provider", "complexity", "input_tokens", "output_tokens",
                 "cost_usd")
        select = ", ".join(n if n in cols else f"NULL AS {n}" for n in names)
        where, params = bounds.sql(cols)
        rows = con.execute(  # nosec B608
            f"SELECT {select} FROM {_LEGACY_TABLE} WHERE success = 1 AND {where} ORDER BY rowid",
            params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return [dict(zip(names, r)) for r in rows]


@dataclass(frozen=True)
class ModelMix:
    """Final models of the window's served decisions, most used first."""

    rows: tuple                 # ((model, n), ...)
    n: int                      # decisions behind ``rows`` (all models, not just the top)
    newest: str | None          # newest routing_decisions timestamp ever (staleness), or None
    window: str
    as_of: str


def model_mix(bounds: Bounds, *, db_path=None, limit: int = 8, timeout_s: float = 0.5) -> ModelMix | None:
    con = _connect(db_path, timeout_s)
    if con is None:
        return None
    try:
        base = _routing_base(con, bounds)
        if base is None or "final_model" not in base[0]:
            return None
        cols, frm, params = base
        rows = con.execute(  # nosec B608
            f"SELECT final_model, COUNT(*) {frm} AND final_model IS NOT NULL AND final_model != '' "
            "GROUP BY final_model ORDER BY COUNT(*) DESC, final_model LIMIT ?", [*params, int(limit)]
        ).fetchall()
        total = con.execute(  # nosec B608
            f"SELECT COUNT(*) {frm} AND final_model IS NOT NULL AND final_model != ''", params
        ).fetchone()[0]
        newest = con.execute("SELECT MAX(timestamp) FROM routing_decisions").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return ModelMix(tuple((m, int(n)) for m, n in rows), int(total), newest,
                    bounds.label, _iso(bounds.until_ts))


# ── which sources exist (presence and counts only) ────────────────────────────

_JSONL_SOURCES = ("proxy_calls.jsonl", "technical_ops.jsonl", "quota_history.jsonl")
_DB_SOURCES = ("usage", "routing_decisions", *_PLATFORM_TABLES)


def _absent() -> dict:
    return {"present": False, "rows": None, "newest_ts": None}


def _newest_ts(lines) -> object:
    """The ``ts`` (or ``timestamp``) of the last line, from the end, that parses to an object carrying one."""
    for ln in reversed(lines):
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        ts = row.get("ts", row.get("timestamp")) if isinstance(row, dict) else None
        if ts is not None:
            return ts
    return None


_TAIL_LINES = 64


def _jsonl_stat(path: Path) -> dict:
    """Presence, non-blank line count and newest ts. Streams the file (it may be 100+ MB): the count is kept
    as a number and only the last ``_TAIL_LINES`` lines as text; the whole file is searched only when none of
    them carries a ts."""
    import collections

    tail: collections.deque = collections.deque(maxlen=_TAIL_LINES)
    n = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if ln.strip():
                    n += 1
                    tail.append(ln)
        newest = _newest_ts(tail)
        if newest is None and n > _TAIL_LINES:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                newest = _newest_ts([ln for ln in fh if ln.strip()])
    except OSError:
        return _absent()
    return {"present": True, "rows": n, "newest_ts": newest}


def _db_sources(db_path) -> dict:
    """Presence / rows / newest timestamp of each database table. An unreadable database reports
    every table absent (the answer is "cannot see it", which a surface prints as n/a)."""
    out = {name: _absent() for name in _DB_SOURCES}
    con = _connect(db_path, 0.5)
    if con is None:
        return out
    try:
        for name in _DB_SOURCES:
            if not _table_exists(con, name):
                continue
            col = "timestamp" if "timestamp" in _columns(con, name) else None
            row = con.execute(  # nosec B608 -- table names are module constants
                f"SELECT COUNT(*), {'MAX(' + col + ')' if col else 'NULL'} FROM {name}").fetchone()
            out[name] = {"present": True, "rows": int(row[0]), "newest_ts": row[1]}
    except sqlite3.Error:
        return {name: _absent() for name in _DB_SOURCES}
    finally:
        con.close()
    return out


def sources_map(*, db_path=None, proxy_path=None, seats=None) -> dict:
    """``{name: {present, rows, newest_ts}}`` for each source a surface may print from. Rows are
    the source's whole row count (not the window's). ``seats.json`` also carries ``stale``."""
    out = _db_sources(db_path)
    for name in _JSONL_SOURCES:
        path = _proxy_ledger_path(proxy_path) if name == "proxy_calls.jsonl" else paths.state_path(name)
        out[name] = _jsonl_stat(path)
    if seats is None:
        out["seats.json"] = {**_absent(), "stale": None}
    else:
        out["seats.json"] = {"present": True, "rows": 1, "newest_ts": seats.detected_at or None,
                             "stale": bool(seats.is_stale())}
    return out


# ── the window summary every surface prints ───────────────────────────────────



def _load_seats():
    from llm_router import seats as _seats          # stdlib-only module

    return _seats.load_seats()


@dataclass(frozen=True)
class LedgerWindow:
    """Schema v2. Unknown is ``None``, never 0: ``n`` and the class counts are None without any
    execution source, ``saved_*`` without a usage database."""

    as_of: str
    window: str                  # label
    source: str
    estimated: bool              # the saved figure is an estimate, never realized money
    n: int | None = None         # executed calls in the window (sum of ``executed``)
    executed: tuple = ()         # ((provider, n), ...) sorted by -n, provider
    local_n: int | None = None
    subscription_n: int | None = None
    paid_n: int | None = None
    unclassified_n: int | None = None
    # W8: ``subscription_n`` split by seat (``subscription_seat``): the Claude Code seat vs every other seat
    # (Codex, Gemini CLI). None = unknown, and an older v2 cache has neither: a reader falls back to the one bucket.
    subscription_claude_n: int | None = None
    subscription_other_n: int | None = None
    # DEPRECATED (F121 / D-247): the merged verified + estimated sum and its n. Kept in the schema
    # so v2 cache files and external JSON readers keep parsing, and as the "usage db exists"
    # gate of the Stop hook. Never print it; read verified_* and unverified_* instead.
    saved_usd: float | None = None
    saved_n: int | None = None
    verified_usd: float | None = None
    unverified_usd: float | None = None
    verified_n: int | None = None       # rows behind verified_usd (the measured segment's n)
    unverified_n: int | None = None     # rows behind unverified_usd (the estimated segment's n)
    spent_usd: float | None = None      # money actually spent in the window (usage + platform tables)
    spent_n: int | None = None
    latency_p50: Figure | None = None
    latency_p95: Figure | None = None
    latency_p99: Figure | None = None
    latency_n_recorded: int | None = None
    latency_n_total: int | None = None
    # P3.1-7: the judge's figures for THIS window's bounds, read once from ``judge_view.judge_summary``.
    # None = unknown (no judge_results.jsonl, or an older cache without the field); never 0.
    judge_n: int | None = None
    judge_mean: float | None = None         # None at judge_n 0
    judge_self_judge: int | None = None
    judge_not_informative: bool | None = None   # fewer than judge_view.MIN_N judged answers
    sources: dict = field(default_factory=dict)
    scope: str = "all"
    has_data: bool = True
    v: int = 2

    def line(self) -> str:
        return format_line(self)

    def figures(self) -> dict:
        """The printed fields as :class:`Figure` s: ``executed``, ``mix_<class>``, ``saved``,
        ``latency_p50/p95/p99``."""
        def fig(value, n, source, kind="measured", why=None):
            return Figure(value, n, self.window, self.as_of, source, kind,
                          None if value is not None else (why or "source missing"))

        out = {"executed": fig(self.n, self.n, self.source),
               "spent": fig(self.spent_usd, self.spent_n, self.source),
               # P35-2: the two halves of "saved", each with its own n, never summed on a statusline
               "saved_measured": fig(self.verified_usd, self.verified_n, self.source),
               "saved_estimated": fig(self.unverified_usd, self.unverified_n, self.source, "estimated")}
        for cls in CLASSES:
            out[f"mix_{cls}"] = fig(getattr(self, f"{cls}_n" if cls != "local" else "local_n"),
                                    self.n, self.source)
        out["mix_subscription_claude"] = fig(self.subscription_claude_n, self.n, self.source)
        out["mix_subscription_other"] = fig(self.subscription_other_n, self.n, self.source)
        for key in ("latency_p50", "latency_p95", "latency_p99"):
            lat = getattr(self, key)
            if lat is not None:
                out[key] = lat
        out["judge"] = Figure(self.judge_mean, self.judge_n, self.window, self.as_of, "judge_results.jsonl",
                              "measured", None if self.judge_mean is not None else "no judged calls")
        return out

    def judge_line(self) -> str:
        return judge_line(self)

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__
             if k not in ("executed", "latency_p50", "latency_p95", "latency_p99")}
        d["executed"] = [[p, n] for p, n in self.executed]
        for key in ("latency_p50", "latency_p95", "latency_p99"):
            lat = getattr(self, key)
            d[key] = lat.to_dict() if lat is not None else None
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "LedgerWindow":
        d = json.loads(text)
        if d.get("v") != 2:
            raise ValueError(f"unsupported LedgerWindow version: {d.get('v')!r}")
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        known["executed"] = tuple((p, n) for p, n in d.get("executed") or ())
        for key in ("latency_p50", "latency_p95", "latency_p99"):
            known[key] = Figure.from_dict(d[key]) if d.get(key) else None
        return cls(**known)


_SCOPE_WINDOWS = {"all": "lifetime", "session": "session", "day": "today", "7d": "7d"}


def _is_number(x) -> bool:
    return isinstance(x, (int, float, datetime)) and not isinstance(x, bool)


def judge_figures(bounds: Bounds, summary=None) -> dict:
    """The judge fields of a :class:`LedgerWindow` for ``bounds``, from ``judge_view.judge_summary``
    (no new judge logic); pass ``summary`` (an already computed ``JudgeSummary``) to skip the read. Unreadable judge files give all-None (unknown), recorded, never 0."""
    try:
        from llm_router import judge_view

        js = summary if summary is not None else judge_view.judge_summary(
            bounds.since_ts, bounds.until_ts, bounds.session_id, label=bounds.label, now=bounds.until_ts)
        return {"judge_n": js.n, "judge_mean": js.mean, "judge_self_judge": js.self_judge,
                "judge_not_informative": js.not_informative}
    except Exception as exc:  # noqa: BLE001 -- the ledger renders without judge figures, recorded
        from llm_router import failopen

        failopen.record("CHZ-FO-LEDGER-JUDGE", exc)
        return {}


def judge_line(lw: LedgerWindow) -> str:
    """``judge: mean X (n=N, window)`` / ``judge: n/a (...)``: ``judge_view.format_line`` over this window's figures."""
    from llm_router import judge_view

    return judge_view.format_line({"window": {"label": lw.window}, "n": lw.judge_n, "mean": lw.judge_mean,
                                   "not_informative": bool(lw.judge_not_informative)})


def window_summary(since: "str | Bounds | float | datetime | None" = "24h",
                   until: "float | datetime | None" = None, scope: str = "all", *,
                   session_id: str | None = None, name: str | None = None, db_path=None,
                   proxy_path=None, now=None, session_start: float | None = None,
                   seats=_LOAD_SEATS, judge: bool = False) -> LedgerWindow:
    """Everything a surface prints for one window, from one call.

    * ``window_summary(since, until=None, scope="all"|"session"|"day"|"7d", *, session_id, name)``:
      ``since`` an epoch (or datetime), ``until`` default now, closed bounds; ``name`` labels it.
      ``since=None`` takes the named window for ``scope`` (``day`` = today, ``7d``, ``all`` =
      lifetime, ``session``). ``scope="session"`` with a ``session_id`` narrows to that id.
    * Legacy: ``window_summary("24h", now=...)`` (a named window string or a ``Bounds``).

    ``seats`` is a ``seats.Seats`` or None (no seats file); by default ``seats.json`` is read, so
    call this only from a refresher or a CLI, never a hook's synchronous path.

    ``judge`` (P3.1-7) adds the judge figures for the same bounds (``judge_*`` fields). Default False:
    reading ``judge_results.jsonl`` is O(file), so only a surface that prints the judge line opts in
    (the kpi judge section, the session-end child's ledger cache); the synchronous Stop paths
    (``dashboard_data.summary``) and the refreshers never pay it."""
    if isinstance(since, Bounds):
        bounds = since
    elif _is_number(since):
        until_ts = _now_ts(now if until is None else until)
        since_ts = _now_ts(since)
        sid = session_id if scope == "session" else None
        label = name or ("custom" if sid is None else f"session {sid[:8]}")
        bounds = Bounds(name or "custom", label, since_ts, until_ts,
                        "session_id" if sid else "all", sid)
    else:
        if since is None:
            if scope not in _SCOPE_WINDOWS:
                raise ValueError(f"unknown scope: {scope!r}")
            since = _SCOPE_WINDOWS[scope]
        bounds = resolve(since, now=now if until is None else until,
                         session_start=session_start, session_id=session_id)
    seat_obj = _load_seats() if seats is _LOAD_SEATS else seats
    rows = executed_rows(bounds, db_path=db_path, proxy_path=proxy_path)
    sources = sources_map(db_path=db_path, proxy_path=proxy_path, seats=seat_obj)
    lat, n_rec, n_tot = latency_figures(bounds, db_path=db_path)
    money = money_window(bounds, db_path=db_path) if _db_path(db_path).is_file() else None
    classes = classify_rows(rows, seat_obj, now=bounds.until_ts)
    seat_split = split_subscription(rows, seat_obj, now=bounds.until_ts)
    counts: dict[str, int] = {}
    for provider, _a, _w in rows or ():
        counts[provider] = counts.get(provider, 0) + 1
    items = tuple(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return LedgerWindow(
        as_of=_iso(bounds.until_ts), window=bounds.label,
        source="routing_decisions(runtime)+proxy_calls.jsonl; usage+savings_stats (saved)",
        estimated=True, n=None if rows is None else len(rows), executed=items,
        local_n=None if classes is None else classes["local"],
        subscription_n=None if classes is None else classes["subscription"],
        paid_n=None if classes is None else classes["paid"],
        unclassified_n=None if classes is None else classes["unclassified"],
        subscription_claude_n=None if seat_split is None else seat_split[SEAT_CLAUDE],
        subscription_other_n=None if seat_split is None else seat_split[SEAT_OTHER],
        saved_usd=None if money is None else money.saved_usd,
        saved_n=None if money is None else money.saved_n,
        verified_usd=None if money is None else money.verified_usd,
        unverified_usd=None if money is None else money.unverified_usd,
        verified_n=None if money is None else money.verified_calls,
        unverified_n=None if money is None else money.unverified_calls,
        spent_usd=None if money is None else money.cost_usd,
        spent_n=None if money is None else money.calls,
        latency_p50=lat["p50"], latency_p95=lat["p95"], latency_p99=lat["p99"],
        latency_n_recorded=n_rec, latency_n_total=n_tot, sources=sources,
        scope=bounds.scope, has_data=rows is not None, **(judge_figures(bounds) if judge else {}))


def format_line(lw: LedgerWindow) -> str:
    """The one printed form. Identity tests compare this string across surfaces. Unknown parts
    print ``n/a``; ``unclassified`` appears only when non-zero."""
    if not lw.has_data:
        return f"ledger {lw.window}: no execution data (usage.db and proxy ledger missing)"
    na = lambda v: "n/a" if v is None else f"{v}"                      # noqa: E731
    by = " ".join(f"{p} {n}" for p, n in lw.executed) or "none"
    if None not in (lw.subscription_n, lw.subscription_claude_n, lw.subscription_other_n):
        # W8: the Claude seat (what the router wants to spend less of) and every other seat (Codex, Gemini CLI)
        # never share one number; an older cache without the split prints the one bucket
        subscription = (f"subscription {lw.subscription_n} (Claude seat {lw.subscription_claude_n}"
                        f" + other seats {lw.subscription_other_n})")
    else:
        subscription = f"subscription {na(lw.subscription_n)}"
    mix = (f"local {na(lw.local_n)} / {subscription} / paid {na(lw.paid_n)}"
           + (f" / unclassified {lw.unclassified_n}" if lw.unclassified_n else ""))
    # UX-MONEY-1: no money in the ledger line (the est./verified segments are gone); the one savings
    # figure is the upper bound, ``upper_bound()``, printed beside it by the surfaces that show money.
    return f"ledger {lw.window}: {na(lw.n)} executed ({by}) · mix {mix}"
