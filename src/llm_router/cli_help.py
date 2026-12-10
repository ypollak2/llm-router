"""A shared `--help` guard for the standalone console scripts.

GH#51/#52. Only `llm-router` and `llm-router-install-hooks` handled `--help`.
`llm-router-onboard` and `llm-router-quickstart` ignored it, ran their
interactive flows and died on `EOFError` the moment stdin was not a TTY;
`llm-router-isolation-test` ignored it and ran a full health check;
`llm-router-sse` tried `int("--help")` as a port — after having already made a
live model call, which on a paid provider key is a billed request from the
safest flag on the CLI.

Two properties matter, and the second is the one that bites:

1. `--help` prints usage and exits 0, on a closed stdin.
2. `--help` is INERT. It must run before anything that opens a socket, writes
   a file or prompts. So the guard is called at the TOP of each entry point,
   before any other import or setup work.
"""
from __future__ import annotations

import sys

_HELP_FLAGS = ("-h", "--help", "help")


def handle_help(prog: str, summary: str, *, usage: str = "", notes: str = "") -> None:
    """Print usage and exit 0 if the invocation asks for help. Otherwise return.

    Args:
        prog: The console-script name as a user types it.
        summary: One line describing what the command does.
        usage: Optional usage line; defaults to ``prog`` taking no arguments.
        notes: Optional extra paragraph (interactivity requirements, etc).
    """
    argv = sys.argv[1:]
    if not any(a in _HELP_FLAGS for a in argv):
        return

    print(f"usage: {usage or prog}")
    print()
    print(f"  {summary}")
    if notes:
        print()
        for line in notes.strip().splitlines():
            print(f"  {line.strip()}")
    print()
    print("options:")
    print("  -h, --help    show this message and exit")
    sys.exit(0)


