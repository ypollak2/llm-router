"""LLM Router — Mission Control TUI Dashboard.

A sophisticated terminal UI dashboard built on Textual that provides
real-time visibility into routing metrics, subscription usage, cost
savings, and historical activity patterns.

Launch:
    llm-router dashboard      (alias: llm-router tui)
    python -m llm_router.dashboard

This is the ONE terminal dashboard (UX-TUI-1): the second Textual app and the web dashboard are gone.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

from llm_router.claude_jsonl_usage import CCUsageSummary, read_cc_usage

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.timer import Timer
from textual.widgets import Footer, Static
from llm_router.tool_surface import route_tool  # CHZ-SURF-01

from llm_router import paths
from llm_router.state_files import connect_sqlite
from llm_router.provider_classes import not_error_row_sql, real_decision_sql
from llm_router.sqlite_wal import enable_wal

# ── Paths ─────────────────────────────────────────────────────────────────────

def _state_dir():
    return paths.llm_router_home()
def _db_path():
    return _state_dir() / "usage.db"
def _usage_json():
    return _state_dir() / "usage.json"
def _savings_log():
    return _state_dir() / "savings_log.jsonl"
def _session_spend():
    return _state_dir() / "session_spend.json"

# ── Tokyo Night Palette (true-color hex) ──────────────────────────────────────

class TN:
    """Tokyo Night Storm palette — muted bg, vibrant accents."""
    BG = "#1a1b26"
    BG_DARK = "#16161e"
    BG_HIGHLIGHT = "#292e42"
    FG = "#c0caf5"
    FG_DIM = "#565f89"
    FG_DARK = "#3b4261"
    COMMENT = "#565f89"
    CYAN = "#7dcfff"
    BLUE = "#7aa2f7"
    MAGENTA = "#bb9af7"
    GREEN = "#9ece6a"
    YELLOW = "#e0af68"
    ORANGE = "#ff9e64"
    RED = "#f7768e"
    TEAL = "#73daca"
    SPRING = "#9ece6a"
    CORAL = "#f7768e"

# ── Braille Sparkline Renderer ────────────────────────────────────────────────

BRAILLE_BASE = 0x2800
# Braille dot positions (row, col) -> bit offset
# Col 0: dots 1,2,3,7  Col 1: dots 4,5,6,8
_DOT_MAP = [
    [0x01, 0x08],  # row 0
    [0x02, 0x10],  # row 1
    [0x04, 0x20],  # row 2
    [0x40, 0x80],  # row 3
]


def braille_sparkline(values: list[float], width: int = 30, height: int = 4) -> list[str]:
    """Render a list of values as a dense Braille-pattern graph.

    Each character encodes a 2-wide x 4-tall dot matrix, giving
    ``width * 2`` data points horizontally and ``height * 4`` vertical
    resolution levels.
    """
    if not values:
        return [" " * width] * height

    cols = width * 2
    rows = height * 4

    # Resample values to fit cols
    resampled: list[float] = []
    for i in range(cols):
        idx = i * len(values) / cols
        lo = int(idx)
        hi = min(lo + 1, len(values) - 1)
        frac = idx - lo
        resampled.append(values[lo] * (1 - frac) + values[hi] * frac)

    v_min = min(resampled)
    v_max = max(resampled)
    v_range = v_max - v_min if v_max > v_min else 1.0

    # Normalize to 0..rows-1
    scaled = [int((v - v_min) / v_range * (rows - 1)) for v in resampled]

    # Build grid (row 0 = top)
    grid: list[list[bool]] = [[False] * cols for _ in range(rows)]
    for col_idx, level in enumerate(scaled):
        # Fill from bottom up to level
        for r in range(rows - 1, rows - 1 - level - 1, -1):
            if 0 <= r < rows:
                grid[r][col_idx] = True

    # Encode to braille characters
    lines: list[str] = []
    for block_row in range(height):
        line = ""
        for block_col in range(width):
            code = BRAILLE_BASE
            for dr in range(4):
                for dc in range(2):
                    gr = block_row * 4 + dr
                    gc = block_col * 2 + dc
                    if gr < rows and gc < cols and grid[gr][gc]:
                        code |= _DOT_MAP[dr][dc]
            line += chr(code)
        lines.append(line)
    return lines


def mini_sparkline(values: list[float], width: int = 14) -> str:
    """Single-row sparkline using block characters."""
    blocks = " " + "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
    if not values:
        return " " * width
    mx = max(values) if max(values) > 0 else 1
    out = ""
    step = max(1, len(values) // width)
    for i in range(0, min(len(values), width * step), step):
        idx = int(values[i] / mx * 7)
        out += blocks[min(idx, 7)]
    return out[:width].ljust(width)

# ── Data Layer (sync SQLite reads) ────────────────────────────────────────────


@dataclass
class DashboardData:
    """Snapshot of all metrics consumed by the TUI."""
    # Session / subscription. ``None`` means UNKNOWN (no usage.json, or no usable number in it): the
    # panel prints "unknown", never 0% (UX-27 / UX-23).
    session_pct: float | None = None
    weekly_pct: float | None = None
    model_breakdown: dict[str, float] = field(default_factory=dict)
    plan_name: str = "unknown"

    # Calls & costs
    total_calls: int = 0
    today_calls: int = 0
    today_cost: float = 0.0
    today_tokens: int = 0
    month_calls: int = 0
    month_cost: float = 0.0

    # Model usage
    models: list[dict] = field(default_factory=list)
    task_types: list[dict] = field(default_factory=list)
    profiles: list[dict] = field(default_factory=list)
    complexity_breakdown: dict[str, int] = field(default_factory=dict)

    # Routing engine
    heuristic_count: int = 0
    ollama_count: int = 0
    api_count: int = 0
    total_decisions: int = 0
    zero_cost_pct: float = 0.0

    # Savings
    today_saved: float = 0.0
    week_saved: float = 0.0
    month_saved: float = 0.0
    lifetime_saved: float = 0.0
    today_saved_calls: int = 0
    week_saved_calls: int = 0
    month_saved_calls: int = 0
    lifetime_saved_calls: int = 0
    lifetime_tokens: int = 0
    lifetime_cost: float = 0.0

    # L14 daily series
    daily_calls: list[int] = field(default_factory=list)
    daily_tokens: list[int] = field(default_factory=list)
    daily_cost: list[float] = field(default_factory=list)
    daily_labels: list[str] = field(default_factory=list)
    l14_total_calls: int = 0
    l14_total_tokens: int = 0

    # Direct Claude Code subscription usage (from ~/.claude/projects/**/*.jsonl)
    cc_usage: CCUsageSummary = field(default_factory=CCUsageSummary)


def _read_usage_json() -> dict:
    try:
        return json.loads(_usage_json().read_text())
    except Exception:
        return {}


def _pct_or_none(value: object) -> float | None:
    """A percentage from usage.json, or ``None`` when it is absent or not a real number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _fetch_data() -> DashboardData:
    """Synchronous data fetch from SQLite + JSON files."""
    d = DashboardData()

    # ── Usage JSON (subscription) ─────────────────────────────────────
    uj = _read_usage_json()
    d.session_pct = _pct_or_none(uj.get("session_pct"))
    d.weekly_pct = _pct_or_none(uj.get("weekly_pct"))
    d.plan_name = str(uj.get("plan") or "unknown")
    d.model_breakdown = uj.get("model_breakdown") or {}

    if not _db_path().exists():
        return d

    try:
        conn = connect_sqlite(_db_path(), create=False, timeout=3)
        # M-06 / the sqlite_wal adoption gap. `busy_timeout` governs how long the
        # journal_mode PRAGMA itself waits for its exclusive lock, so setting it
        # AFTER is the one ordering that leaves that statement on the 5s default.
        # The PRAGMA also reports failure by RETURNING the mode in effect rather
        # than raising -- lose the cold-start race and you silently proceed in
        # rollback-journal mode. `enable_wal` handles both and was adopted by only
        # 3 of 9 sites.
        enable_wal(conn, busy_timeout_ms=2000, label="dashboard_tui")
    except Exception:
        return d

    try:
        # ── Today ─────────────────────────────────────────────────────
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(cost_usd),0), "
            "COALESCE(SUM(input_tokens+output_tokens),0) "
            "FROM usage WHERE date(timestamp,'localtime') = date('now','localtime') AND " + not_error_row_sql(conn)
        ).fetchone()
        if row:
            d.today_calls, d.today_cost, d.today_tokens = row[0], row[1], row[2]

        # ── Month ─────────────────────────────────────────────────────
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(cost_usd),0) FROM usage "
            "WHERE timestamp >= datetime('now','start of month') AND " + not_error_row_sql(conn)
        ).fetchone()
        if row:
            d.month_calls, d.month_cost = row[0], row[1]

        # ── Total / lifetime ──────────────────────────────────────────
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens+output_tokens),0), "
            "COALESCE(SUM(cost_usd),0) FROM usage"
        ).fetchone()
        if row:
            d.total_calls, d.lifetime_tokens, d.lifetime_cost = row[0], row[1], row[2]

        # ── Top models (7d) ───────────────────────────────────────────
        rows = conn.execute(
            "SELECT model, COUNT(*) as n, COALESCE(SUM(cost_usd),0), "
            "COALESCE(AVG(latency_ms),0) "
            "FROM usage WHERE timestamp >= datetime('now','-7 days') "
            "GROUP BY model ORDER BY n DESC LIMIT 8"
        ).fetchall()
        d.models = [
            {"model": r[0], "calls": r[1], "cost": round(r[2], 6), "latency": round(r[3], 0)}
            for r in rows
        ]

        # ── Task types (7d) ───────────────────────────────────────────
        rows = conn.execute(
            "SELECT task_type, COUNT(*) FROM usage "
            "WHERE timestamp >= datetime('now','-7 days') GROUP BY task_type"
        ).fetchall()
        d.task_types = [{"type": r[0], "calls": r[1]} for r in rows]

        # ── Profiles (7d) ─────────────────────────────────────────────
        rows = conn.execute(
            "SELECT profile, COUNT(*) FROM usage "
            "WHERE timestamp >= datetime('now','-7 days') GROUP BY profile"
        ).fetchall()
        d.profiles = [{"profile": r[0], "calls": r[1]} for r in rows]

        # ── Complexity breakdown (7d) ─────────────────────────────────
        try:
            rows = conn.execute(
                "SELECT complexity, COUNT(*) FROM usage "
                "WHERE timestamp >= datetime('now','-7 days') GROUP BY complexity"
            ).fetchall()
            d.complexity_breakdown = {r[0]: r[1] for r in rows if r[0]}
        except Exception:
            pass

        # ── Routing decisions ─────────────────────────────────────────
        try:
            row = conn.execute("SELECT COUNT(*) FROM routing_decisions WHERE " + real_decision_sql(conn)).fetchone()
            d.total_decisions = row[0] if row else 0

            rows = conn.execute(
                "SELECT classifier_type, COUNT(*) FROM routing_decisions "
                "WHERE " + real_decision_sql(conn) + " GROUP BY classifier_type"
            ).fetchall()
            for r in rows:
                ct = (r[0] or "").lower()
                if "heuristic" in ct:
                    d.heuristic_count += r[1]
                elif "ollama" in ct:
                    d.ollama_count += r[1]
                else:
                    d.api_count += r[1]

            row = conn.execute(
                "SELECT COUNT(*) FROM routing_decisions WHERE (cost_usd = 0 OR cost_usd IS NULL) AND " + real_decision_sql(conn)
            ).fetchone()
            if row and d.total_decisions > 0:
                d.zero_cost_pct = row[0] / d.total_decisions * 100
        except Exception:
            pass

        # ── Savings computation (unified across all sources) ─────────────
        # Uses dashboard_data.query_window() which UNIONs usage + claude_usage
        # + codex_usage + gemini_usage + savings_stats — fixes the v9.3 drift
        # where this panel only queried the legacy usage table (missing 68%).
        try:
            from llm_router.dashboard_data import query_window as _qw
            for _window, _saved_attr, _calls_attr in [
                ("today",    "today_saved",    "today_saved_calls"),
                ("week",     "week_saved",     "week_saved_calls"),
                ("month",    "month_saved",    "month_saved_calls"),
                ("lifetime", "lifetime_saved", "lifetime_saved_calls"),
            ]:
                _t = _qw(_window, db_path=_db_path())
                setattr(d, _saved_attr, _t.saved_usd)
                setattr(d, _calls_attr, _t.calls)
        except Exception:
            pass

        # ── L14 daily series ──────────────────────────────────────────
        # daily_tokens / daily_cost come from the gateway usage table only
        # (free-model throughput + actual API cost paid). daily_cost is the
        # real cost paid to free APIs — NOT a savings figure.
        rows = conn.execute(
            "SELECT date(timestamp,'localtime') as day, COUNT(*), "
            "COALESCE(SUM(input_tokens+output_tokens),0), COALESCE(SUM(cost_usd),0) "
            "FROM usage WHERE timestamp >= datetime('now','-14 days') "
            "GROUP BY day ORDER BY day"
        ).fetchall()
        for r in rows:
            d.daily_labels.append(r[0][-5:])  # MM-DD
            d.daily_calls.append(r[1])
            d.daily_tokens.append(r[2])
            d.daily_cost.append(r[3])

        d.l14_total_calls = sum(d.daily_calls)
        d.l14_total_tokens = sum(d.daily_tokens)

    except Exception:
        pass
    finally:
        conn.close()

    # ── Direct Claude Code subscription usage (local JSONL) ───────────────
    try:
        d.cc_usage = read_cc_usage()
    except Exception:
        pass

    return d


