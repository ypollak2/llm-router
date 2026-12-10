"""Terminal styling system for llm_router v6.0+

Provides ANSI color codes, Unicode symbols, and formatting functions
for rendering the Visibility + Memory design system across:
- Statusline HUD (live routing decisions)
- Session replay (structured transcript)
- Profile cards (personalization visualization)
- Savings cards (shareable proof)
- Quality alerts (safety assurance)

Design system: docs/DESIGN_SYSTEM_v6.md
Design tokens: .claude-plugin/design-tokens.json
"""

import os
import re
import sys
from enum import Enum
from typing import Optional
from dataclasses import dataclass


def colors_enabled(stream=None) -> bool:
    """True when ANSI colour may be written to ``stream`` (default ``sys.stdout``).

    UX-CLI-1 (UX-24): ``last``, ``okf status``, ``semantic status`` and ``doctor`` printed raw
    ``\\x1b[`` sequences into pipes and chat panes because nothing checked the stream. Order:
    ``NO_COLOR`` (any non-empty value, https://no-color.org) is off; ``FORCE_COLOR`` or
    ``LLM_ROUTER_FORCE_COLOR`` (anything but empty/``0``) is on; otherwise on only for a TTY.
    """
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR", "") not in ("", "0"):
        return True
    if os.environ.get("LLM_ROUTER_FORCE_COLOR", "") not in ("", "0"):
        return True
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except (AttributeError, ValueError):
        return False


class Color(Enum):
    """ANSI color codes matching design tokens."""

    # Primary colors
    ORCHESTRATE_BLUE = "\033[34m"  # Routing flow, intelligence
    MEMORY_AMBER = "\033[33m"  # Learning, personalization
    CONFIDENCE_GREEN = "\033[32m"  # Success, savings, high confidence

    # Semantic colors
    WARNING_RED = "\033[31m"  # Low confidence, escalation, errors
    INFO_GRAY = "\033[37m"  # Secondary info, metadata
    SUBTLE = "\033[90m"  # Tertiary info, less important

    # Reset
    RESET = "\033[0m"

    @property
    def is_enabled(self) -> bool:
        """Check if ANSI colors are enabled (NO_COLOR, FORCE_COLOR, and whether stdout is a TTY)."""
        return colors_enabled()

    def __call__(self, text: str) -> str:
        """Apply color to text, respecting NO_COLOR env var."""
        if not self.is_enabled:
            return text
        return f"{self.value}{text}{Color.RESET.value}"


class Symbol(Enum):
    """Unicode symbols for routing language."""

    # Routing flow
    ARROW = "→"
    LIGHTNING = "⚡"
    ESCALATE_UP = "⬆"
    ESCALATE_DOWN = "⬇"

    # Memory & learning
    MEMORY = "💾"
    BRAIN = "🧠"
    LIBRARY = "📚"

    # Quality & confidence
    STAR_FULL = "★"
    STAR_EMPTY = "☆"
    CHECK = "✓"
    WARNING = "⚠"
    ALERT = "🚨"

    # Status & outcome
    SUCCESS = "✅"
    CLOCK = "⏱"
    MONEY = "💰"
    CHART = "📊"


class ConfidenceLevel(Enum):
    """Confidence levels with visual representation."""

    VERY_HIGH = (95, 100)  # ★★★★★★★★★★
    HIGH = (80, 94)  # ★★★★★★★★☆☆
    MEDIUM = (60, 79)  # ★★★★★☆☆☆☆☆
    LOW = (40, 59)  # ★★★☆☆☆☆☆☆☆
    VERY_LOW = (0, 39)  # ★☆☆☆☆☆☆☆☆☆

    def stars(self, confidence_pct: float) -> str:
        """Return star visualization for confidence percentage."""
        total_stars = 10
        filled = int((confidence_pct / 100) * total_stars)
        empty = total_stars - filled
        return Symbol.STAR_FULL.value * filled + Symbol.STAR_EMPTY.value * empty