# ── `llm-router --help`: commands grouped by purpose (UX-28) ────────────────────────────────
#
# One short line per command, nothing wider than 80 columns. The per-command flag reference lives
# in `cli.__doc__` and is what `llm-router <command> --help` prints; this table is only the map.
# `tests/test_f38_every_command_is_documented.py` fails when a dispatchable command is missing here.
HELP_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Get started", (
        ("install", "hooks, rules and MCP config (--check, --host H, --force)"),
        ("uninstall", "remove hooks and MCP registration (--purge: also state)"),
        ("setup", "wizard: providers and API keys"),
        ("init-policy", "wizard: choose or create a routing policy"),
        ("quickstart", "guided first run: detect hosts, install, verify"),
        ("welcome", "the post-install orientation screen"),
        ("onboard", "interactive onboarding walkthrough"),
        ("update", "re-sync hooks, rules and MCP config"),
        ("setup-local", "opt-in local routing sized to this Mac"),
        ("dev-refresh", "reinstall from a source checkout (developers)"),
        ("init-claude-memory", "write routing guidance into this repo's CLAUDE.md"),
    )),
    ("See what happened", (
        ("status", "routing status, savings, subscription pressure"),
        ("summary", "session summary of routing and savings"),
        ("savings", "the upper bound (up to $X) per window"),
        ("savings-report", "token and cost breakdown (--period week)"),
        ("gain", "token-savings analytics for a period"),
        ("last", "your last routing decisions (--count N)"),
        ("why", "why the router chose that (--last N, --json)"),
        ("replay", "transcript of routing decisions this session"),
        ("snapshot", "mid-session accuracy trends and gap detection"),
        ("retrospect", "session debrief with routing directives"),
        ("sessions", "list recorded sessions"),
        ("dashboard", "interactive TUI dashboard (--web: legacy web)"),
        ("tui", "full-screen dashboard (needs the tui extra)"),
        ("statusline", "refresh or print the status line"),
    )),
    ("Check health", (
        ("doctor", "is everything wired up (read-only; --fix tightens modes)"),
        ("verify", "end-to-end health check (30 seconds)"),
        ("test", "run the routing self-test"),
        ("test-delta", "compare routing before and after a change"),
        ("probe", "probe provider reachability"),
        ("benchmark", "run the routing benchmark suite"),
        ("migrate", "migrate state from an older layout"),
        ("gc", "sweep stale session shards (dry run by default)"),
    )),
    ("Models, providers, policy", (
        ("discover", "local models, key names and seats found (--rescan)"),
        ("inventory", "models this machine can run: route, quota, privacy"),
        ("map", "seats, local models, keys, quota and priority"),
        ("resolve", "what the resolver would pick (inspection only)"),
        ("provider", "providers skipped until a reset (list, unban)"),
        ("profile", "show or auto-generate the routing profile"),
        ("policy", "inspect or switch the active routing policy"),
        ("mode", "routing authority: route (default) or advise"),
        ("prefer", "set routing priorities in plain language"),
        ("set-enforce", "enforcement mode: smart, soft, hard, off"),
        ("budget", "spend, cap and pressure per provider"),
        ("config", "show the resolved configuration"),
        ("routing", "current routing configuration"),
        ("calibrate", "measure per-model capability (local by default)"),
        ("local-check", "measure your local model on a public benchmark"),
        ("eligibility", "record a pre-registered text-job verdict"),
        ("demo", "routing decisions for sample prompts"),
    )),
    ("Measurement and reports", (
        ("routing-report", "routing accuracy and share over a window"),
        ("routing-health", "reach, context, use and latency per day"),
        ("northstar", "routed-and-used share, per session"),
        ("ns-check", "North Star mechanism check for one session"),
        ("kpi", "scorecard; --health, --daily-install, --maintenance"),
        ("measure", "one UTC day's local-offload line (--daily)"),
        ("explain-dashboard", "what each dashboard figure means"),
        ("invoice", "provider invoice reconciliation"),
        ("audit", "audit-trail queries"),
        ("team", "team savings: report, push, setup"),
        ("team-sync", "sync team savings to the configured channel"),
        ("stats", "combined download stats"),
        ("soak", "replay the realized-savings soak corpus"),
        ("learn", "fold new examples into the kNN index"),
        ("judge", "grade queued responses (drain, status)"),
        ("redo-label", "label a frozen redo draw"),
        ("redo-sample", "census or freeze redo-detector pairs"),
        ("redo-score", "score frozen redo validation labels"),
        ("okf", "what knowledge is stored and injected (status, gc)"),
        ("semantic", "project scope, index and arm (status, explain)"),
    )),
    ("Servers and integrations", (
        ("serve", "HTTP route endpoint (loopback only)"),
        ("gateway", "OpenAI/Anthropic/Ollama-compatible gateway"),
        ("proxy", "opt-in per-call proxy (ANTHROPIC_BASE_URL)"),
        ("proxy-shim", "fail-open shim in front of the proxy"),
        ("fwdproxy", "beta forward proxy for Remote Control"),
        ("pi", "run the Pi coding agent on a local Ollama model"),
        ("broker", "run the session broker"),
        ("cp", "control-plane client commands"),
        ("mod", "receipt band mod for Claude Code (opt-in)"),
        ("run", "one task through the tool layer (propose-only)"),
        ("run-hook", "execute one installed hook by name (debugging)"),
    )),
)


def render_grouped_help() -> str:
    """The text of ``llm-router --help``: every command, one line each, 80 columns at most."""
    width = max(len(name) for _, rows in HELP_GROUPS for name, _ in rows) + 2
    out = [
        "usage: llm-router [command] [options]",
        "",
        "  No command: start the MCP server (stdio).",
        "  llm-router <command> --help   usage and flags for one command",
    ]
    for title, rows in HELP_GROUPS:
        out += ["", title]
        out += [f"  {name.ljust(width)}{desc}" for name, desc in rows]
    out += ["", "  -v, --version   print the version", "  -h, --help      show this message"]
    return "\n".join(out)
