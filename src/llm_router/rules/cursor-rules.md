<!-- llm_router-rules-version: 3 -->
# LLM Router — Cursor IDE Routing Rules

> LLM Router routes each task to the cheapest capable model before Cursor generates
> its own response. Call the appropriate tool BEFORE answering.
>
> **Pull routing:** Cursor uses pull routing — YOU must call the tool. The tool
> returns the response; relay it verbatim. The model decides whether to call it; if it
> does not, the turn is not routed.

## Task Type → Tool Mapping

| Task | Tool | Notes |
|---|---|---|
| Simple factual question | `llm_query` | Ollama → Gemini Flash → GPT-4o-mini |
| Research / current events | `llm_research` | Perplexity (web-grounded) |
| Writing / content | `llm_generate` | Gemini Flash → Haiku |
| Deep analysis / review | `llm_analyze` | Ollama → GPT-4o |
| Code generation / refactor | `llm_code` | Ollama → Codex → o3 |
| Deep reasoning / proofs | `llm_reason` | Extended-thinking model |
| Unknown / auto-detect | `llm_auto` | Classifies + routes automatically |

## Rules

1. Call the matching tool **before** generating your own response.
2. Return the tool's output to the user **as-is** (don't paraphrase).
3. Only use native Cursor intelligence for file navigation, terminal commands,
   or when all LLM Router MCP servers are unavailable.
4. If `llm_code` or similar is unavailable, proceed normally and note it.

## Tips

- Use `llm_research` for anything time-sensitive — Ollama has a training cutoff
- Use `llm_auto` when unsure which tool to call
- Specify complexity for better model selection: `llm_code(prompt="...", complexity="complex")`

## Token-Efficient Responses

Skip preamble. Lead with result. Fragments fine when meaning is clear.
No trailing summaries. ≥3 items → bullets. Never restate the user's request.
