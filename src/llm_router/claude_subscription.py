"""The one reader of ``LLM_ROUTER_CLAUDE_SUBSCRIPTION``.

An explicit value always wins: ``1/true/yes/on`` is subscription mode,
``0/false/no/off`` (or any other non-empty text) is not. When the variable is
unset or empty, a claude.ai login in Claude Code's own ``.claude.json`` (an
``oauthAccount`` key) counts as subscription mode, so a machine that is already
logged in does not need a hand-edited ``.env``.

Presence of the key only: the value (account, organisation, tokens) is never
read into a variable, stored or logged. Stdlib only, so a hook can import it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

ENV_VAR = "LLM_ROUTER_CLAUDE_SUBSCRIPTION"
_TRUE = frozenset({"1", "true", "yes", "on"})


def oauth_account_present() -> bool:
    """Whether ``.claude.json`` has an ``oauthAccount`` key (presence only)."""
    try:
        from llm_router.install_hooks import claude_json_path

        data = json.loads(claude_json_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "oauthAccount" in data


def is_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when Claude subscription mode is on, per the rule in the module docstring."""
    raw = (os.environ if env is None else env).get(ENV_VAR, "").strip().lower()
    if raw:
        return raw in _TRUE
    return oauth_account_present()
