"""CLI entry point for llm_router.

Usage:
    llm-router                  — start the MCP server (stdio transport)
    llm-router install              — install hooks, rules, and MCP server config globally
    llm-router install --check      — show what would be installed without doing it
    llm-router install --force      — reinstall even if already present
    llm-router install --claw-code  — also install into claw-code (auto-detects ~/.claw-code/)
    llm-router install --headless   — install for Docker/agent/CI environments (API-key mode, no OAuth)
    llm-router install --host codex       — write Codex CLI config files
    llm-router install --host opencode    — write OpenCode config files
    llm-router install --host gemini-cli  — write Gemini CLI config files
    llm-router install --host copilot-cli — write GitHub Copilot CLI config files
    llm-router install --host openclaw    — write OpenClaw config files
    llm-router install --host trae        — write Trae IDE config files
    llm-router install --host pi          — not supported by `llm-router install` yet (Pi coding agent)
    llm-router install --host factory     — confirm Factory Droid plugin manifest
    llm-router install --host desktop     — print Claude Desktop config snippet
    llm-router install --host copilot     — install VS Code / GitHub Copilot pull-routing configs
    llm-router install --host windsurf    — install Windsurf / Cascade pull-routing configs
    llm-router install --host kimi        — not supported by `llm-router install` yet (Kimi Code)
    llm-router install --host all         — install / print all host configs
    llm-router uninstall        — remove hooks and MCP registration
    llm-router uninstall --purge — also delete ~/.llm-router/ (usage DB, .env, logs)
    llm-router uninstall --purge-models — also remove the local model that `setup-local` pulled
    llm-router setup            — interactive wizard: configure providers and API keys
    llm-router init-policy      — interactive wizard: choose or create a routing policy (v7.5.0)
    llm-router status           — show routing status, today's savings, subscription pressure
    llm-router savings          — the upper bound (up to $X) per window: today / 7d / since 12-07 (W1) / since each source's first row
    llm-router savings --detail — plus the per-source counts behind it
    llm-router savings-report   — detailed token/cost breakdown (all-time, by model/provider)
    llm-router savings-report --period week  — weekly savings report
    llm-router doctor           — check that everything is wired up correctly
    llm-router okf status       — what knowledge is stored and injected for this project
    llm-router okf gc           — find stored model prose; --apply quarantines it
    llm-router provider list    — providers skipped until a reported reset time
    llm-router provider unban <name>  — lift that skip now (or --all)
    llm-router discover [--rescan] [--json]  — local models, key names and seats found; --rescan re-scans now
    llm-router inventory [--json]     — models this machine can run: route, path, quota, privacy
    llm-router map [--json]           — the one resource map: seats, local models, keys, quota, priority
    llm-router mode [advise|route]    — routing authority: route (default) or advise (the proxy forwards the model you asked for and only logs its proposal)
    llm-router calibrate [--models M] [--allow-paid] — measure per-model capability (local-only by default)
    llm-router local-check [run|status|explain|enable <lane>|disable <lane>] [--dry-run] [--no-judge] [--yes] [--model M] — measure YOUR local model on a public benchmark (plan screen first; --dry-run makes no model call)
    llm-router eligibility record --prereg DIR [--apply] — record a pre-registered text-job verdict (dry run unless --apply)
    llm-router resolve --tier T [--needs tools,vision] — what the resolver would pick (inspection only)
    llm-router semantic status  — project scope, derived index, and selected arm
    llm-router semantic explain — what a prompt would retrieve, without sending it
    llm-router demo             — show routing decisions for sample prompts
    llm-router dashboard        — launch interactive TUI dashboard (real-time monitoring)
    llm-router dashboard --web [--port 7338]  — legacy web dashboard at localhost:7337
    llm-router set-enforce <mode>  — switch enforcement mode (smart|soft|hard|off)
    llm-router prefer "<text>"     — natural-language routing priorities (English and Hebrew)
    llm-router team report [period]  — show team savings report (default: week)
    llm-router team push [period]    — push report to Slack/Discord/Telegram/webhook
    llm-router team setup            — interactively configure team endpoint
    llm-router budget                — show all providers with spend, cap, pressure
    llm-router budget set <p> <amt>  — set monthly cap in USD for provider p
    llm-router budget remove <p>     — clear the cap for provider p
    llm-router last [--count N]      — show your last N routing decisions (default: 5)
    llm-router why [--last N] [--json] — why the router chose that: class, confidence, layer, quota, alternatives
    llm-router run --model M --verify CMD "task" — one task through the tool layer (propose-only patch)
    llm-router replay [--limit N]    — full transcript of routing decisions this session
    llm-router snapshot [--date DATE] — mid-session monitoring: accuracy trends and gap detection
    llm-router retrospect [--weekly] — IAF-style session debrief with routing directives
    llm-router learn [--dry-run] [--replay PATH] [--json] [--purge-user-examples] — fold new examples into the kNN index behind the 2-pt update gate
    llm-router stats [--period recent] — show combined download stats (llm-routing + claude-code-llm_router)
    llm-router verify                — end-to-end health check (30 seconds)
    llm-router gc [--ttl-days N] [--apply] — sweep stale session shards from ~/.llm-router (dry-run by default)
    llm-router soak [--use-gold-complexity] [--full] [--out PATH] — replay the realized-savings soak corpus and write soak/report.json
    llm-router gain [today|week|month|all] — token-savings analytics for a period

  Setup and hosts
    llm-router quickstart       — guided first-run: detect hosts, install, verify
    llm-router welcome          — the post-install orientation screen
    llm-router onboard          — interactive onboarding walkthrough
    llm-router update           — re-sync hooks, rules and MCP config from this version
    llm-router setup-local [--yes] — opt-in local routing sized to this Mac's RAM (45 GiB+: qwen3.6, 9.1 GiB+: qwen3.5 estimated, else cloud only): supervised Ollama on :11435
    llm-router dev-refresh      — reinstall from a source checkout (developers)
    llm-router init-claude-memory — write CLAUDE.md routing guidance into this repo

  Servers and integrations
    llm-router serve            — run the HTTP route endpoint (loopback only)
    llm-router gateway          — run the OpenAI/Anthropic/Ollama-compatible gateway
    llm-router proxy [stats]    — opt-in per-call proxy for one Claude Code session (ANTHROPIC_BASE_URL)
    llm-router proxy-shim       — fail-open shim: main proxy, or Anthropic directly when it is down
    llm-router fwdproxy         — beta, opt-in: local forward proxy so Claude Code Remote Control still routes (ca|install|uninstall|status)
    llm-router pi               — run the Pi coding agent on a local Ollama model (local agent profile)
    llm-router broker           — run the session broker
    llm-router cp               — control-plane client commands
    llm-router run-hook <name>  — execute one installed hook by name (debugging)

  Inspection and reporting
    llm-router summary [--session [ID]] — session summary of routing and savings; --session: one session's block, each figure with n
    llm-router routing          — current routing configuration
    llm-router routing-report   — routing accuracy and share over a window
    llm-router routing-health   — reach, context, USED and latency per day, with n
    llm-router northstar        — routed-and-used share, per session (NS1)
    llm-router ns-check --session ID — North Star mechanism check from the proxy ledger: decided %, reasons, verdicts
    llm-router kpi              — NS/O1-O2/D1-D5/G1-G4 scorecard; --health: measured/blind/stale; --daily-install/--daily-uninstall: daily row scheduler; --maintenance: daily backfill + weekly report
    llm-router measure --daily [YYYY-MM-DD] [--append] [--exclude-sessions FILE] [--json] — one UTC day's organic local-offload line from the proxy ledger (share, Claude cost, ledger net/toll); --append records the day once (full days only); not `kpi --daily`, which is the scorecard scheduler
    llm-router redo-label --run ID --judge|--owner [--projects-dir DIR] [--seed N] [--others N] [--max-calls N] [--max-usd X] [--model-id ID] [--allow-api-key] [--force-quota] [--force-streak] [--force-unresolved] — P3.6-c: label a frozen redo draw; --judge = sealed isolated claude -p runner (6 calibration pairs per batch of 20, model check, spend cap, resumable); --owner = blind terminal UI (y/n/u/q; every screen shows the judge's label definition; warns when a complete pass is all y or all n; needs a TTY). Writes ids+labels only to labels_judge.jsonl / labels_owner.jsonl (pass to redo-score --labels); no text is stored; exit 2 run not found, 3 no TTY, 4 stopped
    llm-router redo-sample --census|--freeze|--tune|--void-tune [--run ID] [--detector v2|v3a|v3b|v3c|v3d] [--seed N] [--days D] [--allow-below-threshold] [--allow-empty-exclusion] [--include-untagged] [--exclusion-file PATH] [--allow-nondefault-projects-dir] [--reason TEXT] — P3.6-c: counts-only census of redo-detector pairs; --freeze draws the seeded validation strata into the state dir (no text is printed or stored), excluding every tune pair and recording --detector (a non-baseline --detector is refused unless its tune_log.jsonl rows at the current detector sha256 are the strict argmax of overall tune F1 in the canonical tune set: the one live tune run's first complete scoring, same labels digest, scored-pair digest and projects dir, holding a v2 row and a row for every other current-sha candidate; the row hash, log hash and tune-set digests are recorded in frozen.json); --tune draws THE disjoint TUNE set of the study into tune-ID (own seed, purpose tune, v2 strata, no supply gate; refused while a live tune run exists and, without --allow-nondefault-projects-dir, from a non-default --projects-dir); --void-tune --run ID --reason TEXT voids a tune run (recorded in later frozen.json; its rows are never compared again); --include-untagged admits untagged sessions as a disclosed stratum (default off); --exclusion-file: local M0.9 exclusion hashes (default: state dir redo_m09_excluded.txt); exit 2 run dir exists, bad exclusion file or unreadable proxy ledger (--include-untagged), 3 below threshold, 4 no transcripts, 5 empty M0.9 exclusion list
    llm-router redo-score --run ID [--labels PATH ...] [--dry-score] [--seed N] [--reps N] — P3.6-c: text-free scoring of frozen redo validation labels; --tune [--candidate v2|v3a|v3b|v3c|v3d] [--projects-dir DIR] scores a candidate detector against a tune set's labels (counts only, repeatable, never writes test.used; refuses a test run, a voided tune run, a third distinct (candidate, detector sha256) pair and labels other than the run's first complete scoring's; appends redo_validation/tune_log.jsonl with the labels, scored-pair and projects-dir digests)
    llm-router statusline       — status line cache refresh (--refresh); prints the line otherwise
    llm-router mod              — receipt band mod for Claude Code: install / uninstall (opt-in)
    llm-router sessions         — list recorded sessions
    llm-router config           — show the resolved configuration
    llm-router profile          — show or auto-generate the routing profile
    llm-router policy           — inspect or switch the active routing policy
    llm-router explain-dashboard — explain what each dashboard figure means
    llm-router invoice          — provider invoice reconciliation
    llm-router audit            — audit-trail queries
    llm-router team-sync        — sync team savings to the configured channel
    llm-router tui              — full-screen dashboard (needs the `tui` extra)

  Testing and diagnostics
    llm-router test             — run the routing self-test
    llm-router test-delta       — compare routing before and after a change
    llm-router probe            — probe provider reachability
    llm-router benchmark        — run the routing benchmark suite
    llm-router migrate          — migrate state from an older layout
    llm-router judge drain      — grade queued responses with an independent judge model (--force: drain during a benchmark)
    llm-router judge status     — today's judge calls and tokens against the daily caps

  Every command above is dispatchable; `tests/test_f38_every_command_is_documented.py`
  fails if a new one is added without a line here. (T-19: 28 of 51 subcommands
  were absent from this text, and 22 appeared in no documentation at all.)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from llm_router.tool_surface import localize# CHZ-SURF-01

from llm_router import paths


# ── Helper functions: JSON MCP config management ────────────────────────────────


def _write_json_idempotent(file_path: Path | str, data: dict) -> str:
    """Write JSON file idempotently, returning action message."""
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)

    # Check if file exists with same content
    if file_path.exists():
        existing = json.loads(file_path.read_text())
        if existing == data:
            return f"skipped: {file_path.name} already has current content"

    file_path.write_text(json.dumps(data, indent=2))
    return f"Created: {file_path}"


def _merge_json_mcp_block(
    config_path: Path | str,
    server_name: str,
    config_dict: dict,
    root_key: str = "mcpServers",
) -> list[str]:
    """Merge MCP server config into JSON file, idempotently.

    Args:
        config_path: Path to JSON config file
        server_name: Name of MCP server (e.g., "llm_router")
        config_dict: Server config dict (e.g., {"command": "llm-router"})
        root_key: Root key for servers (default "mcpServers", VS Code uses "servers")

    Returns:
        List of action strings describing what was done
    """
    config_path = Path(config_path)
    actions = []

    # Create parent directories if needed
    config_path.parent.mkdir(parents=True, exist_ok=True)

    # Load existing config or create new
    if config_path.exists():
        data = json.loads(config_path.read_text())
    else:
        data = {}

    # Ensure root_key exists
    if root_key not in data:
        data[root_key] = {}

    # Check if already present (idempotency)
    if server_name in data[root_key]:
        if data[root_key][server_name] == config_dict:
            actions.append(f"skipped: {server_name} already configured in {config_path.name}")
            config_path.write_text(json.dumps(data, indent=2))
            return actions

    # Add/update server config
    data[root_key][server_name] = config_dict
    config_path.write_text(json.dumps(data, indent=2))
    actions.append(f"Added: {server_name} to {config_path}")

    return actions


def _append_routing_rules(
    dest_path: Path | str,
    rules_filename: str,
) -> list[str]:
    """Append routing rules from a template file, idempotently.

    RED1-20 / RED8-06 (WP-08): this WAS a second, independent implementation of
    the same installer, and it differed from the one in `commands/install.py` in
    two ways that both mattered:

    * it did not localize tool names against the active surface, so every
      non-Claude host it served got a rules file naming tools that are not
      registered — the defect CHZ-SURF-01 fixed for Claude Code only;
    * it never recorded to the install manifest, so the rules files it wrote
      survived `llm_router uninstall` entirely.

    Two copies is how one gets fixed and the other does not. There is now one
    implementation; this delegates to it. Kept as a thin alias rather than
    deleted because eight call sites in this module reference it by name, and
    renaming them would be churn with no reader benefit.
    """
    from llm_router.commands.install import _append_routing_rules as _impl

    return _impl(Path(dest_path), rules_filename)


# ── Platform-specific install functions ────────────────────────────────────────


_COPILOT_AGENT_CONTENT = localize("""\
---
description: Cost-optimized assistant that routes every task through LLM Router first.
tools: ['llm_router']
---
You are a cost-aware coding assistant powered by LLM Router routing.

