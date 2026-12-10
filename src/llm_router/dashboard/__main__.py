"""Entry point for: python -m llm_router.dashboard (the terminal dashboard)."""

from __future__ import annotations

import sys


def main() -> None:
    from llm_router.commands.dashboard import cmd_dashboard

    sys.exit(cmd_dashboard(sys.argv[1:]))


if __name__ == "__main__":
    main()
