"""The one reader of ``LLM_ROUTER_CLAUDE_SUBSCRIPTION``.

An explicit value always wins. The truthy words are exactly what ``RouterConfig``
(a pydantic bool) accepts, case-insensitive and stripped: ``1/t/true/y/yes/on``
is subscription mode; ``0/f/false/n/no/off`` (or any other non-empty text) is
not. An empty or whitespace-only value counts as unset.

When the variable is unset, a Claude login (an ``oauthAccount`` key in Claude
Code's own ``.claude.json``) counts as subscription mode, but only when
``ANTHROPIC_API_KEY`` is also unset or empty: a console login with an API key
is metered, not a subscription seat. So a machine that is already logged in
does not need a hand-edited ``.env``.

Presence of the key only: the value (account, organisation, tokens) is never
read into a variable, stored or logged. Stdlib only, so a hook can import it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

ENV_VAR = "LLM_ROUTER_CLAUDE_SUBSCRIPTION"
_TRUE = frozenset({"1", "t", "true", "y", "yes", "on"})
# (path, mtime_ns, size) -> has oauthAccount. One statusline render calls this
# many times; the file can be megabytes.
_cache: dict[tuple[str, int, int], bool] = {}


def oauth_account_present() -> bool:
    """Whether ``.claude.json`` has an ``oauthAccount`` key (presence only)."""
    try:
        from llm_router.install_hooks import claude_json_path

        path = claude_json_path()
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key in _cache:
            return _cache[key]
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return False
    found = isinstance(data, dict) and "oauthAccount" in data
    _cache.clear()
    _cache[key] = found
    return found


def login_autodetected(env: Mapping[str, str] | None = None, *, api_key: str = "") -> bool:
    """True when subscription mode would come from a Claude login alone.

    Needs: the variable unset or empty, no ``ANTHROPIC_API_KEY`` (in ``env`` or
    ``api_key``), and an ``oauthAccount`` in ``.claude.json``.
    """
    e = os.environ if env is None else env
    if e.get(ENV_VAR, "").strip():
        return False
    if api_key.strip() or e.get("ANTHROPIC_API_KEY", "").strip():
        return False
    return oauth_account_present()


def is_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when Claude subscription mode is on, per the rule in the module docstring."""
    raw = (os.environ if env is None else env).get(ENV_VAR, "").strip().lower()
    if raw:
        return raw in _TRUE
    return login_autodetected(env)