For EVERY request, call the most specific LLM Router tool BEFORE producing your own answer,
then relay the routed result to the user. Do NOT generate your own answer first.

| Task | Tool |
|---|---|
| Code generation, refactors, tests | `llm_code` |
| Questions, explanations, how-to | `llm_query` |
| Debug, review, analysis | `llm_analyze` |
| Research, current events, docs | `llm_research` |
| Prose, docs, email | `llm_generate` |
| Deep reasoning, proofs, root cause | `llm_reason` |

Never skip routing for non-trivial tasks. LLM Router routes to the cheapest capable
model (Ollama → Flash → GPT-4o-mini → Claude), conserving premium quota.
""")


def _install_vscode_files() -> list[str]:
    """Install llm_router MCP config for VS Code / GitHub Copilot (pull routing).

    Installs three things:
    1. User-level mcp.json (global, all workspaces) — the canonical global config.
    2. Workspace .vscode/mcp.json in cwd — project-scoped, committed to repo.
    3. .github/copilot-instructions.md — biases Copilot to call LLM Router tools first.
    4. .github/agents/llm_router.agent.md — tool-first custom agent (strongest lever).

    Pull routing note: Copilot has no UserPromptSubmit hook. These configs make
    LLM Router tools available and instruct the model to call them first, but
    invocation is non-deterministic (model decides). Use Claude Code for
    guaranteed push routing on every turn.
    """
    actions = []
    home = Path.home()

    # ── 1. User-level MCP config (global, all workspaces) ────────────────────
    if sys.platform == "darwin":
        user_mcp = home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    elif sys.platform == "win32":
        user_mcp = home / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
    else:
        user_mcp = home / ".config" / "Code" / "User" / "mcp.json"

    # VS Code uses "servers" key (NOT "mcpServers" — that's the Cursor/Claude Desktop key)
    actions.extend(
        _merge_json_mcp_block(
            user_mcp,
            "llm_router",
            {"type": "stdio", "command": "llm-router", "args": []},
            root_key="servers",
        )
    )

    # ── 2. Workspace .vscode/mcp.json (project-scoped, commit to repo) ───────
    workspace_mcp = Path.cwd() / ".vscode" / "mcp.json"
    workspace_mcp.parent.mkdir(parents=True, exist_ok=True)
    actions.extend(
        _merge_json_mcp_block(
            workspace_mcp,
            "llm_router",
            {"type": "stdio", "command": "llm-router", "args": []},
            root_key="servers",
        )
    )

    # ── 3. .github/copilot-instructions.md ───────────────────────────────────
    github_dir = Path.cwd() / ".github"
    github_dir.mkdir(parents=True, exist_ok=True)
    instructions = github_dir / "copilot-instructions.md"
    actions.extend(_append_routing_rules(instructions, "vscode-rules.md"))

    # ── 4. .github/agents/llm_router.agent.md (tool-first custom agent) ──────────
    agents_dir = github_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent_file = agents_dir / "llm_router.agent.md"
    if not agent_file.exists():
        agent_file.write_text(_COPILOT_AGENT_CONTENT, encoding="utf-8")
        actions.append(f"Wrote {agent_file}")
    else:
        actions.append(f"Already exists: {agent_file}")

    actions.append(
        "NOTE (pull routing): Copilot has no hook mechanism. Tools are available "
        "in Agent mode; the model decides when to call them. Enable Agent mode and "
        "select the 'llm_router' agent for best results. For guaranteed routing use "
        "Claude Code (llm_router-install-hooks)."
    )

    return actions


def _install_cursor_files() -> list[str]:
    """Install llm_router MCP config for Cursor IDE."""
    actions = []
    home = Path.home()

    # Cursor mcp.json location
    mcp_json = home / ".cursor" / "mcp.json"
    actions.extend(
        _merge_json_mcp_block(
            mcp_json,
            "llm_router",
            {"command": "llm-router", "args": []},
            root_key="mcpServers",
        )
    )

    # Add cursor rules
    cursor_rules = home / ".cursor" / "rules" / "llm_router.md"
    actions.extend(_append_routing_rules(cursor_rules, "cursor-rules.md"))

    return actions


def _install_opencode_files() -> list[str]:
    """Install llm_router MCP config for OpenCode."""
    actions = []
    home = Path.home()

    # OpenCode config
    config = home / ".config" / "opencode" / "config.json"
    actions.extend(
        _merge_json_mcp_block(
            config,
            "llm_router",
            {"command": "llm-router", "args": []},
        )
    )

    # OpenCode instructions
    instructions = home / ".config" / "opencode" / "instructions.md"
    actions.extend(_append_routing_rules(instructions, "opencode-rules.md"))

    return actions


def _install_gemini_cli_files() -> list[str]:
    """Install llm_router MCP config for Gemini CLI."""
    actions = []
    home = Path.home()

    # Gemini settings.json
    settings = home / ".gemini" / "settings.json"
    actions.extend(
        _merge_json_mcp_block(
            settings,
            "llm_router",
            {"command": "llm-router", "args": []},
        )
    )

    # Gemini extension manifest
    ext_dir = home / ".gemini" / "extensions" / "llm_router"
    manifest = ext_dir / "gemini-extension.json"

    manifest_data = {
        "name": "llm_router",
        "version": "9.0.1",
        "description": "Multi-LLM routing MCP server",
    }
    actions.append(_write_json_idempotent(manifest, manifest_data))

    # Gemini hooks.json
    hooks_file = ext_dir / "hooks" / "hooks.json"

    hooks_data = {
        "hooks": {
            "PostToolUse": {
                "enabled": True,
            }
        }
    }
    actions.append(_write_json_idempotent(hooks_file, hooks_data))

    # Gemini instructions
    instructions = ext_dir / "INSTRUCTIONS.md"
    actions.extend(_append_routing_rules(instructions, "gemini-cli-rules.md"))

    return actions


def _install_copilot_cli_files() -> list[str]:
    """Install llm_router MCP config for GitHub Copilot CLI."""
    actions = []
    home = Path.home()

    # Copilot mcp.json
    mcp_json = home / ".config" / "gh" / "copilot" / "mcp.json"
    actions.extend(
        _merge_json_mcp_block(
            mcp_json,
            "llm_router",
            {"command": "llm-router", "args": []},
        )
    )

    # Copilot instructions
    instructions = home / ".config" / "gh" / "copilot" / "instructions.md"
    actions.extend(_append_routing_rules(instructions, "copilot-cli-rules.md"))

    return actions


def _install_windsurf_files() -> list[str]:
    """Install llm_router MCP config for Windsurf / Cascade (pull routing)."""
    actions = []
    home = Path.home()

    # Windsurf global MCP config
    if sys.platform == "darwin":
        mcp_json = home / "Library" / "Application Support" / "Windsurf" / "User" / "mcp.json"
    elif sys.platform == "win32":
        mcp_json = home / "AppData" / "Roaming" / "Windsurf" / "User" / "mcp.json"
    else:
        mcp_json = home / ".config" / "Windsurf" / "User" / "mcp.json"

    # Windsurf uses "mcpServers" key
    actions.extend(
        _merge_json_mcp_block(
            mcp_json,
            "llm_router",
            {"command": "llm-router", "args": []},
            root_key="mcpServers",
        )
    )

    # Workspace .windsurf/mcp.json (project-scoped)
    workspace_mcp = Path.cwd() / ".windsurf" / "mcp.json"
    workspace_mcp.parent.mkdir(parents=True, exist_ok=True)
    actions.extend(
        _merge_json_mcp_block(
            workspace_mcp,
            "llm_router",
            {"command": "llm-router", "args": []},
            root_key="mcpServers",
        )
    )

    # Windsurf instructions (.github/copilot-instructions.md is also read by Windsurf)
    github_dir = Path.cwd() / ".github"
    github_dir.mkdir(parents=True, exist_ok=True)
    instructions = github_dir / "copilot-instructions.md"
    actions.extend(_append_routing_rules(instructions, "vscode-rules.md"))

    actions.append(
        "NOTE (pull routing): Windsurf/Cascade has no hook mechanism. "
        "Tools are available in Cascade agent mode; the model decides when to call them. "
        "For guaranteed routing use Claude Code (llm_router-install-hooks)."
    )

    return actions


def _install_kimi_files() -> list[str]:
    """Install llm_router MCP config for Kimi Code CLI (Moonshot AI) — pull routing.

    Kimi Code is an MCP client (like Claude Code) but has no UserPromptSubmit hook,
    so routing is pull-based: the model chooses when to call LLM Router tools.

    Installs:
    1. Global ~/.kimi/mcp.json — available in all Kimi Code sessions.
    2. Workspace .kimi/mcp.json — project-scoped, committable to repo.
    3. KIMI.md in cwd — Kimi Code reads this as project-level instructions,
       like CLAUDE.md for Claude Code.
    """
    actions = []
    home = Path.home()

    # Global Kimi Code MCP config
    global_mcp = home / ".kimi" / "mcp.json"
    global_mcp.parent.mkdir(parents=True, exist_ok=True)
    actions.extend(
        _merge_json_mcp_block(
            global_mcp,
            "llm_router",
            {"command": "llm-router", "args": [], "description": (
                "LLM Router smart LLM router — routes tasks to the cheapest capable model. "
                "Call before answering to route to a cheaper capable model."
            )},
            root_key="mcpServers",
        )
    )

    # Workspace .kimi/mcp.json (project-scoped, commit to repo)
    workspace_mcp = Path.cwd() / ".kimi" / "mcp.json"
    workspace_mcp.parent.mkdir(parents=True, exist_ok=True)
    actions.extend(
        _merge_json_mcp_block(
            workspace_mcp,
            "llm_router",
            {"command": "llm-router", "args": []},
            root_key="mcpServers",
        )
    )

    # KIMI.md — project-level instructions (Kimi Code's equivalent of CLAUDE.md)
    kimi_md = Path.cwd() / "KIMI.md"
    kimi_rules = localize("""\

