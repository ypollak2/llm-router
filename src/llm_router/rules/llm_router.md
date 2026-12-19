<!-- llm_router-rules-version: 13 -->
# LLM Router — Global Routing Rules

> Installed by llm_router. These rules help you route each task to the cheapest capable
> model. **What actually happens depends on the enforcement mode** (default:
> `smart`). In `smart` (default), on a question/analysis turn that a cheap backend on
> this machine can serve, the PreToolUse hook *holds* a write tool (Bash/Edit/Write/MultiEdit/NotebookEdit)
> until you call a routing tool. A hold costs at most one retry: the second held call
> in the same turn, of any tool, releases it. Nothing is held when no cheap backend is
> known to be reachable, when `LLM_ROUTER_QA_ROUTING=off`, or for code tasks.
> Read/Glob/Grep/LS always proceed. In `hard`, Bash/Edit/Write/MultiEdit/NotebookEdit are
> ALL held until you route (only Read/Glob/Grep/LS proceed). In
> `advise`/`suggest`/`soft`/`shadow`/`off`, nothing is blocked. You can satisfy
> the route, use an escape valve, or run `llm-router set-enforce off`. Whether a tool
> is held is therefore **mode-dependent** — not a blanket guarantee. See
> `Docs/configuration.md` and `llm-router doctor` for the resolved mode.

## Routing guarantees — honest scope (CHZ-AUD-A-03/A-05)

- **Push (Claude Code hook):** interception of every eligible prompt is
  guaranteed, but **external execution as the answer is NOT** — in the default
  (non-zero-Claude) modes the routed result is *advisory context* and Claude
  keeps the final call. **Only `LLM_ROUTER_ZERO_CLAUDE=1`** turns a successful route
  into an authoritative turn replacement.
- **PreToolUse enforcement cannot intercept a prose-only answer.** It gates
  *tool calls*; if Claude answers directly in text, no PreToolUse mode (including
  `hard`) can force routing. Prose-only routing needs the UserPromptSubmit layer
  with zero-Claude semantics.
- **Pull integrations (Cursor / Copilot / Windsurf / Gemini / OpenCode):**
  best-effort — the host model *decides* whether to call a LLM Router tool. Not
  guaranteed interception.

---

## How to read a routing hint

When `⚡ ROUTE:` appears in your context, the UserPromptSubmit hook classified the prompt
and is *suggesting* the cheapest model that can likely handle it. Format:

```
⚡ ROUTE: query/simple → try llm_query(complexity="simple") [via heuristic]
⚡ ROUTE: research/moderate → try llm_research
⚡ ROUTE: code/complex → try llm_code(complexity="complex")
```

**The economic point**: a good-enough answer from a local/cheap model (Ollama, Codex,
Gemini, Kimi) can be much cheaper than Claude handling it directly. So when the suggested
model can clearly do the job, prefer it. That's the whole value of LLM Router.

## Edit-shaped work → `llm_edit` first

Editing a small, known set of files (a refactor, a bug fix, a small feature) is not
"just do it yourself" work — call **`llm_edit(task, files=[...])`** before reading the
files and reasoning about the change yourself. It routes to a cheap model that reads
the files and returns validated `{file, old_string, new_string}` pairs: every
`old_string` is checked for an exact, unique match and the result is syntax-checked
before you ever see it, with up to 3 retries (rejection reason fed back to the model)
baked in. **Apply the returned pairs with your Edit tool exactly as given** — do not
re-derive or paraphrase them; that throws away the point of routing the reasoning off
Claude. Prefer it whenever the edit touches ≤3 files you can already name. It still
does not decide for you: if the result comes back unapplied (validation failed after
3 tries) or the task genuinely needs exploration across many unknown files, do the
edit yourself — this is guidance, not enforcement.