# ── Helper: Gradient Progress Bar ─────────────────────────────────────────────

def gradient_bar(pct: float, width: int = 20, label: str = "") -> str:
    """Render a gradient-shaded progress bar with true-color escape codes."""
    pct = max(0.0, min(100.0, pct))
    filled = int(pct / 100 * width)
    empty = width - filled

    # Color gradient: green -> yellow -> orange -> red
    bar = ""
    for i in range(filled):
        ratio = i / max(width - 1, 1)
        if ratio < 0.5:
            r, g, b = _lerp_color((0x9e, 0xce, 0x6a), (0xe0, 0xaf, 0x68), ratio * 2)
        elif ratio < 0.8:
            r, g, b = _lerp_color((0xe0, 0xaf, 0x68), (0xff, 0x9e, 0x64), (ratio - 0.5) / 0.3)
        else:
            r, g, b = _lerp_color((0xff, 0x9e, 0x64), (0xf7, 0x76, 0x8e), (ratio - 0.8) / 0.2)
        bar += f"\033[38;2;{r};{g};{b}m\u2588"

    bar += "\033[38;2;59;66;97m" + "\u2591" * empty + "\033[0m"
    pct_str = f"{pct:.0f}%" if pct >= 1 else f"{pct:.1f}%"
    if label:
        return f"  {label:<12} {bar} {pct_str}"
    return f"  {bar} {pct_str}"