## LLM Router routing — cost-aware LLM routing

LLM Router MCP tools route each task to the cheapest capable model (Ollama → Flash → GPT-4o → Claude).
Call the relevant tool BEFORE generating your own answer — relay the routed result to the user.

> **Pull routing note:** Unlike Claude Code (which intercepts prompts via hooks automatically),
> Kimi Code uses pull routing: YOU must call the tool. The tool returns the response.

| Task | Tool |
|---|---|
| Code generation, refactors, tests | `llm_code` |
| Questions, explanations, how-to | `llm_query` |
| Debug, review, analysis | `llm_analyze` |
| Research, current events, docs | `llm_research` |
| Prose, docs, email | `llm_generate` |
| Deep reasoning, proofs, root cause | `llm_reason` |

Never skip routing for non-trivial tasks. LLM Router routes to the cheapest capable model.
""")
    # The guard must look for something the block ACTUALLY contains. It used to
    # test for "llm_router", a token that appears nowhere in kimi_rules — the
    # text says "LLM Router" with a space throughout, and localize() rewrites
    # the tool names to llm(task="…"). So the guard was always true and every
    # install appended another copy; the committed KIMI.md in this repo reached
    # 53 of them. Anchor on the section heading instead, which is part of the
    # written text and therefore cannot drift away from it.
    _KIMI_MARKER = "## LLM Router routing"
    if kimi_md.exists():
        content = kimi_md.read_text()
        if _KIMI_MARKER not in content:
            kimi_md.write_text(content + kimi_rules)
            actions.append(f"Appended: LLM Router routing rules to {kimi_md}")
            # It also recorded nothing, so uninstall had no way to strip what it
            # wrote and every copy survived `llm_router uninstall`.
            try:
                from llm_router import install_manifest
                install_manifest.record("text_block", kimi_md, block=kimi_rules)
            except Exception:
                pass  # a manifest write must never break install
        else:
            actions.append(f"Skipped: {kimi_md} already has LLM Router rules")
    else:
        kimi_md.write_text(f"# Project Instructions\n{kimi_rules}")
        actions.append(f"Created: {kimi_md} with LLM Router routing rules")
        try:
            from llm_router import install_manifest
            install_manifest.record("created_file", kimi_md, block=kimi_rules)
        except Exception:
            pass

    actions.append(
        "NOTE (pull routing): Kimi Code has no UserPromptSubmit hook. "
        "LLM Router tools are available in the MCP tool menu; the model decides when to call them. "
        "For guaranteed routing, use Claude Code (llm_router-install-hooks)."
    )

    return actions


def _install_openclaw_files() -> list[str]:
    """Install llm_router MCP config for OpenClaw."""
    actions = []
    home = Path.home()

    # OpenClaw mcp.json
    mcp_json = home / ".openclaw" / "mcp.json"
    actions.extend(
        _merge_json_mcp_block(
            mcp_json,
            "llm_router",
            {"command": "llm-router", "args": []},
        )
    )

    # OpenClaw instructions
    instructions = home / ".openclaw" / "instructions.md"
    actions.extend(_append_routing_rules(instructions, "openclaw-rules.md"))

    return actions


def _install_trae_files() -> list[str]:
    """Install llm_router MCP config for Trae IDE."""
    actions = []
    home = Path.home()

    # Trae mcp.json (location varies by Trae version, try common location)
    mcp_json = home / ".trae" / "mcp.json"
    actions.extend(
        _merge_json_mcp_block(
            mcp_json,
            "llm_router",
            {"command": "llm-router", "args": []},
        )
    )

    # Trae routing rules
    rules_dest = home / ".trae" / "rules" / "llm_router.md"
    actions.extend(_append_routing_rules(rules_dest, "trae-rules.md"))

    return actions


def _install_pi_files() -> list[str]:
    """Install llm_router MCP config for Pi coding agent (pi.dev).

    One implementation only (P212-6, as RED8-06 for Codex): the writer lives in
    commands/install.py. Pi reads ~/.pi/agent/mcp.json; it never read the
    INSTRUCTIONS.md this function used to write, nor its ``lifecycle`` key."""
    from llm_router.commands.install import _install_pi_files as _write

    return _write()


def _print_claude_desktop_config() -> list[str]:
    """Print Claude Desktop config snippet."""
    config = {
        "mcpServers": {
            "llm_router": {
                "command": "llm-router",
                "args": []
            }
        }
    }
    print("Add this to your claude_desktop_config.json:")
    print(json.dumps(config, indent=2))
    return ["Config snippet for claude_desktop_config.json"]


def _print_vs_code_copilot_config() -> list[str]:
    """Print VS Code / Copilot config snippet."""
    config = {
        "servers": {
            "llm_router": {
                "command": "llm-router",
                "args": []
            }
        }
    }
    print("Add this to your VS Code mcp.json:")
    print(json.dumps(config, indent=2))
    return ["Config snippet for mcp.json"]


def _install_host(host: str) -> None:
    """Dispatch to appropriate install function based on host."""
    host = host.lower()

    if host in ("vscode", "vs-code"):
        actions = _install_vscode_files()
        print("VS Code configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "cursor":
        actions = _install_cursor_files()
        print("Cursor IDE configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "opencode":
        actions = _install_opencode_files()
        print("OpenCode configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "gemini-cli":
        actions = _install_gemini_cli_files()
        print("Gemini CLI configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "copilot-cli":
        actions = _install_copilot_cli_files()
        print("GitHub Copilot CLI configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "openclaw":
        actions = _install_openclaw_files()
        print("OpenClaw configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "trae":
        actions = _install_trae_files()
        print("Trae IDE configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "pi":
        actions = _install_pi_files()
        print("Pi coding agent (pi.dev) configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "codex":
        # One implementation only (RED8-06): the real writer lives in
        # commands/install.py and targets config.toml, hooks.json, AGENTS.md.
        from llm_router.commands.install import _install_codex_files
        actions = _install_codex_files()
        print("Codex CLI configuration:")
        for action in actions:
            print(f"  {action}")
    elif host == "desktop":
        print("Claude Desktop configuration:")
        actions = _print_claude_desktop_config()
        for action in actions:
            print(f"  {action}")
    elif host in ("copilot", "vscode-copilot", "github-copilot"):
        # --host copilot: full install of VS Code/Copilot pull-routing configs
        actions = _install_vscode_files()
        print("GitHub Copilot / VS Code configuration (pull routing):")
        for action in actions:
            print(f"  {action}")
    elif host in ("windsurf", "cascade"):
        actions = _install_windsurf_files()
        print("Windsurf / Cascade configuration (pull routing):")
        for action in actions:
            print(f"  {action}")
    elif host in ("kimi", "kimi-code", "moonshot"):
        actions = _install_kimi_files()
        print("Kimi Code / Moonshot AI configuration (pull routing):")
        for action in actions:
            print(f"  {action}")
    elif host == "all":
        for h in ["vscode", "cursor", "windsurf", "kimi", "opencode", "gemini-cli", "copilot-cli", "openclaw", "trae", "pi", "codex", "desktop", "copilot"]:
            _install_host(h)
            print()
    else:
        print(f"Unknown host: {host}")


# ── Main dispatcher ────────────────────────────────────────────────────────────

def isolation_test_command() -> None:
    """Run the isolation test suite for router health verification.

    Validates: cache isolation, routing logic, dashboard accuracy, database persistence.
    """
    from llm_router.cli_help import handle_help

    # GH#51: this ignored --help and ran the full health check instead.
    handle_help(
        "llm-router-isolation-test",
        "Run the router isolation suite: cache isolation, routing logic, "
        "dashboard accuracy and database persistence.",
        notes="Runs real checks against ~/.llm-router/ and may take a minute.",
    )

    import subprocess
    from pathlib import Path

    # Try to find the bash script first (for repo installations)
    package_dir = Path(__file__).parent.parent.parent
    script_path = package_dir / "scripts" / "router_isolation_test.sh"

    if script_path.exists():
        # Run via bash script if available
        result = subprocess.run(
            ["bash", str(script_path)] + sys.argv[1:],
            cwd=paths.llm_router_home()
        )
        sys.exit(result.returncode)

    # For tool installations, pytest may not have access to tests directory
    # Run a simple health check instead
    print("Running llm_router health check...")
    print()

    # Quick health checks without pytest
    try:
        from llm_router.commands.status import cmd_status
        print("✓ Status check:")
        cmd_status([])
        print()
        print("✅ Router health check passed!")
        print()
        print("For comprehensive isolation tests, run from a llm_router repo clone:")
        print("  pytest tests/test_isolation_routing.py -v")
        sys.exit(0)
    except Exception as e:
        print(f"✗ Health check failed: {e}")
        sys.exit(1)


def _make_output_encoding_safe() -> None:
    """Stop the CLI dying on Windows because its own output has emoji in it.

    CHZ-WIN-01. `llm-router doctor` prints ✓ / ✗ / ⚡ / 💰. On Windows the console
    default is cp1252, which cannot encode any of them, so the first status glyph
    raises UnicodeEncodeError and the command exits non-zero with a traceback —
    on a machine where nothing is actually wrong.

    CI did not catch this because the windows smoke job sets PYTHONUTF8=1 and
    PYTHONIOENCODING=utf-8 at the JOB level. Those env vars make the suite pass
    and do nothing for a user, who has neither. Adding them to the new
    docs-command job would have turned CI green while leaving every Windows user
    with a crashing `doctor` — fixing the CI signal instead of the defect.

    `errors="replace"` rather than a strict re-encode: a console that genuinely
    cannot represent a glyph should print `?` and carry on. A diagnostic command
    that refuses to run because it cannot draw a tick is worse than one that
    draws the wrong character.

    No-op where stdout is already UTF-8, and guarded because a detached or
    redirected stream may not support reconfigure at all — this must never be
    the reason a command fails.
    """
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc in ("utf8", "utf8mb4"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass  # nothing to do; better a mangled glyph than a dead command


# Every literal subcommand name dispatched below (GH#61). Used only to power
# a "did you mean" suggestion for typos — NOT a second source of truth for
# dispatch itself, so it can drift without breaking anything except the
# suggestion quality. Keep it roughly in sync with the if/elif chain.
_KNOWN_SUBCOMMANDS = frozenset(
    {
        "install",
        "uninstall",
        "update",
        "setup",
        "setup-local",
        "status",
        "probe",
        "welcome",
        "dev-refresh",
        "serve",
        "doctor",
        "init-policy",
        "demo",
        "dashboard",
        "set-enforce",
        "prefer",
        "team",
        "budget",
        "config",
        "profile",
        "routing",
        "routing-report",
        "routing-health",
        "northstar",
        "ns-check",
        "kpi",
        "measure",
        "redo-label",
        "redo-sample",
        "redo-score",
        "statusline",
        "mod",
        "broker",
        "gateway",
        "proxy",
        "proxy-shim",
        "mode",
        "pi",
        "invoice",
        "cp",
        "summary",
        "onboard",
        "quickstart",
        "init-claude-memory",
        "okf",
        "provider",
        "semantic",
        "sessions",
        "tui",
        "test",
        "verify",
        "audit",
        "last",
        "why",
        "replay",
        "gc",
        "soak",
        "gain",
        "retrospect",
        "learn",
        "snapshot",
        "stats",
        "savings-report",
        "savings",
        "benchmark",
        "test-delta",
        "migrate",
        "team-sync",
        "policy",
        "explain-dashboard",
        "judge",
        "run",
        "local-check",
    }
)


_HELP_FLAGS = ("-h", "--help")
# CLI-HELP-1: subcommands that print their own help for -h/--help in any
# position (argparse, or an explicit check over all args).
_OWN_HELP_ANYWHERE = frozenset({
    "audit", "calibrate", "cp", "dev-refresh", "discover", "eligibility", "fwdproxy", "gc", "install", "inventory", "invoice",
    "judge", "kpi", "last", "learn", "local-check", "map", "measure", "migrate", "mod", "mode", "northstar", "ns-check", "pi", "policy", "prefer",
    "proxy", "redo-label", "redo-sample", "redo-score",
    "quickstart", "replay", "resolve", "retrospect", "run", "serve", "setup-local", "snapshot", "stats",
    "statusline", "team-sync", "test-delta", "verify", "welcome", "why",
})
# ...only when the flag comes straight after the subcommand (`okf --help`,
# not `okf gc --help`).
_OWN_HELP_FIRST = frozenset({"benchmark", "okf", "provider", "semantic", "sessions"})


def _subcommand_help(args: list[str]) -> bool:
    """Print help for ``llm-router <cmd> ... --help`` and return True when the
    subcommand would not handle the flag itself.

    CLI-HELP-1: every other subcommand ignored --help and ran: `uninstall --help`
    uninstalled (and edited .vscode/mcp.json in the cwd), `update`/`onboard`
    rewrote hooks, `gateway`/`broker` started servers. Help must be inert, so
    the default is to answer here, from this module's usage text, without
    importing the subcommand.
    """
    if len(args) < 2 or not any(a in _HELP_FLAGS for a in args[1:]):
        return False
    cmd = args[0]
    if cmd in _OWN_HELP_ANYWHERE or (cmd in _OWN_HELP_FIRST and args[1] in _HELP_FLAGS):
        return False
    prefix = f"llm-router {cmd}"
    lines = [ln.strip() for ln in (__doc__ or "").splitlines()
             if ln.strip() == prefix or ln.strip().startswith(prefix + " ")]
    if not lines:
        # Fail closed: no usage line must never mean "run the command". A name
        # nobody registered is answered as unknown (exit 2, nothing runs); a
        # registered one gets a generic usage line.
        if cmd not in _KNOWN_SUBCOMMANDS | _OWN_HELP_ANYWHERE | _OWN_HELP_FIRST:
            print(f"llm-router: unknown command '{cmd}' — see 'llm-router --help'",
                  file=sys.stderr)
            sys.exit(2)
        lines = [f"{prefix} [options]"]
    import textwrap

    print("usage:")
    for ln in lines:
        # UX-28: one entry is 1,500+ characters; wrap at 80 columns, continuation indented.
        print(textwrap.fill(ln, width=80, initial_indent="  ", subsequent_indent="      ",
                            break_long_words=False, break_on_hyphens=False))
    print()
    print("options:")
    print("  -h, --help    show this message and exit")
    return True


def main() -> None:
    """Unified CLI: dispatches to MCP server or subcommands."""
    _make_output_encoding_safe()
    # ~/.llm-router/.env -> os.environ, once, before any subcommand, the MCP
    # server or the proxy reads a setting (real environment wins).
    from llm_router.env_loader import load_dotenv_files
    load_dotenv_files()
    args = sys.argv[1:]

    if args and args[0] in ("-h", "--help"):
        from llm_router.cli_help import render_grouped_help

        print(render_grouped_help())
        return

    if args and args[0] in ("-v", "--version"):
        from llm_router import __version__
        print(f"llm-router v{__version__}")
        return

    # `run-hook <path>` — execute a hook script in this interpreter.
    #
    # Hooks are registered as `<interpreter> <hook>.py`, which assumes a Python
    # on the machine. A standalone binary has none: sys.executable IS the
    # binary, and handing it a .py path would just be an unknown argument. This
    # gives the frozen build a way to run its own hooks, so a user without
    # Python still gets auto-routing rather than only the MCP tools.
    #
    # Deliberately not argparse'd or advertised in --help: it is an internal
    # entry point that install_hooks writes into settings.json, not something to
    # invoke by hand.
    if args and args[0] == "run-hook":
        if len(args) < 2:
            print("llm-router run-hook: expected a hook path", file=sys.stderr)
            sys.exit(2)
        import runpy

        hook_path = args[1]
        # The hook reads sys.argv itself, so present it the argv it would have
        # seen had it been launched directly.
        sys.argv = [hook_path, *args[2:]]
        try:
            runpy.run_path(hook_path, run_name="__main__")
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            # A hook that raises must not take the host's turn down with it —
            # the same fail-open contract the hooks apply internally.
            print(f"llm-router run-hook: {hook_path} failed: {exc}", file=sys.stderr)
            sys.exit(0)
        return

    if _subcommand_help(args):
        return

    if args and args[0] == "install":
        from llm_router.commands.install import cmd_install
        sys.exit(cmd_install(args[1:]))
    elif args and args[0] == "uninstall":
        from llm_router.commands.uninstall import cmd_uninstall
        sys.exit(cmd_uninstall(args[1:]))
    elif args and args[0] == "update":
        from llm_router.commands.update import cmd_update
        sys.exit(cmd_update(args[1:]))
    elif args and args[0] == "setup":
        from llm_router.commands.setup import cmd_setup
        sys.exit(cmd_setup(args[1:]))
    elif args and args[0] == "setup-local":
        # Opt-in local routing, model and window from the machine's profile (local_profile.resolve). Never run by install.
        from llm_router.commands.setup_local import cmd_setup_local
        sys.exit(cmd_setup_local(args[1:]))
    elif args and args[0] == "status":
        from llm_router.commands.status import cmd_status
        sys.exit(cmd_status(args[1:]))
    elif args and args[0] == "probe":
        # Probe which locally-installed Ollama models can actually drive the
        # agentic tool-loop, cache the verdicts, and show the dynamic pick.
        from llm_router.commands.probe import cmd_probe
        sys.exit(cmd_probe(args[1:]))
    elif args and args[0] == "welcome":
        # Print the painterly LLM Router banner on demand. Use this from your
        # shell rc (e.g., `claude` wrapper function in ~/.zshrc) to put the
        # welcome in your terminal scrollback before Claude Code's TUI takes
        # over — Claude Code's SessionStart hooks cannot surface output to
        # the user's terminal directly.
        from llm_router.commands.welcome import cmd_welcome
        sys.exit(cmd_welcome(args[1:]))
    elif args and args[0] == "dev-refresh":
        # Full dev refresh: reinstall package, sync hooks, restart MCP
        # servers — all three layers that need updating after a source
        # edit. Wraps the three-step pipeline that historically caused
        # "I reinstalled but my change isn't live" confusion when any
        # one layer was skipped.
        from llm_router.commands.dev_refresh import cmd_dev_refresh
        sys.exit(cmd_dev_refresh(args[1:]))
    elif args and args[0] == "serve":
        # E3: run llm_router as a long-lived HTTP service (container / systemd
        # entrypoint). Default = secured SSE MCP server; --admin = admin API.
        from llm_router.commands.serve import cmd_serve
        sys.exit(cmd_serve(args[1:]))
    elif args and args[0] == "gateway":
        # OpenAI-compatible HTTP gateway: any litellm/openai client routes through
        # LLM Router by pointing OPENAI_BASE_URL at it. The Surface-C fix.
        from llm_router.gateway import main as gateway_main
        gateway_main()
    elif args and args[0] == "proxy":
        # Opt-in per-call proxy: the user points ONE session at it with
        # ANTHROPIC_BASE_URL. Nothing installs or enables it.
        from llm_router.proxy.server import cmd_proxy
        sys.exit(cmd_proxy(args[1:]))
    elif args and args[0] == "proxy-shim":
        # P0.10 (D-17 = A): owns the settings.json port; forwards to the main
        # proxy, or straight to Anthropic when the main proxy is down.
        from llm_router.proxy.failopen_shim import main as shim_main
        sys.exit(shim_main(args[1:]))
    elif args and args[0] == "broker":
        # Session broker: run from an INTERACTIVE terminal so the headless gateway
        # daemon can delegate gated backends (Codex/Gemini CLI) that need the
        # session's live auth. See llm_router.session_broker.
        import asyncio as _asyncio
        from llm_router.session_broker import run_broker_server
        try:
            _asyncio.run(run_broker_server())
        except KeyboardInterrupt:
            print("\nsession broker stopped.")
    elif args and args[0] == "routing-health":
        # Is local routing doing work: reach, context, USED, latency — with n.
        from llm_router.routing_health import main as health_main
        sys.exit(health_main(args[1:]))
    elif args and args[0] == "routing-report":
        # Observability: deep-dive report of what routed (tokens / latency / savings).
        from llm_router.routing_report import main as report_main
        report_main()
    elif args and args[0] == "northstar":
        # NS1: the North Star metric — per-session routed-and-used share.
        from llm_router.commands.northstar import cmd_northstar
        sys.exit(cmd_northstar(args[1:]))
    elif args and args[0] == "ns-check":
        # North Star mechanism check: reads the proxy ledger for one session.
        from llm_router.commands.ns_check import cmd_ns_check
        sys.exit(cmd_ns_check(args[1:]))
    elif args and args[0] == "fwdproxy":
        # Beta, opt-in: forward proxy for Remote Control (docs/fwdproxy.md).
        from llm_router.commands.fwdproxy import cmd_fwdproxy
        sys.exit(cmd_fwdproxy(args[1:]))
    elif args and args[0] == "pi":
        # Local agent profile: Pi + an Ollama model (integrations/pi/).
        from llm_router.commands.pi import cmd_pi
        sys.exit(cmd_pi(args[1:]))
    elif args and args[0] == "kpi":
        # KPI-SPEC scorecard: NS, O1-O2, D1-D5, G1-G4.
        from llm_router.commands.kpi import cmd_kpi
        sys.exit(cmd_kpi(args[1:]))
    elif args and args[0] == "measure":
        from llm_router.commands.measure import cmd_measure
        sys.exit(cmd_measure(args[1:]))
    elif args and args[0] == "redo-label":
        from llm_router.redo_label import cmd_redo_label
        sys.exit(cmd_redo_label(args[1:]))
    elif args and args[0] == "redo-sample":
        # P3.6-c: counts-only census and frozen strata draw for the redo detector validation.
        from llm_router.redo_sample import cmd_redo_sample
        sys.exit(cmd_redo_sample(args[1:]))
    elif args and args[0] == "redo-score":
        from llm_router.redo_score import cmd_redo_score
        sys.exit(cmd_redo_score(args[1:]))
    elif args and args[0] == "statusline":
        # The status line's cache refresh (started by the status line itself).
        from llm_router.statusline_refresh import cmd_statusline
        sys.exit(cmd_statusline(args[1:]))
    elif args and args[0] == "mod":
        # The Claude Code receipt band mod: install / uninstall and its host calls.
        from llm_router.receipt_band import cmd_mod
        sys.exit(cmd_mod(args[1:]))
    elif args and args[0] == "invoice":
        from llm_router.commands.invoice import cmd_invoice
        sys.exit(cmd_invoice(args[1:]))
    elif args and args[0] == "cp":
        from llm_router.commands.cp import cmd_cp
        sys.exit(cmd_cp(args[1:]))
    elif args and args[0] == "routing":
        from llm_router.commands.routing import cmd_routing
        sys.exit(cmd_routing(args[1:]))
    elif args and args[0] == "profile":
        from llm_router.commands.profile import cmd_profile
        sys.exit(cmd_profile(args[1:]))
    elif args and args[0] == "init-claude-memory":
        from llm_router.cli_init_memory import run_init_claude_memory
        run_init_claude_memory()
    elif args and args[0] == "sessions":
        from llm_router.commands.sessions import cmd_sessions
        cmd_sessions(args[1:])
    elif args and args[0] == "okf":
        from llm_router.commands.okf import cmd_okf
        cmd_okf(args[1:])
    elif args and args[0] == "provider":
        from llm_router.commands.provider import cmd_provider
        cmd_provider(args[1:])
    elif args and args[0] == "inventory":
        # Read-only: what models this machine can run (never prints a secret).
        from llm_router.commands.inventory import cmd_inventory
        sys.exit(cmd_inventory(args[1:]))
    elif args and args[0] == "discover":
        from llm_router.commands.discover import cmd_discover
        sys.exit(cmd_discover(args[1:]))
    elif args and args[0] == "map":
        from llm_router.commands.map import cmd_map
        sys.exit(cmd_map(args[1:]))
    elif args and args[0] == "prefer":
        from llm_router.commands.prefer import cmd_prefer
        sys.exit(cmd_prefer(args[1:]))
    elif args and args[0] == "mode":
        from llm_router.commands.mode import cmd_mode
        sys.exit(cmd_mode(args[1:]))
    elif args and args[0] == "calibrate":
        # Short per-model capability probes; local-only unless --allow-paid.
        from llm_router.commands.calibrate import cmd_calibrate
        sys.exit(cmd_calibrate(args[1:]))
    elif args and args[0] == "local-check":
        # Measure the user's own local model on the bundled public benchmark (LC-6).
        from llm_router.commands.local_check import cmd_local_check
        sys.exit(cmd_local_check(args[1:]))
    elif args and args[0] == "eligibility":
        # Record a pre-registered text-job qualification (F124); dry run unless --apply.
        from llm_router.commands.eligibility import cmd_eligibility
        sys.exit(cmd_eligibility(args[1:]))
    elif args and args[0] == "resolve":
        # Inspect the resolver's decision for a tier + needs. Not live routing.
        from llm_router.commands.resolve import cmd_resolve
        sys.exit(cmd_resolve(args[1:]))
    elif args and args[0] == "semantic":
        from llm_router.commands.semantic import cmd_semantic
        sys.exit(cmd_semantic(args[1:]))
    elif args and args[0] == "doctor":
        from llm_router.commands.doctor import cmd_doctor
        sys.exit(cmd_doctor(args[1:]))
    elif args and args[0] == "quickstart":
        from llm_router.quickstart import main as _qs_main
        _qs_main()
    elif args and args[0] == "demo":
        from llm_router.commands.demo import cmd_demo
        sys.exit(cmd_demo(args[1:]))
    elif args and args[0] == "dashboard":
        from llm_router.commands.dashboard import cmd_dashboard
        sys.exit(cmd_dashboard(args[1:]))
    elif args and args[0] == "summary":
        # Session Summary Dashboard — rich terminal overview.
        # Flags: --since-hours N, --limit N, --markdown, --watch,
        #        --watch-interval N (seconds, default 5); --session [ID] (P35-4)
        rest = args[1:]
        if "--session" in rest:
            if "--watch" in rest:
                print("llm-router summary: --watch cannot be combined with --session "
                      "(the session block is a one-shot view)", file=sys.stderr)
                raise SystemExit(2)
            # P35-4: the session summary block, n + window on every figure. The id after the
            # flag, else session_id.txt.
            from llm_router import session_report
            i = rest.index("--session")
            sid = rest[i + 1] if i + 1 < len(rest) and not rest[i + 1].startswith("--") else None
            try:
                text = session_report.render(session_report.build(sid))
            except ValueError as exc:  # F116: an invalid id is refused, not rewritten
                print(f"llm-router summary: {exc}", file=sys.stderr)
                raise SystemExit(2) from None
            print(text, end="")
            raise SystemExit(0)
        from llm_router.observability.summary import cli_summary
        since = 24.0
        limit = 5000
        markdown = False
        watch = False
        watch_interval = 5.0
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--since-hours" and i + 1 < len(rest):
                since = float(rest[i + 1])
                i += 2
                continue
            if tok == "--limit" and i + 1 < len(rest):
                limit = int(rest[i + 1])
                i += 2
                continue
            if tok == "--markdown":
                markdown = True
                i += 1
                continue
            if tok == "--watch":
                watch = True
                i += 1
                continue
            if tok == "--watch-interval" and i + 1 < len(rest):
                watch_interval = float(rest[i + 1])
                i += 2
                continue
            i += 1
        raise SystemExit(cli_summary(
            since_hours=since, limit=limit, markdown=markdown,
            watch=watch, watch_interval=watch_interval,
        ))
    elif args and args[0] == "tui":
        # T-18: this raised a raw `ModuleNotFoundError: No module named 'textual'`
        # traceback at the user. `textual` is a DECLARED optional extra — the
        # command is absent by design on a default install — so the honest
        # response names the extra and the command to install it, not a stack
        # trace that reads like a bug in llm-router.
        try:
            from llm_router.dashboard.tui import run as _tui_run
        except ImportError as exc:
            missing = getattr(exc, "name", "") or "textual"
            print(
                f"llm-router tui needs the optional '{missing}' dependency.\n"
                f"\n"
                f"  pip install 'llm-routing[tui]'\n"
                f"\n"
                f"Everything else works without it; `llm-router status` and "
                f"`llm-router dashboard` cover the same data.",
                file=sys.stderr,
            )
            sys.exit(1)
        _tui_run()
    elif args and args[0] == "test":
        from llm_router.commands.test import cmd_test
        sys.exit(cmd_test(args[1:]))
    elif args and args[0] == "onboard":
        from llm_router.commands.onboard import cmd_onboard
        sys.exit(cmd_onboard(args[1:]))
    elif args and args[0] == "config":
        from llm_router.commands.config import cmd_config
        sys.exit(cmd_config(args[1:]))
    elif args and args[0] == "init-policy":
        from llm_router.cli_init_policy import run_init_policy_wizard
        run_init_policy_wizard()
    elif args and args[0] == "set-enforce":
        from llm_router.commands.set_enforce import cmd_set_enforce
        sys.exit(cmd_set_enforce(args[1:]))
    elif args and args[0] == "team":
        from llm_router.commands.team import cmd_team
        sys.exit(cmd_team(args[1:]))
    elif args and args[0] == "budget":
        from llm_router.commands.budget import cmd_budget
        sys.exit(cmd_budget(args[1:]))
    elif args and args[0] == "replay":
        from llm_router.commands.replay import main as _replay_main
        sys.exit(_replay_main(args[1:]))  # CFG-010: propagate the exit code
    elif args and args[0] == "verify":
        # CHZ-PKG-005: propagate verify's exit code. main() returns 1 when any
        # health check fails; discarding it made `llm_router verify` always exit 0,
        # so a CI/install gate keying on the exit code treated a broken install
        # as healthy.
        from llm_router.commands.verify import main as _verify_main
        sys.exit(_verify_main(args[1:]))
    elif args and args[0] == "audit":
        from llm_router.commands.audit import main as _audit_main
        sys.exit(_audit_main(args[1:]))
    elif args and args[0] == "run":
        # Router-owned tool layer, phase 1: propose-only, sandboxed, local Ollama.
        from llm_router.commands.run import cmd_run
        sys.exit(cmd_run(args[1:]))
    elif args and args[0] == "last":
        from llm_router.commands.last import main as _last_main
        sys.exit(_last_main(args[1:]))  # CFG-010: propagate the exit code
    elif args and args[0] == "why":
        from llm_router.commands.why import main as _why_main
        sys.exit(_why_main(args[1:]))
    elif args and args[0] == "gc":
        from llm_router.commands.gc import main as _gc_main
        sys.exit(_gc_main(args[1:]))
    elif args and args[0] == "soak":
        from llm_router.commands.soak import cmd_soak
        sys.exit(cmd_soak(args[1:]))
    elif args and args[0] == "gain":
        # M-12. `commands/gain.py` has been a complete implementation
        # (`show_gain`) the whole time and was never wired to the CLI, while
        # `commands/demo.py` told users to run it. A command that is advertised
        # and unreachable is worse than one that does not exist: the user
        # concludes the tool is broken rather than that the docs are.
        from llm_router.commands.gain import show_gain
        _period = args[1] if len(args) > 1 and not args[1].startswith("-") else "week"
        if _period not in ("today", "week", "month", "all"):
            print(f"unknown period {_period!r}; expected today|week|month|all",
                  file=sys.stderr)
            sys.exit(2)
        print(show_gain(_period))
        sys.exit(0)
    elif args and args[0] == "learn":
        from llm_router.commands.learn import main as _learn_main
        sys.exit(_learn_main(args[1:]))
    elif args and args[0] == "retrospect":
        from llm_router.commands.retrospect import main as _retrospect_main
        sys.exit(_retrospect_main(args[1:]))  # CFG-010: propagate the exit code
    elif args and args[0] == "snapshot":
        from llm_router.commands.snapshot import main as _snapshot_main
        sys.exit(_snapshot_main(args[1:]))  # CFG-010: propagate the exit code
    elif args and args[0] == "stats":
        from llm_router.commands.stats import cmd_stats
        sys.exit(cmd_stats(args[1:]))
    elif args and args[0] == "savings":
        from llm_router.commands.savings_report import history_main as _savings_history_main
        sys.exit(_savings_history_main(args[1:]))
    elif args and args[0] == "savings-report":
        from llm_router.commands.savings_report import main as _savings_report_main
        sys.exit(_savings_report_main(args[1:]))
    elif args and args[0] == "benchmark":
        from llm_router.commands.benchmark import cmd_benchmark
        sys.exit(cmd_benchmark(args[1:]))
    elif args and args[0] == "test-delta":
        from llm_router.test_delta import main as _td_main
        sys.exit(_td_main(args[1:]))
    elif args and args[0] == "judge":
        from llm_router.commands.judge import main as _judge_main
        sys.exit(_judge_main(args[1:]))
    elif args and args[0] == "migrate":
        from llm_router.commands.migrate import main as _migrate_main
        sys.exit(_migrate_main(args[1:]))
    elif args and args[0] == "team-sync":
        from llm_router.commands.team_sync import main as _team_sync_main
        sys.exit(_team_sync_main(args[1:]))
    elif args and args[0] == "policy":
        from llm_router.commands.policy import cmd_policy
        sys.exit(cmd_policy(args[1:]))
    elif args and args[0] == "explain-dashboard":
        from llm_router.commands.explain_dashboard import cmd_explain_dashboard
        sys.exit(cmd_explain_dashboard(args[1:]))
    elif args:
        # GH#61: an unrecognized args[0] used to fall through to the final
        # `else` below and silently start the MCP stdio server, which then
        # hangs forever waiting for JSON-RPC input on a bare terminal. Any
        # non-empty, unmatched subcommand belongs here instead — never in
        # the server-startup branch.
        import difflib

        suggestion = difflib.get_close_matches(args[0], _KNOWN_SUBCOMMANDS, n=1)
        msg = f"llm-router: unknown command '{args[0]}' — see 'llm-router --help'"
        if suggestion:
            msg += f" (did you mean '{suggestion[0]}'?)"
        print(msg, file=sys.stderr)
        sys.exit(2)
    else:
        # Default: start the MCP server (original behavior). Only reached
        # when no CLI arguments were given at all — this is the documented
        # `llm-router` (no args) behavior.
        from llm_router.server import main as _mcp_main
        _mcp_main()


if __name__ == "__main__":
    main()
