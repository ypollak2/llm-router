**Why one config (expected, not verified):** Hermes Desktop is the official Nous Research Electron app for
the same agent. Per the `hermes_cli` source of hermes-agent 0.19.0 (read 2026-12-10), `hermes desktop` builds
and launches it against `hermes serve`, and every Hermes process resolves `get_hermes_home()` and reads
`load_config()` (`hermes_cli/main.py`, `hermes_constants.py`). Desktop's own code was not read and the app was
not run, so that it shares this config is an inference. The community app `fathah/hermes-desktop` is a
different project and was not examined.

# LLM Router — Host Support Matrix

This page documents **exactly which features work where**, without sugar-coating limitations. Pick your editor, know what you get.

## Feature Availability by Host

| Feature | Claude Code | Codex CLI | Gemini CLI | Qwen Code | Pi (pi.dev) | VS Code/Cursor | Terminal dashboard | Local CLI |
|---------|:-----------:|:---------:|:----------:|:---------:|:-----------:|:--------------:|:-------:|:---------:|
| **Auto-Routing Hooks** | ✅ Full | ⚠️ Prompt hook only | ⚠️ Prompt + tool hooks, unmeasured† | ⚠️ Prompt hook only | ❌ None (MCP only) | 🔜 Not yet | ❌ No | ✅ Limited |
| **Session-End Tracking** | ✅ Yes | ❌ No | ❌ No | ✅ Yes | 🔜 Not yet (16.1) | ❌ No | ❌ No | ✅ Manual |
| **Quota Pressure Display** | ✅ Yes | ❌ No | ❌ No | ✅ Yes | ❌ No | ❌ No | ❌ No | ❌ No |
| **MCP tools (direct)** | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes | ✅ Yes |
| **Cost Optimization** | ✅ — | ⚠️ Opt-in* | ⚠️ Unmeasured | ✅ — | ⚠️ Routed calls only | ⚠️ Partial* | ❌ No | ✅ Manual |
| **Free-First Routing** | ✅ Yes | ⚠️ Opt-in | ⚠️ Unmeasured | ✅ Yes | ⚠️ Routed calls only | ⚠️ Opt-in | ❌ No | ⚠️ Opt-in |
| **Saved Usage Analytics** | ✅ Yes | ⚠️ Routed calls only | ⚠️ Routed calls only | ✅ Yes | ⚠️ Routed calls only | ⚠️ Manual** | ❌ No | ✅ Yes |
| **Decision Replay** | ✅ Yes | ⚠️ Routed calls only | ⚠️ Routed calls only | ✅ Yes | ⚠️ Routed calls only | ❌ No | ❌ No | ✅ Yes |

**Legend:**
- ✅ **Yes** — Fully supported, automatic
- ⚠️ **Partial** — Limited or requires configuration
- 🔜 **Not yet** — *the host supports this; llm-router has not shipped it*
- ❌ **No** — Not possible on this host
- *Codex: the prompt-routing hook (`UserPromptSubmit`) is installed and on by default; tool-call enforcement (`PreToolUse`) is not — `hosts/events.py:routing_ready("codex")` is False until its payload keys are verified*
- *Gemini CLI: the prompt-routing hook (`UserPromptSubmit`) is installed and on by default; tool-call enforcement (`PreToolUse`) is not implemented — `hosts/events.py:routing_ready("gemini-cli")` is False*
- †*Qwen Code: push + pull (`llm-router install --host qwen-code`). Hook firing verified with a stub model on qwen-code 0.29.7 (prompt hint delivered as `additionalContext`, `PreToolUse` ran); routing quality on real Qwen model turns is unmeasured, and there is no PostToolUse/Stop telemetry for it yet*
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
| Codex CLI | `UserPromptSubmit` | yes — `{"decision":"block"}` | shipped (`llm-router install`; hook trust record written to config.toml) |
| Cursor | `beforeSubmitPrompt` | yes | not yet |
| Gemini CLI | `UserPromptSubmit` | yes | shipped |
| Qwen Code | `UserPromptSubmit` (+ `PreToolUse` deny) | yes | shipped (`llm-router install --host qwen-code`); firing verified with a stub model, routing quality unmeasured |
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

### 🟡 Codex CLI (prompt-routing hook; no tool-call enforcement)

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
  `PostToolUse` → telemetry.
- `~/.codex/AGENTS.md` — a marked block of routing rules, replaced on re-run.

Earlier versions wrote `config.yaml`, `config.json`, `rules/llm_router.md`
and `instructions.md`. Codex reads none of them; install removes ours.

