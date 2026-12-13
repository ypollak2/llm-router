<h1 align="center">llm-router</h1>

<p align="center">
  <strong>Stop spending your Claude Pro/Max quota on questions a free model can answer.</strong>
</p>

<p align="center">
  llm-router hooks into your coding tool's own lifecycle, reads each prompt before the
  model does, and drafts an answer on a free or local model first. No API keys needed
  on a Claude subscription — routing runs through MCP tools and local models.
</p>

<p align="center">
  <sub><b>One caveat:</b> routed answers are advisory by default — Claude still takes the
  turn unless you opt in to zero-Claude mode. By default some tool calls wait until a
  prompt is routed; <code>LLM_ROUTER_ENFORCE=off</code> turns that off (all user settings: <a href="docs/configuration.md">docs/configuration.md</a>). Draft-rate and
  acceptance figures live in <a href="docs/MEASUREMENT.md">docs/MEASUREMENT.md</a>, with
  their n, window and conditions.</sub>
</p>

<p align="center">
  <a href="https://pypi.org/project/llm-routing/"><img src="https://img.shields.io/pypi/v/llm-routing?style=flat-square&color=4F46E5" alt="PyPI"></a>
  <a href="https://pepy.tech/projects/llm-routing"><img src="https://static.pepy.tech/personalized-badge/llm-routing?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads" alt="PyPI Downloads"></a>
  <a href="https://github.com/ypollak2/llm-router/actions"><img src="https://img.shields.io/github/actions/workflow/status/ypollak2/llm-router/ci.yml?style=flat-square&label=tests" alt="Tests"></a>
  <a href="https://github.com/ypollak2/llm-router/stargazers"><img src="https://img.shields.io/github/stars/ypollak2/llm-router?style=flat-square&color=F59E0B&v=2" alt="Stars"></a>
  <a href="https://github.com/RouteWorks/RouterArena"><img src="https://img.shields.io/badge/RouterArena-listed-F59E0B?style=flat-square&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHBhdGggZmlsbD0id2hpdGUiIGQ9Ik0xMiAyTDMgN2w5IDUgOS01LTktNXpNMyAxN2w5IDUgOS01TTMgMTJsOSA1IDktNSIvPjwvc3ZnPg==" alt="Listed on RouterArena"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-10B981?style=flat-square" alt="License"></a>
</p>

<details>
<summary><b>📑 Table of Contents</b></summary>

