"""Premium llm-router status command with Tokyo Night styling.

Refactored from commands/status.py to use new UI components.
"""

from __future__ import annotations

from llm_router.provider_classes import real_decision_sql

import re
import json
import os
from typing import Optional

from rich.console import Console
from rich.text import Text
from rich.panel import Panel
from rich.console import Group

from llm_router.ui.theme import PALETTE, progress_bar

from llm_router import paths
from llm_router.state_files import connect_sqlite


def _as_pct(value) -> Optional[float]:
    """A usage percentage as a finite float, or None. Accepts numeric strings."""
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


class PremiumStatusCommand:
    """Premium status display for llm-router status command."""

    def __init__(self, console: Optional[Console] = None):
        """Initialize status command."""
        self.console = console or Console()
        self.state_dir = paths.llm_router_home()
        self.usage_json = self.state_dir / "usage.json"
        self.db_path = self.state_dir / "usage.db"

    def health_state(self) -> tuple[str, list[str], list[str]]:
        """(verdict, reasons, unknown_sources) from the same state the panels below print.

        UX-22: the header said "Health: Optimal" unconditionally (a hard-coded string) over a screen
        listing thousands of fail-open events and a half-open breaker. There is no scoring and no
        threshold: any one of these facts, each shown in its own panel, makes the verdict
        "degraded".

        ``unknown`` lists the sources that say nothing: one that raised, or one whose file does not
        exist (a fresh install has no fail-open store, no quality breaker and no provider-health
        snapshot yet). ``ok`` means every source was READ and none carried a reason. Unknown is
        never reported as healthy: an empty list of reasons on its own does not mean OK.
        """
        reasons: list[str] = []
        unknown: list[str] = []
        try:
            from llm_router import failopen

            if not failopen.store_path().exists():
                unknown.append("fail-open counters")      # no store yet: nothing was ever written
            counts = failopen.snapshot()
            if not counts.readable:
                reasons.append("fail-open counters unreadable")
            else:
                if counts.total:
                    reasons.append(f"{counts.total} fail-open events")
                if counts.unpersisted_total:
                    reasons.append(f"{counts.unpersisted_total} fail-open events not recorded")
        except Exception:  # noqa: BLE001 — status must still render
            unknown.append("fail-open counters")
        try:
            from llm_router import quality_breaker

            if not quality_breaker._state_path().exists():
                unknown.append("quality breaker")
            n_open = len(quality_breaker.open_classes())
            if n_open:
                reasons.append(f"{n_open} quality-breaker class(es) open or half-open")
        except Exception:  # noqa: BLE001
            unknown.append("quality breaker")
        try:
            from llm_router import provider_reset

            if not provider_reset._state_file().exists():
                unknown.append("provider resets")
            n_wait = len(provider_reset.all_provider_resets())
            if n_wait:
                reasons.append(f"{n_wait} provider(s) waiting for a reset")
        except Exception:  # noqa: BLE001
            unknown.append("provider resets")
        try:
            from llm_router.health import _snapshot_path, effective_circuit_state, read_health_snapshot

            if not _snapshot_path().exists():
                unknown.append("provider breaker")        # no snapshot yet: nothing was ever recorded
            else:
                providers = (read_health_snapshot() or {}).get("providers", {})
                tripped = sorted(
                    name for name, st in providers.items()
                    if effective_circuit_state(st) in ("open", "rate_limited", "half_open")
                )
                if tripped:
                    reasons.append("provider breaker open: " + ", ".join(tripped))
        except Exception:  # noqa: BLE001
            unknown.append("provider breaker")
        if reasons:
            return "degraded", reasons, unknown
        if unknown:
            return "unknown", [], unknown
        return "ok", [], []

    def health_reasons(self) -> list[str]:
        """The reasons ``health_state`` collected (the ``degraded`` verdict's list)."""
        return self.health_state()[1]

    def render_header(self) -> str:
        """Render premium header with health status."""
        verdict, reasons, unknown = self.health_state()
        if verdict == "degraded":
            health = "degraded: " + "; ".join(reasons)
        elif verdict == "unknown":
            health = "unknown (no " + ", ".join(unknown) + " data)"
        else:
            health = "OK"
        header = f"⚡ LLM_ROUTER Status  ·  Health: {health}"
        return f"[bold {PALETTE.accent}]{header}[/]"

    def load_pressure(self) -> Optional[dict]:
        """Return the subscription pressure data, or None when it is unknown.

        None and "0%" are different facts and must not be conflated. A fresh
        install has no usage.json until the first refresh runs, and reporting
        that as 0% told the user they had their whole quota left when the truth
        was that nothing had been measured yet.
        """
        try:
            with open(self.usage_json) as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict):
            return None
        # `pending` is the install-time placeholder; `is_fallback` is the one
        # session-start.py writes when the OAuth fetch fails, setting session,
        # weekly and sonnet all to 50. This method originally covered only the
        # first — the missing-file case — and the second is the more common one:
        # it was observed rendering "50%/5h 50%/wk" while the API returned 2%
        # and 24%.
        #
        # Absence of is_fallback means measured. The refresh hook's success path
        # omits the key, so defaulting the other way blanks the quota on every
        # healthy install.
        if data.get("pending") or data.get("is_fallback"):
            return None
        return data

    def render_subscription_quotas(self) -> Group:
        """Render Claude Code subscription quotas."""
        lines = [Text("📊  Claude Code Subscription", style=f"bold {PALETTE.accent}")]

        pressure_data = self.load_pressure()
        if pressure_data is None:
            # Says "usage" deliberately. The placeholder must still identify what
            # it is a placeholder FOR — a panel that goes silent reads as a
            # missing feature rather than pending data, and a caller checking
            # that the status mentions usage should not have to special-case the
            # unmeasured state.
            lines.append(
                Text(
                    "  Usage not measured yet — run `llm-router status` inside your\n"
                    "  host, or wait for the first session refresh to populate it.",
                    style=PALETTE.muted if hasattr(PALETTE, "muted") else PALETTE.warning,
                )
            )
            return Group(*lines)

        quotas = [
            ("Session Quota (5h)", pressure_data.get("session_pct"), "5h window"),
            ("Weekly Usage", pressure_data.get("weekly_pct"), "7d window"),
            ("Sonnet Monthly", pressure_data.get("sonnet_pct"), "30d window"),
        ]

        for label, raw, window in quotas:
            if raw is None:
                lines.append(Text(f"  {label:<20} {'—':<16}  not reported  ·  {window}"))
                continue
            pct = _as_pct(raw)
            if pct is None:
                lines.append(Text(f"  {label:<20} {'—':<16}  n/a  ·  {window}"))
                continue
            bar = progress_bar(pct, max_val=100.0, width=16)
            pct_color = (
                PALETTE.success if pct < 70 else PALETTE.warning if pct < 90 else PALETTE.error
            )
            line = f"  {label:<20} {bar}  [{pct_color}]{pct:.0f}%[/]  ·  {window}"
            # S7: markup in the string, so it must be PARSED, not rendered
            # literally. `Text(...)` does the latter.
            lines.append(Text.from_markup(line))

        return Group(*lines)

    def render_routing_savings(self) -> Group:
        """Render routing savings by period."""
        lines = [
            Text("💎  Routing Savings", style=f"bold {PALETTE.accent}"),
        ]

        if not os.path.exists(self.db_path):
            lines.append(Text("  No data yet — route some tasks first"))
            return Group(*lines)

        try:
            from llm_router.dashboard_data import summary

            windows = [
                ("Today", "today"),
                ("This week", "week"),
                ("This month", "month"),
                ("All time", "lifetime"),
            ]

            any_data = False
            seen_text: set[str] = set()
            for label, window in windows:
                # ONE canonical function — the same `dashboard_data.summary()`
                # `llm-router savings-report`, `llm-router gain`, and the
                # statusline call, so this panel cannot print a different
                # estimate or a different baseline model than any of the
                # other three surfaces on the same database.
                s = summary(window, db_path=str(self.db_path))
                if s.routed_n == 0:
                    continue

                any_data = True
                # 2026-09-27 product decision: ONE labelled estimate, never
                # "verified"/"unverified" wording — Summary.display() is the
                # single implementation every user-facing surface calls (see
                # its docstring). `s.display()` already carries its own `n`
                # and baseline; no separate label_money/unverified_note call
                # is made here any more.
                # UX-MONEY-1: display() is the ONE upper-bound text; a window that predates W1 reports the
                # since-W1 bound, so windows with the same text print once (the first, narrowest label).
                shown = s.display()
                if shown in seen_text:
                    continue
                seen_text.add(shown)
                line = f"  [{PALETTE.success}]{label:<15}[/]  [{PALETTE.success}]{shown}[/]"
                lines.append(Text.from_markup(line))

            if not any_data:
                lines.append(Text("  No external routing yet — route some tasks first"))

            # 2026-09-27 (#182): the North Star primary-metric line ("Verified
            # share of eligible Claude turns") used to render here too. The
            # owner decided user-facing savings displays show only the ONE
            # labelled estimate above — the computation itself is unchanged
            # and still lives in `dashboard_data.query_primary_metric` /
            # `PrimaryMetric.render()` for `doctor`/debug use, it is just not
            # printed in this panel any more.

            # Top models inline
            top_models_text = "  Top models:  "
            try:
                conn = connect_sqlite(str(self.db_path), create=False)
                rows = conn.execute(
                    "SELECT final_model as model, COUNT(*) as n "
                    f"FROM routing_decisions WHERE success=1 AND {real_decision_sql(conn)} "
                    "GROUP BY final_model ORDER BY n DESC LIMIT 3"
                ).fetchall()
                conn.close()

                if rows:
                    models_str = "  ·  ".join(
                        f"{row[0].split('/')[-1]} ({row[1]}×)" for row in rows
                    )
                    top_models_text += models_str
                    lines.append(Text(top_models_text, style=PALETTE.text_dim))
            except Exception:
                pass

        except ImportError:
            lines.append(Text("  dashboard_data module not available"))
        except Exception as e:
            lines.append(Text(f"  Error querying savings: {e}"))

        return Group(*lines)

    def render_session(self) -> Text:
        """The per-session snapshot the status line used to print as its second and third rows.

        UX-POLISH-1 (UX-19): those rows were 343-384 columns and repeated row 1, so they moved here.
        One line per field (router, offload, quota, quality, saved, judge, routing) with its own n
        and window, from the snapshot ``statusline_snapshot.refresh`` wrote for the current session.
        Empty ``Text`` when there is no session or no fresh snapshot (same only-when-present rule as
        the other optional panels): this command never recomputes it, so it stays fast.
        """
        out = Text()
        try:
            import time

            from llm_router import ledger_view, statusline_snapshot as snap

            sid = ledger_view.read_session_id(self.state_dir)
            data = snap.read("claude_code", sid) if sid else None
            if not data or not 0 <= time.time() - data["written_at"] <= snap.STALE_S:
                return out
            # The snapshot is a file another process wrote: no control character (an ESC, a C1 CSI) may
            # reach the terminal from it. The shell used to strip these; this panel is the printer now.
            def clean(text: str) -> str:
                return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)

            out.append("This session\n", style=f"bold {PALETTE.accent}")
            for field in clean(str(data["line"])).split(" | "):
                out.append(f"  {field}\n", style=PALETTE.text_dim)
            if isinstance(data.get("routing_line"), str) and data["routing_line"].strip():
                out.append(f"  {clean(data['routing_line'])}\n", style=PALETTE.text_dim)
            out.rstrip()
        except Exception:  # noqa: BLE001 — status must still render
            return Text()
        return out

    def render_quick_actions(self) -> str:
        """Render quick action shortcuts footer."""
        actions = [
            "① llm-router savings    — Savings summary",
            "② llm-router doctor     — System health check",
            "③ llm-router update     — Pull latest hooks",
        ]
        return "\n".join(f"  {action}" for action in actions)

    def render_full_status(self) -> Group:
        """Render complete premium status display."""
        panels = [
            Panel(
                # S7: `Text(...)` does NOT interpret markup — it renders the
                # literal characters. `render_header()` returns a markup
                # string, so the first command the README sends a new user to
                # printed `[bold #7aa2f7]⚡ LLM_ROUTER Status …[/]` verbatim on
                # a clean install of 15.0.0. `from_markup` is what parses it.
                Text.from_markup(self.render_header(), justify="center"),
                border_style=PALETTE.muted_border,
                expand=False,
            ),
            Text(""),
            Panel(
                self.render_subscription_quotas(),
                border_style=PALETTE.muted_border,
                expand=False,
            ),
            Text(""),
            Panel(
                self.render_routing_savings(),
                border_style=PALETTE.muted_border,
                expand=False,
            ),
            Text(""),
        ]
        # UX-19: the status line's former second and third rows (router, offload, quota, quality,
        # saved, routing), one field per line, only when a fresh snapshot exists.
        _session = self.render_session()
        if str(_session):
            panels += [Panel(_session, border_style=PALETTE.muted_border, expand=False), Text("")]
        _codex = self.render_codex_window()
        if str(_codex):
            panels += [Panel(_codex, border_style=PALETTE.muted_border, expand=False), Text("")]
        # Owner decision 2026-12-13: always shown -- what is connected, and whether whole-task delegation is ON and why.
        _whole = self.render_whole_task()
        if str(_whole):
            panels += [Panel(_whole, border_style=PALETTE.muted_border, expand=False), Text("")]
        # T-07: only when something actually degraded — a panel that is always
        # there and always empty is furniture, not a signal.
        _degraded = self.render_degraded_operations()
        if str(_degraded):
            panels += [
                Panel(_degraded, border_style=PALETTE.warning, expand=False),
                Text(""),
            ]
        # NS4: same rule for the quality breaker — only shown when a class is
        # actually open/half_open.
        _breaker = self.render_quality_breaker()
        if str(_breaker):
            panels += [
                Panel(_breaker, border_style=PALETTE.warning, expand=False),
                Text(""),
            ]
        # P3.6-b: classifier agreement with n, the PSI drift line and the conservative-mode notice.
        _health = self.render_classifier_health()
        if str(_health):
            panels += [Panel(_health, border_style=PALETTE.muted_border, expand=False), Text("")]
        # F124: text jobs a pre-registered run qualified (visibility only; grants no routing).
        _tj = self.render_text_job_qualification()
        if str(_tj):
            panels += [Panel(_tj, border_style=PALETTE.muted_border, expand=False), Text("")]
        # Providers benched until a reported reset time — same only-when-present rule.
        _resets = self.render_provider_resets()
        if str(_resets):
            panels += [
                Panel(_resets, border_style=PALETTE.warning, expand=False),
                Text(""),
            ]
        panels += [
            Panel(
                Text("🔧  Quick Actions", style=f"bold {PALETTE.accent}")
                + "\n"
                + self.render_quick_actions(),
                border_style=PALETTE.muted_border,
                expand=False,
            ),
        ]

        return Group(*panels)

    def render_codex_window(self) -> Text:
        """The rolling 5h Codex sub-agent budget: ``codex: 3/15 used this window,
        resets 21:14``. Always shown -- an unspent window is a fact worth seeing."""
        try:
            from llm_router import codex_window

            return Text(codex_window.status_line(), style=PALETTE.text_dim)
        except Exception:  # noqa: BLE001 — status must still render
            return Text()

    def render_whole_task(self) -> Text:
        """Connected providers (connected / not connected / quota-limited) and the whole-task switch's verdict."""
        try:
            from llm_router import whole_task

            lines = whole_task.report_lines()
            out = Text(f"⇄  {lines[0]}\n", style=f"bold {PALETTE.accent}")
            for line in lines[1:]:
                out.append(f"{line}\n", style=PALETTE.text_dim)
            return out
        except Exception:  # noqa: BLE001 — status must still render
            return Text()

    def render_degraded_operations(self) -> Text:
        """Fail-open counters (T-07). Empty Text when there is nothing to say.

        58 `failopen.record()` sites, 0 readers outside tests. `doctor` is the
        full report; `status` shows it only when something HAS degraded, so a
        healthy install stays quiet and a degraded one cannot be missed.
        """
        out = Text()
        try:
            from llm_router import failopen

            counts = failopen.snapshot()
            if counts.readable and not counts.total and not counts.unpersisted_total:
                return out
            out.append("⚠️  Degraded operations\n", style=f"bold {PALETTE.warning}")
            for line in counts.render_report(limit=4):
                if "could NOT be recorded" in line or "UNREADABLE" in line:
                    out.append(f"{line}\n", style=f"bold {PALETTE.error}")
                else:
                    out.append(f"{line}\n", style=PALETTE.text_dim)
            out.append("run `llm-router doctor` for the full list", style=PALETTE.text_dim)
        except Exception:  # noqa: BLE001 — status must still render
            return Text()
        return out

    def render_quality_breaker(self) -> Text:
        """NS4: classes currently open/half_open. Empty ``Text`` when none are
        (same T-07 rule as ``render_degraded_operations`` — a panel that is
        always there and always empty is furniture, not a signal)."""
        out = Text()
        try:
            from llm_router import quality_breaker

            rows = quality_breaker.open_classes()
            if not rows:
                return out
            out.append("🔌  Quality breaker — classes off\n", style=f"bold {PALETTE.warning}")
            for row in rows[:6]:
                rate = row.get("failure_rate")
                rate_s = f"{rate * 100:.0f}%" if rate is not None else "n/a"
                out.append(
                    f"  {row['key']:<28s} {row['state']:<10s} "
                    f"failure_rate={rate_s} n={row.get('n', 0)}\n",
                    style=PALETTE.text_dim,
                )
            out.append("run `llm-router northstar` for the full breakdown", style=PALETTE.text_dim)
        except Exception:  # noqa: BLE001 — status must still render
            return Text()
        return out

    def render_classifier_health(self) -> Text:
        """P3.6-b: 7-day shadow agreement with n, the PSI drift line, and the one-line
        conservative-mode notice while it is on. Checking here is what moves the mode."""
        try:
            from llm_router import classifier_health

            update = classifier_health.evaluate_and_update()
            out = Text("🎯  Classifier\n", style=f"bold {PALETTE.accent}")
            for line in classifier_health.lines(update.health):
                out.append(f"  {line}\n", style=PALETTE.text_dim)
            if update.notice:
                out.append(f"  {update.notice}\n", style=PALETTE.warning)
            return out
        except Exception:  # noqa: BLE001 — status must still render
            return Text()

    def render_text_job_qualification(self) -> Text:
        """Text jobs a pre-registered run or the user's own local-check measured for a local model. Empty when none."""
        out = Text()
        try:
            from llm_router.local_check import display

            lines = display.lines()
            if lines:
                out.append("🧪  Local text jobs\n", style=f"bold {PALETTE.accent}")
                for ln in lines:
                    # No failure colour anywhere here: not passed / stale / not measured are information.
                    out.append(f"  {ln.text}\n", style=PALETTE.text_dim)
        except Exception:  # noqa: BLE001 — status must still render
            return Text()
        return out

    def render_provider_resets(self) -> Text:
        """Providers skipped until a reset time they reported. Empty ``Text``
        when none are (same only-when-present rule as the panels above)."""
        out = Text()
        try:
            import time

            from llm_router import provider_reset

            resets = provider_reset.all_provider_resets()
            if not resets:
                return out
            out.append("⏳  Providers unavailable until reset\n", style=f"bold {PALETTE.warning}")
            for name, until in sorted(resets.items()):
                when = time.strftime("%H:%M", time.localtime(until))
                if until - time.time() > 20 * 3600:
                    when = time.strftime("%a %H:%M", time.localtime(until))
                out.append(f"  {name} unavailable until {when}\n", style=PALETTE.text_dim)
        except Exception:  # noqa: BLE001 — status must still render
            return Text()
        return out

    def print_status(self) -> None:
        """Print complete status to console."""
        from llm_router import ledger_view

        # The four savings windows read the same proxy ledger; parse it once, not four times.
        with ledger_view.scan_cache():
            status = self.render_full_status()
        self.console.print(status)


def cmd_status_premium() -> int:
    """Execute: llm-router status (premium version)"""
    cmd = PremiumStatusCommand()
    cmd.print_status()
    return 0
