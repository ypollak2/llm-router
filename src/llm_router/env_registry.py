"""Central registry of every environment variable **the package** reads.

SCOPE, stated because it was over-claimed (T-28, audit 2026-09-22). This covers
`src/llm_router/`. It does NOT cover `scripts/`, where an independent AST scan
found 18 further variables. The previous first line said "every environment
variable this codebase reads", which is a larger claim than the registry keeps —
and a registry that over-states its own coverage is worse than one that does
not exist, because it stops people looking.

Extending the scan to `scripts/` is a real option; declaring the boundary is the
minimum. `tests/test_env_registry.py` enforces the boundary as written here.

RED8-10. 195 distinct variables are read across 313 sites, and nothing declared
them. A config surface nobody has enumerated cannot be documented, cannot be
validated, and drifts silently -- the audit counted 186; by the time it was
measured here it was 195, and no one had noticed the difference.

WHY THIS IS A CHECKED-IN LITERAL AND NOT GENERATED
--------------------------------------------------
The obvious implementation is to walk the AST at import time and build this dict
from what the code actually reads. That would be worthless. The test that
validates the registry ALSO walks the AST, so a generated registry validates
against itself and passes unconditionally -- exactly the trap this audit has
already found twice:

  * ``tool_surface.unregistered()`` checked tier constants against ``_TIERS``,
    which IS the tier constants. A bogus tool name passed lint and 106 tests.
  * ``lint_tool_surface.py`` checks emitters against emitters, and reports clean
    under the same mutation.

Both LOOKED like validation. So this literal is the DECLARATION and the AST scan
is INDEPENDENT ground truth; the test compares them. Adding a new
``os.environ.get("X")`` fails that test until someone declares X here, which is
the entire point -- the friction is the feature.

CATEGORIES
----------
``llm_router``              this project's own configuration
``provider_credential`` third-party API keys and tokens -- never log these
``external_tool``       config for tools we shell out to or integrate with
``platform``            OS/terminal conventions (HOME, NO_COLOR, ...)
``test_only``           set by the test runner; must not affect production paths
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "ENV_REGISTRY",
    "CATEGORIES",
    "registered_names",
    "category_of",
    "PUBLIC",
    "PublicSetting",
    "MAX_PUBLIC",
    "is_public",
    "public_names",
]

CATEGORIES = frozenset(
    {"llm_router", "provider_credential", "external_tool", "platform", "test_only"}
)

#: name -> (category, first_module_that_reads_it, module_count_at_registration)
ENV_REGISTRY: dict[str, tuple[str, str, int]] = {
    # ── llm_router  (154) ──
    "LLM_ROUTER_ADMIN_ACTIONS_PATH": ("llm_router", "admin_actions.py", 1),
    # opt-in forward proxy (beta): listen port the install command writes into the service file
    "FWDPROXY_PORT": ("llm_router", "commands/fwdproxy.py", 1),
    "LLM_ROUTER_AGENTIC_MODEL": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_AGENTS_CONFIG": ("llm_router", "tools/agents.py", 1),
    "LLM_ROUTER_AGENT_POLICY_MODE": ("llm_router", "router.py", 1),
    "LLM_ROUTER_AGENT_ROUTE_ALLOW": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_AGENT_WORKERS": ("llm_router", "agent_exec.py", 1),
    "LLM_ROUTER_AGENT_SLOT_TTL_S": ("llm_router", "hooks/agent-route.py", 2),
    "LLM_ROUTER_AGENT_ROUTE_CODEX": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_AGENT_RESULTS_DAYS": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_AGENT_ROUTE_CODEX_DAILY_BUDGET": ("llm_router", "hooks/agent-route.py", 1),
    # 2026-10-03: the Codex agent model used for subagent delegation (gpt-6-astra
    # by default — see codex_agent/REPORT.txt: 13/17 vs Claude's 13/17 on
    # identical real tasks, Wilson95 CIs overlapping). Previously hardcoded via
    # omission (run_codex's own default, gpt-5.5, which the evidence never
    # measured because that arm hit the account's quota on task 1).
    "LLM_ROUTER_CODEX_AGENT_MODEL": ("llm_router", "hooks/agent-route.py", 1),
    # 2026-10-03: delegations per rolling 5h Codex window (default 15, below the
    # ~17 a ChatGPT Plus account managed before its usage limit). 0 blocks all
    # Codex delegation (kill switch); it does not remove the cap.
    "LLM_ROUTER_CODEX_WINDOW_BUDGET": ("llm_router", "codex_window.py", 1),
    # 2026-11-04 (D-373): weekly Plus-meter percentage (default 60) at or above which every Codex caller except
    # agent-route refuses; "off" disables the reserve. Read in codex_meter.py.
    "LLM_ROUTER_CODEX_RESERVE_PCT": ("llm_router", "codex_meter.py", 1),
    # 2026-11-04 (R2): "off" stops the router lifting a Codex bench itself (fresh-meter headroom, one canary per 3 h).
    "LLM_ROUTER_CODEX_BENCH_PROBE": ("llm_router", "codex_bench.py", 1),
    # 2026-09-28: opt-in override that keeps agent-route active (Codex/DIRECT
    # routing) in a headless (CLAUDE_CODE_ENTRYPOINT=sdk-*) session. Default
    # off — see the headless-guard note in hooks/agent-route.py.
    "LLM_ROUTER_AGENT_ROUTE_HEADLESS": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_ALERT_WEBHOOK": ("llm_router", "alerts.py", 1),
    # T-09: the quality/cost exchange rate in the bandit's reward — what one
    # correct answer is worth, in dollars. 0 makes the bandit rank purely by
    # cheapness, which is what the old unbounded ratio effectively did.
    "LLM_ROUTER_ANSWER_VALUE_USD": ("llm_router", "telemetry.py", 1),
    # Batch editing beta; off by default, read on each call.
    # Local repair always requires a sandboxed check.
    "LLM_ROUTER_APPLY_REPAIR": ("llm_router", "apply_tool.py", 1),
    "LLM_ROUTER_APPLY_REPAIR_S": ("llm_router", "apply_tool.py", 1),
    "LLM_ROUTER_APPLY_SANDBOX": ("llm_router", "apply_tool.py", 1),
    "LLM_ROUTER_APPLY": ("llm_router", "apply_tool.py", 1),
    # T-15: explicit override for the HOST config dir (~/.claude). Distinct from
    # LLM_ROUTER_HOME, which covers llm-router's own state.
    "LLM_ROUTER_CLAUDE_DIR": ("llm_router", "install_hooks.py", 1),
    "LLM_ROUTER_ALLOWED_HOSTS": ("llm_router", "route_server.py", 1),
    "LLM_ROUTER_ALLOW_STUBS": ("llm_router", "cost.py", 2),
    "LLM_ROUTER_ALLOW_SUBAGENTS": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_ANOMALY_THRESHOLD": ("llm_router", "session_spend.py", 1),
    "LLM_ROUTER_AUDIT_DISABLED": ("llm_router", "misroute_audit.py", 1),
    "LLM_ROUTER_AUDIT_PATH": ("llm_router", "enterprise/audit.py", 1),
    # PR2 follow-up (2026-09-24): opt-in gate for the background benchmark
    # fetch, shared by benchmarks.py's benchmark_auto_fetch_enabled() and
    # hooks/session-start.py's ImportError fallback of the same check — off
    # by default (North Star #5, local-first).
    "LLM_ROUTER_AUTO_BENCHMARK_FETCH": ("llm_router", "benchmarks.py", 2),
    "LLM_ROUTER_BANDIT": ("llm_router", "router.py", 1),
    "LLM_ROUTER_BASH_COMPRESS": ("llm_router", "hooks/bash-compress.py", 1),
    "LLM_ROUTER_BENCHMARK_TTL_DAYS": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_BLOCK_PROVIDERS": ("llm_router", "router.py", 1),
    "LLM_ROUTER_BOUNDED_OPERATIONAL": ("llm_router", "bounded_operational.py", 1),
    "LLM_ROUTER_BROKER_CONCURRENCY": ("llm_router", "session_broker.py", 1),
    "LLM_ROUTER_BROKER_SECRET_FILE": ("llm_router", "session_broker.py", 1),
    "LLM_ROUTER_BROKER_SOCK": ("llm_router", "session_broker.py", 1),
    "LLM_ROUTER_BUDGETS_DB_PATH": ("llm_router", "budget_backend.py", 1),
    "LLM_ROUTER_BUDGET_BACKEND": ("llm_router", "budget_backend.py", 1),
    "LLM_ROUTER_BUDGET_FORECAST_HORIZON_SECONDS": ("llm_router", "budget_backend.py", 1),
    "LLM_ROUTER_BUDGET_FORECAST_MODE": ("llm_router", "budget_backend.py", 1),
    "LLM_ROUTER_BUDGET_FORECAST_WINDOW_SECONDS": ("llm_router", "budget_backend.py", 1),
    "LLM_ROUTER_BUDGET_POSTGRES_DSN": ("llm_router", "budget_backend_postgres.py", 1),
    "LLM_ROUTER_CAPABILITY_ROUTING": ("llm_router", "capabilities.py", 1),
    "LLM_ROUTER_CLASSIFY_LOCAL_ONLY": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_CLAUDE_SUBSCRIPTION": ("llm_router", "commands/demo.py", 6),
    "LLM_ROUTER_CLAUDE_TIMEOUT": ("llm_router", "claude_agent.py", 1),
    "LLM_ROUTER_CODEX_BASELINE": ("llm_router", "cost.py", 1),
    "LLM_ROUTER_CODEX_MODELS": ("llm_router", "codex_agent.py", 1),
    # PLAN v16 P3.6: held-out replay set for the learning update gate; min usable rows; conservative-mode switch.
    "LLM_ROUTER_LEARNING_REPLAY": ("llm_router", "classifier_learning.py", 1),
    "LLM_ROUTER_LEARNING_MIN_REPLAY": ("llm_router", "classifier_learning.py", 1),
    "LLM_ROUTER_CLASSIFIER_CONSERVATIVE": ("llm_router", "classifier_health.py", 1),
    "LLM_ROUTER_COMPLEXITY_KNN": ("llm_router", "complexity_knn.py", 1),
    "LLM_ROUTER_COMPLEXITY_KNN_ARTIFACT": ("llm_router", "complexity_knn.py", 1),
    "LLM_ROUTER_COMPLEXITY_KNN_THRESHOLD": ("llm_router", "complexity_knn.py", 1),
    "LLM_ROUTER_COMPRESS_RESPONSE": ("llm_router", "tools/text.py", 1),
    # 2026-10-02: opt-in gate for llm_text_job (commit messages, PR
    # descriptions, long-output summaries on a local model with a checked
    # fallback). 1 = full chain; unset = LOCAL-ONLY (the passed model alone, hand-back on any failure)
    # when a local-check PASS exists (D-272/D-277), otherwise not taken; 0/false/off or an
    # unrecognised value = off. See tools/text.py's _local_text_jobs_flag.
    "LLM_ROUTER_LOCAL_TEXT_JOBS": ("llm_router", "tools/text.py", 1),
    # 2026-12-07: 1 restores the old combined "saved ~$X est." figure (helper calls + local net + tier summed).
    # PLAN v16 P1.3: opt-in trim / bigger-window before ContextOverflow. Off by default (D-47).
    "LLM_ROUTER_PACK_OVERFLOW": ("llm_router", "pack_overflow.py", 1),
    # W7 (D-360): what a bound commit message holds besides the subject: model | files (default) | none.
    "LLM_ROUTER_TEXT_JOB_BODY": ("llm_router", "text_job_bind/engine.py", 1),
    "LLM_ROUTER_CONFIDENCE_THRESHOLD": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_CONTEXT_OPTIMIZER": ("llm_router", "context.py", 1),
    "LLM_ROUTER_COST_PROFILE": ("llm_router", "repo_config.py", 1),
    "LLM_ROUTER_CP_AUDIT_PATH": ("llm_router", "control_plane/audit.py", 1),
    "LLM_ROUTER_CP_POSTGRES_DSN": ("llm_router", "control_plane/store_postgres.py", 1),
    "LLM_ROUTER_CP_STORE_PATH": ("llm_router", "commands/cp.py", 2),
    "LLM_ROUTER_DB_PATH": ("llm_router", "agentic/telemetry.py", 2),
    "LLM_ROUTER_DELEGATE": ("llm_router", "hooks/enforce-route.py", 1),
    "LLM_ROUTER_DEPLOYMENT_PROFILE": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_DEV_SRC": ("llm_router", "commands/dev_refresh.py", 1),
    "LLM_ROUTER_DIRECT_EXECUTION": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_DRAFT_REVERT_AFTER": ("llm_router", "hooks/draft_usage.py", 1),
    "LLM_ROUTER_DRAFT_TASKS": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_ENFORCE_CONTEXT": ("llm_router", "hooks/auto-route.py", 1),
    # D1 context diet (2026-12-12): opt-in, default off. Shrinks the SessionStart context, drops the SubagentStart
    # block and the CONTEXT PROMPT paragraph of the route hint.
    "LLM_ROUTER_HOOK_DIET": ("llm_router", "hooks/session-start.py", 3),
    # Whole-task delegation (owner decision 2026-12-13): on|off|auto, default auto (ON with a connected, healthy,
    # within-quota subscription delegate); see whole_task.py. The Codex-only flag is its back-compat alias.
    "LLM_ROUTER_WHOLE_TASK": ("llm_router", "whole_task.py", 1),
    "LLM_ROUTER_CODEX_WHOLE_TASK": ("llm_router", "whole_task.py", 1),
    "LLM_ROUTER_QA_ROUTING": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_DISABLE_CONTINUATION_BYPASS": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS": ("llm_router", "router.py", 1),
    "LLM_ROUTER_DYNAMIC_LEADERBOARD_ORDERING": ("llm_router", "dynamic_routing.py", 1),
    "LLM_ROUTER_ENFORCE": ("llm_router", "commands/doctor.py", 9),
    "LLM_ROUTER_ENSEMBLE": ("llm_router", "ensemble.py", 1),
    "LLM_ROUTER_ENSEMBLE_PRIMARY": ("llm_router", "ensemble.py", 1),
    "LLM_ROUTER_ENSEMBLE_SECONDARY": ("llm_router", "ensemble.py", 1),
    "LLM_ROUTER_ENSEMBLE_TIMEOUT": ("llm_router", "ensemble.py", 1),
    "LLM_ROUTER_ESCALATE_DEADLINE_S": ("llm_router", "router.py", 1),
    "LLM_ROUTER_ESCALATE_ON_QUALITY": ("llm_router", "router.py", 1),
    "LLM_ROUTER_ESCALATE_THRESHOLD": ("llm_router", "router.py", 1),
    "LLM_ROUTER_EXECUTION_LEDGER_DB": ("llm_router", "execution_ledger.py", 1),
    "LLM_ROUTER_EXPLAIN": ("llm_router", "tools/routing.py", 2),
    "LLM_ROUTER_FORCE_COLOR": ("llm_router", "surface_status.py", 1),
    "LLM_ROUTER_FREE_TIER_DRAFTS": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_GATES": ("llm_router", "gates.py", 1),
    "LLM_ROUTER_GROUNDING_CHECK": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_LOOP": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_AGENT_WRITES": ("llm_router", "hooks/agent_writes.py", 1),
    "LLM_ROUTER_AGENT_COMMANDS": ("llm_router", "hooks/agent_writes.py", 1),
    "LLM_ROUTER_AGENT_LOOP_BUDGET_S": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_OKF_AUTOINDEX": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_OKF_AUTOINDEX_TTL_H": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_HOOK_BUDGET_S": ("llm_router", "hooks/auto-route.py", 1),
    # P0.7-c: the only switch for the hook's LLM classifier layers (default off).
    "LLM_ROUTER_HOOK_LLM_LAYER": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_CONSTRAINED_TOOLS": ("llm_router", "hooks/agent_loop.py", 1),
    "LLM_ROUTER_AGENT_NUM_CTX": ("llm_router", "hooks/agent_loop.py", 1),
    "LLM_ROUTER_LOCAL_NUM_CTX": ("llm_router", "hooks/agent_loop.py", 1),
    "LLM_ROUTER_AGENT_TEMPERATURE": ("llm_router", "hooks/agent_loop.py", 1),
    "LLM_ROUTER_AGENT_WINDOW": ("llm_router", "hooks/context_budget.py", 1),
    "LLM_ROUTER_MAX_TOOL_RESULT_CHARS": ("llm_router", "hooks/context_budget.py", 1),
    "LLM_ROUTER_LOCAL_VISION": ("llm_router", "vision_registry.py", 1),
    "LLM_ROUTER_TECH_OPS_MAX_BYTES": ("llm_router", "technical_ops.py", 1),
    "LLM_ROUTER_VISION_MODEL": ("llm_router", "vision_registry.py", 1),
    "LLM_ROUTER_COMPRESS_EMIT": ("llm_router", "hooks/bash-compress.py", 1),
    "LLM_ROUTER_IMAGE_INTERCEPT": ("llm_router", "hooks/tool_intercept.py", 1),
    "LLM_ROUTER_TOOLLAYER": ("llm_router", "toolkit/sandbox.py", 1),
    "LLM_ROUTER_TRACE": ("llm_router", "trace.py", 1),
    "LLM_ROUTER_DISCOVERY_TTL_HOURS": ("llm_router", "model_discovery.py", 1),
    "LLM_ROUTER_RESCAN_INTERVAL_S": ("llm_router", "discovery_rescan.py", 1),
    "LLM_ROUTER_REASK_PARAPHRASE": ("llm_router", "reask_detect.py", 1),
    "LLM_ROUTER_TRANSCRIPT_SCAN_CAP_MB": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_CONTEXT_INJECTION": ("llm_router", "context_injection.py", 1),
    "LLM_ROUTER_CACHE_LAYOUT": ("llm_router", "cache_layout.py", 1),
    "LLM_ROUTER_TRACE_FILE": ("llm_router", "trace.py", 1),
    "LLM_ROUTER_BASH_INTERCEPT": ("llm_router", "hooks/tool_intercept.py", 1),
    "LLM_ROUTER_SYNTHETIC": ("llm_router", "routing_quality.py", 2),
    "BENCH_SANDBOX": ("test_only", "routing_quality.py", 1),
    "LLM_ROUTER_GATEWAY_TOKEN": ("provider_credential", "gateway.py", 1),
    "LLM_ROUTER_HARNESS": ("llm_router", "scripts/routerarena/apply_divert_router.py", 1),
    "LLM_ROUTER_HOME": ("llm_router", "hooks/agent_writes.py", 2),
    # NS1 (2026-09-27): override for Claude Code's transcript directory, read by
    # northstar.py so a test (or a future multi-host build) can point the North
    # Star metric at a fixture tree instead of the operator's real ~/.claude.
    # Same override name scripts/groundtruth/sources.py already reads (out of
    # this registry's declared scope, hence declared here where it FIRST
    # enters src/llm_router/).
    "CLAUDE_PROJECTS_DIR": ("llm_router", "northstar.py", 1),
    "LLM_ROUTER_SYMBOL_GROUNDING": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_GATEWAY_HOST": ("llm_router", "presets.py", 1),
    "LLM_ROUTER_GATEWAY_PORT": ("llm_router", "presets.py", 1),
    "LLM_ROUTER_GATEWAY_URL": ("llm_router", "presets.py", 1),
    "LLM_ROUTER_EST_CALIBRATED": ("llm_router", "token_estimate.py", 1),
    "LLM_ROUTER_PROXY_STEPS": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_HEDGE_S": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_STEP_BUDGET_S": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_DEADLINE_BY_SIZE": ("llm_router", "proxy/deadline.py", 1),
    "LLM_ROUTER_COLD_GUARD": ("llm_router", "proxy/cold_guard.py", 1),
    "LLM_ROUTER_DEADLINE_CAP_S": ("llm_router", "proxy/deadline.py", 1),
    "LLM_ROUTER_PREFILL_TOK_S": ("llm_router", "proxy/deadline.py", 1),
    "LLM_ROUTER_TIER_COLD_CACHE_ONLY": ("llm_router", "proxy/cache_cost.py", 1),
    "LLM_ROUTER_PROXY_KEEPALIVE": ("llm_router", "proxy/keepalive.py", 1),
    "LLM_ROUTER_PROXY_KEEPALIVE_AFTER_S": ("llm_router", "proxy/keepalive.py", 1),
    "LLM_ROUTER_PROXY_KEEPALIVE_INTERVAL_S": ("llm_router", "proxy/keepalive.py", 1),
    "LLM_ROUTER_PROXY_R1_GATE": ("llm_router", "proxy/r1_gate.py", 1),
    "LLM_ROUTER_EASY_ROUTE": ("llm_router", "proxy/easy_route.py", 1),
    "LLM_ROUTER_EASY_PROMPT_CAP": ("llm_router", "proxy/easy_route.py", 1),
    "LLM_ROUTER_BASH_READONLY": ("llm_router", "proxy/bash_readonly.py", 1),
    "LLM_ROUTER_XML_RETRY": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_MODEL": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_TRIM": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_MASK": ("llm_router", "proxy/history_mask.py", 1),
    "LLM_ROUTER_PERMCHECK_CAPTURE": ("llm_router", "proxy/permcheck_capture.py", 1),
    "LLM_ROUTER_PROXY_CAP_AFTER_REDUCE": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_MR": ("llm_router", "proxy/mr_summary.py", 1),
    "LLM_ROUTER_PROXY_LAYOUT": ("llm_router", "proxy/history_layout.py", 1),
    "LLM_ROUTER_PROXY_LAYOUT_K": ("llm_router", "proxy/history_layout.py", 1),
    "LLM_ROUTER_PROXY_LAYOUT_SHADOW": ("llm_router", "proxy/history_layout.py", 1),
    "LLM_ROUTER_PIN_BUDGET_CHARS": ("llm_router", "proxy/summary_gate.py", 1),
    "LLM_ROUTER_SUMMARY_GATE": ("llm_router", "proxy/summary_gate.py", 1),
    "LLM_ROUTER_MR_CHUNK_TARGET": ("llm_router", "proxy/mr_summary.py", 1),
    "LLM_ROUTER_MR_CLOSE_THRESHOLD": ("llm_router", "proxy/mr_summary.py", 1),
    "LLM_ROUTER_MR_MAP_NUM_PREDICT": ("llm_router", "proxy/mr_summary.py", 1),
    "LLM_ROUTER_CHUNK_STORE": ("llm_router", "proxy/chunk_store.py", 1),
    "LLM_ROUTER_CHUNK_STORE_MAX": ("llm_router", "proxy/chunk_store.py", 1),
    "LLM_ROUTER_COMPACT_BG": ("llm_router", "proxy/compact_worker.py", 1),
    "LLM_ROUTER_COMPACT_BG_TOOL_GAPS": ("llm_router", "proxy/compact_worker.py", 1),
    "LLM_ROUTER_CAP_GUARD_RECONCILE": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_OKF_BY_WINDOW": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_UNDERCAP_UNPIN": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_UNPIN": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_FULL_CAP": ("llm_router", "proxy/backends.py", 1),
    # Raises the shared local model's window (local_models.raised_window); derived caps follow.
    "LLM_ROUTER_WINDOW_STEP": ("llm_router", "local_models.py", 1),
    "LLM_ROUTER_PROXY_NUM_CTX": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_UPSTREAM": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_PORT": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_UPSTREAM_PORT": ("llm_router", "proxy/failopen_shim.py", 1),
    "LLM_ROUTER_PROXY_LOOP_MAX_CONSECUTIVE": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_LOOP_REPEAT_WINDOW": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_BACKEND_RECYCLE_CMD": ("llm_router", "proxy/backend_recycle.py", 1),
    # D-601: built-in wedge recovery of the dedicated runner (kill flag default on; inert without the pidfile path).
    "LLM_ROUTER_RUNNER_AUTORECOVER": ("llm_router", "proxy/runner_recover.py", 1),
    "LLM_ROUTER_RUNNER_PIDFILE": ("llm_router", "proxy/runner_recover.py", 1),
    # 16.1.2: the setup-local service has no pidfile; the repair reads the server pid from this launchd job.
    "LLM_ROUTER_RUNNER_LAUNCHD_LABEL": ("llm_router", "proxy/runner_recover.py", 1),
    # D-650: also recover on a consecutive_invalid/empty_body trip (default off); optional runner log corroborates it.
    "LLM_ROUTER_RUNNER_RECOVER_ON_EMPTY": ("llm_router", "proxy/runner_recover.py", 1),
    "LLM_ROUTER_RUNNER_LOG": ("llm_router", "proxy/server.py", 1),
    # Local-model web search (tools/web_search.py, search/backend.py): off by default.
    "LLM_ROUTER_WEB_SEARCH": ("llm_router", "tools/web_search.py", 1),
    "LLM_ROUTER_SEARXNG_URL": ("llm_router", "search/backend.py", 1),
    # Cap trip falls back one step without pinning the session to Claude (default off).
    "LLM_ROUTER_PINFIX": ("llm_router", "proxy/local_mode.py", 1),
    "LLM_ROUTER_PINFIX_K": ("llm_router", "proxy/local_mode.py", 1),
    "LLM_ROUTER_PINFIX_MAX_FALLBACKS": ("llm_router", "proxy/local_mode.py", 1),
    "LLM_ROUTER_LOOP_GUARD_CAP_NO_PIN": ("llm_router", "proxy/server.py", 1),
    # SAVEFIX-A3: once Claude answered a sub-agent conversation, it is never served locally again (default on).
    "LLM_ROUTER_CLAUDE_STICKY": ("llm_router", "proxy/local_mode.py", 1),
    # Cap on content blocks added since the last Claude step (suggested 14, off when unset/0): keeps the next
    # Claude call inside the prompt cache's ~20-block lookback (proxy/loop_guard.py BlockCap).
    "LLM_ROUTER_HANDOVER_AT": ("llm_router", "hooks/status-bar.py", 1),
    "LLM_ROUTER_LOCAL_MAX_BLOCKS": ("llm_router", "proxy/loop_guard.py", 1),
    # Main-thread cap on consecutive local steps before a hand-back to Claude (suggested 5, off when unset/0;
    # proxy/loop_guard.py local_main_max_steps). Sub-agent threads keep the loop guard cap. Caveat: the legacy
    # guard's streak is keyed by session id and may include sub-agent steps; the PINFIX guard is per conversation.
    "LLM_ROUTER_LOCAL_MAIN_MAX_STEPS": ("llm_router", "proxy/loop_guard.py", 1),
    # Admission gate (proxy/loop_guard.py local_min_msgs, off when unset/0): no local run starts on a request with
    # fewer than N messages (suggested 20; reason min_msgs, never pins). _ARM = share of conversations gated.
    "LLM_ROUTER_LOCAL_MIN_MSGS": ("llm_router", "proxy/loop_guard.py", 1),
    "LLM_ROUTER_LOCAL_MIN_MSGS_ARM": ("llm_router", "proxy/loop_guard.py", 1),
    # Admission gate (proxy/loop_guard.py local_skip_models, off when unset/empty): comma-separated substrings of the
    # requested model (e.g. "opus") whose runs do not START locally (reason model_skip, never pins).
    "LLM_ROUTER_LOCAL_SKIP_MODELS": ("llm_router", "proxy/loop_guard.py", 1),
    # Toll gate (proxy/toll_gate.py, off when unset): off | shadow | enforce. Prices the saving of a local run against the
    # prompt-cache re-write toll of the next Claude call at run START; shadow records the would-be decision on the row,
    # enforce forwards to Claude with reason toll_gate (never pins). Experimental: the estimate assumes every non-first run
    # misses the cache, so enforce refuses most runs on long prompts; run shadow first and compare with the ledger.
    "LLM_ROUTER_LOCAL_TOLL_GATE": ("llm_router", "proxy/toll_gate.py", 1),
    # Cache anchor (proxy/cache_anchor.py, off when unset): after local steps, the first Claude call of the conversation
    # on the same model gets a cache_control breakpoint where the last Claude-served request ended.
    "LLM_ROUTER_CACHE_ANCHOR": ("llm_router", "proxy/cache_anchor.py", 1),
    # C3 run-start cool-down (proxy/lane_cooldown.py): seconds after a budget_exceeded / local_queue_timeout during which a new
    # local run is not started (reason local_cooldown, never pins). Unset/0 = off. MODE=enforce refuses; otherwise SHADOW:
    # decision unchanged, the ledger row gets cooldown_would_refuse + cooldown_left_s.
    "LLM_ROUTER_LOCAL_FAILFAST_COOLDOWN_S": ("llm_router", "proxy/lane_cooldown.py", 1),
    "LLM_ROUTER_LOCAL_FAILFAST_MODE": ("llm_router", "proxy/lane_cooldown.py", 1),
    # Cache-aware admission (proxy/prefill_gate.py): a local step whose estimated uncached prompt tokens exceed N goes to
    # Claude with reason cache_miss_prefill, never pins. Unset = off, except 15000 for a model flagged slow-prefill;
    # explicit 0 = off. Judged against the one prefix the runner holds (the last request dispatched to it).
    # Filed provider_credential only because the name contains "_TOKEN" (test_credentials_are_categorised_as_such); it
    # holds an integer, as LLM_ROUTER_ESCALATE_MIN_PROMPT_TOKENS below.
    "LLM_ROUTER_LOCAL_MAX_PREFILL_TOKENS": ("provider_credential", "proxy/prefill_gate.py", 1),
    # Local-serving alarm (proxy/local_alarm.py), default off; population label for bench proxies (proxy/obs_fields.py).
    "LLM_ROUTER_LOCAL_ALARM": ("llm_router", "proxy/local_alarm.py", 1),
    "LLM_ROUTER_POP_LABEL": ("llm_router", "proxy/obs_fields.py", 1),
    # Backend-health breaker (proxy/backend_health.py): consecutive empty or
    # sub-second invalid replies before local serving pauses, and the pause.
    "LLM_ROUTER_PROXY_BACKEND_FAIL_N": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_BACKEND_COOLDOWN_S": ("llm_router", "proxy/server.py", 1),
    # Opt-in serve mode (proxy/local_mode.py): off (default) or local-agent.
    "LLM_ROUTER_PROXY_LOCAL_AGENT_MODE": ("llm_router", "proxy/server.py", 1),
    # PR-A: off (default) | on. Conversations whose first user message holds "[[llm-router:claude-only]]"
    # are never served locally (reason claude_marker; proxy/local_mode.py, per request).
    "LLM_ROUTER_CLAUDE_MARKER": ("llm_router", "proxy/local_mode.py", 1),
    # PR-C: unset (default) | turn. turn: a fallback pin lasts one human turn; after
    # LLM_ROUTER_PIN_TURN_MAX_FALLBACKS (default 3) fallbacks it is sticky (reason pinned_sticky).
    "LLM_ROUTER_PIN_SCOPE": ("llm_router", "proxy/local_mode.py", 1),
    "LLM_ROUTER_PIN_TURN_MAX_FALLBACKS": ("llm_router", "proxy/local_mode.py", 1),
    # D-455: which exempt classes refuse local serving (proxy/local_mode.py, read per request
    # through EXEMPT_POLICY_ENV): "coordinator,subagent" (default; also unset/empty/invalid),
    # "coordinator", "coordinator_main" (PR-D; main thread of a coordinator session only; not with
    # "coordinator"), "subagent" or "none"; case-insensitive.
    "LLM_ROUTER_LOCAL_PROMPT_CAP": ("llm_router", "proxy/local_mode.py", 1),
    "LLM_ROUTER_LOCAL_EXEMPT": ("llm_router", "proxy/local_mode.py", 1),
    # SAVEFIX-A2: on (default) | off/0/false/no. Sub-agent threads of a headless (claude -p / SDK)
    # session are refused local serving whatever LLM_ROUTER_LOCAL_EXEMPT says (proxy/local_mode.py, per request).
    "LLM_ROUTER_LOCAL_EXEMPT_HEADLESS": ("llm_router", "proxy/local_mode.py", 1),
    # Opt-in SHADOW mode (proxy/local_shadow.py): off (default) or on.
    "LLM_ROUTER_PROXY_LOCAL_GATE": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_LOCAL_SHADOW": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_TIERS": ("llm_router", "proxy/server.py", 1),
    "LLM_ROUTER_PROXY_LANE_A": ("llm_router", "proxy/lane_a.py", 1),
    "LLM_ROUTER_PROXY_TIER_POLICY": ("llm_router", "proxy/server.py", 1),
    # P2.2-A: routing authority, route (default) | advise; authority.py, per request.
    "LLM_ROUTER_AUTHORITY": ("llm_router", "authority.py", 1),
    # P0.11 (PLAN v16, D-20): the proxy's Haiku guard inputs (proxy/haiku_guard.py).
    "LLM_ROUTER_HAIKU_GUARD_KINDS": ("llm_router", "proxy/haiku_guard.py", 1),
    "LLM_ROUTER_HAIKU_GUARD_AUDIT_DIR": ("llm_router", "proxy/haiku_guard.py", 1),
    "LLM_ROUTER_HAIKU_GUARD_SHADOW_VERDICTS": ("llm_router", "proxy/haiku_guard.py", 1),
    # GE4 (PLAN v16, OD-4): the Frontier shadow switch, off unless on/1/true/yes (shadow_frontier.py).
    "LLM_ROUTER_SHADOW_FRONTIER": ("llm_router", "shadow_frontier.py", 1),
    # P1.7 decision ledger: kill switch (default on); shadow FLAG on ledger rows (off | on; on also
    # needs a passing P1.7-c gate file; it does NOT govern LLM_ROUTER_LOCAL_CLASSIFIER, the older
    # classifier shadow); and the flag's sampling rate (clamped to 5-10%).
    "LLM_ROUTER_DECISION_LEDGER": ("llm_router", "decision_ledger.py", 1),
    "LLM_ROUTER_DECISION_SHADOW": ("llm_router", "decision_ledger.py", 1),
    "LLM_ROUTER_DECISION_SHADOW_RATE": ("llm_router", "decision_ledger.py", 1),
    # Kill switch for the tier decision's quota-pressure step (off/0/false/no).
    "LLM_ROUTER_PROXY_QUOTA_PRESSURE": ("llm_router", "proxy/quota_pressure.py", 1),
    # Escalation signals (proxy/escalation.py): the correction-signal
    # tool-failure streak, and the long/multi-part first-prompt safety floor.
    "LLM_ROUTER_PROXY_ESCALATION_TOOL_FAIL_N": ("llm_router", "proxy/escalation.py", 1),
    "LLM_ROUTER_PROXY_LONG_PROMPT_WORDS": ("llm_router", "proxy/escalation.py", 1),
    "LLM_ROUTER_PROXY_LONG_PROMPT_PARTS": ("llm_router", "proxy/escalation.py", 1),
    "LLM_ROUTER_LOCAL_AGENT": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_TOP_K": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_PROMPT_BUDGET": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_KEEP_RESULTS": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_TOOL_DESC_CHARS": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_EMBED_MODEL": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_LOCAL_AGENT_EDIT": ("llm_router", "local_agent/__init__.py", 1),
    "LLM_ROUTER_GEMINI_BASELINE": ("llm_router", "cost.py", 1),
    "LLM_ROUTER_GEMINI_SUBSCRIPTION": ("llm_router", "commands/demo.py", 3),
    "LLM_ROUTER_GEMINI_TIMEOUT": ("llm_router", "gemini_cli_agent.py", 1),
    "LLM_ROUTER_HEALTH_SNAPSHOT": ("llm_router", "health.py", 1),
    "LLM_ROUTER_PROVIDER_RESET_PATH": ("llm_router", "provider_reset.py", 1),
    "LLM_ROUTER_HISTORY_RELAY": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_HOOK_SLOW_SECONDS": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_HTTP_TIMEOUT": ("llm_router", "hooks/session-end.py", 2),
    "LLM_ROUTER_IDEMPOTENCY_PATH": ("llm_router", "idempotency.py", 1),
    "LLM_ROUTER_IDENTITY_PATH": ("llm_router", "enterprise/identity.py", 1),
    "LLM_ROUTER_INDICATOR": ("llm_router", "surface_status.py", 1),
    "LLM_ROUTER_INVOICE_DISCREPANCY_PCT": ("llm_router", "invoice_reconciliation/__init__.py", 1),
    "LLM_ROUTER_JUDGE_AUTODRAIN": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_MAINTENANCE_AUTO": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_MAINTENANCE_STALE_H": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_JUDGE_CASCADE_SAMPLE_RATE": ("llm_router", "judge_cascade.py", 1),
    "LLM_ROUTER_JUDGE_CASCADE_THRESHOLD": ("llm_router", "judge_cascade.py", 1),
    "LLM_ROUTER_JUDGE_MODEL": ("llm_router", "judge_cascade.py", 1),
    "LLM_ROUTER_JUDGE_HAIKU_FALLBACK": ("llm_router", "judge_select.py", 1),
    "LLM_ROUTER_JUDGE_QUEUE_MAX_ENTRIES": ("llm_router", "judge.py", 1),
    "LLM_ROUTER_JUDGE_QUEUE_MAX_AGE_DAYS": ("llm_router", "judge_hygiene.py", 1),
    "LLM_ROUTER_JUDGE_HAIKU_MAX_CALLS": ("llm_router", "judge_ledger.py", 1),
    "LLM_ROUTER_JUDGE_HAIKU_DAILY_VOLUME": ("llm_router", "judge_ledger.py", 1),
    "LLM_ROUTER_JUDGE_SAMPLE_RATE": ("llm_router", "judge.py", 1),
    "LLM_ROUTER_BREAKER_LOCK_WAIT_S": ("llm_router", "hooks/agent-route.py", 3),
    "LLM_ROUTER_LIBRARIAN_MODEL": ("llm_router", "library/sealer.py", 1),
    "LLM_ROUTER_LOG_JSON": ("llm_router", "logging.py", 1),
    "LLM_ROUTER_LOG_LEVEL": ("llm_router", "logging.py", 1),
    "LLM_ROUTER_MAX_AGENT_DEPTH": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_MAX_CONCURRENT_AGENTS": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_METRICS_INCLUDE_PRESSURE": ("llm_router", "admin_api.py", 1),
    "LLM_ROUTER_MCP_DEADLINE_S": ("llm_router", "mcp_door.py", 1),
    "LLM_ROUTER_MINI_SUMMARY_EVERY": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_OIDC_AUDIENCE": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_OIDC_DEFAULT_ORG": ("llm_router", "server.py", 2),
    "LLM_ROUTER_OIDC_DEFAULT_TEAM": ("llm_router", "server.py", 2),
    "LLM_ROUTER_OIDC_EMAIL_CLAIM": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_OIDC_GROUPS_CLAIM": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_OIDC_ISSUER": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_OIDC_JWKS_URI": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_OIDC_ROLE_MAP": ("llm_router", "enterprise/oidc.py", 1),
    "LLM_ROUTER_ROLLING_SUMMARY": ("llm_router", "hooks/session-end.py", 1),
    "LLM_ROUTER_SUMMARY_EVERY": ("llm_router", "context_summary.py", 1),
    "LLM_ROUTER_SUMMARY_MODEL": ("llm_router", "context_summary.py", 1),
    "LLM_ROUTER_OKF": ("llm_router", "okf.py", 1),
    "LLM_ROUTER_OKF_BUDGET": ("llm_router", "okf.py", 1),
    "LLM_ROUTER_OKF_MIN_SCORE": ("llm_router", "okf.py", 1),
    "LLM_ROUTER_OLLAMA_MODEL": ("llm_router", "model_discovery.py", 1),
    "LLM_ROUTER_PROMOTE_GATE": ("llm_router", "model_discovery.py", 1),
    "LLM_ROUTER_OLLAMA_NUM_CTX": ("llm_router", "providers.py", 1),
    "LLM_ROUTER_OLLAMA_THINK": ("llm_router", "providers.py", 1),
    "LLM_ROUTER_OLLAMA_TIMEOUT": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_OLLAMA_URL": ("llm_router", "hooks/agent_loop.py", 3),
    # One big local model on its own Ollama server; small models keep LLM_ROUTER_OLLAMA_URL.
    # Single-big-local-model limit: the one allowed model, and the VRAM above which another resident model blocks.
    "LLM_ROUTER_LOCAL_MODEL": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_LOCAL_MAX_OTHER_VRAM_GB": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_LOCAL_MODEL_URL": ("llm_router", "toolkit/adapters/ollama.py", 1),
    # "user": LLM_ROUTER_LOCAL_MODEL / LLM_ROUTER_WINDOW_STEP are the user's choice, not the machine profile's (local_profile.effective).
    "LLM_ROUTER_LOCAL_PROFILE": ("llm_router", "local_profile.py", 1),
    # setup-local --preload peer list; same variable scripts/release/quality_gate.py reads.
    "QUALITY_GATE_PEER_OLLAMA_URLS": ("llm_router", "local_ollama.py", 1),
    # Memory guard (ensure_fits): no local model load past what this machine's memory allows.
    "LLM_ROUTER_LOCAL_QUEUE": ("llm_router", "toolkit/local_gate.py", 1),
    "LLM_ROUTER_LOCAL_QUEUE_START_MAX_WAIT_S": ("llm_router", "proxy/backends.py", 1),
    "LLM_ROUTER_LOCAL_SLOTS": ("llm_router", "toolkit/local_gate.py", 1),
    "LLM_ROUTER_LOCAL_GATE_DIR": ("llm_router", "toolkit/local_gate.py", 1),
    "LLM_ROUTER_MEM_GUARD": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_MEM_HEADROOM": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_MEM_RESERVE_GB": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_MEM_ON_PRESSURE": ("llm_router", "toolkit/adapters/ollama.py", 1),
    "LLM_ROUTER_OLLAMA_WARMUP": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_OLLAMA_WATCHDOG": ("llm_router", "ollama_watchdog.py", 1),
    "LLM_ROUTER_OLLAMA_WATCHDOG_FAIL_N": ("llm_router", "ollama_watchdog.py", 1),
    "LLM_ROUTER_OLLAMA_WATCHDOG_MIN_INTERVAL_S": ("llm_router", "ollama_watchdog.py", 1),
    "LLM_ROUTER_OLLAMA_WATCHDOG_RESTART": ("llm_router", "ollama_watchdog.py", 1),
    "LLM_ROUTER_OLLAMA_WATCHDOG_TIMEOUT_S": ("llm_router", "ollama_watchdog.py", 1),
    "LLM_ROUTER_OLLAMA_WARMUP_MODEL": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_PLAYWRIGHT_COMPRESS": ("llm_router", "hooks/playwright-compress.py", 1),
    "LLM_ROUTER_POLICY": ("llm_router", "cli_init_policy.py", 2),
    "LLM_ROUTER_POLICY_PATH": ("llm_router", "control_plane/migration.py", 1),
    "LLM_ROUTER_PREMIUM_MAX_PRESSURE": ("llm_router", "router.py", 1),
    "LLM_ROUTER_PRESET": ("llm_router", "presets.py", 1),
    "LLM_ROUTER_PROFILE": ("llm_router", "repo_config.py", 2),
    "LLM_ROUTER_PROJECT_DIR": ("llm_router", "semantic/scope.py", 1),
    "LLM_ROUTER_PROVIDER_REGISTRY_PATH": ("llm_router", "provider_registry.py", 1),
    "LLM_ROUTER_PXPIPE_ENABLED": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_PXPIPE_HEAVY_MODELS": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_PXPIPE_URL": ("llm_router", "hooks/session-start.py", 1),
    # NS4 quality breaker — a class (lever, task_type[, model]) whose routed
    # answers keep failing (northstar.units() redo/discarded) is un-routed
    # automatically. See quality_breaker.py for the state machine.
    "LLM_ROUTER_QUALITY_BREAKER_COOLDOWN_S": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_LOOKBACK_DAYS": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_MIN_N": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_PATH": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_PROBE_SIZE": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_THRESHOLD": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_BREAKER_WINDOW": ("llm_router", "quality_breaker.py", 1),
    "LLM_ROUTER_QUALITY_MIN_CALLS": ("llm_router", "quality_feedback.py", 1),
    "LLM_ROUTER_QUALITY_SKIP": ("llm_router", "quality_feedback.py", 1),
    "LLM_ROUTER_QUALITY_SKIP_THRESHOLD": ("llm_router", "quality_feedback.py", 1),
    "LLM_ROUTER_QUOTAS_PATH": ("llm_router", "enterprise/quotas.py", 1),
    "LLM_ROUTER_QUOTA_DELAY": ("llm_router", "quota_tracker.py", 1),
    "LLM_ROUTER_QUOTA_RETRY": ("llm_router", "quota_tracker.py", 1),
    "LLM_ROUTER_QUOTA_MAX_AGE": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_QUOTA_TTL": ("llm_router", "hooks/auto-route.py", 2),
    "LLM_ROUTER_NO_DETACHED_SPAWN": ("llm_router", "hooks/auto-route.py", 1),
    # Verifier PR C (SHADOW): kill switch for patch capture + worker spawn, and the per-unit
    # verify budget (default 120 s, capped at 300 s).
    "LLM_ROUTER_VERIFY": ("llm_router", "verify_queue.py", 1),
    "LLM_ROUTER_VERIFY_BUDGET_S": ("llm_router", "verify_worker.py", 1),
    "LLM_ROUTER_RENDER_MODE": ("llm_router", "hooks/response_formatter.py", 1),
    "LLM_ROUTER_RESPONSE_ROUTER": ("llm_router", "commands/doctor.py", 3),
    "LLM_ROUTER_ROUTE_BANNER": ("llm_router", "hooks/agent-route.py", 2),
    "LLM_ROUTER_ROUTING_LEDGER": ("llm_router", "routing_quality.py", 1),
    "LLM_ROUTER_SECRETS_BACKEND": ("llm_router", "secrets_vault.py", 1),
    "LLM_ROUTER_SEMANTIC_ARM": ("llm_router", "semantic/modes.py", 2),
    "LLM_ROUTER_SEMANTIC_AUTOINDEX": ("llm_router", "semantic/autoindex.py", 1),
    "LLM_ROUTER_SEMANTIC_AUTOINDEX_COOLDOWN_S": ("llm_router", "semantic/autoindex.py", 1),
    "LLM_ROUTER_SEMANTIC_AUTOINDEX_MAX_FILES": ("llm_router", "semantic/autoindex.py", 1),
    "LLM_ROUTER_SEMANTIC_AUTOINDEX_SCRATCH_PREFIXES": ("llm_router", "semantic/autoindex.py", 1),
    "LLM_ROUTER_SEMANTIC_CACHE": ("llm_router", "semantic_cache.py", 2),
    "LLM_ROUTER_SEMANTIC_CACHE_THRESHOLD": ("llm_router", "semantic_cache.py", 1),
    "LLM_ROUTER_SEMANTIC_CENTROIDS": ("llm_router", "semantic_classify.py", 1),
    "LLM_ROUTER_SEMANTIC_CLASSIFIER_BACKEND": ("llm_router", "semantic_classify.py", 1),
    "LLM_ROUTER_SEMANTIC_HISTORY": ("llm_router", "semantic/modes.py", 1),
    "LLM_ROUTER_SEMANTIC_INTERVENTION": ("llm_router", "semantic/modes.py", 1),
    "LLM_ROUTER_SEMANTIC_REFRESH": ("llm_router", "semantic/refresh.py", 1),
    "LLM_ROUTER_SEMANTIC_REFRESH_EVERY": ("llm_router", "semantic/refresh.py", 1),
    "LLM_ROUTER_SEMANTIC_SOURCE": ("llm_router", "semantic/modes.py", 1),
    "LLM_ROUTER_SEMANTIC_ST_MODEL": ("llm_router", "semantic_classify.py", 1),
    "LLM_ROUTER_SERVICE_PORT": ("llm_router", "hook_client.py", 3),
    "LLM_ROUTER_SESSIONS_PATH": ("llm_router", "agents/session.py", 1),
    "LLM_ROUTER_SESSION_BUDGET": ("llm_router", "hooks/enforce-route.py", 1),
    "LLM_ROUTER_SESSION_CONTEXT": ("llm_router", "session_store.py", 1),
    "LLM_ROUTER_SESSION_RESCUE": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_SESSION_CONTEXT_DRAFT_BUDGET": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_SESSION_ID": ("llm_router", "hooks/auto-route.py", 2),
    "LLM_ROUTER_SESSION_KIND": ("llm_router", "session_kind.py", 1),
    "LLM_ROUTER_KPI_BENCHMARK_PATH": ("llm_router", "commands/kpi.py", 1),
    "LLM_ROUTER_HOOK_LATENCY": ("llm_router", "hook_latency.py", 1),
    "LLM_ROUTER_HOOK_LATENCY_MAX_BYTES": ("llm_router", "hook_latency.py", 1),
    "LLM_ROUTER_PI_BIN": ("llm_router", "commands/pi.py", 1),
    "LLM_ROUTER_PI_CONTEXT": ("llm_router", "commands/pi.py", 1),
    "LLM_ROUTER_PI_MODEL": ("llm_router", "commands/pi.py", 1),
    "LLM_ROUTER_PI_PROFILE_DIR": ("llm_router", "commands/pi.py", 1),
    "LLM_ROUTER_SESSION_PAID_CAP": ("llm_router", "hooks/auto-route.py", 1),
    "LLM_ROUTER_SESSION_START_USAGE_COOLDOWN_S": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_SESSION_START_USAGE_FRESH_S": ("llm_router", "hooks/session-start.py", 1),
    "LLM_ROUTER_SIDECAR_PREFETCH": ("llm_router", "commands/doctor.py", 2),
    "LLM_ROUTER_SLIM": ("llm_router", "tool_surface.py", 1),
    "LLM_ROUTER_STALE_PRESSURE_FLOOR": ("llm_router", "budget.py", 1),
    "LLM_ROUTER_STATE_DIR": ("llm_router", "surface_status.py", 1),
    # Read by the shell script, not by Python: the AST scan cannot see it, so it
    # is listed in tests/test_env_registry.py's _INDIRECT_READS. "fast" = the
    # debug fast line only; "both" = the full line then the fast line on a second
    # row; anything else (the default, "full") = the full status line only.
    "LLM_ROUTER_STATUSLINE": ("llm_router", "hooks/statusline-command.sh", 1),
    "LLM_ROUTER_STATUSLINE_TIMING": ("llm_router", "hooks/statusline-command.sh", 1),
    # Set to 1 by the P3.3 daily scheduler entry; stamps run_by="scheduler" on daily rows.
    "LLM_ROUTER_SCHEDULED": ("llm_router", "daily_offload.py", 1),
    # S1FIX: path of the synth-live manifest.jsonl; `kpi --daily` uses it when --synthetic-manifest is absent,
    # and the daily scheduler install copies it into the job's environment.
    "LLM_ROUTER_SYNTH_MANIFEST": ("llm_router", "daily_offload.py", 1),
    # Read by scripts/release/eval_gate.py (--skip-quality tag policy, PLAN v16 P3.2),
    # a release script outside src/ -- hand-declared, like the other out-of-scan readers.
    "LLM_ROUTER_RELEASE_OWNER_OVERRIDE": ("llm_router", "scripts/release/eval_gate.py", 1),
    # Read by npm/install.js (JavaScript, the npm postinstall; v16 P2.12 P212-2), outside
    # src/ -- hand-declared like the release script above. 1, true, yes or on (any case)
    # skips the postinstall's `llm-router install --auto`. An install-time switch,
    # deliberately not in PUBLIC.
    "LLM_ROUTER_NO_AUTO_INSTALL": ("llm_router", "npm/install.js", 1),
    "LLM_ROUTER_STATUSLINE_REFRESH_CMD": ("llm_router", "statusline_tick.py", 1),
    "LLM_ROUTER_STATUSLINE_SLOW_MS": ("llm_router", "statusline_refresh.py", 1),
    "LLM_ROUTER_STATUS_EVERY": ("llm_router", "hooks/status-bar-clawcode.py", 2),
    "LLM_ROUTER_STATUS_MODE": ("llm_router", "hooks/status-bar.py", 1),
    "LLM_ROUTER_STREAMING_JUDGE": ("llm_router", "streaming_judge.py", 1),
    "LLM_ROUTER_SUBAGENT_CLI_DELEGATION": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_SUBAGENT_CLI_TIMEOUT": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_SUBAGENT_DIRECT": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_SUBAGENT_DIRECT_MAX_COMPLEXITY": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_SUBAGENT_GOVERNANCE": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_SUBAGENT_MODEL_PIN": ("llm_router", "hooks/agent-route.py", 1),
    "LLM_ROUTER_STOP_HOOK": ("llm_router", "hooks/codex-stop.py", 3),
    "LLM_ROUTER_SUBPROCESS_TIMEOUT": ("llm_router", "hooks/session-end.py", 2),
    "LLM_ROUTER_SUBSCRIPTION_USD_PER_MONTH": ("llm_router", "quota_savings.py", 1),
    "LLM_ROUTER_SUPPRESS_PRICING_STALENESS": ("llm_router", "pricing.py", 1),
    "LLM_ROUTER_URL": ("llm_router", "commands/doctor.py", 1),
    "LLM_ROUTER_USAGE_DB_PATH": ("llm_router", "quota_savings.py", 1),
    "LLM_ROUTER_USAGE_TTL_SEC": ("llm_router", "statusline_tick.py", 1),
    "LLM_ROUTER_USAGE_PATH": ("llm_router", "commands/invoice.py", 1),
    "LLM_ROUTER_WEEKLY_QUOTA_USD": ("llm_router", "quota_savings.py", 1),
    "LLM_ROUTER_WEEKLY_QUOTA_USD_OPUS_EQUIV": ("llm_router", "quota_savings.py", 1),
    "LLM_ROUTER_ZERO_CLAUDE": ("llm_router", "hooks/auto-route.py", 2),
    "LLM_ROUTER_ZERO_CLAUDE_SCOPE": ("llm_router", "zero_claude_edit.py", 1),
    # Plan 3.3: gate for the pre-write lint check (ruff) on scoped zero-Claude
    # edits. Defaults ON — see local_agent/verify.py's _DEFAULT_ENABLED.
    "LLM_ROUTER_ZERO_CLAUDE_VERIFY": ("llm_router", "local_agent/verify.py", 1),
    # Plan 3.7 (warm.py): keep the zero-Claude edit model resident, fail fast cold.
    "LLM_ROUTER_LOCAL_KEEP_ALIVE": ("llm_router", "warm.py", 1),
    # Bounded idle time for the shared one-model runner (unset = -1, never expire).
    "LLM_ROUTER_SHARED_KEEP_ALIVE": ("llm_router", "toolkit/adapters/ollama.py", 1),
    # P2 local-usage plan: shadow-only would-be "local" tier (log only, never routes).
    "LLM_ROUTER_LOCAL_TIER": ("llm_router", "local_tier.py", 1),
    # P1.6 engine core: decide() cache mode sqlite|memory|off (default sqlite), and the L3 / calibration
    # artifact path overrides (default $LLM_ROUTER_HOME/engine_lexical.json, engine_calibration.json).
    "LLM_ROUTER_DECIDE_CACHE": ("llm_router", "engine.py", 1),
    "LLM_ROUTER_ENGINE_ABSTAIN": ("llm_router", "engine.py", 1),
    # P1.6 wiring mode (D-72): shadow (default) | decide | off. decide is opt-in; P1.6-g FAILed.
    "LLM_ROUTER_ENGINE_MODE": ("llm_router", "engine.py", 1),
    "LLM_ROUTER_ENGINE_LEXICAL": ("llm_router", "engine.py", 1),
    "LLM_ROUTER_ENGINE_CALIBRATION": ("llm_router", "engine.py", 1),
    # LOCAL-TIMEOUT-1: seconds a local model that just timed out stays at the back of the chain (0 = off).
    "LLM_ROUTER_LOCAL_TIMEOUT_COOLDOWN_S": ("llm_router", "router.py", 1),
    # F106 / D-235: 1 = ignore measured failed lanes in local_eligibility.json (pre-F106 chain).
    "LLM_ROUTER_IGNORE_ELIGIBILITY": ("llm_router", "eligibility_routing.py", 1),
    # Local Ollama classifier (one v6 verdict per human turn): off|shadow|on, default off.
    "LLM_ROUTER_DOOR_VERDICT_BUDGET_MS": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_DOOR_OPUS_MIN_CONF": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_DOOR_HAIKU_MIN_CONF": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_DOOR_SONNET_MIN_CONF": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_DOOR_VERDICT_PROMPT_BUDGET_MS": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_CLASSIFIER_PRELOAD": ("llm_router", "door_verdict.py", 1),
    "LLM_ROUTER_CLASSIFIER_ALLOW_REMOTE": ("llm_router", "local_privacy.py", 1),
    "LLM_ROUTER_LOCAL_CLASSIFIER": ("llm_router", "local_classifier.py", 1),
    "LLM_ROUTER_LOCAL_CLASSIFIER_TIMEOUT_MS": ("llm_router", "local_classifier.py", 1),
    # PR-B: the classifier may decide local (all default off).
    "LLM_ROUTER_CLASSIFIER_SINGLE_MODEL": ("llm_router", "proxy/cls_decide.py", 1),
    "LLM_ROUTER_CLASSIFIER_ELIGIBLE_SHADOW": ("llm_router", "proxy/cls_decide.py", 1),
    "LLM_ROUTER_CLS_EMBED": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_URL": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_MODEL": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_BUDGET_MS": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_ARTIFACT": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_KEEP_ALIVE": ("llm_router", "proxy/cls_embed.py", 1),
    "LLM_ROUTER_CLS_EMBED_AUTHORITY": ("llm_router", "proxy/cls_embed_authority.py", 1),
    "LLM_ROUTER_CLASSIFIER_AUTHORITY": ("llm_router", "proxy/cls_decide.py", 1),
    "LLM_ROUTER_CLASSIFIER_BUDGET_S": ("llm_router", "proxy/cls_decide.py", 1),
    # The classifier's own Ollama alias (M1.4): other callers load qwen3.5 at a different
    # num_ctx, and a shared name would reload the runner back and forth.
    "LLM_ROUTER_CLASSIFIER_MODEL": ("llm_router", "local_classifier.py", 1),
    # N19b: exact local model names exempt from the classifier / llamacpp: exclusion in code chains.
    "LLM_ROUTER_LOCAL_ALLOW_MODELS": ("llm_router", "discover.py", 1),
    "LLM_ROUTER_CLASSIFIER_KEEP_ALIVE": ("llm_router", "local_classifier.py", 1),
    # M1.8 round 3: decision-model backend (Ollama /v1/systemone, nimble). Default OFF
    # (backend "chat" = the v6 /api/chat classifier); see decision_classifier.py.
    "LLM_ROUTER_CLASSIFIER_BACKEND": ("llm_router", "local_classifier.py", 1),
    "LLM_ROUTER_DECISION_MODEL": ("llm_router", "decision_classifier.py", 1),
    "LLM_ROUTER_DECISION_ABSTAIN_BELOW": ("llm_router", "decision_classifier.py", 1),
    # P1.7: truth labels (JSONL text_sha/session_id/truth) for kpi's "classifier shadow vs rules" line.
    "LLM_ROUTER_SHADOW_LABELS": ("llm_router", "commands/kpi.py", 1),
    # P1.7-d: opt-in sample of shadow turns whose TEXT is kept in shadow_text.jsonl (0600) for the labeller.
    "LLM_ROUTER_SHADOW_TEXT_SAMPLE": ("llm_router", "proxy/shadow_text.py", 1),
    "LLM_ROUTER_ZCE_COLD_BUDGET_S": ("llm_router", "warm.py", 1),
    "LLM_ROUTER_ZCE_WARMUP": ("llm_router", "warm.py", 1),
    # ── indirect reads: DECLARED BY HAND, invisible to the AST scan ──
    # These are read through a VARIABLE, not a string literal:
    #     for env in (ALLOW_PUBLIC_ENV, LEGACY_SSE_ALLOW_PUBLIC_ENV):
    #         os.environ.get(env)
    # The scanner matches os.environ.get("LITERAL") only, so it cannot see them —
    # and neither can any similar tool. Stated here rather than quietly omitted,
    # because a registry that silently under-reports its own surface is the same
    # class of defect as the guards this audit keeps finding: it looks complete.
    "LLM_ROUTER_ALLOW_PUBLIC_BIND": ("llm_router", "net_bind.py", 1),
    "LLM_ROUTER_SSE_ALLOW_PUBLIC": ("llm_router", "net_bind.py", 1),

    # ── provider_credential  (20) ──
    "ANTHROPIC_ADMIN_KEY": ("provider_credential", "invoice_reconciliation/anthropic.py", 1),
    "LLM_ROUTER_CP_ED25519_PRIVATE_KEY": ("provider_credential", "control_plane/signing.py", 1),
    "LLM_ROUTER_CP_SIDECAR_TOKEN": ("provider_credential", "control_plane/api.py", 1),
    "LLM_ROUTER_ESCALATE_MIN_PROMPT_TOKENS": ("provider_credential", "router.py", 1),
    "LLM_ROUTER_HF_TOKENIZERS": ("provider_credential", "token_budget.py", 1),
    "LLM_ROUTER_PROJECT_ID": ("provider_credential", "session_store.py", 1),
    "LLM_ROUTER_PROJECT_ALLOWLIST": ("llm_router", "gateway.py", 1),
    "LLM_ROUTER_PROJECT_ROOT": ("llm_router", "semantic/scope.py", 1),
    "LLM_ROUTER_RESPONSE_ROUTER_TOKEN_THRESHOLD": ("provider_credential", "response_router.py", 1),
    "LLM_ROUTER_SCIM_TOKEN": ("provider_credential", "admin_api.py", 2),
    "LLM_ROUTER_SEATS_AUTO": ("llm_router", "subscription_local_routing.py", 1),
    "LLM_ROUTER_SUBSCRIPTION_PROVIDER": ("llm_router", "subscription_local_routing.py", 2),
    "LLM_ROUTER_TOKEN": ("provider_credential", "identity.py", 1),
    "DEEPSEEK_API_KEY": ("provider_credential", "commands/doctor.py", 1),
    "GEMINI_ACCESS_TOKEN": ("provider_credential", "invoice_reconciliation/gemini.py", 1),
    "GEMINI_API_KEY": ("provider_credential", "commands/demo.py", 7),
    "GEMINI_PROJECT_ID": ("provider_credential", "invoice_reconciliation/gemini.py", 1),
    "GOOGLE_API_KEY": ("provider_credential", "commands/demo.py", 3),
    "HELICONE_API_KEY": ("provider_credential", "integrations/helicone.py", 1),
    "OPENAI_ADMIN_KEY": ("provider_credential", "invoice_reconciliation/openai.py", 1),
    "OPENAI_API_KEY": ("provider_credential", "commands/demo.py", 7),
    "OPENROUTER_API_KEY": ("provider_credential", "commands/doctor.py", 1),
    "PERPLEXITY_API_KEY": ("provider_credential", "commands/demo.py", 1),
    "VAULT_TOKEN": ("provider_credential", "org_policy.py", 1),
    # ── external_tool  (24) ──
    "CLAUDE_CODE_PATH": ("external_tool", "claude_agent.py", 1),
    # Codex's own state directory; codex_meter.py reads the rollouts under it (read-only) for the Plus meter.
    "CODEX_HOME": ("external_tool", "codex_meter.py", 1),
    # Claude Code's own config directory (AUD1218-CLAUDE-CONFIG-DIR): when set, Claude Code reads settings.json,
    # hooks, rules, transcripts and .claude.json from it instead of ~/.claude. paths.claude_config_dir() is the
    # rule; the installer, the verify/status readers and four hooks follow it. Read-only: never set by llm_router.
    "CLAUDE_CONFIG_DIR": ("external_tool", "paths.py", 7),
    # Hermes Agent's own home directory; hosts/hermes.py writes config.yaml under it (as get_hermes_home does).
    "HERMES_HOME": ("external_tool", "hosts/hermes.py", 1),
    # P0.13: the project root llm_act may write in, when the MCP client sends no roots.
    "CLAUDE_PROJECT_DIR": ("external_tool", "tools/agentic.py", 1),
    "CLAUDE_CODE_SESSION_ID": ("external_tool", "hooks/agent-depth-release.py", 3),
    # P0.14-d: which CLI ran a hook (hook_latency.detect_host). Each host exports its own
    # plugin root to plugin hooks; CLAUDECODE=1 is set by Claude Code for its children.
    "CLAUDE_PLUGIN_ROOT": ("external_tool", "hook_latency.py", 1),
    "CODEX_PLUGIN_ROOT": ("external_tool", "hook_latency.py", 1),
    "CLAUDECODE": ("external_tool", "hook_latency.py", 1),
    # 2026-09-28: Claude Code's own headless-vs-interactive signal ("cli" for an
    # interactive session, "sdk-cli"/"sdk-py" for `-p`/SDK callers). Verified
    # empirically against a real `claude -p ... --output-format json` run
    # (see hooks/agent-route.py's headless-guard note) — not read from the
    # PreToolUse hook payload itself, which carries no entrypoint field.
    "CLAUDE_CODE_ENTRYPOINT": ("external_tool", "hooks/agent-route.py", 1),
    "CLAUDE_SESSION_ID": ("external_tool", "hooks/context-capture.py", 6),
    "CODEX_PATH": ("external_tool", "codex_agent.py", 1),
    "GEMINI_CLI_PATH": ("external_tool", "gemini_cli_agent.py", 1),
    "GEMINI_CLI_TIER": ("external_tool", "gemini_cli_quota.py", 1),
    "HOST": ("external_tool", "server.py", 1),
    "LOCALAPPDATA": ("external_tool", "install_hooks.py", 1),
    # LiteLLM's Ollama base URL; read by the LC-12f pre-dispatch check so it asks the daemon that will serve the call.
    "OLLAMA_API_BASE": ("external_tool", "eligibility_routing.py", 1),
    "OLLAMA_BASE_URL": ("external_tool", "agentic/react.py", 8),
    "OLLAMA_BUDGET_MODELS": ("external_tool", "model_discovery.py", 1),
    # Ollama server's own tuning knob (operator-set, not ours to default):
    # the window `local_context_guard.effective_window` falls back to when no
    # explicit `num_ctx` and no `/api/ps` reading are available.
    "OLLAMA_CONTEXT_LENGTH": ("external_tool", "local_context_guard.py", 1),
    "OLLAMA_MODELS": ("external_tool", "model_discovery.py", 1),
    "OLLAMA_HOST": ("external_tool", "hooks/playwright-compress.py", 1),
    "OLLAMA_URL": ("external_tool", "commands/doctor.py", 2),
    # Host config locations `install --host copilot-cli|openclaw` and doctor follow
    # (PARITY-HOST-INSTALL-PATHS): the hosts' own documented overrides, never ours to default.
    "COPILOT_HOME": ("external_tool", "commands/install.py", 3),  # + copilot_cli_hooks.py (hooks/llm-router.json)
    "OPENCLAW_CONFIG_PATH": ("external_tool", "commands/install.py", 1),
    "OPENCLAW_WORKSPACE_DIR": ("external_tool", "commands/install.py", 1),
    "OPENCLAW_STATE_DIR": ("external_tool", "commands/install.py", 1),
    "OPENCLAW_HOME": ("external_tool", "commands/install.py", 1),
    "OPENCLAW_PROFILE": ("external_tool", "commands/install.py", 1),
    "OTEL_EXPORTER_OTLP_ENDPOINT": ("external_tool", "observability.py", 2),
    "OTEL_EXPORTER_OTLP_INSECURE": ("external_tool", "tracing.py", 1),
    "OTEL_SERVICE_NAME": ("external_tool", "observability.py", 2),
    "PORT": ("external_tool", "server.py", 1),
    "RESPONSE": ("external_tool", "hooks/response-router.py", 1),
    "VAULT_ADDR": ("external_tool", "org_policy.py", 1),
    "ANTHROPIC_BASE_URL": ("external_tool", "hooks/session-start.py", 1),
    "_SESSION_BUDGET_WARNING": ("external_tool", "hooks/enforce-route.py", 1),
    # ── platform  (5) ──
    "APPDATA": ("platform", "commands/doctor.py", 4),
    "CDPATH": ("platform", "write_policy.py", 1),
    "NO_COLOR": ("platform", "commands/budget.py", 16),
    "FORCE_COLOR": ("platform", "terminal_style.py", 1),
    "COLUMNS": ("platform", "terminal_style.py", 1),
    "HOME": ("platform", "check_sandbox.py", 1),
    "PATH": ("platform", "statusline_tick.py", 1),
    "XDG_CONFIG_HOME": ("platform", "install_hooks.py", 1),
    # ── read only via pydantic RouterConfig (field name == env name, case-insensitive);
    #    the literal-arg AST scan cannot see them. See _INDIRECT_READS in the test. ──
    "LLM_ROUTER_MONTHLY_BUDGET": ("llm_router", "config.py", 1),
    "ANTHROPIC_API_KEY": ("provider_credential", "config.py", 1),
    "MISTRAL_API_KEY": ("provider_credential", "config.py", 1),
    "GROQ_API_KEY": ("provider_credential", "config.py", 1),
    "TOGETHER_API_KEY": ("provider_credential", "config.py", 1),
    "XAI_API_KEY": ("provider_credential", "config.py", 1),
    "COHERE_API_KEY": ("provider_credential", "config.py", 1),
    "FAL_KEY": ("provider_credential", "config.py", 1),
    "STABILITY_API_KEY": ("provider_credential", "config.py", 1),
    "ELEVENLABS_API_KEY": ("provider_credential", "config.py", 1),
    "RUNWAY_API_KEY": ("provider_credential", "config.py", 1),
    "REPLICATE_API_TOKEN": ("provider_credential", "config.py", 1),
    # ── test_only  (1) ──
    "PYTEST_CURRENT_TEST": ("test_only", "config.py", 4),
}


def registered_names() -> frozenset[str]:
    return frozenset(ENV_REGISTRY)


def category_of(name: str) -> str | None:
    entry = ENV_REGISTRY.get(name)
    return entry[0] if entry else None


# ── Public config surface (PLAN v16 P3.8-a, D-23) ────────────────────────────
#: At most this many documented user settings. The ~400 other names in
#: ENV_REGISTRY stay internal and undocumented; deleting them is deferred (16.1).
MAX_PUBLIC = 10


@dataclass(frozen=True)
class PublicSetting:
    """One documented user setting. ``docs/configuration.md`` is generated from these.

    ``members`` makes a grouped row (e.g. provider API keys): the row counts as ONE
    setting, and every member name must itself be in ``ENV_REGISTRY``.
    """

    name: str
    type: str
    default: str
    description: str
    aliases: tuple[str, ...] = ()
    members: tuple[str, ...] = ()


PUBLIC: dict[str, PublicSetting] = {
    s.name: s
    for s in (
        PublicSetting(
            "LLM_ROUTER_COST_PROFILE",
            "enum: budget | balanced | premium | reasoning | quota_balanced | subscription_local",
            "balanced",
            "Cost/quality tier that picks the model chain. Unrecognised values fall back to balanced with one warning.",
            aliases=("LLM_ROUTER_PROFILE",),
        ),
        PublicSetting(
            "LLM_ROUTER_MONTHLY_BUDGET",
            "float (USD)",
            "20.0",
            "Monthly spend cap in US dollars.",
        ),
        PublicSetting(
            "LLM_ROUTER_ENFORCE",
            "enum: smart | hard | advise | suggest | soft | shadow | off",
            "smart",
            "How strongly the hooks hold tool calls until a prompt is routed; off, shadow, advise, suggest and soft never block. The environment variable wins; otherwise the session file, repo config (.llm_router.yml) or ~/.llm-router/routing.yaml decide.",
        ),
        PublicSetting(
            "LLM_ROUTER_HOME",
            "path",
            "~/.llm-router",
            "Directory for all llm-router state (usage database, traces, caches).",
        ),
        PublicSetting(
            "LLM_ROUTER_BLOCK_PROVIDERS",
            "comma-separated provider names",
            "empty (nothing blocked)",
            "Providers removed from routing entirely, e.g. codex,gemini_cli,openai,anthropic,ollama.",
        ),
        PublicSetting(
            "LLM_ROUTER_LOG_LEVEL",
            "logging level name",
            "INFO",
            "Log verbosity (DEBUG, INFO, WARNING, ERROR).",
        ),
        PublicSetting(
            "LLM_ROUTER_CLAUDE_SUBSCRIPTION",
            "bool (1 | true | yes | on)",
            "off",
            "Declares a flat-rate Claude subscription so savings are computed against it, not per-token prices.",
        ),
        PublicSetting(
            "OLLAMA_BASE_URL",
            "URL",
            "http://127.0.0.1:11434",
            "Ollama server used for local models. The other Ollama URL settings are read in one fixed order, and this default applies when none is set.",
        ),
        PublicSetting(
            "LLM_ROUTER_DIRECT_EXECUTION",
            "bool (1 | true | yes | on = enabled; any other value disables)",
            "true",
            "Security switch. On by default: a local model gets write_file, edit_file and run_command under a confined, allowlisted path. Set to false to turn it off. See the README and SECURITY.md for what it grants.",
        ),
        PublicSetting(
            "PROVIDER_API_KEYS",
            "secret strings",
            "unset",
            "Provider API keys (text and media providers). Set the ones you have; a provider with no key is skipped.",
            members=(
                "OPENAI_API_KEY",
                "GEMINI_API_KEY",
                "ANTHROPIC_API_KEY",
                "PERPLEXITY_API_KEY",
                "MISTRAL_API_KEY",
                "DEEPSEEK_API_KEY",
                "GROQ_API_KEY",
                "TOGETHER_API_KEY",
                "XAI_API_KEY",
                "COHERE_API_KEY",
                "OPENROUTER_API_KEY",
                "FAL_KEY",
                "STABILITY_API_KEY",
                "ELEVENLABS_API_KEY",
                "RUNWAY_API_KEY",
                "REPLICATE_API_TOKEN",
            ),
        ),
    )
}


def public_names() -> frozenset[str]:
    """Every documented env name: single settings, their aliases, and group members.

    ``PROVIDER_API_KEYS`` is a row label, not a variable, so it is not included.
    """
    out: set[str] = set()
    for s in PUBLIC.values():
        if s.members:
            out.update(s.members)
        else:
            out.add(s.name)
        out.update(s.aliases)
    return frozenset(out)


def is_public(name: str) -> bool:
    return name in public_names()
