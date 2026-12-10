"""Subscription usage tools — llm_check_usage, llm_update_usage, llm_refresh_claude_usage."""

from __future__ import annotations

from llm_router.claude_usage import FETCH_USAGE_JS, parse_api_response
from llm_router import state as _state
from llm_router.tool_surface import route_tool  # CHZ-SURF-01

from llm_router import paths


async def llm_check_usage() -> str:
    """Check real-time Claude subscription usage (session limits, weekly limits, extra spend).

    Shows cached data if available. If no data cached, returns the JS snippet
    to run via Playwright's browser_evaluate (one call, no page navigation needed).

    The budget pressure from this data feeds directly into model routing —
    higher usage = more aggressive downshifting to cheaper models.
    """
    _last_usage = _state.get_last_usage()
    if _last_usage:
        return _last_usage.summary()

    return (
        "No cached usage data yet.\n\n"
        "**Quick setup** (one Playwright call):\n"
        "1. `browser_navigate` to `https://claude.ai` (any page, just need auth cookies)\n"
        "2. `browser_evaluate` with this JS:\n"
        f"```js\n{FETCH_USAGE_JS}\n```\n"
        "3. Pass the result to `llm_update_usage`\n\n"
        "This fetches the same JSON API that claude.ai's settings page uses."
    )


async def llm_update_usage(data: dict) -> str:
    """Update cached Claude usage from the JSON API response.

    Call this with the result from browser_evaluate(FETCH_USAGE_JS).
    Accepts the full JSON object from the claude.ai internal API.

    The cached data is used by llm_classify for real budget pressure
    instead of token-based estimates.

    Args:
        data: JSON response from the claude.ai usage API (via browser_evaluate).
    """
    import os
    import time

    from llm_router.claude_usage import set_claude_pressure

    _last_usage = parse_api_response(data)
    _state.set_last_usage(_last_usage)

    # Propagate pressure into the routing layer so model chains are
    # reordered immediately (Claude first below 85%, externals first above).
    # Use highest_pressure (raw max of session/weekly), not effective_pressure.
    # The 99% hard cap must hold unconditionally — even when a session reset
    # is imminent, we don't want to risk crossing the weekly limit.
    set_claude_pressure(_last_usage.highest_pressure)

    # Write refresh timestamp so the usage-refresh hook knows when data
    # was last fetched and can decide whether to prompt for a re-fetch.
    import asyncio
    import json as _json

    state_dir = str(paths.llm_router_home())
    await asyncio.to_thread(os.makedirs, state_dir, None, True)

    state_file = os.path.join(state_dir, "usage_last_refresh.txt")
    await asyncio.to_thread(
        lambda: open(state_file, "w").write(str(time.time()))
    )

    # Write usage.json so hook scripts (agent-route.py etc.) can read current
    # pressure without importing Python packages or hitting the DB.
    usage_json_file = os.path.join(state_dir, "usage.json")
    await asyncio.to_thread(
        lambda: open(usage_json_file, "w").write(_json.dumps({
            "session_pct": round(_last_usage.session_pct * 100, 1),
            "weekly_pct": round(_last_usage.weekly_pct * 100, 1),
            "sonnet_pct": round(_last_usage.sonnet_pct * 100, 1),
            "highest_pressure": round(_last_usage.highest_pressure, 4),
            "updated_at": time.time(),
        }))
    )

    return _last_usage.summary()


async def llm_refresh_claude_usage() -> str:
    """Refresh Claude subscription usage via the OAuth API — no browser required.

    Reads the Claude Code OAuth token from the macOS Keychain, calls the
    Anthropic OAuth usage endpoint, and updates the local usage cache.

    Requires: Claude Code installed and authenticated on macOS.
    """
    import json as _json
    import urllib.request

    from llm_router.claude_creds import read_oauth
    from llm_router.claude_usage import parse_oauth_response, set_claude_pressure
    from llm_router.safe_subprocess import get_safe_env

    # ── Step 1: read OAuth token (macOS Keychain, else ~/.claude/.credentials.json) ──
    try:
        creds = read_oauth(timeout=8, env=get_safe_env())
    except Exception as e:
        return f"Keychain error: {e}"
    if creds is None:
        return (
            "Could not read Claude Code credentials (macOS Keychain or ~/.claude/.credentials.json).\n"
            "Make sure Claude Code is installed and you are signed in."
        )
    token = creds.get("accessToken", "")
    if not token:
        return "OAuth token not found in Claude Code credentials. Try signing out and back into Claude Code."

    # ── Step 2: call the OAuth usage API ─────────────────────────────────────
    url = "https://api.anthropic.com/api/oauth/usage"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
        data = _json.loads(body)
    except Exception as e:
        return f"OAuth usage API call failed: {e}"

    # ── Step 3: parse and cache ───────────────────────────────────────────────
    _last_usage = parse_oauth_response(data)
    _state.set_last_usage(_last_usage)

    set_claude_pressure(_last_usage.highest_pressure)

    import os
    import time
    state_dir = str(paths.llm_router_home())
    os.makedirs(state_dir, exist_ok=True)

    with open(os.path.join(state_dir, "usage_last_refresh.txt"), "w") as f:
        f.write(str(time.time()))

    with open(os.path.join(state_dir, "usage.json"), "w") as f:
        _json.dump({
            "session_pct": round(_last_usage.session_pct * 100, 1),
            "weekly_pct": round(_last_usage.weekly_pct * 100, 1),
            "sonnet_pct": round(_last_usage.sonnet_pct * 100, 1),
            "highest_pressure": round(_last_usage.highest_pressure, 4),
            "updated_at": time.time(),
        }, f)

    return _last_usage.summary()


