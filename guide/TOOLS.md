# LLM Router Tools Reference

Complete documentation of all 68 MCP tools provided by llm-router for Claude Code, Cursor, VS Code, Codex, and other AI development environments.

> **Default install note**: by default (`LLM_ROUTER_SLIM=consolidated`), only 12 front-door
> tools are registered — `llm(task=..., tier=...)`, `llm_act`, `llm_route`, `llm_router_status`,
> `llm_router_admin`, `llm_router_session`, `llm_image`, `llm_audio`, `llm_edit`,
> `llm_local_task` — the one default tool that can edit files and run commands through
> the local agent loop (see SECURITY.md) — and the two `llm_router_agent_*` session tools. Every tool below still exists as an implementation
> function and becomes directly callable with `LLM_ROUTER_SLIM=off` (full legacy surface) or
> `=routing`/`=core` for the subsets those tiers cover — see `tool_surface.py` for exactly
> which tier registers which name. Where a tool isn't registered under the default tier, its
> entry below says so and gives the front-door call that reaches the same functionality today.
>
> **Counts**: 68 is the full surface (`LLM_ROUTER_SLIM=off`); 12 is the default. These are not in either
> number and register only when switched on: `web_search` (`LLM_ROUTER_WEB_SEARCH`), `llm_text_job`
> (`LLM_ROUTER_LOCAL_TEXT_JOBS`, or a switched-on Ollama lane), `llm_whole_task` (`LLM_ROUTER_WHOLE_TASK`, default
> auto: listed when a subscription delegate is connected; see below), the `llm_fs_*` tools (`LLM_ROUTER_FS_TOOLS`), the
> `agoragentic_*` tools (`LLM_ROUTER_AGORAGENTIC`), and the push tools `llm_team_push` (`LLM_ROUTER_TEAM_ENDPOINT`)
> and `llm_digest` (`LLM_ROUTER_WEBHOOK_URL` or the team endpoint). A running server can so list more than 12 by default.
> `tests/test_ux_mcp_doc_polish.py` checks these numbers against the registry.

---

## Quick Reference