- [Why install this](#why-install-this)
- [Quick Start](#quick-start)
- [Works With](#works-with)
- [How It Works](#how-it-works)
- [Features](#features)
- [Reference](#reference)
- [Savings](#savings)
- [Trust and Security](#trust-and-security)
- [Documentation](#documentation)
- [Enterprise, Contributing, License](#enterprise-contributing-license)

</details>

---

## Why install this

You are on a Claude Pro or Max plan, have not spent a cent beyond it, and still
hit the five-hour limit — not because you asked too much, but because *every*
prompt went to the premium model: "what does this error mean", "reformat this
JSON", "is the service up" drew the same quota as the question that needed it.

### Why a proxy cannot do this

Most routers here are a **proxy**: your agent forwards requests using *your
API keys*. That has a hard limit — a proxy cannot intercept a session
authenticated by a subscription, because there is no key to forward.

|  | Pays per token | Pays a subscription |
|---|---|---|
| What runs out | your invoice | your five-hour window |
| Needs API keys | yes | **no** |
| A proxy can help | yes | **no — nothing to intercept** |
| llm-router helps | yes | **yes** |

### Honesty as a feature

`llm-router status` reports **verified** and **unverified** savings
separately, each with its own n — not a blended percentage. This project does
not publish a general savings percentage; any number depends on your own
workload. See [Savings](#savings) below.

---

## Quick Start

```bash
pip install llm-routing        # installs the `llm-router` command
llm-router install             # wire up Claude Code (default host)
llm-router doctor               # check provider connectivity and setup
llm-router status               # verify it's routing — est. savings vs baseline
```

Works with **no API keys** on a Claude Pro/Max subscription — routing goes
through MCP tools and local models. Adding provider keys widens the pool;
nothing requires them. See **[guide/PROVIDERS.md](guide/PROVIDERS.md)**. To
install into another host, see [Works With](#works-with). The daily KPI job is installed only with consent (`install --schedule-daily`, or Y when asked; `--no-schedule` skips); `uninstall` removes it.

Python agents route in-process, no server: `from llm_router import Router; r = Router(budget_usd=0.50).run("...")` (`await .arun(...)` in async code; `BudgetExceeded` when the cap is spent).

---

## Works With

Status per host, one row each, so a later re-measure changes one line. Every live number below comes from one source: **re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run** per host per set (probe sets v1 and v2; the record is kept outside this repo and summarised in [guide/HOST_SUPPORT_MATRIX.md](guide/HOST_SUPPORT_MATRIX.md)). Pass counts on v1/v2 do **not** separate hosts: v2 failed its own acceptance check (with the local model `qwen4:q2kxl`, 16 GB resident (`ollama ps` in every run's `meta.json`), not a small model, as the host model, Pi and OpenCode passed 12/12, the same as real Claude), so the routing and attribution counts are the evidence that matters. No savings figure is claimed for any host. **Measured live** = a real run through the host's own agent turn showed llm-router acting. **Ran live, 0 routed calls** = the host did the probes with llm-router configured, and no routed llm-router call was recorded. That is an absence, not a count: in the Pi and OpenCode runs no usage ledger was created, in the Qwen Code run the usage query found no usage table, and MCP tool calls do not show in these hosts' text output. **Built, not measured live** = the install command and adapter exist and are tested, but no live run has shown routing in that host. That label is not a claim that it fails.

**Measured live**

| Host | Install | Status |
|------|---------|--------|
| **Claude Code** (default) | `llm-router install` | Measured live (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run; the live install's hooks, with scoped zero-Claude for edit prompts switched on): v1 11/12 passed (5/12 on 16.3.0, 2026-12-09, when the hook blocked turns), the hook answered 5 of 12 v1 turns; v2 12/12 passed, 38 routed llm-router calls in 5 of 12 probes |
| **Codex CLI** | `llm-router install --host codex` | Measured live (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run): routing hint + MCP pull, 12 routed llm-router calls in 11 of 12 probes in each set; all 12 MCP ledger rows per set carry host `codex` (2026-12-09 on 16.3.0: 12 of 12 were `unknown:mcp`); v1 10/12 passed, v2 11/12. The `PreToolUse` hold ran live in `suggest` mode only, which does not block: the prompt hook logged a hold row (suggest mode; nothing held) in 12 of 12 probes per set, the `PreToolUse` hook logged 12 llm-router door calls per set (in 11 of 12 probes) and logged a release in 10 of 12 probes (v1) and 9 of 12 (v2); the blocking modes were not exercised live |

**Ran live, 0 routed calls** (the host works; no routed llm-router call was recorded)

| Host | Install | Status |
|------|---------|--------|
| **OpenCode** | `llm-router install --host opencode` | Ran live, 0 routed calls (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run): ran as a host, v1 11/12 passed, v2 12/12, no llm-router call recorded in 24 probes (no usage ledger was created in the run, and MCP tool calls do not show in this host's text output). The local model (`qwen4:q2kxl`) was the host model, and the config was hand-written, not installer output. Separately, the installer's config was checked with OpenCode 1.19.6 (llm-router 16.5.0, 2026-12-11, isolated prefix): config read; connection failed in the check (llm-router not on the test PATH) |
| **Pi (pi.dev)** | `llm-router install --host pi` | Ran live, 0 routed calls (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run): MCP server only; ran as a host, v1 11/12 passed, v2 12/12, no llm-router call recorded in 24 probes (no usage ledger was created in the run, and MCP tool calls do not show in this host's text output). The local model (`qwen4:q2kxl`) was the host model, and the `mcp.json` was hand-written, not installer output |
| **Qwen Code** | `llm-router install --host qwen-code` | Ran live, 0 routed calls (re-measure 2026-12-11, llm-router 16.5.0, N=12 per probe set, one run): ran as a host on installer output (Qwen Code 0.29.7, isolated prefix), v1 12/12 passed, v2 11/12, with the local model (`qwen4:q2kxl`) as the host model; the llm-router hooks ran on every prompt: v1 12 `UserPromptSubmit` + 50 `PreToolUse` hook ledger rows, v2 12 + 155 (155 = every tool call in the v2 session transcripts; the v1 transcripts were not kept); the rows carry no host field; the route hint reached the model's context in 12 of 12 probes per set; 0 llm-router MCP calls in the session transcripts, and no llm-router call recorded (the usage query found no usage table) <!-- provenance: exempt (source: re-measure 2026-12-11 record, llm-router 16.5.0, N=12 per probe set, one run; kept outside this repo) --> |

**Built, not measured live**

| Host | Install | Status |
|------|---------|--------|
| **Gemini CLI** | `llm-router install --host gemini-cli` | Built, not measured live (not in the audit) |
| **GitHub Copilot CLI** | `llm-router install --host copilot-cli` | Built, not measured live (needs a Copilot login). Copilot CLI 1.0.123 reads the installed config and lists `llm_router` (llm-router 16.5.0, 2026-12-11, isolated prefix); connected: not shown |
| **OpenClaw** | `llm-router install --host openclaw` | Built, not measured live. OpenClaw 2026.12.6 reads the installed config and lists `llm_router` (llm-router 16.5.0, 2026-12-11, isolated prefix); connected: not shown |
| **Factory Droid** | `llm-router install --host factory` | Built, not measured live (written from Factory's docs; needs a Factory login) |
| **Hermes Agent** | `llm-router install --host hermes` | Built, not measured live. hermes-agent 0.19.0 connected to llm-router and listed its tools (llm-router 16.5.0, 2026-12-11, isolated prefix); no model turn was run |
| **Hermes Desktop** (official Nous Research desktop app for Hermes Agent) | `llm-router install --host hermes` (same config expected) | Built, not checked (same config expected; GUI not launched) |
| **Claude Desktop** (chat app) | plain `llm-router install` (`--host desktop` only prints a snippet) | Built, not measured live. MCP tools only |
| **Trae IDE** | `llm-router install --host trae` | Built, not measured live (not in the audit) |
| **VS Code** (native MCP) | `llm-router install --host vscode` | Built, not measured live (not in the audit) |
| **Cursor** | `llm-router install --host cursor` | Built, not measured live (not in the audit) |
| **GitHub Copilot in VS Code** (capability extension, no cost-routing) | `llm-router install --host copilot` | Built, not measured live (not in the audit) |
| **Windsurf / Cascade** | `llm-router install --host windsurf` | Built, not measured live (not in the audit) |
| **Kimi Code (Moonshot AI)** | none: was planned (16.1), not in any release up to 16.5.0; `--host kimi` prints "not wired into `llm-router install` yet" and exits 2 | Not built. Separately, Moonshot (Kimi) models are a routing provider when `MOONSHOT_API_KEY` is set |

`llm-router install --host all` installs or prints every host config in one
pass. Full per-host detail, including what each host genuinely cannot do:
**[guide/HOST_SUPPORT_MATRIX.md](guide/HOST_SUPPORT_MATRIX.md)**.

---

## How It Works

Hooks intercept the prompt before your coding tool's own model sees it. A free
regex heuristic classifies it instantly, scoring about half of real prompts
with confidence — **788 of 1,571 measured** (`scripts/measure_low_signal_rate.py`,
run 2026-09-23); the rest fall back to a default. A routable prompt gets a
draft from a free/local model first, then walks up the chain toward paid
models only if needed.

The draft is **advisory** — handed to Claude as an unverified hint, not a turn
replacement, unless you opt in to zero-Claude mode. Enforcement acts at the
tool-call level: `smart` (default) holds selected tool calls until the prompt
is routed; `off` disables that. Full modes and per-host overrides:
**[guide/GETTING_STARTED.md](guide/GETTING_STARTED.md)**.

---

## Features

- **A prompt with a secret goes to a local model or nowhere.** When a routed
  call (the `llm_*` text tools, the gateway, streaming) contains an API key,
  token or private key, llm-router sends it only to Ollama models on a loopback
  daemon — direct, not through an HTTP proxy, with no semantic cache, judge
  queue or cloud fallback — or refuses it with the secret's category and how to
  proceed (`cloud:` prefix to override one request). Placeholders such as
  `AKIA...EXAMPLE` or `postgres:postgres@` are not refused. Not every door
  enforces this: the router, gateway, SDK, `llm_stream`, `llm_codex`, `llm_gemini`
  and the `agent-route` hook do; the Claude Code proxy (logs only), the opt-in
  `auto-route` cloud classifiers, the hook's direct-execution Gemini/OpenAI calls,
  agent delegation and other opt-in features do not, and what a host already
  sent to its own model is out of reach. **[The per-door table, details and limits](SECURITY.md#data-handling--storage-mapping)**.
- **Automatic fallback with circuit breakers.** A provider that fails or
  rate-limits is skipped, not retried into the ground.
- **You can see it working.** A status line and terminal title
  show the last model routed and health.
- **Session-end summary.** Savings vs baseline, tier mix, per-provider cost,
  latency p50/p95/p99 and top routes.
- **Media and pipelines too.** `llm_image` / `llm_video` / `llm_audio`, and
  `llm_orchestrate` for multi-step research.

---

### Local routing (sized to your Mac's RAM)

Opt-in; plain `install` never does this (it prints one line: what this machine would get). `setup-local` picks the
model for your RAM and asks first:

| RAM (GiB) | Model @ window | Status | Peak (GiB) | Download (GiB) |
|---|---|---|---|---|
| 45.0 and up | `qwen3.6:35b-a3b-coding` @ 131072 (MLX) | measured | 29.32 | 21.98 |
| 9.1 up to 45.0 | `qwen3.5:latest` @ 131072 (llama.cpp) | estimated | 5.94 | 6.15 |
| below 9.1 | none: cloud only | n/a | n/a | n/a |

Fit rule: the measured peak plus a safety margin must fit in three quarters of RAM (macOS arm64 only; exact rule in `docs/proxy.md`). Source of every number:
`docs/measurements/local_profiles_20261202.md` (raw runs: `coord/ram-profile/measure/*.json`, 2026-12-02).
Limits of that measurement, stated plainly: simulated on one 48 GB Mac (the smaller profile was not run on a smaller machine);
the prompt did not fill the whole window and each candidate ran only twice (cold, then a warm repeat); no generation to the
full window; quality on real agent turns was not measured for `qwen3.5:latest` (hence "estimated"), and a long turn
takes minutes to read on the measuring Mac (details in the measurement file above). Other platforms keep
the old single configuration; the automatic profile is Apple silicon only.

```bash
llm-router setup-local          # picks the profile above; "cloud only" below 9.1 GiB; asks first (`--yes` to consent headless)
llm-router install --proxy-default   # point Claude Code at the proxy with the local model
llm-router doctor               # "Local routing" block: any failing row prints `local routing: NONE`
```

`llm-router uninstall` removes the service (the model stays; `--purge-models` removes it).

## Reference

The default MCP surface shows **12 front-door tools** (the `CONSOLIDATED_TOOLS` set in
`src/llm_router/tool_surface.py`; `tests/test_doc_tool_counts_match_registration.py` checks
this count against it); turning the slim tier off registers the full surface of **68 tools**. A server can list a
few more than 12 by default, because some tools register only when switched on: `web_search`, `llm_text_job`
(or a usable local-check pass), `llm_whole_task` (on by default when a subscription agent such as Codex is connected;
`llm-router status` shows what is connected), the `llm_fs_*` tools, the `agoragentic_*` tools, and the push tools
`llm_team_push` and `llm_digest`. How to switch each on is in [docs/configuration.md](docs/configuration.md).

| Topic | What | Guide |
|-------|------|-------|
| CLI | `install`, `status`, `gain`, `doctor`, `okf index/status`, `sessions status` and more | [guide/GETTING_STARTED.md](guide/GETTING_STARTED.md) |
| Providers | Free-first — Ollama (local), OpenRouter, Gemini, Groq, your Claude subscription | [guide/PROVIDERS.md](guide/PROVIDERS.md) |
| Routing Policies | `conservative` → `balanced` (default) → `cost_aggressive`; thresholds and YAML schema | [guide/POLICIES.md](guide/POLICIES.md) |
| MCP Tools | Every tool with its signature | [guide/TOOLS.md](guide/TOOLS.md) |

```bash
llm-router gain today           # savings so far today
llm-router okf status           # knowledge base freshness
llm-router sessions status      # per-session summary
```

---

## Savings

Savings figures are a *counterfactual* — what the same tokens would have cost
at API list price, against what was actually spent — not money saved on a flat
subscription. `llm-router status` and `llm-router savings-report` split
**verified** from **unverified** savings, each with its own n. Methodology,
assumptions and limitations: **[docs/MEASUREMENT.md](docs/MEASUREMENT.md)**.

---

## Trust and Security

llm-router runs entirely on your machine — no hosted proxy, nothing sent to an
llm-router service, no account required. A **grounding check**
(`src/llm_router/grounding.py`) discards any draft citing a file or function
absent from its context and the indexed repo, falling through to Claude.

`LLM_ROUTER_DIRECT_EXECUTION` is default on — a local model gets `write_file`,
`edit_file` and `run_command` under a confined, allowlisted path, and none of
that stops targeted deletes, `git push --force`, or exfiltration. Shell
redirects and copies that write outside the project root are refused by a static
tripwire, not a sandbox; these command paths have no OS sandbox (only the separate
tool layer's shell runs under macOS `sandbox-exec`, `src/llm_router/toolkit/sandbox.py`). A command the tripwire
cannot judge (an interpreter one-liner, `sudo`, a `$(...)`) returns
`needs_approval`, but approval is not wired anywhere yet, so both command paths
treat it as refused and do not run it. Turn it off
with `LLM_ROUTER_DIRECT_EXECUTION=false`. Full analysis:
**[SECURITY.md](SECURITY.md)**.

Self-audits are published in **[audit/](audit/)** and
**[docs/repo_goals/AUDIT-2026-09-25.md](docs/repo_goals/AUDIT-2026-09-25.md)**
(on 2026-09-25, of 20 goals: 13 met, 6 partial, 1 not met), including negative results.

**Ground Truth accumulation** (opt-in) builds a
corpus of replayable routing decisions instead of unlinked telemetry; off by
default since it's the only part that writes prompt text to disk. Details:
**[guide/GROUND_TRUTH.md](guide/GROUND_TRUTH.md)**.

---

## Documentation

Full index: **[guide/README.md](guide/README.md)**

| Document | Purpose |
|----------|---------|
| [Quick Start](guide/QUICKSTART_2MIN.md) | Fastest path to working routing |
| [Getting Started](guide/GETTING_STARTED.md) | Full setup walkthrough |
| [Host Support Matrix](guide/HOST_SUPPORT_MATRIX.md) | Per-host feature comparison |
| [Providers](guide/PROVIDERS.md) | Provider setup and model recommendations |
| [Routing Policies](guide/POLICIES.md) | `routing.yaml` schema and authoring your own policy |
| [Tool Reference](guide/TOOLS.md) | All MCP tools with examples |
| [Architecture](guide/ARCHITECTURE.md) | Internal design and module structure |
| [Troubleshooting](guide/TROUBLESHOOTING.md) | Common issues and fixes |
| [Testing the Router](guide/TESTING.md) | Isolation suite for verifying routing health |
| [Measurement](docs/MEASUREMENT.md) | What "savings" means and how it's computed |
| [RouterArena](docs/ROUTERARENA.md) | Benchmark methodology, results and negative findings |
| [Ground Truth](guide/GROUND_TRUTH.md) | Replayable routing corpus, opt-in |
| [Benchmarks](docs/BENCHMARKS.md) | Model cost/latency/quality table, regenerated by CI |
| [Changelog](CHANGELOG.md) | Release notes ([archive](CHANGELOG-ARCHIVE.md)) |

`llm-router` is scored on the [RouterArena](https://github.com/RouteWorks/RouterArena)
benchmark, graded locally with this repo's harness and **not yet independently
verified**. Results with their n and source files, methodology and negative
results (including a proxy split that misled tuning):
**[docs/ROUTERARENA.md](docs/ROUTERARENA.md)**.

---

## Enterprise, Contributing, License

`llm-router` is built for individual developers and small teams: local cost
savings, zero ops overhead, no hosted anything. For team-wide policy
enforcement, audit export, SSO or per-org budgets, see
**[Chuzom](https://github.com/Chuzom/Chuzom)** — a separate, sibling product.

Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/ypollak2/llm-router.git
cd llm-router
uv sync --extra dev
uv run pytest tests/ -q         # Run tests
uv run ruff check src/ tests/   # Lint
```

MIT License. [Issues](https://github.com/ypollak2/llm-router/issues) ·
[Discussions](https://github.com/ypollak2/llm-router/discussions) ·
[PyPI](https://pypi.org/project/llm-routing/) · [Changelog](CHANGELOG.md)