**Features:**
- ✅ Push routing: the same ⚡ ROUTE hint Claude Code gets, on every prompt
- ✅ MCP routing via `llm_auto` and routed tools
- ✅ Codex injected as free tier 1 in all chains
- ✅ Cost tracking via SQLite; decision analytics

**Limitations:**
- Requires Codex CLI installed locally
- PreToolUse payload keys are not yet captured, so `enforce-route` is Claude Code only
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

### 🟡 Qwen Code (push + pull, unmeasured)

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

**Limitations:**
- Routing quality on real Qwen model turns is unmeasured.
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
> and no end-of-turn line: the Pi end-of-turn line is planned in 16.1.

**Activation:**
```bash
llm-router install --host pi
pi mcp list        # llm_router: connected
```

**What works:** the llm-router MCP tools, reached as `mcp__llm_router__<tool>` (through Pi's
`codemode` exposure by default).

**Limitations:**
- No hooks: nothing routes a prompt automatically; the model has to call the tools.
- No end-of-turn line yet (16.1).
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
| Hermes Agent | `llm-router install --host hermes` | `pre_llm_call` adds a route hint; `pre_tool_call` holds `web_search`, `web_extract` and `delegate_task` (`hard`/`strict`: also `terminal`, `execute_code`, `write_file`, `patch`) until a routing door call carries the request | `hermes mcp test llm_router` connected and listed the tools, hermes-agent 0.19.0 (PyPI) in an isolated prefix with a temp HOME, 2026-12-09, one run (`tests/test_hermes_host.py`) | **unmeasured** |
| Hermes Desktop | same config as Hermes Agent (expected, not verified) | same hooks | **unmeasured**: GUI not launched, Desktop code not read | **unmeasured** |

**Why one config:** Hermes Desktop is the official Nous Research Electron app for the same agent
(`hermes desktop` builds and launches it; it talks to `hermes serve`). Both resolve `get_hermes_home()` and
read `load_config()` (`hermes_cli/main.py`, `hermes_constants.py` in hermes-agent 0.19.0). The community
app `fathah/hermes-desktop` is a different project and was not examined.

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
- Lower savings than Claude Code (not measured)

**Recommendation:**
If you're already in VS Code/Cursor and want to try llm-router: use it. But for maximum cost savings, switch to Claude Code.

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
→ **Codex CLI** (the prompt hook routes automatically; tool calls are not enforced; native turns are not tracked)

### "I want to use Gemini for free tier"
→ **Gemini CLI** (free tier included; prompt hook only, no tool-call enforcement)

### "I want to use Pi's coding agent"
→ **Pi** — not installable via `llm-router install` today (see the Pi section)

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
- Codex CLI ⚠️ (prompt hook only; no tool-call enforcement)
- Gemini CLI ⚠️ (prompt hook only; no tool-call enforcement)
- Pi (pi.dev) ❌ (not installable today)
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
- Pi (pi.dev) ❌ (not installable today)
- VS Code/Cursor ❌ (would need manual invocation)
- Terminal dashboard ❌
- Local CLI ✅ (manual `llm-router snapshot`)

Automatic session tracking logs every routing decision for analytics. Manual tracking requires periodic snapshots.

### Cost Optimization Quality

**Savings by host:** not measured (see the Claude Code section above).

| Host | Best Case | Typical | Worst Case | Notes |
|------|-----------|---------|-----------|-------|
| Claude Code | — | — | — | Hooks catch every decision |
| Codex CLI | — | — | — | Prompt hook routes; tool calls not enforced |
| Gemini CLI | — | — | — | Prompt hook installed; tool-call enforcement not implemented |
| Factory Droid | — | — | — | `llm-router install --host factory` writes `~/.factory/mcp.json` + `hooks.json` (prompt hook + `PreToolUse` enforcement); built from Factory's docs, unmeasured (needs Factory login) |
| Pi (pi.dev) | — | — | — | Not installable today |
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
3. **Codex CLI** — Explicit MCP routing only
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
| Auto-routing | ✅ Yes | ❌ No | ⚠️ Prompt only | ✅ Yes | ❌ No | ❌ No | ⚠️ Partial |
| Recommend | **🥇 Gold** | ⚠️ Manual | **🥈 Silver** | ⛔ Not installable | ⚠️ Manual | 📊 Analytics | 🔧 Advanced |

**TL;DR:** Want max savings? Use Claude Code. Want flexibility? Pick your editor, use MCP tools manually. Want analytics? Check the dashboard.
