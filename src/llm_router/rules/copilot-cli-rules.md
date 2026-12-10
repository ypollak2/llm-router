<!-- llm_router-rules-version: 2 -->
# LLM Router — GitHub Copilot CLI Routing Rules

> These rules apply when using llm_router MCP tools inside GitHub Copilot CLI.
> Copilot CLI supports MCP servers via /mcp add or config file.
> Copilot CLI reads MCP servers from `~/.copilot/mcp-config.json`; `llm-router install --host copilot-cli` writes the llm_router entry there.
> `llm-router install --host copilot-cli` also writes `~/.copilot/hooks/llm-router.json` (SessionStart context, PreToolUse hold).

---

## How to Route

Copilot CLI loads MCP servers from the project or global config. Once llm_router is
registered, call MCP tools directly:

```
Rule: for research/generate/code/analyze tasks → call llm_auto(prompt=<the task>)
```

For research tasks specifically, always prefer `llm_research` (web-grounded via Perplexity).

---

## Task Type → Tool Mapping

| Task | Tool | Notes |
|---|---|---|
| Simple factual question | `llm_query` | Ollama → Gemini Flash → GPT-4o-mini |
| Research / current events | `llm_research` | Perplexity (web-grounded) |
| Writing / content | `llm_generate` | Gemini Flash → Haiku |
| Deep analysis | `llm_analyze` | Ollama → GPT-4o |
| Code generation | `llm_code` | Ollama → Codex → o3 |
| Deep reasoning / proofs | `llm_reason` | Extended-thinking model |
| Unknown / auto-detect | `llm_auto` | Classifies + routes automatically |

---

## When NOT to Route

- File edits — execute directly with Copilot CLI tools
- Short inline questions you already know

---

## Savings Visibility

Run `llm_savings` to see cross-session totals.

---

## Token-Efficient Responses

Skip preamble. Lead with result. Fragments fine when meaning is clear.
No trailing summaries. ≥3 items → bullets. Never restate the user's request.
