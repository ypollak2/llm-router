"""D3 auto-scout (experimental, branch exp/auto-scout). Stdlib-only PostToolUse hook that serves compact tool results.

Nothing here is registered in hooks/hooks.json; the bench installs it per run through `claude --settings`.
Modules use a try-relative / flat import fallback because the bench runs hook.py as a plain script from a run dir.
"""
