---
id: UX-GAIN-DOC-1
status: fixed on `fix/llm-gain-tool-text` (found by the 16.4.0 VERIFY pass, 2026-12-10; deploy: refresh the installed package and reconnect the MCP server)
---
## UX-GAIN-DOC-1. The `llm_gain` tool description still promised the savings figures 16.4.0 removed

- **Symptom (2026-12-10).** After 16.4.0 (UX-MONEY-1) `llm_gain` prints only the `up to $X (upper bound)` line, actual billed cost and counts, but its docstring in `src/llm_router/tools/admin.py` — the MCP tool description loaded into the model's tool list — still said "showing actual costs vs. Opus baseline and efficiency multiplier" and listed "Total savings and efficiency multiplier" as a feature. Found by the independent 16.4.0 VERIFY claim audit.
- **Cause.** The UX-MONEY-1 grep-gate (`tests/test_ux_one_money_line.py`) walks string constants but deliberately skips docstrings, because many docstrings explain the removed forms. A tool function's docstring is not such a comment: it is user-visible text.
- **Fix.** The `llm_gain` docstring describes what the tool prints now. `test_mcp_tool_descriptions_carry_no_savings_claim` applies the gate's banned patterns, plus "efficiency multiplier", "opus baseline" and "total savings", to the docstring of every function under `src/llm_router/` named `llm`, `llm_*`, `web_search` or `agoragentic_*`, nested ones included (the front-door `llm` is defined inside its register function): 91 at the time of the fix.
- **Known limit.** A tool registered under a function name outside that pattern (for example the `_fn` closures `tools/agents.py` registers for `llm_router_agent_*`) is scanned only if its function is itself named to match.
- **Test.** `tests/test_ux_one_money_line.py::test_mcp_tool_descriptions_carry_no_savings_claim` (fails on the old docstring with three hits, passes on the new one; asserts it scanned at least 40 tool functions).
