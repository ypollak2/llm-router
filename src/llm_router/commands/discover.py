"""Inspect cached discovery or explicitly refresh it."""
from __future__ import annotations

import json
import sys

from llm_router import discovery_rescan, model_discovery, seats

_USAGE = "usage: llm-router discover [--rescan] [--json]"


def _checked_text(epoch, now: float | None = None) -> str:
    """``2026-12-09 14:03 (12 min ago)`` for an epoch, local time; ``unknown`` if it is not a number."""
    import time

    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or epoch != epoch:
        return "unknown"
    now = time.time() if now is None else now
    secs = max(0, int(now - epoch))
    if secs < 90:
        ago = "just now"
    elif secs < 5400:
        ago = f"{secs // 60} min ago"
    elif secs < 172800:
        ago = f"{secs // 3600} h ago"
    else:
        ago = f"{secs // 86400} days ago"
    return f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))} ({ago})"


def cmd_discover(args) -> int:
    if any(arg in ("-h", "--help") for arg in args):
        print(_USAGE)
        return 0
    if any(arg not in ("--rescan", "--json") for arg in args):
        print(_USAGE, file=sys.stderr)
        return 2
    if "--rescan" in args:
        result = discovery_rescan.rescan(force=True)
        if "--json" in args:
            print(json.dumps(result.to_dict(), sort_keys=True))
            return 0
        for label, names in (
            ("Models added", result.ollama_added),
            ("Models removed", result.ollama_removed),
            ("Models modified", result.ollama_modified),
            ("Keys added", result.keys_added),
            ("Keys removed", result.keys_removed),
            ("Seats changed", result.seats_changed),
        ):
            from llm_router.terminal_style import fit_text

            print(fit_text(f"{label}: {len(names)}" + (f" ({', '.join(names)})" if names else "")))
        if not result.changed:
            print("no changes")
        if not result.ollama_reachable:
            print("Ollama unreachable; previous cache retained.")
        return 0

    models, _age = model_discovery._read_cache()
    keys = discovery_rescan.key_names_present()
    state = discovery_rescan._read_state()
    cached_seats = seats.load_seats()
    if "--json" in args:
        view = discovery_rescan.RescanResult().to_dict()
        view.update({
            "models": models, "key_names": keys,
            "checked_at": state["checked_at"] if state else None,
            "seats": discovery_rescan._seat_state(cached_seats) if cached_seats else None,
        })
        print(json.dumps(view, sort_keys=True))
        return 0
    from llm_router.terminal_style import fit_text

    # UX-44: say what the count counts (the cached local-model list, not every model `inventory` or `map`
    # lists), and print the check time as a person reads it, not as a raw epoch.
    lines = [f"Local models cached ({len(models)}): " + (", ".join(models) or "none"),
             "Key names: " + (", ".join(keys) or "(none)"),
             f"Last checked: {_checked_text(state['checked_at']) if state else 'never'}"]
    if cached_seats is not None:
        lines.append(cached_seats.summary_line())
    lines.append("Run llm-router discover --rescan to refresh.")
    print(fit_text("\n".join(lines)))
    return 0
