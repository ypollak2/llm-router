"""Whole-task delegation: what is connected for this user, and whether delegation is ON.

Owner decision (2026-12-13): whole-task delegation is ON by default for whoever has a subscription delegate connected
(Codex today), with the same rules for every subscription, and the user must be able to see what is connected and what
is not. This module is that one code path:

* **Adapters** (:data:`ADAPTERS`), one per provider the router already knows. Each supplies how it is detected (its seat
  in ``seats.json``, the binary its runner would start), how its quota is read, and, for a delegate, how it runs a whole
  task. ``codex`` and ``gemini`` are delegates. ``claude`` (the host, which reviews), ``copilot`` (no non-interactive
  runner in the router) and ``ollama`` are report-only: local whole tasks measured -70 pts (FoD-1), so local is never a
  whole-task delegate.
* **Detection** (:func:`detect`) is file reads only: ``seats.json`` (kept fresh by session-start, the MCP server's
  discovery rescan, ``install`` and ``doctor``; this module never probes a CLI and never calls a model), the runner's own
  binary lookup, ``provider_reset.json`` (benches with a reported reset time), the Codex meter
  (:func:`llm_router.codex_meter.check`) and this module's own quota marks (:data:`LIMITS_FILE`). The result is cached
  in-process for :data:`CACHE_TTL_S` seconds. It never raises: anything unreadable is reported as unknown.
* **Switch** (:func:`read_switch`): ``LLM_ROUTER_WHOLE_TASK=on|off|auto``, default ``auto``.
  ``auto`` is ON iff at least one delegate is connected, healthy and not quota-limited. ``on`` forces ON (the tool is
  listed; with no usable delegate a call falls back). An explicit off always wins, from either variable. The old
  ``LLM_ROUTER_CODEX_WHOLE_TASK`` is a back-compat alias: a true value means ``on``, any other non-empty value means
  ``off``. Precedence: an off in either variable; then ``LLM_ROUTER_WHOLE_TASK=on``; an unrecognised
  ``LLM_ROUTER_WHOLE_TASK`` value (off, fail closed, and said so); then the alias; then auto.

Evidence (CONDENSE study of 2026-12-12, n = 29 paired tasks x 1, Codex only): Claude $ -58% (Claude only, Codex quota
not counted), pass rate -6.9 pts [95% CI -17.2, 0], strict-bar verdict NO EFFECT / not proven, review +3.4 pts
[-6.9, 13.9] over Codex alone, 3.4x wall time, the Codex 5-hour quota binds. Gemini whole tasks are not measured.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from llm_router import paths

CACHE_TTL_S = 60.0
#: How long a quota error with no parseable reset time keeps a delegate marked limited.
LIMIT_HOLD_S = 30 * 60
LIMITS_FILE = "whole_task_limits.json"
LEDGER_FILENAME = "whole_task_outcomes.jsonl"
MAX_LEDGER_BYTES = 1024 * 1024

QUOTA_OK = "ok"
QUOTA_LIMITED = "limited"
QUOTA_UNKNOWN = "unknown"

_ON = frozenset({"1", "on", "true", "yes"})
_OFF = frozenset({"0", "off", "false", "no"})
_AUTO = frozenset({"", "auto"})

#: A failed delegate run whose text says this is a provider limit, not a task failure.
_QUOTA_RE = re.compile(
    r"usage limit|rate.?limit|too many requests|quota|resource.?exhausted|\b429\b|hit your .{0,40}limit",
    re.IGNORECASE,
)


# ── switch ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Switch:
    mode: str    # "on" | "off" | "auto"
    source: str  # where it came from, for the status line and the tool's answer


def read_switch() -> Switch:
    """The effective switch. Literal env names: tests/test_env_registry.py finds env reads by their string literal."""
    raw = (os.environ.get("LLM_ROUTER_WHOLE_TASK") or "").strip().lower()
    legacy = (os.environ.get("LLM_ROUTER_CODEX_WHOLE_TASK") or "").strip().lower()
    if raw in _OFF:
        return Switch("off", f"LLM_ROUTER_WHOLE_TASK={raw}")
    if legacy and legacy not in _ON:
        return Switch("off", f"LLM_ROUTER_CODEX_WHOLE_TASK={legacy} (alias)")
    if raw in _ON:
        return Switch("on", f"LLM_ROUTER_WHOLE_TASK={raw}")
    if raw not in _AUTO:
        return Switch("off", f"LLM_ROUTER_WHOLE_TASK={raw} is not on|off|auto, so off")
    if legacy:
        return Switch("on", f"LLM_ROUTER_CODEX_WHOLE_TASK={legacy} (alias)")
    return Switch("auto", "LLM_ROUTER_WHOLE_TASK=auto" if raw else "default auto")


# ── adapters ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class DelegateRun:
    """What a delegate's run returned. ``ok`` is the CLI's own success, never a verdict on the work. ``limit_text`` is
    the CLI's own error report (never the agent's answer or a timeout's partial output): the only text read for a
    provider-limit message, so a task ABOUT rate limits cannot mark its delegate quota-limited."""
    ok: bool
    output: str
    reason_code: str = ""
    limit_text: str = ""


Runner = Callable[[str, str, float], Awaitable[DelegateRun]]  # (prompt, cwd, timeout_s)


def _codex_binary() -> str | None:
    from llm_router.codex_agent import find_codex_binary
    return find_codex_binary()


def _gemini_binary() -> str | None:
    from llm_router.gemini_cli_agent import find_gemini_binary
    return find_gemini_binary()


def _codex_meter(now: float) -> tuple[str, float | None, str]:
    """The D-373 reserve guard ``run_codex`` applies to this caller, read without logging a refusal."""
    from llm_router import codex_meter

    verdict = codex_meter.check("codex_whole_task", now)
    if not verdict.allowed:
        return QUOTA_LIMITED, None, f"Codex meter: {verdict.reason}"
    if verdict.source in ("meter", "counters"):
        return QUOTA_OK, None, f"Codex meter ({verdict.source}): {verdict.reason}"
    return QUOTA_UNKNOWN, None, f"Codex meter: {verdict.reason}"


async def _codex_run(prompt: str, cwd: str, timeout_s: float) -> DelegateRun:
    from llm_router import local_privacy
    from llm_router.codex_agent import run_codex

    try:
        prompt = local_privacy.guard_cloud_cli(prompt, what="llm_whole_task")
    except local_privacy.SecretLocalOnlyRefused as refusal:
        return DelegateRun(False, str(refusal), "secret_refused")
    res = await run_codex(prompt, working_dir=cwd, timeout=int(timeout_s), sandbox="workspace-write",
                          caller="codex_whole_task")
    # cli_error: Codex's own error events (a usage limit arrives as these); empty_completion: no answer, only CLI noise
    limit = res.content if res.reason_code in ("cli_error", "empty_completion") else ""
    return DelegateRun(res.success, res.content, res.reason_code or "", limit)


#: Verified with ``gemini --help`` of Gemini CLI 0.73.0: ``--approval-mode auto_edit`` auto-approves edit tools only
#: (no shell), ``--skip-trust`` trusts the (temporary) workspace for this session. An older CLI without them exits
#: non-zero and the call falls back.
GEMINI_WHOLE_TASK_ARGS = ("--approval-mode", "auto_edit", "--skip-trust")


async def _gemini_run(prompt: str, cwd: str, timeout_s: float) -> DelegateRun:
    from llm_router import local_privacy
    from llm_router.gemini_cli_agent import run_gemini_cli

    try:
        prompt = local_privacy.guard_cloud_cli(prompt, what="llm_whole_task")
    except local_privacy.SecretLocalOnlyRefused as refusal:
        return DelegateRun(False, str(refusal), "secret_refused")
    res = await run_gemini_cli(prompt, working_dir=cwd, timeout=int(timeout_s), extra_args=GEMINI_WHOLE_TASK_ARGS)
    limit = res.content if res.exit_code not in (0, 124) else ""  # 124 is a timeout: its text is partial output
    return DelegateRun(res.success, res.content, "" if res.success else f"exit_{res.exit_code}", limit)


@dataclass(frozen=True)
class Adapter:
    name: str
    seat: str                      # attribute of seats.Seats
    kinds: tuple[str, ...]         # seat kinds that count as a subscription login
    role: str                      # "delegate" | "host" | "report"
    role_note: str = ""            # why a non-delegate is not one
    binary: Callable[[], str | None] | None = None
    reset_name: str | None = None  # provider name in provider_reset.json
    meter: Callable[[float], tuple[str, float | None, str]] | None = None
    run: Runner | None = None

    @property
    def delegate(self) -> bool:
        return self.role == "delegate" and self.run is not None


ADAPTERS: tuple[Adapter, ...] = (
    Adapter("codex", "codex", ("chatgpt",), "delegate", binary=_codex_binary, reset_name="codex",
            meter=_codex_meter, run=_codex_run),
    Adapter("gemini", "gemini", ("google",), "delegate", binary=_gemini_binary, reset_name="gemini_cli",
            run=_gemini_run),
    Adapter("claude", "claude", ("claude.ai",), "host", "the host session; it reviews, it is not a delegate"),
    Adapter("copilot", "copilot", ("github-copilot",), "report", "no non-interactive runner in the router"),
    Adapter("ollama", "ollama", ("local",), "report", "local, never a whole-task delegate (FoD-1: -70 pts)"),
)


# ── quota marks (this module's own, cross-process) ──────────────────────────

def _limits_path():
    return paths.state_path(LIMITS_FILE)


def _read_limits() -> dict:
    try:
        data = json.loads(_limits_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def looks_quota_limited(text: str) -> bool:
    return bool(_QUOTA_RE.search(text or ""))


def mark_quota_limited(name: str, text: str, now: float | None = None) -> float:
    """Mark delegate ``name`` quota-limited. The reset comes from ``text`` when it names one (``provider_reset``'s
    parser), else :data:`LIMIT_HOLD_S` from now. The router's own bench is told too, through the same call its chain
    uses. Never raises; returns the until-epoch."""
    now = time.time() if now is None else now
    until, known = now + LIMIT_HOLD_S, False
    adapter = next((a for a in ADAPTERS if a.name == name), None)
    try:
        from llm_router import provider_reset

        parsed, _src = provider_reset.parse_reset(text, now=now)
        if parsed is not None:
            until, known = parsed, True
        if adapter is not None and adapter.reset_name:
            provider_reset.note_provider_error(adapter.reset_name, RuntimeError((text or "")[:500]), text=text or "")
    except Exception:  # noqa: BLE001 -- a parse/bench failure keeps the default hold
        pass
    try:
        from llm_router import state_files

        data = _read_limits()
        data[name] = {"until": until, "reset_known": known, "at": now, "reason": (text or "").strip()[:200]}
        path = _limits_path()
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        with state_files.open_private(tmp, "w", encoding="utf-8") as fh:  # 0600, dir 0700
            fh.write(json.dumps(data))
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 -- the in-process cache below still holds the mark
        pass
    _CACHE.clear()
    return until


# ── detection ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProviderStatus:
    name: str
    role: str
    connected: bool
    healthy: bool
    quota: str               # ok | limited | unknown
    reset_at: float | None   # when a limited quota resets, if known
    reason: str

    @property
    def delegate(self) -> bool:
        return self.role == "delegate"

    @property
    def usable(self) -> bool:
        return self.delegate and self.connected and self.healthy and self.quota != QUOTA_LIMITED


@dataclass(frozen=True)
class Decision:
    on: bool
    switch: Switch
    delegates: tuple[str, ...]  # usable delegates, in adapter order
    reason: str


@dataclass(frozen=True)
class Detection:
    providers: tuple[ProviderStatus, ...]
    decision: Decision
    detected_at: float
    seats_age_s: float | None

    def provider(self, name: str) -> ProviderStatus | None:
        return next((p for p in self.providers if p.name == name), None)


def _clock(epoch: float | None) -> str:
    if not epoch:
        return "?"
    fmt = "%a %H:%M" if epoch - time.time() > 20 * 3600 else "%H:%M"
    return time.strftime(fmt, time.localtime(epoch))


def _quota(adapter: Adapter, now: float, limits: dict) -> tuple[str, float | None, str]:
    mark = limits.get(adapter.name)
    if isinstance(mark, dict) and isinstance(mark.get("until"), (int, float)) and mark["until"] > now:
        until = float(mark["until"])
        when = f"until {_clock(until)}" if mark.get("reset_known") else f"reset unknown, held until {_clock(until)}"
        return QUOTA_LIMITED, until if mark.get("reset_known") else None, f"quota limit reported ({when})"
    if adapter.reset_name:
        try:
            from llm_router import provider_reset

            until = provider_reset.get_provider_reset_until(adapter.reset_name, now)
        except Exception:  # noqa: BLE001
            until = None
        if until is not None:
            return QUOTA_LIMITED, until, f"provider reported a limit, resets {_clock(until)}"
    if adapter.meter is not None:
        try:
            return adapter.meter(now)
        except Exception as exc:  # noqa: BLE001
            return QUOTA_UNKNOWN, None, f"meter unreadable ({type(exc).__name__})"
    return QUOTA_UNKNOWN, None, "no quota signal"


def _status(adapter: Adapter, seat, now: float, limits: dict) -> ProviderStatus:
    if seat is None:
        return ProviderStatus(adapter.name, adapter.role, False, False, QUOTA_UNKNOWN, None,
                              "no seat detection yet (seats.json missing); a new session or `llm-router doctor` "
                              "writes it")
    connected = seat.kind in adapter.kinds
    if not connected:
        if seat.kind == "api-key":
            why = seat.reason or "API-key login: metered, not a subscription"
        else:
            why = seat.reason or "not logged in"
        return ProviderStatus(adapter.name, adapter.role, False, False, QUOTA_UNKNOWN, None, why)
    label = seat.label()  # e.g. chatgpt(plus), google(google-account), local(12 models)
    if adapter.role != "delegate":
        return ProviderStatus(adapter.name, adapter.role, True, True, QUOTA_UNKNOWN, None,
                              f"{label}; {adapter.role_note}")
    try:
        binary = adapter.binary() if adapter.binary else None
    except Exception:  # noqa: BLE001
        binary = None
    if not binary:
        return ProviderStatus(adapter.name, adapter.role, True, False, QUOTA_UNKNOWN, None,
                              f"{label} login, but the runner finds no {adapter.name} binary")
    quota, reset_at, qwhy = _quota(adapter, now, limits)
    return ProviderStatus(adapter.name, adapter.role, True, True, quota, reset_at, f"{label} login; {qwhy}")


def decide(providers: tuple[ProviderStatus, ...], switch: Switch) -> Decision:
    usable = tuple(p.name for p in providers if p.usable)
    if switch.mode == "off":
        return Decision(False, switch, usable, f"switched off ({switch.source})")
    if switch.mode == "on":
        tail = f"delegate: {', '.join(usable)}" if usable else "no usable delegate right now, calls fall back"
        return Decision(True, switch, usable, f"switched on ({switch.source}); {tail}")
    if usable:
        return Decision(True, switch, usable, f"auto: {', '.join(usable)} connected, healthy, within quota")
    blocked = "; ".join(f"{p.name}: {_short(p)}" for p in providers if p.delegate) or "no delegate adapter"
    return Decision(False, switch, usable, f"auto: no delegate is connected, healthy and within quota ({blocked})")


def _short(p: ProviderStatus) -> str:
    if not p.connected:
        return "not connected"
    if not p.healthy:
        return "unhealthy"
    if p.quota == QUOTA_LIMITED:
        return f"quota-limited until {_clock(p.reset_at)}" if p.reset_at else "quota-limited"
    return "usable"


_CACHE: dict = {}


def detect(*, now: float | None = None, use_cache: bool = True, seats_obj=None) -> Detection:
    """Who is connected, and the switch's verdict. File reads only; cached :data:`CACHE_TTL_S`; never raises."""
    now = time.time() if now is None else now
    switch = read_switch()
    key = (switch, str(paths.llm_router_home()))
    injected = seats_obj is not None
    hit = _CACHE.get("entry")
    if use_cache and not injected and hit and hit[0] == key and 0 <= now - hit[1] < CACHE_TTL_S:
        return hit[2]
    try:
        seats_age = None
        if seats_obj is None:
            from llm_router import seats

            seats_obj = seats.load_seats()
        if seats_obj is not None:
            seats_age = seats_obj.age_seconds(now)
        limits = _read_limits()
        statuses = []
        for adapter in ADAPTERS:
            try:
                seat = getattr(seats_obj, adapter.seat) if seats_obj is not None else None
                statuses.append(_status(adapter, seat, now, limits))
            except Exception as exc:  # noqa: BLE001 -- one broken adapter is unknown, not a crash
                statuses.append(ProviderStatus(adapter.name, adapter.role, False, False, QUOTA_UNKNOWN, None,
                                               f"detection failed ({type(exc).__name__})"))
        providers = tuple(statuses)
        det = Detection(providers, decide(providers, switch), now, seats_age)
    except Exception as exc:  # noqa: BLE001 -- never raise: report everything unknown, delegation OFF unless forced
        providers = tuple(ProviderStatus(a.name, a.role, False, False, QUOTA_UNKNOWN, None,
                                         f"detection failed ({type(exc).__name__})") for a in ADAPTERS)
        det = Detection(providers, decide(providers, switch), now, None)
    if not injected:
        _CACHE["entry"] = (key, now, det)
    return det


