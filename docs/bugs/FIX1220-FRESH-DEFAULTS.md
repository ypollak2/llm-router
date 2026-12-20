---
id: FIX1220-FRESH-DEFAULTS
status: fixed on `fix/fresh-install-defaults`
---
## FIX1220-FRESH-DEFAULTS. A fresh machine needs hand-set subscription mode and serves nothing through the proxy

- **Symptom.** (1) A machine logged in to Claude with a claude.ai account ran in API-key mode until `LLM_ROUTER_CLAUDE_SUBSCRIPTION=true` was added to `.env` by hand. (2) With `session_kind_overrides.json` missing, the proxy refused every step with `exempt_session`, detail `missing`: 0 of 60 fixture rows served against 2 of 60 with the file present as `{}` (`fixplan-2026-12-20/evidence/d3-gate/BASELINE.md`, "Finding").
- **Cause.** (1) About twenty readers parsed the variable themselves and none looked at the login. (2) Nothing in `src/` writes the overrides file, and a missing file fails closed by coordinator decision.
- **Fix.** (1) `llm_router.claude_subscription.is_enabled()` is the one reader: an explicit value wins; unset or empty means "an `oauthAccount` key is present in `.claude.json`" (path from `install_hooks.claude_json_path`; presence only, the value is never read). `RouterConfig`, `config_lite` and the readers in savings, statusline, user_rules, task_availability, dashboard, doctor, demo, setup, install_hooks and both hooks go through it. `cost._host_is_metered` is unchanged: its unset answer was already "subscription". Accepted truthy words are now the same everywhere (`1/true/yes/on`). (2) `session_kind.ensure_overrides_file()` creates the file as `{}` (0600, exclusive create) at the end of `llm-router install`; an existing file, readable or not, is never touched, so an unreadable file still fails closed.
- **Not changed.** `CLAUDE_CONFIG_DIR` is not honoured: `claude_json_path` does not read it. The proxy has no setup step of its own, so a machine that never ran install still has no file.
- **Test.** `tests/test_fix1220_claude_subscription_autodetect.py` (unset + login true, unset + no file false, explicit false + login false) and `tests/test_fix1220_overrides_seeded.py` (fresh install creates `{}`, then `exempt_reason` reports no `missing`; existing and unreadable files untouched). Both fail on origin/main.