@dataclass
class RoutingDecision:
    """Represents a routing decision with styling information."""

    model: str
    confidence: float  # 0.0-1.0
    task: str  # "code/simple", "analysis/moderate", etc.
    complexity: str  # "simple", "moderate", "complex"
    cost: float  # USD cost
    reason: Optional[str] = None
    escalated: bool = False

    def format_hud(self) -> str:
        """Format as live statusline HUD (~50 chars).

        Example: → haiku [87%] (code/simple) $0.001 ⚡
        """
        confidence_pct = int(self.confidence * 100)

        # Color-code the model name based on estimated cost tier
        if self.model in ("haiku", "gemini-flash", "gpt-4o-mini"):
            model_colored = Color.CONFIDENCE_GREEN(self.model)
        elif self.model in ("sonnet", "gpt-4o"):
            model_colored = Color.ORCHESTRATE_BLUE(self.model)
        else:
            model_colored = Color.MEMORY_AMBER(self.model)

        # Cost display
        cost_colored = Color.CONFIDENCE_GREEN(f"${self.cost:.4f}")

        return (
            f"{Symbol.ARROW.value} {model_colored} [{confidence_pct}%] "
            f"({self.task}) {cost_colored} {Symbol.LIGHTNING.value}"
        )

    def format_compact(self) -> str:
        """Format as compact decision line for replay (80 chars max)."""
        confidence_pct = int(self.confidence * 100)
        stars = ConfidenceLevel.MEDIUM.stars(self.confidence)

        return (
            f"      {Symbol.ARROW.value} Routed to: {Color.ORCHESTRATE_BLUE(self.model)}\n"
            f"      {Symbol.STAR_FULL.value} Confidence: {stars} {confidence_pct}%\n"
            f"      {Symbol.BRAIN.value} Reasoning: {self.reason or 'N/A'}\n"
            f"      {Symbol.MONEY.value} Cost: {Color.CONFIDENCE_GREEN(f'${self.cost:.4f}')}"
        )

    def format_quality_alert(self, quality_score: float) -> str:
        """Format as quality alert box."""
        if quality_score >= 0.9:
            status = f"{Symbol.SUCCESS.value} Excellent"
            color = Color.CONFIDENCE_GREEN
        elif quality_score >= 0.8:
            status = f"{Symbol.CHECK.value} Good"
            color = Color.CONFIDENCE_GREEN
        elif quality_score >= 0.6:
            status = f"{Symbol.WARNING.value} Marginal"
            color = Color.WARNING_RED
        else:
            status = f"{Symbol.ALERT.value} Poor"
            color = Color.WARNING_RED

        quality_pct = int(quality_score * 100)
        return color(f"{status} ({quality_pct}%)")


def format_confidence_bar(confidence: float, width: int = 20) -> str:
    """Create a bar chart for confidence percentage.

    Example: ████████░░░░░░░░░░ 87%
    """
    filled = int((confidence / 100) * width) if isinstance(confidence, (int, float)) else 0
    empty = width - filled
    bar = "█" * filled + "░" * empty
    return f"{Color.CONFIDENCE_GREEN(bar)} {int(confidence)}%" if confidence else f"{bar} {confidence}%"


def format_box(
    title: str,
    lines: list[str],
    width: int = 50,
    color: Color = Color.ORCHESTRATE_BLUE,
) -> str:
    """Format content as a box drawing.

    Args:
        title: Box title (goes in top-left corner)
        lines: Content lines
        width: Total box width
        color: Color for box lines and title
    """
    # Top border
    box_lines = [color(f"╔{'═' * (width - 2)}╗")]

    # Title line
    if title:
        title_padded = f"  {title}".ljust(width - 2)
        box_lines.append(color("║") + title_padded + color("║"))
        box_lines.append(color(f"╠{'═' * (width - 2)}╣"))

    # Content lines
    for line in lines:
        # Truncate or pad to fit width
        if len(line) > width - 4:
            line = line[: width - 7] + "..."
        line_padded = line.ljust(width - 2)
        box_lines.append(color("║") + " " + line_padded + color("║"))

    # Bottom border
    box_lines.append(color(f"╚{'═' * (width - 2)}╝"))

    return "\n".join(box_lines)


def format_profile_header(
    title: str = "PERSONAL ROUTING PROFILE",
    width: int = 60,
) -> str:
    """Format profile section header with memory symbol.

    Example:
    ╔════════════════════════════════════════════════════════╗
    ║  💾 PERSONAL ROUTING PROFILE                           ║
    ╚════════════════════════════════════════════════════════╝
    """
    border_width = width - 4
    top = f"╔{'═' * border_width}╗"
    content = f"║  {Symbol.MEMORY.value} {title.ljust(border_width - 4)}║"
    bottom = f"╚{'═' * border_width}╝"

    return Color.MEMORY_AMBER(f"{top}\n{content}\n{bottom}")


