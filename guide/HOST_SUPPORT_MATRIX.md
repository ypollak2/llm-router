# LLM Router — Host Support Matrix

This page documents **exactly which features work where**, without sugar-coating limitations. Pick your editor, know what you get.

## Status by host (read this first)

Each row is one line, so a later live measurement changes one row. Evidence, both kept outside this repo:

- **Live column:** re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run per host per set
  (probe sets v1 and v2). The "before" figures are the 2026-12-09 host-parity audit on 16.3.0 (`PARITY.md` §2).
  Pass counts do **not** separate hosts: probe set v2 failed its pre-registered acceptance check (with the local
  model `qwen4:q2kxl`, 16 GB resident (`ollama ps` in every run's `meta.json`), not a small model, as the host model, Pi and OpenCode passed 12/12, the
  same as real Claude). The routed-call and attribution counts are the evidence that separates hosts.
- **Config column:** real-binary install checks, llm-router 16.5.0, 2026-12-11 04:29–04:33 UTC, isolated prefixes
  with temp HOMEs, no model calls. "Reads the installed config (listed)" means the host's own `mcp list` (or
  equivalent) read the file the installer wrote and listed `llm_router`; it does not show that the server
  connected. "Connected" is claimed only where the host showed the connection.

The per-fix summaries are `docs/bugs/PARITY-*.md`. No savings figure is claimed for any host.