<!-- llm_router-text-job-bind:begin commit -->
<!-- llm_router-text-job-bind:begin pr -->
## Commit messages and PR bodies → do not write them: use the placeholder
<!-- llm_router-text-job-bind:end -->
<!-- llm_router-text-job-bind:begin no-pr -->
## Commit messages → do not write them: use the placeholder
<!-- llm_router-text-job-bind:end -->

A PreToolUse hook (`llm_router-text-job-bind.py`, listed by `llm-router verify`) writes the text from the
real diff with the local model, checks it, and puts it in your command.
You do not write that text and you do not copy it. Write exactly:

```
git commit -m "${LLM_TEXT:?}"
<!-- llm_router-text-job-bind:begin pr -->
gh pr create --title "<short title>" --body "${LLM_TEXT:?}"
<!-- llm_router-text-job-bind:end -->
```

- Keep the double quotes. If the hook did not replace the placeholder the command does not run: Claude Code
  refuses it ("A variable in braces in this command can't be checked before it runs") or the shell aborts it
  (`LLM_TEXT: parameter not set`), so the placeholder is never committed or posted. Either message means the
  hook is not active here: write the text yourself.
- **Stage in its own command first** (`git add <paths>`), then run the commit alone. A `git add` (or any
  command that changes files) before it on the same line is refused: the text is built from the repository
  as it is when the hook runs.
<!-- llm_router-text-job-bind:begin pr -->
  For a PR, commit and push first.
<!-- llm_router-text-job-bind:end -->
  `cd <dir> && git commit ...` and `git -C <dir> commit ...` are fine.
- Anything else you write in the same command stays. Put attribution lines in a second `-m "Co-Authored-By: ..."`.
<!-- llm_router-text-job-bind:begin pr -->
  In a PR body, put them on new lines after the placeholder inside the quotes (a real line break, not a
  typed `\n`).
<!-- llm_router-text-job-bind:end -->
- Not supported with the placeholder: `--amend`, paths after the message, `-F`, heredocs and `$(...)` in the
  message.
<!-- llm_router-text-job-bind:begin pr -->
  For a PR also: `--fill` and `--web`.
<!-- llm_router-text-job-bind:end -->
- A denied command is not a failure: the reason says why (the local job did not pass its checks, did not
  finish in time, or the shape is unsupported) and nothing was run. Write the text yourself and run the
  command again without the placeholder.
<!-- llm_router-text-job-bind:begin no-pr -->
- Pull request bodies have no placeholder here: write them yourself, as you would without this hook.
<!-- llm_router-text-job-bind:end -->
<!-- llm_router-text-job-bind:end -->

## Self-contained text jobs → `llm_text_job` (on by default for a passed local model)

<!-- llm_router-text-job-bind:begin commit -->
<!-- llm_router-text-job-bind:begin pr -->
(Commit messages and PR bodies in a git/gh command use the placeholder above, which is this same job,
bound. This section is for a summary of long output and for hosts where that hook is not installed.)
<!-- llm_router-text-job-bind:end -->
<!-- llm_router-text-job-bind:begin no-pr -->
(Commit messages in a git command use the placeholder above, which is this same job, bound. This section
is for PR descriptions, a summary of long output, and for hosts where that hook is not installed.)
<!-- llm_router-text-job-bind:end -->
<!-- llm_router-text-job-bind:end -->
Writing a commit message from a diff, a PR description from commits/diff, or a summary
of long test/log output is a job whose ENTIRE input is already in hand — there is
nothing for a local model to guess, which is the usual failure mode this file warns
about elsewhere. If `LLM_ROUTER_LOCAL_TEXT_JOBS=1` is set, or the flag is unset and a `local-check` pass covers the job (the tool is then listed), call
**`llm_text_job(job, input_text)`** for these three jobs (`commit_message`,
`pr_description`, `summarize_output`) instead of writing them yourself. The result is
checked before you see it (grounded in a real changed file, keeps error lines/file:line
refs/exit codes, has the required sections) and comes back `accepted`, `rejected`, or
`fallback`. **Only use the text when `status=accepted`** — on `rejected` or `fallback`
(including when no pass covers the job, or, with the flag unset, the local model failed: that call never reaches a cloud model) do the job yourself from
`input_text`; that is expected, not a failure. Ollama cloud models (`-cloud` / `:cloud` tags) are excluded from local routing. `accepted` means the structural checks passed, not that the text is true —
skim it against the diff or output before using it. Docstrings are edit-shaped work on a
known file, not a text job — use `llm_edit` for those instead.