def format_alert_box(
    alert_type: str,
    message: str,
    detail: Optional[str] = None,
    action: Optional[str] = None,
    width: int = 50,
) -> str:
    """Format quality or degradation alert box.

    Args:
        alert_type: "quality" or "degradation"
        message: Main message
        detail: Optional detailed explanation
        action: Optional action being taken
        width: Box width
    """
    if alert_type == "quality":
        icon = Symbol.ALERT.value
        color = Color.WARNING_RED
    else:
        icon = Symbol.WARNING.value
        color = Color.WARNING_RED

    lines = [f"{icon} {alert_type.upper()}"]
    if message:
        lines.append(message)
    if detail:
        lines.append(f"\n{detail}")
    if action:
        lines.append(f"\nAction: {Color.CONFIDENCE_GREEN(action)}")

    return format_box(
        title="",
        lines=lines,
        width=width,
        color=color,
    )


def format_savings_card(
    session_cost: float,
    baseline_cost: float = None,
    month_cost: float = None,
    month_savings: float = None,
    annual_projection: float = None,
    width: int = 50,
) -> str:
    """Format a session summary card for sharing.

    UX-MONEY-1 (owner decision 2026-12-08): the card shows the real session cost and the ONE
    savings figure, the router's upper bound (``up to $X (upper bound)``). ``baseline_cost``,
    ``month_savings`` and ``annual_projection`` are accepted for old callers and never printed:
    no baseline, saved amount, percentage or per-year projection appears.

    Example:
    ╔═════════════════════════════════════════════╗
    ║  💰 SESSION SUMMARY                         ║
    ╠═════════════════════════════════════════════╣
    ║  Cost this session:       $0.18             ║
    ║  up to $2.29 (upper bound) · today          ║
    ╚═════════════════════════════════════════════╝
    """
    from llm_router import ledger_view as _lv

    border_width = width - 2

    lines = [
        Color.ORCHESTRATE_BLUE(f"╔{'═' * border_width}╗"),
        (
            Color.ORCHESTRATE_BLUE("║") +
            f"  {Symbol.MONEY.value} SESSION SUMMARY".ljust(border_width) +
            Color.ORCHESTRATE_BLUE("║")
        ),
        Color.ORCHESTRATE_BLUE(f"╠{'═' * border_width}╣"),
    ]

    lines.append(
        Color.ORCHESTRATE_BLUE("║") +
        f"  Cost this session:       ${session_cost:.2f}".ljust(border_width) +
        Color.ORCHESTRATE_BLUE("║")
    )
    bound = _lv.upper_bound(window="today") or "no bound yet"
    lines.append(
        Color.ORCHESTRATE_BLUE("║") +
        f"  {Color.CONFIDENCE_GREEN(bound)}".ljust(border_width) +
        Color.ORCHESTRATE_BLUE("║")
    )
    if month_cost:
        lines.append(
            Color.ORCHESTRATE_BLUE("║") +
            f"  This month: ${month_cost:.2f} spent".ljust(border_width) +
            Color.ORCHESTRATE_BLUE("║")
        )

    lines.append(Color.ORCHESTRATE_BLUE(f"╚{'═' * border_width}╝"))

    return "\n".join(lines)


def disable_colors() -> None:
    """Disable ANSI colors globally (for testing or NO_COLOR env var)."""
    os.environ["NO_COLOR"] = "1"
    os.environ.pop("FORCE_COLOR", None)


def enable_colors() -> None:
    """Enable ANSI colors globally (forces them on, even when stdout is not a TTY)."""
    os.environ.pop("NO_COLOR", None)
    os.environ["FORCE_COLOR"] = "1"