| Host | Install command | Writes | Host reads the installed config | Live run (N=12 per probe set) |
|---|---|---|---|---|
| Claude Code | `llm-router install` | hooks, MCP, statusline | yes | yes (the live install's hooks, with scoped zero-Claude for edit prompts switched on): v1 11/12 passed (16.3.0 on 2026-12-09: 5/12, the hook blocked turns), the hook answered 5 of 12 v1 turns; v2 12/12 passed, 38 routed llm-router calls in 5 of 12 probes |
| Claude Desktop (chat app) | plain `llm-router install` writes it; `--host desktop` only prints a snippet | MCP server in `claude_desktop_config.json` | not checked (GUI) | **no** (GUI app). MCP tools only; no hooks on the chat surface |
| Codex CLI | `llm-router install --host codex` | MCP, `UserPromptSubmit` / `PostToolUse` / `Stop` hooks, `PreToolUse` hold, `AGENTS.md` block | yes (hooks trusted; 12 `UserPromptSubmit` + 12 `Stop` hook rows per set, host `codex`) | yes: 12 routed llm-router calls in 11 of 12 probes in each set; all 12 MCP ledger rows per set carry host `codex` (2026-12-09 on 16.3.0: 12 of 12 were `unknown:mcp`); v1 10/12 passed, v2 11/12. Prompt hint + MCP pull. The `PreToolUse` hold ran live in `suggest` mode only, which does not block: the prompt hook logged a hold row (suggest mode; nothing held) in 12 of 12 probes per set, the `PreToolUse` hook logged 12 llm-router door calls per set (in 11 of 12 probes) and logged a release in 10 of 12 probes (v1) and 9 of 12 (v2); the blocking modes were not exercised live |
| Pi | `llm-router install --host pi` | MCP server in `~/.pi/agent/mcp.json` | not checked: the installer's own file was not run with Pi (the live run used a hand-written `mcp.json`) | Ran live, 0 routed calls (Pi): ran as a host, llm-router configured, **no llm-router call recorded** in 24 probes (no usage ledger was created in the run, and MCP tool calls do not show in Pi's text output); v1 11/12 passed, v2 12/12; the local model (`qwen4:q2kxl`) was the host model |
| OpenCode | `llm-router install --host opencode` | `opencode.json` `mcp.llm_router` (1.x) / `mcp.servers.llm_router` (2.x) + `instructions` | config read, OpenCode 1.19.6; connection failed in the check (llm-router not on the test PATH) (fix: PR #1039) | Ran live, 0 routed calls (OpenCode): ran as a host with a hand-written config, llm-router configured, **no llm-router call recorded** in 24 probes (no usage ledger was created in the run, and MCP tool calls do not show in OpenCode's text output); v1 11/12 passed, v2 12/12; the local model (`qwen4:q2kxl`) was the host model |
| Qwen Code | `llm-router install --host qwen-code` | MCP + `UserPromptSubmit` / `PreToolUse` hooks in `~/.qwen/settings.json` | reads the installed config (listed), Qwen Code 0.29.7; connected: not shown (the check swaps the server for a stub command). Earlier (2026-12-09, stub model) the hooks fired | Ran live, 0 routed calls (Qwen Code): ran as a host on installer output (Qwen Code 0.29.7, isolated prefix); v1 12/12 passed, v2 11/12; the llm-router hooks ran on every prompt: v1 12 `UserPromptSubmit` + 50 `PreToolUse` hook ledger rows, v2 12 + 155 (155 = every tool call in the v2 session transcripts; the v1 transcripts were not kept); the rows carry no host field; the route hint reached the model's context in 12 of 12 probes per set; 0 llm-router MCP calls in the session transcripts, and no llm-router call recorded (the usage query found no usage table); the local model (`qwen4:q2kxl`) was the host model |
| OpenClaw | `llm-router install --host openclaw` | `mcp.servers.llm_router` in `openclaw.json` + `AGENTS.md` rules | reads the installed config (listed), OpenClaw 2026.12.6; connected: not shown (fix: PR #1039) | **no** (no model turn run) |
| GitHub Copilot CLI | `llm-router install --host copilot-cli` | `~/.copilot/mcp-config.json`, `copilot-instructions.md`, `hooks/llm-router.json` | reads the installed config (listed), Copilot CLI 1.0.123; connected: not shown | **no** (no model turn run; needs a Copilot login) |
| Factory Droid | `llm-router install --host factory` (alias `droid`) | `~/.factory/mcp.json` + `hooks.json` | **not checked** (Droid not installed) | **no** (needs a Factory login) |
| Hermes Agent | `llm-router install --host hermes` | `mcp_servers` + `pre_llm_call` / `pre_tool_call` hooks in `~/.hermes/config.yaml` | **connected** (`hermes mcp test` discovered 12 llm-router tools), hermes-agent 0.19.0 (PyPI) | **no** (no model turn run) |
| Hermes Desktop | same config as Hermes Agent (expected, not verified) | same | **not checked** (GUI not launched). Hermes Desktop is the official Nous Research desktop app for Hermes Agent | **no** |

"Not measured live" is not "does not work". It means no number exists for it yet.
Hosts the audit also looked at that have **no** `llm-router install` target: Cline, Oh My Pi, DeepSeek Harness, Poolside.

## Feature Availability by Host

| Feature | Claude Code | Codex CLI | Gemini CLI | Qwen Code | Pi (pi.dev) | VS Code/Cursor | Terminal dashboard | Local CLI |
|---------|:-----------:|:---------:|:----------:|:---------:|:-----------:|:--------------:|:-------:|:---------:|
| **Auto-Routing Hooks** | ✅ Full | ⚠️ Prompt hook + tool hold; hold measured live in non-blocking mode only* | ⚠️ Prompt hook only | ⚠️ Prompt + tool hooks ran; hint delivered, no routed call recorded† | ❌ None (MCP only) | 🔜 Not yet | ❌ No | ✅ Limited |
| **Session-End Tracking** | ✅ Yes | ❌ No | ✅ Yes | ❌ No | 🔜 Not yet | ❌ No | ❌ No | ✅ Manual |
| **Quota Pressure Display** | ✅ Yes | ❌ No | ✅ Yes | ❌ No | ❌ No | ❌ No | ❌ No | ❌ No |
| **MCP tools (direct)** | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes |
| **Cost Optimization** | ✅ — | ⚠️ Opt-in* | ✅ — | ⚠️ No routed call recorded in the live run† | ⚠️ Routed calls only | ⚠️ Partial* | ❌ No | ✅ Manual |
| **Free-First Routing** | ✅ Yes | ⚠️ Opt-in | ✅ Yes | ⚠️ No routed call recorded in the live run† | ⚠️ Routed calls only | ⚠️ Opt-in | ❌ No | ⚠️ Opt-in |
| **Saved Usage Analytics** | ✅ Yes | ⚠️ Routed calls only | ✅ Yes | ⚠️ Routed calls only | ⚠️ Routed calls only | ⚠️ Manual** | ❌ No | ✅ Yes |
| **Decision Replay** | ✅ Yes | ⚠️ Routed calls only | ✅ Yes | ⚠️ Routed calls only | ⚠️ Routed calls only | ❌ No | ❌ No | ✅ Yes |

**Legend:**
- ✅ **Yes** — Fully supported, automatic
- ⚠️ **Partial** — Limited or requires configuration
- 🔜 **Not yet** — *the host supports this; llm-router has not shipped it*
- ❌ **No** — Not possible on this host
- *Codex: the prompt-routing hook (`UserPromptSubmit`) is installed and on by default. `llm-router install --host codex` also installs a `PreToolUse` hold (`codex-pre-tool.py`, same `LLM_ROUTER_ENFORCE` policy as Claude Code), tested with Codex-shaped payloads in a subprocess. Live (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run) it ran in `suggest` mode only, which does not block: the prompt hook logged a hold row (suggest mode; nothing held) in 12 of 12 probes per set, the `PreToolUse` hook logged 12 llm-router door calls per set (in 11 of 12 probes) and logged a release in 10 of 12 probes (v1) and 9 of 12 (v2); the blocking modes were not exercised live; `hosts/events.py:routing_ready("codex")` stays False: the 2026-12-11 live run did not capture the tool-event payload keys*
- *Gemini CLI: the prompt-routing hook (`UserPromptSubmit`) is installed and on by default; tool-call enforcement (`PreToolUse`) is not implemented — `hosts/events.py:routing_ready("gemini-cli")` is False*
- †*Qwen Code: push + pull (`llm-router install --host qwen-code`). Hook firing verified with a stub model on qwen-code 0.29.7 (prompt hint delivered as `additionalContext`, `PreToolUse` ran). Live run on installer output (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run, local `qwen4:q2kxl` as the host model): the hooks ran on every prompt (12 `UserPromptSubmit` rows per set) and wrote 50 (v1) and 155 (v2) `PreToolUse` rows (155 = every tool call in the v2 session transcripts), the route hint reached the model's context in 12 of 12 probes per set, and the session transcripts show 0 llm-router MCP calls in 24 probes. There is no PostToolUse/Stop telemetry for it yet*
- *Factory Droid (`llm-router install --host factory`, alias `droid`): install + hooks shipped from docs; unmeasured (needs Factory login). Writes `~/.factory/mcp.json` and `~/.factory/hooks.json` (`UserPromptSubmit` routing context, `PreToolUse` enforcement via a tool-name adapter); Droid was not run, so no routing or enforcement result inside Droid is claimed*
- *VS Code/Cursor: Manual routing via MCP tools, no automatic native-turn hooks
- **Manual analytics requires running `llm-router snapshot` periodically

### Why "not yet" is a separate row from "no"

Until recently, Claude Code was the only host that let anything intercept a
prompt before the model saw it, and this page said "❌ No" for the others. That
is no longer true, and the distinction matters: **❌** means the host cannot do
it, **🔜** means we haven't built it.

| Host | Prompt-interception hook | Can it block? | Status here |
|---|---|:---:|---|
| Claude Code | `UserPromptSubmit` | yes | shipped |
| Codex CLI | `UserPromptSubmit`, `PreToolUse` | yes — `{"decision":"block"}`; `PreToolUse` deny | shipped (`llm-router install`; hook trust records written to config.toml); the `PreToolUse` hold ran live only in `suggest` mode, which does not block (re-measure 2026-12-11, N=12 per probe set); blocking not exercised live |
| Cursor | `beforeSubmitPrompt` | yes | not yet |
| Gemini CLI | `UserPromptSubmit` | yes | shipped |
| Qwen Code | `UserPromptSubmit` (+ `PreToolUse` deny) | yes | shipped (`llm-router install --host qwen-code`); firing verified with a stub model; live run (re-measure 2026-12-11, llm-router 16.5.0, one run, N=12 per probe set): hooks ran on every prompt, hint in context 12 of 12 probes per set, 0 llm-router MCP calls in the session transcripts |
| GitHub Copilot CLI | `sessionStart` (context) + `preToolUse` (deny); `userPromptSubmitted` output is dropped by the CLI | `preToolUse` only (`permissionDecision: "deny"`) | hooks shipped (`llm-router install --host copilot-cli` writes `~/.copilot/hooks/llm-router.json`), unmeasured (needs Copilot login); door-call release unmeasured (Copilot's MCP tool-name form is assumed); contract from docs.github.com/en/copilot/reference/hooks-configuration, read 2026-12-10 |
| Factory Droid | `UserPromptSubmit` | per docs, untested | install + hooks shipped from docs; unmeasured (needs Factory login) |

Codex hooks are enabled by default and its `PreToolUse` can additionally
*rewrite* tool arguments via `updatedInput`, which the Claude Code path cannot.
Cursor's hooks are project-scoped (`.cursor/hooks.json`) with no plugin-root
variable, and its **cloud agents run project hooks but not prompt hooks** — so
auto-routing will not apply to cloud agents even after the port lands.

The machine-readable version of this table is
`llm_router.hosts.events`, which also records which payload fields have been
verified against a real run of each host versus only read off a docs page.
`routing_ready(host)` is the function this page's first row should agree with.

---

## Host Details

### 🔴 Claude Code (Recommended)

**Tier: Full Cost Optimization**

The best-supported host. Hooks run automatically, tracking happens seamlessly.

**Activation:**
```bash
llm-router install
```

**Features:**
- ✅ Auto-routing hooks (detect task type, route automatically)
- ✅ Session tracking (every decision logged automatically)
- ✅ Quota pressure display (real-time Claude subscription %)
- ✅ Hook health checks (auto-restart if needed)
- ✅ Decision replay (re-run past prompts with different models)

**Cost savings:** not measured — see
[audit/CRITICAL_2026-09-24_local_models_do_no_work.md](../audit/CRITICAL_2026-09-24_local_models_do_no_work.md).

**Why it's best:**
- Hooks have full access to Claude Code's runtime
- Session-level tracking captures every decision
- Real-time quota data from Claude subscription
- No manual routing needed

**Limitations:**
- Hooks only run in Claude Code (not VS Code or Cursor)

---

### 🟡 Codex CLI (prompt-routing hook + tool hold; hold measured live in non-blocking mode only)

**Tier: Automatic Routing (push) + MCP**

OpenAI's agent runner. `llm-router install` detects Codex and wires it the
same way it wires Claude Code, so routing works in both directions: cheap
work from Claude Code lands on the ChatGPT seat, hard work from Codex lands
on the Claude seat.

**Activation:**
```bash
llm-router install            # auto-detects Codex; or: --host codex
llm-router doctor             # Codex CLI section + Seats table
```

**What is written (verified against Codex 0.153):**
- `~/.codex/config.toml` — `[mcp_servers.llm_router]` (via `codex mcp add`, TOML
  fallback) and a `[hooks.state."…"] trusted_hash` record per hook. Codex
  silently skips a hook without that record; earlier installers never wrote it.
- `~/.codex/hooks.json` — `UserPromptSubmit` → auto-route (the ⚡ ROUTE hint),
  `PreToolUse` → the tool hold, `PostToolUse` → telemetry.
- `~/.codex/AGENTS.md` — a marked block of routing rules, replaced on re-run.

Earlier versions wrote `config.yaml`, `config.json`, `rules/llm_router.md`
and `instructions.md`. Codex reads none of them; install removes ours.

**Features:**
- ✅ Push routing: the same ⚡ ROUTE hint Claude Code gets, on every prompt
- ✅ MCP routing via `llm(task=...)`, `llm_route` and the other routed tools
- ✅ Codex injected as free tier 1 in all chains
- ✅ Cost tracking via SQLite; decision analytics

**Limitations:**
- Requires Codex CLI installed locally
- The `PreToolUse` hold is written from Codex's source and docs and tested with Codex-shaped payloads. In the live re-measure (2026-12-11, llm-router 16.5.0, N=12 per probe set, one run) it ran only in `suggest` mode, which does not block (hold row logged, nothing held, in 12 of 12 probes per set, 12 door calls per set in 11 of 12 probes, release logged in 10 of 12 probes v1 and 9 of 12 v2); no live run has exercised a blocking mode
- MCP ledger rows from Codex were `unknown:mcp` in the 2026-12-09 audit (16.3.0); on 16.5.0 all 12 rows per probe set carry host `codex` (re-measure 2026-12-11, N=12 per probe set)
- No native Codex turn/token metering in `llm_session_spend`
- Gateway mode (`--mode gateway`) is opt-in: the gateway does not yet speak
  Codex's "responses" wire format

### 🟡 Gemini CLI (prompt-routing hook; no tool-call enforcement)

**Tier: Automatic Routing (push) + MCP**

Google's agent runner. `llm-router install --host gemini-cli` wires the same
push-routing hook Claude Code gets; the tool-call enforcement hook does not
exist for this host (`hosts/events.py:routing_ready("gemini-cli")` is False).

**Activation:**
```bash
llm-router install --host gemini-cli
```

**Features:**
- ✅ Push routing: the prompt hook (`gemini-cli-auto-route.py`) is installed and on by default
- ✅ Session tracking (cost breakdown logged)
- ✅ Gemini models in primary chains
- ✅ Free-first routing (Ollama → Gemini Flash → GPT-4o)
- ✅ Budget tracking

**Cost savings:** not measured (see the Claude Code section above).

**Why it's good:**
- Gemini CLI runtime is stable and fast
- Google's free tier (1M tokens/day) available
- Works alongside Claude subscription
- Good for cost-conscious teams

**Limitations:**
- Tool-call enforcement (`PreToolUse`) is not implemented for Gemini CLI, so `enforce-route` is Claude Code only
- Gemini Free tier has daily limits
- No real-time quota display
- Requires Gemini account setup

---

### 🟡 Qwen Code (push + pull; ran live, hooks ran, no routed call recorded)

**Tier: Automatic Routing (push) + MCP**

QwenLM's agent CLI. Its hook system mirrors Claude Code's, so the shared
`auto-route` / `enforce-route` hooks run behind one thin dispatcher
(`hooks/qwen-code-hook.py`, the `qwen_code` hook dialect).

**Activation:**
```bash
llm-router install --host qwen-code      # alias: --host qwen
qwen mcp list                            # llm_router listed
```

**What is written** (merged into `~/.qwen/settings.json`; your other settings,
servers and hooks are kept; `llm-router uninstall` removes only these):
- `mcpServers.llm_router` — the MCP server.
- `hooks.UserPromptSubmit` → `~/.llm-router/hooks/qwen-code-hook.py` → auto-route
  (the ROUTE hint arrives as `additionalContext`).
- `hooks.PreToolUse` → the same dispatcher → enforce-route (a held tool call is
  denied with `permissionDecision: "deny"`).

`llm-router doctor` reports the Qwen Code section when the host is present.

**Evidence (2026-12-09, qwen-code 0.29.7, isolated prefix, stub OpenAI-compatible
server instead of a model):** the hook fired, its context reached the model
request, `PreToolUse` ran and read Qwen's `run_shell_command` as read-only Bash.
Payload keys come from that real run (`tests/fixtures/qwen_code_*.json`).

**Live run (re-measure 2026-12-11, llm-router 16.5.0, qwen-code 0.29.7 on installer output, isolated
prefix, N=12 per probe set, one run, local `qwen4:q2kxl` as the host model):** v1 12/12 passed, v2 11/12;
the hooks ran on every prompt: v1 12 `UserPromptSubmit` + 50 `PreToolUse` hook ledger rows, v2 12 + 155 (155 = every
tool call in the v2 session transcripts; the v1 transcripts were not kept); the rows carry no host field. The route
hint reached the model's context in 12 of 12 probes per set. The session transcripts show 0 llm-router MCP calls in
24 probes, and no llm-router call was recorded (the usage query found no usage table).

**Limitations:**
- In the live run the session transcripts show no llm-router MCP call (0 in 24 probes), so no routing result exists for Qwen.
- Not auto-wired by plain `llm-router install`; use `--host qwen-code`.
- No PostToolUse/Stop telemetry hook yet; `hosts/events.py` has no Qwen row.

---

### 🟡 Pi Coding Agent (MCP server only)

> **Status (v16, D-315):** `llm-router install --host pi`, or a plain `llm-router install` on a
> machine with Pi, adds `mcpServers.llm_router` to `~/.pi/agent/mcp.json` (the file and shape
> Pi 0.99.1 documents in its `docs/mcp.md`). Other servers and keys in the file are kept. A file
> that is not valid JSON, a symlink or read-only is refused and left unchanged. When the `pi`
> binary is on PATH both commands run `pi mcp list --json` (it starts every enabled server in the
> file) and print the result; `--host pi` exits 1 on a refusal or a failed check, and a plain or
> `--auto` install also records it in the install receipt (`skipped` without the binary). No hooks
> and no end-of-turn line: the Pi end-of-turn line is not built.

**Activation:**
```bash
llm-router install --host pi
pi mcp list        # lists llm_router when the install is loaded (not checked on 16.5.0)
```

**What works:** the llm-router MCP tools, reached as `mcp__llm_router__<tool>` (through Pi's
`codemode` exposure by default).

**Limitations:**
- No hooks: nothing routes a prompt automatically; the model has to call the tools.
- No end-of-turn line yet.
- Pi's native model isn't tracked by llm-router (only routed calls).
- `llm-router uninstall` removes the `llm_router` entry and nothing else.

---

### 🟡 Hermes Agent and Hermes Desktop (Nous Research)

> **Status (PARITY-HERMES):** `llm-router install --host hermes` (aliases `hermes-agent`,
> `hermes-desktop`) writes `mcp_servers.llm_router` and the `pre_llm_call` / `pre_tool_call` shell hooks
> into `~/.hermes/config.yaml` (`$HERMES_HOME` if set), and records the first-use approval Hermes asks for
> in `~/.hermes/shell-hooks-allowlist.json`. Other keys are kept; the file is rewritten with PyYAML, so
> its comments are dropped and the first write keeps a copy as `config.yaml.llm-router.bak`. A file that is
> not a YAML mapping, or is a symlink, is left unchanged. `llm-router uninstall` removes the `llm_router` entry and the
> hook commands the install recorded (see Limitations). `llm-router install --host all` skips Hermes when neither the `hermes` binary nor
> `~/.hermes` exists.

| Host | Install | Hooks | MCP load | Routing |
|------|---------|-------|----------|---------|
| Hermes Agent | `llm-router install --host hermes` | `pre_llm_call` adds a route hint; `pre_tool_call` holds `web_search`, `web_extract` and `delegate_task` (`hard`/`strict`: also `terminal`, `execute_code`, `write_file`, `patch`) until a routing door call carries the request | `hermes mcp test llm_router` connected and listed the tools, hermes-agent 0.19.0 (PyPI) in an isolated prefix with a temp HOME, 2026-12-09, one run (`tests/test_hermes_host.py`); again on llm-router 16.5.0, 2026-12-11: connected, `Tools discovered: 12` | **unmeasured** (no model turn run) |
| Hermes Desktop | same config as Hermes Agent (expected, not verified) | same hooks | **unmeasured**: GUI not launched, Desktop code not read | **unmeasured** |

**Why one config (expected, not verified):** Hermes Desktop is the official Nous Research Electron app for
the same agent. Per the `hermes_cli` source of hermes-agent 0.19.0 (read 2026-12-10), `hermes desktop` builds
and launches it against `hermes serve`, and every Hermes process resolves `get_hermes_home()` and reads
`load_config()` (`hermes_cli/main.py`, `hermes_constants.py`). Desktop's own code was not read and the app was
not run, so that it shares this config is an inference. The community app `fathah/hermes-desktop` is a
different project and was not examined.

**Limitations:**
- The MCP server needs the `[mcp]` extra of hermes-agent (`pip install "hermes-agent[mcp]"`).
- The tool hold is only opened when `mcp_servers` in `config.yaml` has an `llm_router` entry that is not
  `enabled: false` and whose `command` exists on the hook's PATH (otherwise no routing door exists and the
  hold would strand the session); `pre_tool_call` checks again. It cannot see whether the `[mcp]` extra is
  installed or whether the server connects: without the extra the entry looks fine, the door never appears,
  and a held tool stays vetoed until the next prompt or 1 hour. The veto message names the escape
  (`llm-router set-enforce off`, or `LLM_ROUTER_ENFORCE=off`).
- `llm-router uninstall` removes the whole `mcp_servers.llm_router` entry by name, also one you wrote by hand
  (install leaves such an entry as is). It removes only the hook commands recorded under that entry
  (`llm_router_owned_hooks`), or, for an entry without that record, commands that mention `hermes-hook.py`.
- Windows is untested: the hook command is quoted with `shlex` (POSIX rules, as Hermes parses it with
  `shlex.split`); a path with backslashes was not tried.
- Only hermes-agent 0.19.0 was run; 1.0.0 (latest) was read, not run.
- Hooks run on hermes-agent 0.19.0 (PyPI) and on v1.0.0 (GitHub, 2026-12-08, `agent/shell_hooks.py`
  read, not run): both accept `{"context": ...}` and `{"action": "block", "message": ...}`. v1.0.0 runs
  were not made.
- The hold is smaller than Claude Code's: it keys on Hermes tool names, not on the task, and it does not
  stop a model that answers in plain text.
- Whether routing through Hermes saves anything is not measured.

---

### 🟠 VS Code / Cursor (MCP Only)

**Tier: Manual Routing**

VS Code and Cursor don't run hooks automatically. llm-router is available as an MCP server—you manually invoke routing when needed.

**Activation:**
```bash
llm-router install --host vscode  # or --host cursor
```

**Features:**
- ✅ All 68 MCP tools available (llm_route, llm_query, llm_code, etc.)
- ✅ Manual invocation of routing tools
- ⚠️ No automatic hook-based routing
- ⚠️ No session tracking (unless you invoke tools)
- ⚠️ Analytics require manual snapshots

**Cost savings:** not measured (see the Claude Code section above).

**Why you might use it:**
- VS Code and Cursor are lighter weight than Claude Code
- You have fine-grained control over routing
- Works alongside other extensions
- No hook deadlock risk

**Limitations:**
- No auto-routing (you manually invoke `llm_route`)
- No session tracking unless you run `llm-router snapshot` manually
- Higher cognitive load (you pick tools, not automatic)
- Savings compared with Claude Code: not measured

**Recommendation:**
If you're already in VS Code/Cursor and want to try llm-router: use it. Savings on any host are not measured.

---

### 🟠 Claude Desktop (chat app; MCP only)

**Tier: Manual Routing**

The consumer chat app. Its **Code tab is Claude Code** and uses the Claude Code
row above (same `~/.claude/settings.json` hooks); this section is the chat surface only.

**Activation:** a plain `llm-router install` merges `mcpServers.llm_router` into
`claude_desktop_config.json`. `llm-router install --host desktop` (alias
`claude-desktop`) **only prints a snippet** and writes nothing. `llm-router uninstall` removes the entry.

**What works:** the llm-router MCP tools, when the model chooses to call them.
**What does not:** no hooks on the chat surface, no prompt interception, no hold,
no statusline. Desktop sets no session id; its MCP rows carry the host from `clientInfo`
(`claude_ai` / `claude_desktop`). That client name is taken from docs, not from a live handshake.
**Measured:** not measured live (GUI app); the registration and uninstall round-trip are unit-tested.

---

### 🟠 GitHub Copilot CLI (MCP + hooks; not measured live)

`llm-router install --host copilot-cli` writes `~/.copilot/mcp-config.json`,
`~/.copilot/copilot-instructions.md` and the hook file `~/.copilot/hooks/llm-router.json`
(`COPILOT_HOME` is honoured). Earlier versions wrote `~/.config/gh/copilot/...`, which the CLI never reads.
Copilot CLI does **not** auto-load this repo's `.claude-plugin/` manifest; it reads MCP servers from
`~/.copilot/mcp-config.json`, the workspace `.mcp.json` / `.github/mcp.json`, or a plugin. Its hooks
add session context and can deny a tool call; the `userPromptSubmitted` output is dropped by the CLI, so
there is no per-prompt route hint. The VS Code Copilot target (`--host copilot`) is a different product
with no hook system.
**Measured:** Copilot CLI 1.0.123 reads the installed config and `copilot mcp list` lists `llm_router` (llm-router 16.5.0, 2026-12-11, isolated prefix, temp HOME); connected: not shown; no model turn was run (needs a Copilot login).

---

### 🟠 Factory Droid (MCP + hooks; not measured live)

`llm-router install --host factory` (alias `droid`) merges `mcpServers.llm_router` into `~/.factory/mcp.json`
and `UserPromptSubmit` + `PreToolUse` entries into `~/.factory/hooks.json`. It does **not** run
`factory plugin install`; the `.factory-plugin/` manifest carries skills and metadata only.
Droid is closed source and was not installed for the audit: the file shapes come from Factory's
documentation (`droid plugin marketplace add` / `droid plugin install` are the plugin commands there),
and no routing or enforcement result inside Droid is claimed.

---

### ⚪ Terminal dashboard (Limited)

**Tier: Read-Only**

The terminal dashboard is read-only. You can view analytics, but it can't route or track live.

**Activation:**
```bash
llm-router dashboard
# Opens the terminal dashboard (TUI); `llm-router status` and `llm-router savings` print text
```

**Features:**
- ✅ Cost dashboards (view past routing decisions)
- ✅ Analytics (see which models saved money)
- ✅ Decision replay (inspect past decisions)
- ❌ No live routing
- ❌ No prompt access

**Use case:** Reviewing costs after work, not for active development.

---

### 🟢 Local CLI (Development)

**Tier: Command-Line Tool**

Use llm-router directly from the shell. Useful for scripting and batch operations.

**Activation:**
Already installed with `pip install llm-routing`

**Features:**
- ✅ `llm-router route <prompt>` — Route a single prompt
- ✅ `llm-router snapshot` — Capture analytics
- ✅ `llm-router budget` — Check spending
- ✅ `llm-router verify-hooks` — Validate hook health
- ⚠️ No continuous tracking (only explicit calls)

**Use case:** Scripting, batch processing, verification.

---

## Honest Comparison: Which Host for You?

### "I want maximum cost savings"
→ **Claude Code** (auto-hooks; savings not measured)

### "I'm already in Codex"
→ **Codex CLI** (the prompt hook adds the route hint on every prompt; the model still has to call the tool; a tool hold is installed but not yet measured; native turns are not tracked)

### "I want to use Gemini for free tier"
→ **Gemini CLI** (free tier included; prompt hook only, no tool-call enforcement)

### "I want to use Pi's coding agent"
→ **Pi** — `llm-router install --host pi` adds the MCP server only; the model has to call it (see the Pi section)

### "I prefer VS Code"
→ **VS Code MCP** (manual routing, low friction; savings not measured)

### "I want to check costs after work"
→ **Terminal dashboard** (`llm-router dashboard`, read-only analytics)

### "I'm scripting or batch processing"
→ **Local CLI** (explicit routing per call)

---

## Feature Deep-Dives

### Auto-Routing Hooks

**Supported on:**
- Claude Code ✅
- Codex CLI ⚠️ (prompt hook + tool hold; hold measured live in non-blocking mode only)
- Gemini CLI ⚠️ (prompt hook only; no tool-call enforcement)
- Pi (pi.dev) ❌ (MCP only: nothing routes a prompt automatically)
- Hermes Agent / Hermes Desktop ⚠️ (install + hooks; routing unmeasured)
- VS Code/Cursor ❌
- Terminal dashboard ❌
- Local CLI ⚠️ (manual only)

Hooks run **before** Claude's tool calls, analyzing the prompt to decide if routing is needed. Works only on hosts with runtime hooks support.

### Session Tracking

**Supported on:**
- Claude Code ✅ (automatic)
- Codex CLI ⚠️ (routed MCP calls only)
- Gemini CLI ✅ (automatic)
- Pi (pi.dev) ❌ (no hooks; only routed MCP calls are logged)
- VS Code/Cursor ❌ (would need manual invocation)
- Terminal dashboard ❌
- Local CLI ✅ (manual `llm-router snapshot`)

Automatic session tracking logs every routing decision for analytics. Manual tracking requires periodic snapshots.

### Cost Optimization Quality

**Savings by host:** not measured (see the Claude Code section above).

| Host | Best Case | Typical | Worst Case | Notes |
|------|-----------|---------|-----------|-------|
| Claude Code | — | — | — | Prompt hook adds the hint; `PreToolUse` hold (what it blocks depends on `LLM_ROUTER_ENFORCE`) |
| Codex CLI | — | — | — | Prompt hook adds the hint; tool hold measured live in non-blocking `suggest` mode only |
| Gemini CLI | — | — | — | Prompt hook installed; tool-call enforcement not implemented |
| Factory Droid | — | — | — | `llm-router install --host factory` writes `~/.factory/mcp.json` + `hooks.json` (prompt hook + `PreToolUse` enforcement); built from Factory's docs, unmeasured (needs Factory login) |
| Pi (pi.dev) | — | — | — | MCP only; no llm-router call recorded in 24 probes (no usage ledger was created; re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, hand-written `mcp.json`) |
| VS Code/Cursor | — | — | — | Only when you invoke tools |
| Terminal dashboard | — | — | — | Read-only—no active routing |
| Local CLI | — | — | — | Scripting only—not continuous |

---

## Frequently Asked Questions

### "Can I run llm-router on multiple hosts at once?"

**Yes.** Each host maintains its own `~/.llm-router/` directory. Metrics are shared automatically
across hosts on the same machine since they all read/write the same `~/.llm-router/routing.db`
SQLite file — there's no separate env var to configure this.

```bash
# Claude Code
llm-router install

# Also install for Codex
llm-router install --host codex

# Metrics are shared across all hosts
llm-router snapshot  # Shows combined stats
```

### "Which host should I use if I care about cost savings?"

**Claude Code > Gemini CLI > Codex CLI / VS Code/Cursor**

Ranking by cost optimization (savings not measured — see the Claude Code section above):
1. **Claude Code** — Automatic hooks
2. **Gemini CLI** — Prompt hook only, no tool-call enforcement
3. **Codex CLI** — Prompt hook hint + MCP pull, measured live (see "Status by host"; no savings figure)
4. **VS Code/Cursor** — Manual routing

### "Do hooks ever break things?"

Hooks are reviewed before installation (`llm-router install --check` shows changes). They're also monitored for deadlocks. If a hook causes issues, uninstall with:

```bash
llm-router uninstall
```

### "Can I use llm-router in Cursor?"

**Yes, but limited.** Cursor uses VS Code's architecture, so you get MCP tools but no auto-hooks. You'd manually invoke `llm_route` when needed.

### "What if I want the lowest latency?"

**Local Ollama + Codex CLI.** Both run locally:
- Ollama: ~100ms first-token latency
- Codex: Immediate (local agent)
- External APIs: 500ms–2s (network latency)

### "Can I switch hosts later?"

**Yes.** Your metrics are stored locally in SQLite. If you switch to a new host:

```bash
llm-router install --host <new-host>
# Metrics from previous host are preserved in ~/.llm-router/usage.db
```

---

## Summary

| Dimension | Claude Code | Codex CLI | Gemini CLI | Pi (pi.dev) | VS Code | Terminal dashboard | CLI |
|-----------|:-----------:|:---------:|:----------:|:-----------:|:-------:|:-------:|:---:|
| Cost savings | 🟢 — | ⚠️ Opt-in | 🟡 — | 🟡 — | 🟠 — | ⚪ — | 🟡 — |
| Setup friction | 🟢 Low | 🟡 Med | 🟡 Med | 🟢 Low | 🟢 Low | 🟢 Low | 🟡 Med |
| Auto-routing | ✅ Yes | ⚠️ Prompt hint only | ⚠️ Prompt only | ❌ No (MCP only) | ❌ No | ❌ No | ⚠️ Partial |
| Recommend | **🥇 Gold** | ⚠️ Hint + manual | **🥈 Silver** | ⚠️ Manual (MCP only) | ⚠️ Manual | 📊 Analytics | 🔧 Advanced |

**TL;DR:** Want max savings? Use Claude Code. Want flexibility? Pick your editor, use MCP tools manually. Want analytics? Check the dashboard.