def is_on(**kw) -> bool:
    return detect(**kw).decision.on


def provider_enabled(name: str, **kw) -> bool:
    """For a single-provider caller (``codex_whole_task``): forced on, or auto with ``name`` usable."""
    d = detect(**kw).decision
    if d.switch.mode == "off":
        return False
    return d.switch.mode == "on" or name in d.delegates


def adapter(name: str) -> Adapter | None:
    return next((a for a in ADAPTERS if a.name == name), None)


# ── rendering (text only) ───────────────────────────────────────────────────

def _quota_text(p: ProviderStatus) -> str:
    if p.quota == QUOTA_LIMITED:
        return f"limited until {_clock(p.reset_at)}" if p.reset_at else "limited"
    return p.quota if p.delegate else "-"


def report_lines(det: Detection | None = None) -> list[str]:
    """The connected table for ``llm-router status``: one row per provider, then the switch."""
    det = det or detect()
    d = det.decision
    out = [f"Whole-task delegation: {'ON' if d.on else 'OFF'} — {d.reason}"]
    out.append(f"  {'provider':<8} {'connection':<14} {'health':<9} {'quota':<20} {'role':<9} reason")
    for p in det.providers:
        conn = "connected" if p.connected else "not connected"
        health = ("ok" if p.healthy else "unhealthy") if p.connected else "-"
        out.append(f"  {p.name:<8} {conn:<14} {health:<9} {_quota_text(p):<20} {p.role:<9} {p.reason}")
    if det.seats_age_s is not None:
        out.append(f"  logins from seats.json, {det.seats_age_s / 60:.0f} min old")
    out.append(f"  switch: {d.switch.mode} ({d.switch.source}); turn off with LLM_ROUTER_WHOLE_TASK=off")
    return out