async def llm_quota_saved() -> str:
    """Show cumulative subscription-quota points avoided this week and in the
    last 5h, expressed in percentage points of the Claude quota the
    user sees on claude.ai.

    Frames the llm_router routing benefit in the user's own mental model
    ("you're at 89% weekly — would be 96% on Opus"), not in raw
    dollars. UX-MONEY-1: no dollar figure is printed; the one dollar savings
    figure is the upper bound (``llm_savings``).

    Calibration is via the ``LLM_ROUTER_WEEKLY_QUOTA_USD_OPUS_EQUIV`` env
    var (the dollar value of 100% weekly quota on your plan). With no
    plan value configured the pp figures print ``n/a``.
    """
    from llm_router.quota_savings import compute_quota_savings
    snap = compute_quota_savings()
    if snap is None:
        return (
            f"No cached Claude subscription usage yet — run "
            f"`{route_tool('llm_check_usage')}` (or `llm_refresh_claude_usage`) to "
            "populate the snapshot before the quota-points metric is "
            "available."
        )
    if snap.calibration_usd_per_pp is None:
        return (
            "**Quota saved by routing**\n\n"
            f"• Weekly: {snap.weekly_current_pct:.1f}% now · points avoided n/a (no plan value configured)\n"
            f"•   5h:  {snap.session_current_pct:.1f}% now · points avoided n/a (no plan value configured)\n\n"
            "_Set one of `LLM_ROUTER_WEEKLY_QUOTA_USD_OPUS_EQUIV`, `LLM_ROUTER_WEEKLY_QUOTA_USD` "
            "(the dollar value of 100% weekly quota on your plan) or "
            "`LLM_ROUTER_SUBSCRIPTION_USD_PER_MONTH` (your plan's monthly price) to convert "
            "routed spend into points of quota._"
        )
    if snap.weekly_pp_saved is None or snap.session_pp_saved is None:
        return (
            "**Quota saved by routing**\n\n"
            f"• Weekly: {snap.weekly_current_pct:.1f}% now · points avoided n/a (usage ledger unreadable)\n"
            f"•   5h:  {snap.session_current_pct:.1f}% now · points avoided n/a (usage ledger unreadable)"
        )
    lines = [
        "**Quota points avoided by routing (est.) — cumulative this period**",
        "",
        f"• Weekly: {snap.weekly_current_pct:.1f}% now "
        f"→ would be {snap.weekly_counterfactual_pct:.1f}% on Opus "
        f"(est. {snap.weekly_pp_saved:.1f}pp avoided)",
        f"•   5h:  {snap.session_current_pct:.1f}% now "
        f"→ would be {snap.session_counterfactual_pct:.1f}% on Opus "
        f"(est. {snap.session_pp_saved:.1f}pp avoided)",
        "",
        f"_Calibration: ${snap.calibration_usd_per_pp:.2f}/pp "
        f"(source: {snap.calibration_source}; override via "
        f"`LLM_ROUTER_WEEKLY_QUOTA_USD_OPUS_EQUIV`)._",
    ]
    return "\n".join(lines)


def register(mcp, should_register=None) -> None:
    """Register subscription tools with the MCPServer instance."""
    gate = should_register or (lambda _: True)
    if gate("llm_check_usage"):
        mcp.tool()(llm_check_usage)
    if gate("llm_update_usage"):
        mcp.tool()(llm_update_usage)
    if gate("llm_refresh_claude_usage"):
        mcp.tool()(llm_refresh_claude_usage)
    if gate("llm_quota_saved"):
        mcp.tool()(llm_quota_saved)
