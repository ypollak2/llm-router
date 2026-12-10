"""Dashboard command: the one terminal dashboard (``llm-router dashboard``, alias ``llm-router tui``).

UX-TUI-1. There is ONE dashboard and it lives in the terminal: ``llm_router.dashboard.tui``
(Textual). The browser dashboard (``dashboard --web``, its HTTP server, the budget-write route and
the ``llm_dashboard`` server spawn) is gone; ``--web`` and ``--port`` now exit with a short message.

Both commands go through :func:`cmd_dashboard`, so a missing ``textual`` prints the same
:func:`textual_missing_hint` from every entry point.
"""

from __future__ import annotations

import sys

USAGE = "usage: llm-router dashboard   (alias: llm-router tui)"

REMOVED_WEB = (
    "llm-router: the web dashboard was removed; there is no --web or --port any more.\n"
    "Run `llm-router dashboard` for the terminal dashboard, or `llm-router status` / "
    "`llm-router savings` for plain text."
)


def textual_missing_hint() -> str:
    """The one hint printed when ``textual`` cannot be imported (same text from every entry point).

    ``textual`` is a core dependency of ``llm-routing``, so it is missing only from a broken or
    very old install. Reinstalling is the fix, and the command depends on how the tool was
    installed: ``uv tool`` (the usual way) or ``pip``.
    """
    return (
        "llm-router dashboard needs the 'textual' package, which is missing from this install.\n"
        "Reinstall llm-router with its dependencies:\n"
        "  uv tool install --reinstall llm-routing    (installed with uv)\n"
        "  pip install --upgrade llm-routing          (installed with pip)\n"
        "Everything else works without it: `llm-router status` and `llm-router savings` "
        "print the same data as text."
    )


def cmd_dashboard(args: list[str]) -> int:
    """Execute ``llm-router dashboard`` (or ``llm-router tui``). Returns the exit code."""
    if any(a == "--web" or a == "--port" or a.startswith("--port=") for a in args):
        print(REMOVED_WEB, file=sys.stderr)
        return 2
    if args:
        print(f"llm-router dashboard: unexpected argument {args[0]!r}\n{USAGE}", file=sys.stderr)
        return 2
    return _launch_tui_dashboard()


def _launch_tui_dashboard() -> int:
    """Launch the terminal dashboard; a missing ``textual`` prints the hint and exits non-zero."""
    try:
        from llm_router.dashboard.tui import run
    except ImportError as exc:
        missing = getattr(exc, "name", "") or ""
        if missing.split(".")[0] == "textual":
            print(textual_missing_hint(), file=sys.stderr)
        else:
            print(f"llm-router dashboard could not load: {exc}", file=sys.stderr)
        return 1
    try:
        run()
    except KeyboardInterrupt:
        return 0
    return 0
