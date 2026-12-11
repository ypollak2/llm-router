"""Scout: a standalone, flag-gated (LLM_ROUTER_SCOUT=on) stdio MCP server that delegates bounded read-only sub-tasks
(locate / search / list_usages / run_tests / read_summarize) to a separate delegate and returns a validated, grounded
result. Built for the PREREG-v4 R5 experiment; nothing installs or registers it. See ``scout.server``."""