_SGR = {
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def style(text: str, *names: str, stream=None) -> str:
    """The one styling helper for CLI text: ``style("ok", "bold", "green")``.

    Returns ``text`` unchanged when colour is off for ``stream`` (not a TTY, ``NO_COLOR`` set) so a
    pipe or a chat pane never receives escape codes. Unknown style names are ignored."""
    if not colors_enabled(stream):
        return text
    codes = "".join(_SGR.get(n, "") for n in names)
    return f"{codes}{text}\033[0m" if codes else text


def terminal_width() -> Optional[int]:
    """Columns to fit output into, or ``None`` when there is no limit to honour.

    ``COLUMNS`` (a positive integer) wins, so a caller or a test can say 80; otherwise the width of
    a TTY stdout. Piped output has no width: it is never truncated or re-wrapped."""
    raw = os.environ.get("COLUMNS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    try:
        if sys.stdout.isatty():
            return os.get_terminal_size(sys.stdout.fileno()).columns
    except (AttributeError, ValueError, OSError):
        pass
    return None


def _ellipsize(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(0, width - 1)] + "\u2026"


def _split_lines(value: str) -> list[str]:
    """A stacked cell that carries its own newlines stays one field per line; the empty string is
    still a field the header promised, so it comes back as one empty chunk, not as nothing."""
    return value.split("\n") if value else [""]


def fit_text(text: str, width: Optional[int] = None) -> str:
    """``text`` with every line wider than the terminal wrapped to it (UX-31).

    The wrap keeps the line's own indent and indents continuation lines four spaces further, so
    ``key: a, b, c, ...`` lists and footers stay readable at 80 columns. No width (a pipe) or a
    line that already fits is returned unchanged. Words longer than the width are not split."""
    import textwrap

    width = terminal_width() if width is None else width
    if not width or width < 20:
        return text
    out: list[str] = []
    for line in text.split("\n"):
        if len(line) <= width:
            out.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip(" "))]
        out.extend(textwrap.wrap(
            line.strip(), width=width, initial_indent=indent, subsequent_indent=indent + "    ",
            break_long_words=False, break_on_hyphens=False,
        ) or [line])
    return "\n".join(out)


def fit_table(headers: tuple[str, ...], rows: list[tuple[str, ...]], width: Optional[int] = None,
              sep: str = "  ") -> str:
    """An aligned text table; stacked when it would not fit ``width`` columns (UX-31).

    Wide enough (or no width): one aligned row per record, ``headers`` first. Too wide: each record
    becomes its first cell on a line of its own (ellipsised to the width) followed by indented
    ``header: value`` pairs wrapped to the width. EVERY header gets a value line, even one whose
    cell is empty or ``-``: a row that silently shows fewer fields than the header promises reads
    as a missing field. A cell that holds a newline is printed as-is (the wrap then keeps it on its
    own line) so a stacked cell cannot swallow the pairs after it."""
    import textwrap

    width = terminal_width() if width is None else width
    cols = len(headers)
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i]) for i in range(cols)]
    natural = sum(widths) + len(sep) * (cols - 1)
    if not width or natural <= width:
        lines = [sep.join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in [headers, *rows]]
        return "\n".join(lines)
    out: list[str] = []
    for r in rows:
        out.append(_ellipsize(r[0], width))
        for h, v in zip(headers[1:], r[1:]):
            for chunk in _split_lines(v):
                # textwrap.wrap() breaks on whitespace that INCLUDES a newline, so wrapping all
                # the fields as one string would reflow a cell's own line break away and run the
                # next field onto the same line. One wrap per field: a hard break between fields.
                out.extend(textwrap.wrap(f"{h}: {chunk}", width=width, initial_indent="    ",
                                         subsequent_indent="    ", break_long_words=False,
                                         break_on_hyphens=False) or [])
    return "\n".join(out)


def strip_ansi(text: str) -> str:
    """``text`` without SGR escape sequences."""
    return _ANSI_RE.sub("", text)


def plain_unless_color(text: str, stream=None) -> str:
    """Pre-rendered ``text`` as-is when colour is on for ``stream``, else with its escapes removed.
    For renderers that build their own escapes (the MCP savings dashboard; MCP stdout is never a TTY)."""
    return text if colors_enabled(stream) else strip_ansi(text)


__all__ = [
    "Color",
    "Symbol",
    "ConfidenceLevel",
    "RoutingDecision",
    "format_confidence_bar",
    "format_box",
    "format_profile_header",
    "format_alert_box",
    "format_savings_card",
    "disable_colors",
    "enable_colors",
    "colors_enabled",
    "style",
    "strip_ansi",
    "plain_unless_color",
    "terminal_width",
    "fit_text",
    "fit_table",
]
