---
id: AUD1218-CLAUDE-CONFIG-DIR
status: fixed in this change
---
## AUD1218-CLAUDE-CONFIG-DIR. `CLAUDE_CONFIG_DIR` was ignored by the installer and by the hooks

- **Symptom.** On a machine where Claude Code runs with `CLAUDE_CONFIG_DIR` set (a managed work
  laptop, a second profile), `llm-router install` reported success and wrote hooks, rules,
  `settings.json` entries and the MCP entry into `~/.claude` and `~/.claude.json`. Claude Code
  did not read any of them, so no hook ran and nothing was routed. `install --check` and
  `verify` looked in `~/.claude` too, so they agreed with the install and not with the host.
- **Cause.** `install_hooks.claude_dir()` resolved `LLM_ROUTER_CLAUDE_DIR`, then the
  `LLM_ROUTER_HOME` sandbox, then `~/.claude`; `claude_json_path()` was always a sibling of that
  directory. `CLAUDE_CONFIG_DIR` was never read. The hooks (`session-start.py`,
  `auto-route.py`, `enforce-route.py`, `cc-usage-track.py`) and several readers composed
  `Path.home() / ".claude"` themselves.
- **What Claude Code does (measured, Claude Code 2.1.339, clean room, no credentials).**
  With `CLAUDE_CONFIG_DIR` set and non-empty, everything lives inside it: `settings.json` (its
  hooks fired; the hooks in `~/.claude/settings.json` did not), `.claude.json` (written there
  by `claude mcp add --scope user`), `projects/` transcripts. With the variable unset or empty
  the directory is `~/.claude` and `.claude.json` is its sibling in the home directory. When
  the variable names `~/.claude` itself, `.claude.json` still moves inside. A leading `~` in the
  value is not expanded. A hook process inherits the variable.
- **Fix.** `paths.claude_config_dir()` is that rule in one place. `claude_dir()` uses it after
  `LLM_ROUTER_CLAUDE_DIR` and the `LLM_ROUTER_HOME` sandbox (the sandbox stays ahead, so a
  sandboxed run on a machine that sets the variable cannot write the real config), and
  `claude_json_path()` returns `$CLAUDE_CONFIG_DIR/.claude.json` when the variable is set. The
  four hooks read the variable inline (no import added). The readers on the verify and
  status path follow the same rule: `commands/verify.py`, `hook_health.py`,
  `hook_deadlock_detector.py`, `commands/resolve.py`, `proxy_liveness.py`,
  `statusline_segments.py` and `northstar.py` (the transcript directory the status line
  figures read). `install()` and `install --check` print `Claude config directory: <path>`,
  and the `.claude.json` action lines name the real file.
- **Not fixed here.** `claude_jsonl_usage.py` (an import-time constant), `retrospective.py`,
  `codex_agent.py`, `context_pack.py` (`_is_private`), `commands/doctor.py` (the loophole
  check), `claude_creds.py` (`.credentials.json`), `host_detect.py`, `text_job_bind/ledger.py`,
  `groundtruth_sources.py` and `hook_deadlock_checker.py` (developer tools, not on the
  install, verify, status or hook path) and user-facing strings that still say `~/.claude`.
- **Test.** `tests/test_aud1218_claude_config_dir.py`: with `CLAUDE_CONFIG_DIR=<tmp>/cfg` and
  `HOME=<tmp>/home` the real `install()` writes `settings.json`, the hooks, the rules and
  `.claude.json` into `<tmp>/cfg` and creates nothing under `<tmp>/home/.claude`; the
  `auto-route.py` hook, run as a process, finds the installed hook in `<tmp>/cfg/hooks`; the
  `cc-usage-track.py` hook reads an agent definition from `<tmp>/cfg/agents`; the sandbox still
  wins over the variable.
