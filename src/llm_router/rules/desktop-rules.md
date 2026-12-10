<!-- llm_router-rules-version: 3 -->
# LLM Router — Claude Desktop Routing Rules

> LLM Router routes each task to the cheapest capable model before Claude Desktop generates
> its own response. Call the appropriate tool BEFORE answering.
>
> **Pull routing:** Claude Desktop uses pull routing — YOU must call the tool. The tool
> returns the response; relay it verbatim. (No UserPromptSubmit hook is available in
> Desktop; push routing requires Claude Code CLI.)

## Task Type → Tool Mapping

Every row is a tool this server registers on its default surface (`llm_router_status(view="health")`
lists what is reachable). `llm` is the one completion tool; `task` says what kind of work it is.

| Task | Call | Notes |
|---|---|---|
| Simple factual question | `llm(task="query")` | cheapest capable model |
| Research / current events | `llm(task="research")` | web-grounded when a research provider is configured |
| Writing / content | `llm(task="generate")` | |
| Deep analysis / review / reasoning | `llm(task="analyze")` | add `tier="best"` for the hardest problems |
| Code generation / refactor | `llm(task="code")` | |
| Unknown / auto-detect | `llm_route` | classifies, then routes |
| Edit a few known files | `llm_edit` | returns validated old/new pairs; apply them as given |

## Rules

1. Call the matching tool **before** generating your own response.
2. Return the tool's output to the user **as-is** (don't paraphrase).
3. Only use native Claude intelligence for tasks where all LLM Router MCP servers
   are unavailable (`llm_router_status(view="health")` can verify).
4. Use `llm(task="research")` for anything time-sensitive — training has a cutoff.

## Token-Efficient Responses

Skip preamble. Lead with result. Fragments fine when meaning is clear.
No trailing summaries. ≥3 items → bullets. Never restate the user's request.