**[Routing Tools](#routing-tools)** — Core routing & model selection
**[Text Tools](#text-tools)** — Query, research, generate, analyze, code
**[Media Tools](#media-tools)** — Image, video, audio generation
**[Pipeline Tools](#pipeline-tools)** — Multi-step orchestration
**[Admin Tools](#admin-tools)** — Profile, usage, health, budget
**[Setup Tools](#setup-tools)** — Configuration, reports, sessions
**[Filesystem Tools](#filesystem-tools)** — Find, rename, bulk edit
**[Subscription Tools](#subscription-tools)** — Claude usage tracking

---

## Routing Tools

Core routing intelligence for intelligent model selection.

### Classify (`tools/routing.py`; not in the default tier)

Classify a prompt's complexity and get model recommendations.

**Parameters:**
- `prompt` (required) — Task or question to analyze
- `quality` (optional) — Override mode: "best", "balanced", "conserve"
- `min_model` (optional) — Override minimum: "haiku", "sonnet", "opus"

**Returns:** Classification with complexity, confidence, recommended model, budget pressure bar

**Use When:** You need to understand task complexity before choosing a model, or want to see budget pressure impact on routing

**Default-tier equivalent:** `llm_route(prompt="...")` — full classify-then-route in one call.

**Example (`LLM_ROUTER_SLIM=off`):**
```
User: "What's the most efficient model for code review?"
Tool: (classify) "Review this 500-line Python module"
Result: → Moderate complexity, recommend Sonnet (65% budget), budget pressure: 42%
```

---

### `llm_route`

Route a task to the optimal model from the configured chain.

**Parameters:**
- `prompt` (required) — Task to route and execute
- `task_type` (optional) — Hint: "code", "query", "research", "generate", "analyze"
- `complexity_override` (optional) — Skip classification, force: "simple", "moderate", "complex"
- `system_prompt` (optional) — System instructions for the model
- `temperature` (optional) — Sampling temperature (0.0-2.0)
- `max_tokens` (optional) — Maximum output tokens

**Returns:** LLM response, model used, tokens consumed, cost

**Use When:** You want automatic intelligent routing with full control over parameters

**Example:**
```
User: "I need to write a unit test for this function"
Tool: llm_route("Write pytest tests for this async function...", task_type="code")
Result: → Routes to Ollama (free) or Sonnet (if Ollama unavailable)
```

---

### `llm_auto`

Auto-routing wrapper with persistent savings tracking.

**Parameters:** Same as `llm_route`

**Returns:** Same as `llm_route`, plus cumulative session savings

**Use When:** You're in a host without hook support (Codex CLI, GitHub Copilot) and need savings tracking

**Advantage:** Works from any host; flushes savings records before routing for accuracy

---

### `llm_stream`

Stream responses for long-running tasks (shows output as it arrives).

**Parameters:** Same as `llm_route`, plus:
- `model` (optional) — Explicit model override

**Returns:** Streamed response chunks

**Use When:** Generating long-form content (writing, brainstorming, research) where partial output is valuable

---

### `llm_select_agent`

Classify a task and recommend which Claude Code agent to use.

**Parameters:**
- `prompt` (required) — Task description
- `profile` (optional) — Routing profile: "budget", "balanced", "premium"

**Returns:** Recommended agent (claude_code/codex/gemini_cli), model, task type, complexity, confidence

**Use When:** Deciding which agent CLI to use for a task (Claude Code vs Codex vs Gemini CLI)

---

### `llm_track_usage`

Report Claude Code model token usage for budget tracking.

**Parameters:**
- `model` (required) — Model used: "haiku", "sonnet", "opus"
- `tokens_used` (required) — Approximate tokens consumed
- `complexity` (optional) — Task type: "simple", "moderate", "complex"

**Returns:** Cumulative savings summary

**Use When:** You've manually invoked a model and want to record usage for budget tracking

---

### `llm_reroute`

Override last routing decision and record feedback for learning.

**Parameters:**
- `to_tool` (required) — Tool to use instead (e.g., "llm_analyze", "llm_code")
- `reason` (optional) — Why the original routing was wrong
- `original_tool` (optional) — Tool that made wrong decision
- `original_model` (optional) — Model that was selected

**Returns:** Confirmation with routing correction recorded

**Use When:** You think the router chose the wrong model; feedback improves future decisions

---

## Text Tools

High-level task routing for common AI work.

### `llm_query`

Simple factual questions and lookups.

**Parameters:**
- `prompt` (required) — Question to answer
- `complexity` (optional) — Override: "simple", "moderate", "complex"
- `model` (optional) — Explicit model override
- `system_prompt` (optional) — Custom instructions
- `max_tokens` (optional) — Output limit

**Use When:** Asking factual questions, quick lookups, "how does X work?"

**Routing:** Haiku/Gemini Flash → Sonnet → Opus (based on complexity)

---

### `llm_research`

Web-grounded research with current information.

**Parameters:**
- `prompt` (required) — Research question
- `system_prompt` (optional) — Custom instructions
- `max_tokens` (optional) — Output limit

**Use When:** Research requires current events, recent data, or web sources

**Routing:** Perplexity (web-grounded) with fallback to search-enabled models

---

### `llm_generate`

Creative and long-form content generation.

**Parameters:**
- `prompt` (required) — What to generate (writing, brainstorming, content)
- `complexity` (optional) — Task complexity
- `system_prompt` (optional) — Tone, format, audience
- `temperature` (optional) — Creativity level (higher = more creative)
- `max_tokens` (optional) — Output limit

**Use When:** Writing articles, brainstorming ideas, creating content

**Routing:** Gemini Flash (simple) → GPT-4o (moderate) → o3 (complex)

---

### `llm_analyze`

Deep analysis with strong reasoning.

**Parameters:**
- `prompt` (required) — What to analyze
- `complexity` (optional) — Override: "simple", "moderate", "complex"
- `system_prompt` (optional) — Analysis instructions
- `max_tokens` (optional) — Output limit

**Use When:** Debug complex issues, compare options, deep code review, architectural decisions

**Routing:** Sonnet (moderate) → Opus (complex) for maximum reasoning

---

### `llm_code`

Code generation and refactoring.

**Parameters:**
- `prompt` (required) — Coding task
- `complexity` (optional) — Override complexity
- `system_prompt` (optional) — Language, framework, style
- `max_tokens` (optional) — Output limit

**Use When:** Generate code, refactor, algorithm design, improve performance

**Routing:** Haiku (simple) → Sonnet (moderate) → Opus (complex)

---

### `llm_edit`

Bulk code edits with smart diff generation.

**Parameters:**
- `task` (required) — What to change (natural language)
- `files` (required) — List of file paths to modify
- `context` (optional) — Conversation context

**Returns:** JSON array of `{file, old_string, new_string}` edit instructions

**Use When:** Refactoring multiple files, bulk renames, applying fixes across codebase

**How It Works:**
1. Cheap model reads files
2. Generates exact edit instructions
3. You apply mechanically with Edit tool
4. Cost savings vs manual edits not measured — see
   [audit/CRITICAL_2026-09-24_local_models_do_no_work.md](../audit/CRITICAL_2026-09-24_local_models_do_no_work.md)

---

### `llm_apply` — beta, off by default

Apply all edits and run a check in one call. Enable with
`LLM_ROUTER_APPLY=on` and `LLM_ROUTER_SLIM=off`; this beta is excluded from
core, routing, and the default consolidated surface.

Parameters: `edits` (JSON array of `{file, old_string, new_string}` or fenced
FILE/FIND/REPLACE, NEW FILE, APPEND TO blocks), `check` (optional argv command),
`cwd` (optional, defaults to process cwd inside a git work tree).

The entire batch validates before writing: exact-once replacements compose in
order, only syntax of Python/JSON/YAML is checked, and resolved paths stay inside cwd.
NEW FILE refuses overwrites. Known test/lint runners run without a shell with a
60 s cap; other commands are left for you to run. The reply includes status,
line counts and the check result. Enabled calls open the program ledger for append
before applying anything; an open failure rejects the call without edits with
`ledger not writable: <reason>`. A final append failure is reported in the reply.
Disabled calls change nothing, including the ledger.

Concurrent modification by another process of the same user is out of scope
(that user can already write the repository). After each write the file's realpath
is checked inside cwd; relocation rejects with `path moved outside cwd during write`
and rolls back the batch. Backups are retained if any restoration fails.

The check executes repository code. Executables must be allowlisted bare names found on the
inherited PATH, or `.venv/bin/python`, `venv/bin/python`, `.venv/bin/pytest`,
`venv/bin/pytest` resolving inside cwd. Arguments are an allowlist: a few
harmless switches per runner (pytest `-q -v -x -s -l`, `--tb=short|line|no`,
`-k`/`-m`/`--maxfail` with plain values; go test `-v -short -race -run -count`;
ruff `check format --check --diff --fix`; npm/pnpm test take none) plus paths
that resolve inside cwd. Anything else (config files, plugins, `@argfiles`,
`--pyargs`, compiler flags) is not run; run that check yourself. Runners still
find their own config the usual way (repo, parent folders, `~/.npmrc`,
`~/.config/mypy`, Go and Cargo caches), exactly as when you run them yourself.
The child environment contains only PATH, HOME, USER, LOGNAME, LANG, LC_*, TERM,
TMPDIR, VIRTUAL_ENV, PYTHONDONTWRITEBYTECODE, CI, and NO_COLOR.
Remaining process group members are killed after parent exit or timeout, and
survivors make the check fail. A descendant calling `setsid()` can escape the
group kill, while retaining sandbox restrictions.
**Sandbox.** `LLM_ROUTER_APPLY_SANDBOX=auto` (default) contains only the check
and its descendants when available, and explicitly reports an unsandboxed fallback.
`require` refuses the check when containment is unavailable; `off` disables it.
`auto` preserves today's behaviour for Claude-only edits; local repair forces `require_sandbox=True`, which overrides `off`. macOS uses sandbox-exec:
network denied (including Ollama), writes limited to cwd, private per-run TMPDIR,
and `/dev/null`, `/dev/zero`, `/dev/dtracehelper`, `/dev/urandom`, `/dev/random`
(no tty devices); home data reads limited to cwd and executable-derived
runtime directories, discovered from paths and metadata without execution.
Runtime grants must be real directories and cannot equal or contain the user's
home or be `/`, `/Users`, or `/home`. Its `(allow default)` base is a known limit needed for pytest
on current macOS: reads outside the user's home remain allowed. The short
Mach lookup and executable denylists are best-effort broker restrictions.
**Linux.** Bubblewrap (`bwrap`) is required, with isolated namespaces (including
network), read-only system/runtime mounts, writable cwd and private temporary
storage. It refuses sockets in cwd and scans at most 50,000 entries without
following symlinks.

Ubuntu 23.10+/24.04 restricts unprivileged user namespaces through AppArmor.
Install bubblewrap and the following profile (for `/usr/bin/bwrap`), then load it:

```sh
sudo apt-get update
sudo apt-get install -y bubblewrap
sudo tee /etc/apparmor.d/bwrap > /dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

Without this profile, stock Ubuntu 24.04 with
`kernel.apparmor_restrict_unprivileged_userns=1` can fail the real bwrap probe
with `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`. The probe
treats that as `SandboxUnavailable`: `require` refuses to run the check;
`auto` runs it unsandboxed and reports the probe error (Claude-only edits).
Install and load the profile above to enable containment; do not disable the
system-wide AppArmor restriction.

Neither backend contains edit application or host-side Git, guarantees resource
limits, nor fixes the macOS `setsid()` escape from process-group teardown.
Executable installations must be trusted; this is not a VM boundary.

**Local repair.** When the beta is enabled, `LLM_ROUTER_APPLY_REPAIR` defaults
on; `off`, `0`, `false`, or `no` disables it. `LLM_ROUTER_APPLY_REPAIR_S` defaults
to 60 seconds, clamped to 10–120. One bounded local text-edit generation round
may follow a validation rejection (all batch files must already exist inside cwd)
or `APPLIED_CHECK_FAILED`. It requires an allowlisted check, an available local
model (cache-only discovery), and a successful sandbox probe before generation.
The model receives only the batch files and returns old/new pairs; edits to other
files are refused. Repair edits use the same batch validation and write rules.
The model runs on the host; the verification check always requires the sandbox,
even with `LLM_ROUTER_APPLY_SANDBOX=off`.

A passing repair returns `REPAIRED_BY_LOCAL_AND_PASSED`, identifies the local
model and repaired line counts, and asks Claude to review the diff. Failed repair
restores the exact pre-repair contents (retaining Claude's applied batch on check
failure) and keeps `REJECTED` or `APPLIED_CHECK_FAILED` with the handoff.
Restoration failures report `ROLLBACK INCOMPLETE`. Other statuses remain
`APPLIED_NOT_CHECKED` and `APPLIED_AND_PASSED`.
The ledger adds `repair_attempted`, `repair_passed`, `repair_model`, `repair_s`
(elapsed seconds), and a short `repair_reason`, without prompts or file contents.
Its source is `local` only after a passing repair, otherwise `program`.
After rejection or a failed check, make remaining changes with your edit tools.

---

## Media Tools

Image, video, and audio generation.

### `llm_image`

Generate images with auto-routing to best generation model.

**Parameters:**
- `prompt` (required) — Image description
- `model` (optional) — Override: "gemini/imagen-3", "openai/dall-e-3", "fal/flux-pro", "stability/stable-diffusion-3"
- `size` (optional) — Image size (e.g., "1024x1024", "1792x1024")
- `quality` (optional) — "standard" or "hd" (DALL-E only)

**Returns:** Image URL or base64 encoded image

---

### `llm_video`

Generate videos with auto-routing.

**Parameters:**
- `prompt` (required) — Video description
- `model` (optional) — Override: "gemini/veo-2", "runway/gen3a_turbo", "fal/kling-video"
- `duration` (optional) — Video length in seconds (default: 5)

**Returns:** Video URL

---

### `llm_audio`

Text-to-speech generation.

**Parameters:**
- `text` (required) — Text to convert
- `model` (optional) — Override: "openai/tts-1-hd", "elevenlabs/eleven_multilingual_v2"
- `voice` (optional) — Voice selection

**Returns:** Audio URL or file

---

## Pipeline Tools

Multi-step orchestration across multiple models.

### `llm_orchestrate`

Chain multiple reasoning, analysis, and generation steps.

**Parameters:**
- `task` (required) — Complex task description
- `template` (optional) — Pipeline template: "research_report", "competitive_analysis", "content_pipeline", "code_review_fix"

**Use When:** Task requires research → analysis → generation sequence

**Example:**
```
llm_orchestrate(
  "Create a blog post comparing React vs Vue",
  template="content_pipeline"
)
→ Perplexity (research) → Sonnet (analyze) → GPT-4o (write)
```

---

### `llm_pipeline_templates`

List available pipeline templates.

**Returns:** Available templates with descriptions and use cases

---

## Admin Tools

Profile management, usage tracking, health monitoring.

### `llm_set_profile`

Switch routing profile.

**Parameters:**
- `profile` (required) — "budget", "balanced", or "premium"

**Returns:** Confirmation with new routing behavior

**Profiles:**
- **budget** — Ollama → Codex → Gemini Flash (minimal cost)
- **balanced** — Ollama → Codex → GPT-4o → Claude Sonnet (default)
- **premium** — Ollama → Codex → o3 → Claude Opus (best quality)

---

### `llm_usage`

Show real-time usage dashboard.

**Parameters:**
- `period` (optional) — "today", "week", "month", "all"

**Returns:** Formatted usage table with costs per model

---

### `llm_savings`

Show cost savings from routing.

**Parameters:** None (reads cached session data)

**Returns:** Savings table with efficiency multiplier (how many $ saved per $1 spent)

---

### Health check (`tools/admin.py`; consolidated as `llm_router_status(view="health")`)

Check provider health status.

**Returns:** Health status of all 20+ providers with circuit breaker state

---

### `llm_providers`

List all configured providers and API status.

**Returns:** Provider table with availability, features, cost/token

---

### `llm_hook_health`

Check health of auto-routing hooks.

**Returns:** Hook status, success/error counts, recent errors

---

### `llm_quality_guard`

Show quality scores per model with degradation alerts.

**Returns:** Model quality table with trend arrows (↑↓→) and alerts if score < 0.7

---

### `llm_budget`

Check real-time budget pressure across providers.

**Returns:** Budget summary with pressure bars per provider (Claude sub, API keys, local)

---

## Setup Tools

Configuration, reports, session management.

### Provider setup (`tools/setup.py`; not in the default tier)

Set up and manage API providers, hooks, and routing enforcement.

**Parameters:**
- `action` (required) — "status", "guide", "discover", "add", "test", "provider", "install_hooks", "uninstall_hooks"
- `provider` (optional) — Provider name ("openai", "gemini", "anthropic")
- `api_key` (optional) — API key for "add" action

**Use When:** Configuring providers, testing API keys, installing auto-routing hooks

**Today, from a terminal:** `llm-router setup` (add keys) and `llm-router install` (hooks).

---

### `llm_save_session`

Save current session state for cross-session context.

**Use When:** Ending session; enables next session to have awareness of prior work

---

### Quality report (`tools/admin.py`; not in the default tier)

Generate model classification accuracy report.

**Parameters:**
- `days` (optional) — Time period (default: 7 days)

**Returns:** Routing accuracy metrics, downshift frequency, cost efficiency

**Today, from a terminal:** `llm-router routing-report` or `llm-router summary`.

---

### `llm_benchmark`

Show routing accuracy benchmarks by task type.

**Returns:** Accuracy by task type (code, analyze, generate, etc.)

---

## Filesystem Tools

File operations with smart routing.

### `llm_fs_find`

Find files matching natural language description.

**Parameters:**
- `description` (required) — What you're looking for (e.g., "all Python files that import sqlite3")
- `root` (optional) — Directory to search

**Returns:** Glob/grep commands to execute

---

### `llm_fs_rename`

Generate safe rename/reorganization commands.

**Parameters:**
- `description` (required) — Rename operation (e.g., "move all test_*.py files from tests/unit/ into tests/")
- `dry_run` (optional) — Preview mode (default: true)

**Returns:** Echo-prefixed or executable commands

---

### `llm_fs_edit_many`

Bulk edit across multiple files.

**Parameters:**
- `task` (required) — What to change (e.g., "replace all `import sqlite3` with `import aiosqlite`")
- `files` (optional) — Explicit file list
- `glob_pattern` (optional) — Or use glob to find files
- `max_files` (optional) — Cap on files processed (default: 20)

**Returns:** JSON array of edit instructions

---

### `llm_fs_analyze_context`

Analyze workspace for routing context.

**Parameters:**
- `path` (optional) — Workspace root
- `max_files` (optional) — Files to scan (default: 20)

**Returns:** Semantic context summary for smarter routing

---

## Subscription Tools

Claude subscription usage and monitoring.

### `llm_check_usage`

Get Claude subscription usage (session limits, weekly, extra spend).

**Returns:** JS snippet or cached usage data

---

### `llm_update_usage`

Update usage cache from Claude API response.

**Parameters:**
- `data` (required) — JSON from claude.ai usage API

---

### `llm_refresh_claude_usage`

Refresh Claude usage via OAuth (macOS only).

**Requires:** Claude Code installed and authenticated

---

## Team & Collaboration

### `llm_team_report`

Generate team savings report.

**Parameters:**
- `period` (optional) — "today", "week", "month", "all"

**Returns:** Team usage and savings, auto-detected from git

---

### `llm_team_push`

Push team report to Slack/Discord/Telegram.

**Parameters:**
- `period` (optional) — Time range

**Uses:** `LLM_ROUTER_TEAM_ENDPOINT` environment variable

---

## Advanced Tools

### `llm_codex`

Route to local Codex desktop agent (OpenAI).

**Parameters:**
- `prompt` (required) — Task
- `model` (optional) — OpenAI model

---

### `llm_rate`

Rate last routing decision (thumbs up/down).

**Parameters:**
- `good` (required) — true or false
- `decision_id` (optional) — Which decision to rate (defaults to last)

---

### Policy view (`tools/admin.py`; consolidated as `llm_router_admin(action="policy")`)

Show active routing policy and enforcement events.

---

### `llm_digest`

Generate savings digest with spend anomaly detection.

**Parameters:**
- `period` (optional) — Time range
- `send` (optional) — POST to webhook

---

## Tool Selection Matrix

| Question | Tool |
|----------|------|
| Should I use Haiku or Sonnet for this? | `llm_route` (classify-then-route) |
| I have a web research task | `llm_research` |
| I need to write code | `llm_code` |
| I need deep analysis of a bug | `llm_analyze` |
| I need creative content | `llm_generate` |
| I have a complex pipeline | `llm_orchestrate` |
| How much am I saving? | `llm_savings` |
| Is my API key working? | `llm-router doctor` (CLI) |
| Which models are healthy? | `llm_router_status(view="health")` |
| How's my budget? | `llm_budget` |
| Bulk refactor code | `llm_fs_edit_many` |
| Research + analysis + writing | `llm_orchestrate` (template="research_report") |

---

## Common Patterns

### Pattern: Optimize for Cost
```
1. llm_route(prompt) → see complexity + route in one call
2. Set profile to "budget"
3. llm(prompt, task="auto", tier="fast") → uses cheap models
4. llm_router_status(view="savings") → track savings
```

### Pattern: Deep Analysis
```
1. llm_analyze(complex_problem)
→ Routes to Sonnet/Opus (strong reasoning)
2. llm_rate(true/false)
→ Feedback improves classification
```

### Pattern: Multi-Step Research
```
llm_orchestrate(
  task="Research and summarize...",
  template="research_report"
)
→ Perplexity (research) → Sonnet (analyze) → GPT-4o (summarize)
```

### Pattern: Bulk Code Refactor
```
1. llm_fs_edit_many(
     task="Replace import X with Y",
     glob_pattern="src/**/*.py"
   )
2. Review JSON edits
3. Apply with Edit tool
```

---

## Performance Tips

- Use `llm_query` for simple questions (cheaper, faster)
- Use `llm_route` to understand complexity before deciding
- Batch filesystem operations with `llm_fs_edit_many`
- Monitor `llm_budget` when approaching limits
- Use `llm_router_status(view="health")` to find best available model during provider outages
- Run `llm-router routing-report` weekly to catch model degradation

---

## Troubleshooting

**"Model X is degraded"** → Check `llm_quality_guard` for score trends

**"Budget pressure too high"** → Switch to "budget" profile with `llm_set_profile`

**"Hook not running"** → Run `llm-router install` (from a terminal)

**"API key failing"** → Run `llm-router doctor` (from a terminal)

**"Which model was used?"** → Check `llm_router_status(view="usage")` or `llm_router_status(view="savings")`

---

## Whole-task delegation (`llm_whole_task`, `LLM_ROUTER_WHOLE_TASK`, default auto)

Owner decision of 2026-12-13: whole-task delegation is ON by default for whoever has a subscription agent connected,
with the same rules for every subscription. `llm-router status` shows the table of what is connected (Codex, Gemini
CLI, Claude, Copilot, Ollama: connected / not connected / quota-limited, with the reason) and whether delegation is ON
or OFF and why. The status line adds `⇄ codex` to the mode segment while ON (`🛡  smart ⇄ codex`) and `⇄ off` when
the switch is off; when it is off only because no delegate is usable it adds nothing (a segment of its own pushed
the directory and context segments off a 120-column row), and `llm-router status` says why.

**The switch.** `LLM_ROUTER_WHOLE_TASK=auto` (the default) is ON when at least one delegate is connected, healthy and
not quota-limited, and OFF otherwise. `on` forces it on (a call with no usable delegate falls back). **`off` turns it
off and always wins.** `LLM_ROUTER_CODEX_WHOLE_TASK` (the old Codex-only flag) still works as an alias: a true value
means `on`, any other non-empty value means `off`. Precedence: an off in either variable wins; then
`LLM_ROUTER_WHOLE_TASK=on`; an unrecognised `LLM_ROUTER_WHOLE_TASK` value counts as off; then the alias; then auto.

**Who can be a delegate.** Codex (ChatGPT login) and Gemini CLI (Google login). Claude is the host and the reviewer.
Copilot is shown but the router has no non-interactive runner for it. Local models are shown but are never a
whole-task delegate: local whole tasks measured -70 pts (FoD-1). An API-key login is not a subscription and does not
count.

**Detection** reads files only, no model call and no CLI probe: `seats.json` (written by session start, the MCP
server's discovery rescan, `install` and `doctor`), the runner's own binary lookup, the provider reset benches, the
Codex meter (the D-373 reserve) and the tool's own quota marks. It is cached for 60 s and never raises. A provider limit
reported by the delegate CLI itself (5-hour or weekly limit, 429, "usage limit", quota exhausted; never the agent's own
answer or a timeout's partial output) ends that call at once as `fallback`
and marks the delegate quota-limited until its reported reset (or 30 minutes when none is given), which turns `auto`
OFF while no other delegate is usable.

**The tool.** `llm_whole_task(task, test_command, cwd, provider="")` is listed only while delegation is ON when the
MCP server starts (reconnect with `/mcp` after a change). It makes a temporary `git worktree` of `HEAD` outside your
tree (your working tree is never written; uncommitted and untracked files are not in the copy, and the answer says when
there were some), runs the delegate there with a hard timeout, takes the diff, and then runs `test_command` itself (no
shell, with a timeout). Gitignored things such as a `.venv` or `node_modules` are not in the copy, and an editable
install can make the tests import your original tree instead of the copy: write a test command that tests the copy
(for example `env PYTHONPATH=src python -m pytest tests/test_x.py -q`). It returns JSON with `status`:

- `candidate`: the router's own test run exited 0. The patch is in `patch`; Claude reviews it and applies it with
  `git apply`. It is a proposal, not a finished task.
- `rejected`: the tests failed or timed out, the test runner raised, the delegate changed nothing, or the patch is too
  large (over 60,000 characters). Claude does the task itself.
- `fallback`: nothing ran (switched off, no usable delegate, quota limit, no test command, not a git repository, the
  delegate failed or timed out). Claude does the task itself.

A failing, timed-out or crashing test run can never become `candidate`. Every call writes one row (no prompt text) to
`whole_task_outcomes.jsonl` in the state directory. Gemini runs with `--approval-mode auto_edit --skip-trust` (edit
tools only, no shell), verified with `gemini --help` of Gemini CLI 0.73.0; an older CLI without those flags fails and
the call falls back.

**What the evidence supports** (CONDENSE study of 2026-12-12, REPORT.md section 1b; Codex only):

- n = 29 paired tasks x 1 repeat (30 run, 1 excluded as contaminated). Verdict at the strict cloud bar (-10): NO
  EFFECT, not proven.
- Claude $ -58%, Claude only; Codex quota use is not counted in that figure. Pass rate -6.9 pts [95% CI -17.2, 0];
  3.4x wall time; the Codex 5-hour quota binds.
- The Claude review added no detectable quality over Codex alone: +3.4 pts [-6.9, 13.9].
- REPORT.md said to re-test before any default; the default is the owner's decision, not a new measurement. The
  tool's isolated copy and code-run test gate are new and not measured. Gemini whole tasks are not measured at all.

**Switch it off:** `LLM_ROUTER_WHOLE_TASK=off` in the MCP server's environment, then reconnect.

The Python entry point `llm_router.codex_whole_task.maybe_run_whole_task` (Codex, an injected reviewer, up to 2 FIX
rounds, the same fail-closed test gate) follows the same switch.

---

## See Also

- [README.md](../README.md) — Overview and quick start
- [Documentation index](./README.md) — Every guide page
- [Router Architecture](./ARCHITECTURE.md) — How routing works internally
