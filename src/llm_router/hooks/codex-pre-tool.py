#!/usr/bin/env python3
# llm_router-hook-version: 1
"""Codex CLI PreToolUse hook -- holds blocklisted tools until a request is routed.

Same policy and modes as Claude Code's enforce-route.py (LLM_ROUTER_ENFORCE:
smart | hard | strict hold; advise | soft | off | shadow never block). The work is in
``llm_router.hooks.codex_pretool``; this file is only the entry Codex runs.

Hook input (stdin): Codex PreToolUse JSON. Output: one JSON deny object, or nothing.
"""
from __future__ import annotations

try:
    from llm_router.hooks.codex_pretool import main
except Exception:  # noqa: BLE001 -- llm_router not importable under this interpreter: allow
    raise SystemExit(0)

if __name__ == "__main__":
    main()