def statusline_value(det: Detection | None = None) -> str:
    """``on:codex`` / ``on:none`` / ``off:switch`` / ``off:none``: a short value the status line prints as text."""
    det = det or detect()
    d = det.decision
    if d.on:
        return "on:" + (",".join(d.delegates) or "none")
    return "off:" + ("switch" if d.switch.mode == "off" else "none")


# ── ledger ──────────────────────────────────────────────────────────────────

def record_outcome(*, provider: str, status: str, reason: str, test_exit: int | None = None,
                   files_changed: int = 0, patch_bytes: int = 0, elapsed_s: float = 0.0) -> None:
    """One row per ``llm_whole_task`` call in ``whole_task_outcomes.jsonl`` (text_job_ledger's shape). No prompt text.
    Best-effort: never raises."""
    try:
        from llm_router import capped_log

        try:
            from llm_router.session_store import resolve_session_id
            session_id = resolve_session_id()
        except Exception:  # noqa: BLE001
            session_id = None
        row = {"ts": time.time(), "session_id": session_id, "provider": provider, "status": status,
               "reason": reason[:200], "test_exit": test_exit, "files_changed": int(files_changed),
               "patch_bytes": int(patch_bytes), "elapsed_s": round(float(elapsed_s), 1)}
        capped_log.append(paths.state_path(LEDGER_FILENAME),
                          (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"), MAX_LEDGER_BYTES)
    except Exception:  # noqa: BLE001
        pass