## What to do

1. If the task fits the hint, **call the suggested MCP tool** (`llm_query` / `llm_analyze`
   / `llm_code` / `llm_research` / `llm_generate`) and return its result.
2. If the tool's answer is weak, incomplete, or the model refuses, **you take over** —
   fall back to handling it yourself. No penalty, no violation. This is expected.
3. Use your judgment on where the hint is wrong (e.g. a "simple" prompt that actually
   needs repo context). Routing is a suggestion; correctness wins.

## What NOT to do (honesty guardrails — these matter more than saving tokens)

- **Never fabricate a routed answer.** If you route, actually call the tool; do not invent
  what a cheap model "would have said." A pre-computed DRAFT injected by the hook is an
  unverified hint, not ground truth — verify or route before presenting it as fact.
- **Never present an uncertain routed answer as authoritative.** If the local model may
  lack current or repo-specific context, say so or route WITH context (`context=…`).
- Don't refuse or stall a task because a hint fired. There is no "blocked" state in advise
  mode — if routing doesn't fit, just do the work.

---

## Task Type → Tool Mapping

| Route hint | MCP tool | Notes |
|---|---|---|
| `research/*` | `llm_research` | Perplexity / web-grounded models |
| `generate/*` | `llm_generate` | Gemini Flash / Haiku for writing |
| `analyze/*` | `llm_analyze` | Sonnet-class for deep analysis |
| `code/*` | `llm_code` | Coder models (Ollama qwen-coder, Codex, etc.) — pure code Q&A, not file edits |
| `code/*` (editing known files) | `llm_edit` | Validated old/new pairs, applied as-is with your Edit tool |
| `query/*` | `llm_query` | Haiku / Gemini Flash / Kimi for questions |
| `image/*` | `llm_image` | Image generation models |
| `auto/*` | `llm_route` | Full re-classification |

The pool routes across whatever is available on this machine: local Ollama models,
Codex CLI, Gemini, Kimi/Moonshot, OpenAI, and Claude (subscription or API) for the
genuinely complex tier.

## When no hint is present

Prefer the cheap tools for offloadable work, but never force it:
- Research / current events → `llm_research`
- Writing / content → `llm_generate`
- Deep analysis → `llm_analyze`
- Code questions → `llm_code`
- Editing a small, known set of files → `llm_edit` (see above)
- Simple questions → `llm_query`

Reading files, running commands, and one-off edits you already know the exact change for
are normal agent work — just do it. When technical-op condensing is enabled
(not shipped yet), results of read-only technical operations (Grep, Glob, LS, Read, and
read-only `git`/`ls`/`cat`/`find`/`rg` commands) may arrive pre-summarised by a local model;
re-run the operation only if the summary is insufficient, and say so. With it off, results
arrive raw.
Edit-shaped work on a small known file set is different — see `llm_edit` above: working
out the diff itself is reasoning worth routing.

---

## Token-Efficient Responses

Independent of routing, keep replies tight:

- **Skip preamble** ("I'll help", "Let me", "Great question", "Certainly").
- **Lead with the result**; reasoning only if asked or non-obvious.
- **Fragments are fine**: ✓ "Routed → Gemini Flash." over a full sentence. Never state a dollar saving yourself; the only savings figure is `up to $X (upper bound)`, printed by the router.
- **Drop unnecessary articles** (a/an/the) when omitting them doesn't change meaning.
- **No trailing summaries** restating what you just did.
- **≥3 items → table or bullets**, not prose.
- **Don't restate the user's request** before answering it.
