#!/usr/bin/env python3
# llm_router-hook-version: 1
"""Hermes Agent hook entry: ``hermes-hook.py pre_llm_call|pre_tool_call``, event JSON on stdin.

Thin on purpose. The rules live in ``llm_router.hosts.hermes_hooks``; the wire format in
``llm_router.hooks.hook_payload`` (dialect ``hermes``). Prints one JSON object, or nothing. Any
failure prints nothing and exits 0, so Hermes never waits on or breaks because of this hook.
"""
from __future__ import annotations

import json
import sys

try:
    from llm_router.env_loader import load_dotenv_files as _apply_dotenv
    _apply_dotenv()
except Exception:  # noqa: BLE001 -- no package, no .env: the hook still answers
    pass


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        from llm_router.hosts import hermes_hooks

        out = hermes_hooks.handle(event, payload if isinstance(payload, dict) else {})
    except Exception as exc:  # noqa: BLE001 -- a hook error must never reach the host
        print(f"llm-router hermes hook error (ignored): {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if out:
        sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
