<!-- llm_router-rules-version: 3 -->
# LLM Router — OpenCode IDE Routing Rules

> LLM Router routes each task to the cheapest capable model before OpenCode generates
> its own response. Call the appropriate tool BEFORE answering.
>
> **Pull routing:** OpenCode uses pull routing — YOU must call the tool. The tool
> returns the response; relay it verbatim. Nothing calls it for you: if the model
> does not call the tool, the turn is not routed.

## Task Type → Tool Mapping

| Task | Tool | Notes |
|---|---|---|
| Simple factual question | `llm(task="query")` | Ollama → Gemini Flash → GPT-4o-mini |
| Research / current events | `llm(task="research")` | Perplexity (web-grounded) |
| Writing / content | `llm(task="generate")` | Gemini Flash → Haiku |
| Deep analysis / review / reasoning | `llm(task="analyze", tier="best")` | Ollama → GPT-4o |
| Code questions / generation | `llm(task="code")` | Ollama → Codex → o3 |
| Edits to a small, known set of files | `llm_edit` | Validated `old_string`/`new_string` pairs; apply them as given |
| Unknown / auto-detect | `llm_route` | Classifies and picks the model |

## Rules

1. Call the matching tool **before** generating your own response.
2. Return the tool's output to the user **as-is** (don't paraphrase).
3. Only use native OpenCode intelligence for file navigation, terminal commands,
   or when all LLM Router MCP servers are unavailable.
4. Use `llm(task="research")` for anything time-sensitive — training has a cutoff.

## Token-Efficient Responses

Skip preamble. Lead with result. Fragments fine when meaning is clear.
No trailing summaries. ≥3 items → bullets. Never restate the user's request.