def quota_row(pct: float | None, width: int = 20, label: str = "") -> str:
    """A quota meter row; an unknown quota prints ``unknown`` and no bar (never 0% / 100%)."""
    if pct is None:
        return f"  {label:<12} {_dim('unknown')}" if label else f"  {_dim('unknown')}"
    return gradient_bar(pct, width=width, label=label)


def _lerp_color(c1: tuple[int, ...], c2: tuple[int, ...], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def _tc(hex_color: str, text: str) -> str:
    """True-color ANSI text."""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"\033[38;2;{r};{g};{b}m{text}\033[0m"


def _tc_bold(hex_color: str, text: str) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"\033[1;38;2;{r};{g};{b}m{text}\033[0m"


def _dim(text: str) -> str:
    return _tc(TN.FG_DIM, text)


def _ansi(text: str) -> Text:
    """Turn the panel's ANSI-coloured string into a Rich ``Text`` Textual can lay out.

    A plain ``str`` handed to ``Static.update`` reaches the screen with its ESC bytes inside the
    cells: the colours do not apply and the control characters corrupt the panel borders
    (UX-TUI-1: the dashboard "started" but drew garbage). ``Text.from_ansi`` parses them.
    """
    return Text.from_ansi(text)


# ── Textual Widgets ───────────────────────────────────────────────────────────

class PanelBox(Static):
    """A styled panel container with a title bar."""

    DEFAULT_CSS = """
    PanelBox {
        border: round $accent;
        padding: 0 1;
        margin: 0;
        background: #1a1b26;
    }
    """


class SubscriptionPanel(Static):
    """Panel A — Session Overview & Usage Meters."""

    DEFAULT_CSS = """
    SubscriptionPanel {
        height: auto;
        min-height: 12;
        border: round #7aa2f7;
        padding: 0 1;
        background: #16161e;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="sub-content")

    def refresh_data(self, d: DashboardData) -> None:
        lines: list[str] = []
        lines.append(_tc_bold(TN.BLUE, " SUBSCRIPTION STATUS"))
        lines.append(_dim("─" * 36))

        known = d.session_pct is not None or d.weekly_pct is not None
        plan_color = TN.GREEN if d.plan_name.lower() in ("pro", "max") else TN.YELLOW
        status = _tc_bold(TN.GREEN, "ACTIVE") if known else _tc_bold(TN.YELLOW, "unknown")
        lines.append(f"  Plan: {_tc_bold(plan_color, d.plan_name.upper())}  "
                      f"{_dim('|')}  Status: {status}")
        lines.append("")

        lines.append(quota_row(d.session_pct, width=22, label="Session"))
        lines.append(quota_row(d.weekly_pct, width=22, label="Weekly"))
        lines.append("")

        # Model-specific bars from breakdown
        if d.model_breakdown:
            lines.append(_dim("  Model Quotas"))
            for model, pct in sorted(d.model_breakdown.items()):
                short = model.split("-")[0].capitalize() if "-" in model else model[:10]
                lines.append(quota_row(_pct_or_none(pct), width=18, label=short[:10]))
        elif d.session_pct is not None:
            # Synthetic bars from usage patterns
            opus_est = min(d.session_pct * 1.2, 100)
            sonnet_est = min(d.session_pct * 0.8, 100)
            lines.append(_dim("  Estimated Model Load"))
            lines.append(gradient_bar(opus_est, width=18, label="Opus"))
            lines.append(gradient_bar(sonnet_est, width=18, label="Sonnet"))

        self.query_one("#sub-content").update(_ansi("\n".join(lines)))


class MetricsPanel(Static):
    """Panel B — Dynamic Metrics & Complexity Breakdown."""

    DEFAULT_CSS = """
    MetricsPanel {
        height: auto;
        min-height: 12;
        border: round #bb9af7;
        padding: 0 1;
        background: #16161e;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="metrics-content")

    def refresh_data(self, d: DashboardData) -> None:
        lines: list[str] = []
        lines.append(_tc_bold(TN.MAGENTA, " METRICS & COST ANALYSIS"))
        lines.append(_dim("─" * 40))

        # KPI row
        lines.append(
            f"  {_tc(TN.CYAN, 'Today')} {d.today_calls:>5} calls  "
            f"{_tc(TN.YELLOW, f'${d.today_cost:.4f}')}"
        )
        lines.append(
            f"  {_tc(TN.CYAN, 'Month')} {d.month_calls:>5} calls  "
            f"{_tc(TN.YELLOW, f'${d.month_cost:.4f}')}"
        )
        lines.append(
            f"  {_tc(TN.CYAN, 'Total')} {d.total_calls:>5} calls  "
            f"{_tc(TN.YELLOW, f'${d.lifetime_cost:.4f}')}"
        )
        lines.append("")

        # Top models table
        lines.append(_tc(TN.FG_DIM, "  Model              Calls   Cost     Lat"))
        lines.append(_dim("  " + "─" * 38))
        model_colors = [TN.CYAN, TN.BLUE, TN.TEAL, TN.GREEN, TN.MAGENTA,
                        TN.YELLOW, TN.ORANGE, TN.CORAL]
        for i, m in enumerate(d.models[:6]):
            color = model_colors[i % len(model_colors)]
            name = m["model"][:18].ljust(18)
            calls = str(m["calls"]).rjust(5)
            cost = f"${m['cost']:.4f}".rjust(8)
            lat = f"{m['latency']:.0f}ms".rjust(7)
            lines.append(f"  {_tc(color, name)} {calls} {cost} {lat}")

        lines.append("")

        # Complexity breakdown
        if d.complexity_breakdown:
            lines.append(_tc(TN.FG_DIM, "  Complexity Routing (7d)"))
            total_cx = sum(d.complexity_breakdown.values()) or 1
            for cx, count in sorted(d.complexity_breakdown.items()):
                pct = count / total_cx * 100
                bar_w = int(pct / 100 * 16)
                bar = _tc(TN.TEAL, "\u2588" * bar_w) + _tc(TN.FG_DARK, "\u2591" * (16 - bar_w))
                lines.append(f"  {(cx or '?')[:10]:<10} {bar} {pct:>4.0f}% ({count})")

        self.query_one("#metrics-content").update(_ansi("\n".join(lines)))


class RoutingPanel(Static):
    """Panel C — Routing Engine Logic."""

    DEFAULT_CSS = """
    RoutingPanel {
        height: auto;
        min-height: 12;
        border: round #73daca;
        padding: 0 1;
        background: #16161e;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="routing-content")

    def refresh_data(self, d: DashboardData) -> None:
        lines: list[str] = []
        lines.append(_tc_bold(TN.TEAL, " ROUTING ENGINE"))
        lines.append(_dim("─" * 32))

        total = d.total_decisions or 1

        heur_pct = d.heuristic_count / total * 100
        olla_pct = d.ollama_count / total * 100
        api_pct = d.api_count / total * 100

        lines.append("")
        ico_heur = "\u26a1"
        ico_fast = "\U0001f528"
        ico_adv = "\U0001f9e0"
        heur_s = f"{heur_pct:>5.1f}%"
        olla_s = f"{olla_pct:>5.1f}%"
        api_s = f"{api_pct:>5.1f}%"
        lines.append(
            f"  {_tc(TN.YELLOW, ico_heur)} {_tc_bold(TN.YELLOW, 'Heuristic')}    "
            f"{_tc(TN.FG, heur_s)}  ({d.heuristic_count})"
        )
        lines.append(
            f"  {_tc(TN.ORANGE, ico_fast)} {_tc_bold(TN.ORANGE, 'Fast-Path')}    "
            f"{_tc(TN.FG, olla_s)}  ({d.ollama_count})"
        )
        lines.append(
            f"  {_tc(TN.MAGENTA, ico_adv)} {_tc_bold(TN.MAGENTA, 'Advanced')}     "
            f"{_tc(TN.FG, api_s)}  ({d.api_count})"
        )

        lines.append("")
        lines.append(_dim("─" * 32))
        lines.append(
            f"  Total decisions: {_tc_bold(TN.CYAN, str(d.total_decisions))}"
        )
        lines.append(
            f"  Zero-cost:       {_tc_bold(TN.GREEN, f'{d.zero_cost_pct:.0f}%')}"
        )

        lines.append("")

        # Decision split ring (text-based)
        lines.append(_tc(TN.FG_DIM, "  Decision Split"))
        total_bar = 24
        h_w = max(1, int(heur_pct / 100 * total_bar)) if d.heuristic_count else 0
        o_w = max(1, int(olla_pct / 100 * total_bar)) if d.ollama_count else 0
        a_w = total_bar - h_w - o_w
        ring = (_tc(TN.YELLOW, "\u2588" * h_w)
                + _tc(TN.ORANGE, "\u2588" * o_w)
                + _tc(TN.MAGENTA, "\u2588" * max(0, a_w)))
        lines.append(f"  {ring}")

        # Task type summary
        if d.task_types:
            lines.append("")
            lines.append(_tc(TN.FG_DIM, "  Task Distribution (7d)"))
            tt_total = sum(t["calls"] for t in d.task_types) or 1
            for t in sorted(d.task_types, key=lambda x: x["calls"], reverse=True)[:5]:
                pct = t["calls"] / tt_total * 100
                _tt_icons = {
                    "query": "\u2753", "code": "\U0001f4bb", "research": "\U0001f50d",
                    "analyze": "\U0001f4ca", "generate": "\u270f\ufe0f",
                }
                icon = _tt_icons.get((t["type"] or "").lower(), "\u2022")
                lines.append(
                    f"  {icon} {(t['type'] or '?')[:12]:<12} "
                    f"{_tc(TN.FG, f'{pct:>4.0f}%')} ({t['calls']})"
                )

        self.query_one("#routing-content").update(_ansi("\n".join(lines)))


class SavingsPanel(Static):
    """Panel D — Financial Summary & Wallet."""

    DEFAULT_CSS = """
    SavingsPanel {
        height: auto;
        min-height: 10;
        border: round #9ece6a;
        padding: 0 1;
        background: #16161e;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="savings-content")

    def refresh_data(self, d: DashboardData) -> None:
        lines: list[str] = []
        lines.append(_tc_bold(TN.GREEN, " SAVINGS WALLET"))
        lines.append(_dim("─" * 40))

        # UX-MONEY-1 (owner decision 2026-12-08): calls per period and the ONE money line, the
        # upper bound. No per-period "verified saved" dollars, no trend arrows on a dollar sign and no
        # annualised projection (tokens/cost/savings per year).
        rows = [
            ("Today", d.today_saved_calls),
            ("Week", d.week_saved_calls),
            ("Month", d.month_saved_calls),
            ("Lifetime", d.lifetime_saved_calls),
        ]
        lines.append(f"  {'Period':<10} {'Calls':>7}")
        lines.append(_dim("  " + "─" * 20))
        for label, calls in rows:
            lines.append(f"  {_tc(TN.CYAN, label):<22} {str(calls):>7}")

        lines.append("")
        lines.append(_dim("  " + "─" * 20))
        from llm_router import ledger_view as _lv

        lines.append("  " + _tc_bold(TN.GREEN, _lv.upper_bound(window="today", long=True) or "no bound yet"))

        # ── Direct Claude Subscription Usage ──────────────────────────────
        cc = d.cc_usage
        if cc.models:
            def _fmt(t: int) -> str:
                if t >= 1_000_000:
                    return f"{t / 1_000_000:.1f}M"
                if t >= 1_000:
                    return f"{t / 1_000:.0f}K"
                return str(t)

            lines.append("")
            lines.append(_tc_bold(TN.MAGENTA, " CLAUDE SUBSCRIPTION  "))
            lines.append(_dim("  " + "─" * 36))
            lines.append(
                f"  {_tc(TN.FG_DIM, 'Sessions')}: {_tc(TN.CYAN, str(cc.sessions))}  "
                f"{_tc(TN.FG_DIM, 'Total')}: "
                f"{_tc(TN.CYAN, _fmt(cc.total_input))} in · "
                f"{_tc(TN.CYAN, _fmt(cc.total_output))} out"
            )
            lines.append("")
            for m in cc.models:
                pct = cc.pct_output(m)
                bar_filled = int(pct / 100 * 12)
                bar = _tc(TN.MAGENTA, "█" * bar_filled) + _dim("░" * (12 - bar_filled))
                lines.append(
                    f"  {_tc(TN.FG, m.display_name):<14}"
                    f" {bar} {pct:>5.1f}%"
                )
                lines.append(
                    f"  {_tc(TN.FG_DIM, f'{_fmt(m.input_tokens)} in · {_fmt(m.output_tokens)} out'  ):<36}"
                    f"  {_tc(TN.FG_DIM, f'{m.turns:,} turns')}"
                )

        self.query_one("#savings-content").update(_ansi("\n".join(lines)))


class ActivityPanel(Static):
    """Panel E — L14 Activity Graph with Braille rendering."""

    DEFAULT_CSS = """
    ActivityPanel {
        height: auto;
        min-height: 14;
        border: round #e0af68;
        padding: 0 1;
        background: #16161e;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="activity-content")

    def refresh_data(self, d: DashboardData) -> None:
        lines: list[str] = []
        lines.append(_tc_bold(TN.YELLOW, " L14 ACTIVITY  ") + _dim("Last 14 Days"))
        lines.append(_dim("─" * 60))

        # Summary stats
        avg_calls = d.l14_total_calls / max(len(d.daily_calls), 1)

        def _fmt_tokens(t: int | float) -> str:
            t = int(t)
            if t >= 1_000_000:
                return f"{t / 1_000_000:.1f}M"
            if t >= 1_000:
                return f"{t / 1_000:.0f}K"
            return str(t)

        lines.append(
            f"  {_tc(TN.CYAN, 'Calls')}: {d.l14_total_calls:<6}  "
            f"{_tc(TN.TEAL, 'Tokens')}: {_fmt_tokens(d.l14_total_tokens):<8}  "
            f"{_tc(TN.FG_DIM, 'Avg')}: {avg_calls:.0f}/day"
        )
        lines.append("")

        # Braille graph of calls
        if d.daily_calls:
            graph_width = 28
            graph_height = 3
            braille_lines = braille_sparkline(
                [float(c) for c in d.daily_calls],
                width=graph_width,
                height=graph_height,
            )

            # Y-axis labels
            mx = max(d.daily_calls) if d.daily_calls else 1
            y_labels = [str(mx), str(mx // 2), "0"]
            while len(y_labels) < graph_height:
                y_labels.insert(-1, "")

            vbar = _dim("\u2502")
            lines.append(_tc(TN.FG_DIM, "  Calls/Day"))
            for i, bl in enumerate(braille_lines):
                yl = y_labels[i] if i < len(y_labels) else ""
                yl_fmt = _tc(TN.FG_DIM, yl.rjust(5))
                bl_fmt = _tc(TN.CYAN, bl)
                lines.append(f"  {yl_fmt} {vbar}{bl_fmt}{vbar}")

            # X-axis
            if d.daily_labels:
                first = d.daily_labels[0] if d.daily_labels else ""
                last = d.daily_labels[-1] if d.daily_labels else ""
                axis_width = graph_width
                padding = axis_width - len(first) - len(last)
                x_axis = first + " " * max(1, padding) + last
                corner_l = _dim("\u2514")
                hbar = _dim("\u2500" * graph_width)
                corner_r = _dim("\u2518")
                lines.append(f"        {corner_l}{hbar}{corner_r}")
                lines.append(f"        {_tc(TN.FG_DIM, x_axis)}")

            lines.append("")

            # Token sparkline
            lines.append(
                f"  {_tc(TN.FG_DIM, 'Tokens')} "
                f"{_tc(TN.TEAL, mini_sparkline([float(t) for t in d.daily_tokens], width=28))}"
                f"  {_tc(TN.FG_DIM, 'peak')}: {_fmt_tokens(max(d.daily_tokens) if d.daily_tokens else 0)}"
            )

            # Cost sparkline
            lines.append(
                f"  {_tc(TN.FG_DIM, 'Cost  ')} "
                f"{_tc(TN.YELLOW, mini_sparkline(d.daily_cost, width=28))}"
                f"  {_tc(TN.FG_DIM, 'peak')}: ${max(d.daily_cost) if d.daily_cost else 0:.4f}"
            )

            # Per-day table
            lines.append("")
            lines.append(_tc(TN.FG_DIM, "  Date      Calls  Tokens     Cost"))
            lines.append(_dim("  " + "─" * 36))
            # Show last 7 days
            start = max(0, len(d.daily_labels) - 7)
            for i in range(start, len(d.daily_labels)):
                lbl = d.daily_labels[i]
                c = d.daily_calls[i]
                t = d.daily_tokens[i]
                cost = d.daily_cost[i]
                lines.append(
                    f"  {_tc(TN.FG_DIM, lbl)}  {str(c):>5}  "
                    f"{_fmt_tokens(t):>8}  ${cost:.4f}"
                )
        else:
            lines.append(_dim("  No activity data in the last 14 days."))
            lines.append(_dim(f"  Route tasks via {route_tool('llm_query')} / "
                              f"{route_tool('llm_code')} to start tracking."))

        self.query_one("#activity-content").update(_ansi("\n".join(lines)))


class HeaderBanner(Static):
    """Custom header with branding."""

    DEFAULT_CSS = """
    HeaderBanner {
        height: 3;
        background: #16161e;
        color: #c0caf5;
        text-align: center;
        padding: 0;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="header-text")

    def refresh_data(self, d: DashboardData) -> None:
        now = datetime.now().strftime("%H:%M:%S")
        bolt = "\u26a1"
        dot = "\u25cf"
        title = _tc_bold(TN.CYAN, f"{bolt} LLM Router") + _dim(" | ") + _tc(TN.FG, "Mission Control")
        sep = _dim("|")
        from llm_router import __version__ as _pkg_version

        ver = _tc(TN.FG_DIM, f"v{_pkg_version}")
        live = _tc(TN.GREEN, dot)
        ts = _tc(TN.FG_DIM, now)
        calls_s = _tc(TN.CYAN, str(d.total_calls))
        status = f"{ver}  {sep}  {live} {ts}  {sep}  {calls_s} calls tracked"
        self.query_one("#header-text").update(_ansi(f"{title}    {status}"))


# ── Main App ──────────────────────────────────────────────────────────────────

class MissionControlApp(App):
    """LLM Router Mission Control — Terminal Dashboard."""

    TITLE = "LLM Router Mission Control"
    SUB_TITLE = "Real-time routing intelligence"

    CSS = """
    Screen {
        background: #1a1b26;
    }

    #top-row {
        height: auto;
        min-height: 14;
    }

    #bottom-row {
        height: auto;
        min-height: 12;
    }

    #activity-row {
        height: auto;
        min-height: 16;
    }

    .col-left {
        width: 1fr;
        min-width: 38;
    }

    .col-center {
        width: 1fr;
        min-width: 44;
    }

    .col-right {
        width: 1fr;
        min-width: 36;
    }

    .col-wide {
        width: 1fr;
    }

    .col-half {
        width: 1fr;
    }

    Footer {
        background: #16161e;
        color: #565f89;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("d", "toggle_dark", "Theme"),
    ]

    _refresh_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield HeaderBanner()

        with Horizontal(id="top-row"):
            yield SubscriptionPanel(classes="col-left")
            yield MetricsPanel(classes="col-center")
            yield RoutingPanel(classes="col-right")

        with Horizontal(id="bottom-row"):
            yield SavingsPanel(classes="col-half")

        with Horizontal(id="activity-row"):
            yield ActivityPanel(classes="col-wide")

        yield Footer()

    def on_mount(self) -> None:
        self._do_refresh()
        self._refresh_timer = self.set_interval(10, self._do_refresh)

    def action_refresh(self) -> None:
        self._do_refresh()

    def _do_refresh(self) -> None:
        data = _fetch_data()
        self.query_one(HeaderBanner).refresh_data(data)
        self.query_one(SubscriptionPanel).refresh_data(data)
        self.query_one(MetricsPanel).refresh_data(data)
        self.query_one(RoutingPanel).refresh_data(data)
        self.query_one(SavingsPanel).refresh_data(data)
        self.query_one(ActivityPanel).refresh_data(data)


def run() -> None:
    """Entry point for the TUI dashboard."""
    app = MissionControlApp()
    app.run()


if __name__ == "__main__":
    run()
