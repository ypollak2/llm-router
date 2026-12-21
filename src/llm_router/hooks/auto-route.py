#!/usr/bin/env python3
# llm_router-hook-version: 90
"""UserPromptSubmit hook — scoring classifier with Ollama + API fallback chain.

Classification chain (stops at first success):
  1. Skip patterns → truly local operations, no routing
  2. Heuristic scoring (instant, free) → high-confidence match routes immediately
  3. Ollama local LLM (free, 1-3s) → catches what heuristics miss
  4. Cheap API model (GPT-4o-mini/Gemini Flash, ~$0.0001) → when Ollama unavailable
  5. Weak heuristic match (score > 0 but below threshold)
  6. Auto fallback → llm_route (LLM router's own classifier)

Scoring uses three signal layers:
  Intent patterns  (+3) — action verbs, clear task markers
  Topic patterns   (+2) — domain-specific nouns and terms
  Format patterns  (+1) — structural cues, temporal markers
"""

from __future__ import annotations

import json
import os
import re
import secrets as _secrets_module  # RED1-2-03: route_id uniqueness nonce
import subprocess
import sys
import tempfile
import time
from pathlib import Path


# -- KPI G1: record how long this invocation ran (llm_router.hook_latency) -----
# The clock starts BEFORE the first llm_router import, so the package import is
# inside the measurement. Armed only when run as a script: a test that imports
# this file must not register an exit-time write. Fail-open: no llm_router on
# the path means no row for this run; any other error is reported on stderr
# (never stdout, which the host parses) and the hook carries on.
import time as _hl_time

_HOOK_T0 = _hl_time.monotonic()
if __name__ == "__main__":
    try:
        from llm_router import hook_latency as _hook_latency

        _hook_latency.begin("auto-route", "UserPromptSubmit", _HOOK_T0)
    except ImportError:
        pass  # llm_router is not importable on this host: no recorder, no row
    except Exception as _hl_exc:  # noqa: BLE001 -- timing must never break the hook
        import sys as _hl_sys

        print(f"llm-router: hook latency not recorded ({type(_hl_exc).__name__})", file=_hl_sys.stderr)

# M4.1: name where the time went (phases_ms on the hook_latency row). Both are no-ops
# unless the recorder was armed above, so a test that imports this file records nothing.
try:
    from llm_router.hook_latency import mark_main_start as _hl_mark_main, phase as _hl_phase
except ImportError:  # llm_router is not importable on this host: no recorder, no phases
    import contextlib as _hl_contextlib

    def _hl_phase(name):  # noqa: ARG001
        return _hl_contextlib.nullcontext()

    def _hl_mark_main():
        return None

# W0-4b / S7: state files created by this hook are 0600 from creation (a plain open() makes
# 0666 & ~umask = 0644, readable by other local users). Stdlib only: the hook may run
# where the llm_router package is not importable, so it cannot use llm_router.state_files.
def _priv_open(path, mode="a", **kw):
    return open(path, mode, opener=lambda p, f: os.open(p, f, 0o600), **kw)


def _priv_write_text(path, data, encoding=None):
    with _priv_open(path, "w", encoding=encoding) as fh:
        return fh.write(data)


def _priv_sqlite(path, **kw):
    import sqlite3
    try:
        os.close(os.open(os.fspath(path), os.O_RDONLY | os.O_CREAT, 0o600))
    except OSError:
        pass  # sqlite3.connect below reports the real problem, as it did before
    return sqlite3.connect(str(path), **kw)


class _LazyUrllib:
    """``urllib.request`` on first use. Importing it at start-up drags in http.client
    and the email parser (~7 ms, measured with ``python -X importtime``) for a hook
    that makes no HTTP call on most prompts. ``hook.urllib.request`` still resolves to
    the real module, so a test that patches ``hook.urllib.request.urlopen`` is unchanged."""

    @property
    def request(self):
        import urllib.request as _request

        return _request


urllib = _LazyUrllib()


# ── v6.0 Visibility: HUD integration ─────────────────────────────────────────
try:
    from llm_router.statusline_hud import initialize_hud
except ImportError:
    def initialize_hud():
        """Fallback stub if statusline_hud is unavailable."""
        pass

# ── Model tracking integration ────────────────────────────────────────────────
try:
    from llm_router.model_tracking import log_routing_decision
except ImportError:
    def log_routing_decision(*args, **kwargs):
        """Fallback stub if model_tracking is unavailable."""
        pass

# ── Logging safety (audit §2.1) ───────────────────────────────────────────────
# Claude Code parses this hook's stdout as JSON. structlog's *default* logger is
# a PrintLogger that writes to stdout — so any log call (e.g. model_tracking's
# "Tracked: …" debug line) would corrupt the payload and silently void routing.
# configure_logging() re-points structlog at stdlib logging, whose handler
# defaults to stderr, guaranteeing stdout stays JSON-only.
# configure_logging_lazily runs the same configuration when structlog is first
# imported instead of before: structlog + rich is 25-45 ms, wasted on a prompt that
# never logs. Older llm_router builds without it fall back to configure_logging.
try:
    from llm_router.logging import configure_logging_lazily as _configure_logging
except ImportError:
    try:
        from llm_router.logging import configure_logging as _configure_logging
    except ImportError:
        def _configure_logging(*args, **kwargs):
            """Fallback: ensure stdlib logging never targets stdout."""
            import logging as _logging
            root = _logging.getLogger()
            if not root.handlers:
                root.addHandler(_logging.StreamHandler(sys.stderr))


def _router_home():
    """Router state dir, resolved per call so LLM_ROUTER_HOME is honoured.

    M-04: this was a module constant bound at import, so a hook launched with
    LLM_ROUTER_HOME set still wrote to the operator's real home directory.

    Imports locally: hooks are standalone scripts with varied import headers and
    several do not import Path or os at module scope.
    """
    import os as _os
    from pathlib import Path as _P

    base = _os.environ.get("LLM_ROUTER_HOME", "").strip()
    return _P(base).expanduser() if base else _P.home() / ".llm-router"


def _init_hook_logging() -> None:
    """Force all hook logging to stderr so stdout carries only the JSON payload."""
    try:
        _configure_logging()  # structlog → stdlib → StreamHandler(stderr)
    except Exception:
        # Never let logging setup abort the hook; degrade to a stderr handler.
        import logging as _logging
        root = _logging.getLogger()
        if not root.handlers:
            root.addHandler(_logging.StreamHandler(sys.stderr))

# P0.9 task 5: ``llm_router.profiles`` (yaml + model_aliases, ~43 ms of import) is
# read only by ``_get_selected_model``, after a route is decided; it is imported there.


# ── Registered-tool surface (CHZ-SURF-01) ────────────────────────────────────
# NEVER interpolate a raw tool name into a directive. Which tools exist depends
# on LLM_ROUTER_SLIM, and the DEFAULT tier (`consolidated`) registers NONE of the
# legacy llm_query/llm_analyze/llm_code/llm_research/llm_generate names — they
# live behind the unified `llm(task=…)` door. Emitting a legacy name there gives
# the caller "Error: No such tool available"; the caller then silently does the
# work on the expensive model, and the savings dashboard cannot tell that apart
# from "chose not to route". Every tool name in a user-visible string goes
# through `route_tool()`.
def _load_tool_surface():
    """Return `llm_router.tool_surface.resolve`, or None if it cannot be loaded.

    Tried in order: (1) the installed package — the normal path, since the
    installer points hook commands at `sys.executable`; (2) the stdlib-only copy
    the installer drops next to the hooks, for the case where the hook runs under
    a bare `python3` without llm_router importable; (3) the in-repo source, for tests
    and for running hooks straight out of a checkout.
    """
    try:
        from llm_router.tool_surface import resolve
        return resolve
    except ImportError:
        pass
    try:
        import importlib.util as _ilu
        _here = Path(__file__).resolve().parent
        for _cand in (_here / "llm_router_tool_surface.py",      # installed alongside hooks
                      _here.parent / "tool_surface.py"):      # in-repo (src/llm_router/)
            if not _cand.exists():
                continue
            _spec = _ilu.spec_from_file_location("llm_router_tool_surface", _cand)
            _mod = _ilu.module_from_spec(_spec)
            sys.modules["llm_router_tool_surface"] = _mod  # dataclasses needs this
            _spec.loader.exec_module(_mod)
            return _mod.resolve
    except Exception:  # noqa: BLE001 — a broken support module must not kill the hook
        pass
    return None


_RESOLVE_TOOL = _load_tool_surface()


def route_tool(logical: str) -> str:
    """Logical tool name → the form the caller can ACTUALLY invoke.

    e.g. under the consolidated default ``llm_code`` → ``llm(task="code")``.
    Falls back to the logical name only when the surface is entirely unknowable
    (correct for tier ``off``, and the best available guess otherwise).
    """
    if _RESOLVE_TOOL is None:
        return logical
    try:
        return _RESOLVE_TOOL(logical).display
    except Exception:  # noqa: BLE001
        return logical


def route_call(logical: str, *args: str) -> str:
    """Full invocation form, e.g. ``llm(task="code", prompt=…)``.

    Use this instead of f-string-appending ``(prompt=…)`` to ``route_tool()``,
    which would produce the broken ``llm(task="code")(prompt=…)``.
    """
    if _RESOLVE_TOOL is None:
        return f"{logical}({', '.join(args)})" if args else logical
    try:
        return _RESOLVE_TOOL(logical).render(*args)
    except Exception:  # noqa: BLE001
        return f"{logical}({', '.join(args)})" if args else logical

# ── .env loader (reads llm_router's .env for API keys) ──────────────────────

# ── A4: Self-update check for pull-routing environments ──────────────────────
# Cursor/Windsurf/Codex never start the MCP server so check_and_update_hooks()
# never fires. This check emits a stderr warning when the installed hook is
# older than the bundled one. The user sees it in their IDE's output panel.
_THIS_VERSION_LINE = "# llm_router-hook-version: 90"
try:
    _PKG_HOOK = Path(__file__).resolve()
    # AUD1218-CLAUDE-CONFIG-DIR: Claude Code reads $CLAUDE_CONFIG_DIR instead of ~/.claude when it is set.
    _INSTALLED_HOOK = (Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or Path.home() / ".claude")
                       / "hooks" / "llm_router-auto-route.py")
    if _INSTALLED_HOOK.exists() and _PKG_HOOK != _INSTALLED_HOOK:
        import re as _re
        _inst_match = _re.search(r"llm_router-hook-version:\s*(\d+)", _INSTALLED_HOOK.read_text(encoding="utf-8")[:200])
        _pkg_match = _re.search(r"llm_router-hook-version:\s*(\d+)", _THIS_VERSION_LINE)
        if _inst_match and _pkg_match:
            _inst_ver = int(_inst_match.group(1))
            _pkg_ver = int(_pkg_match.group(1))
            if _pkg_ver > _inst_ver:
                print(
                    f"⚠️  LLM Router hook is outdated (installed v{_inst_ver}, current v{_pkg_ver}). "
                    "Run `llm-router install --force` to update.",
                    file=sys.stderr,
                )
except Exception:
    pass

def _load_dotenv(load_into: "dict[str, str] | None" = None) -> None:
    """Load .env files into `load_into` (default: os.environ); never override.

    One implementation, shared by every entry point: llm_router.env_loader.
    The real environment always wins; the working directory's .env is filtered
    (SEC-002/003). `load_into` lets tests load into a dict instead of os.environ.
    """
    try:
        from llm_router.env_loader import load_dotenv_files
    except Exception:
        load_dotenv_files = None
    if load_dotenv_files is not None:
        load_dotenv_files(extra_paths=[Path(__file__).resolve().parent.parent.parent.parent / ".env"], target=load_into)
        return
    # llm_router is not importable (plugin bundle run by a bare interpreter):
    # user-level files only. The project's own .env is never trusted without
    # the SEC-002/003 filter that lives in llm_router.env_loader.
    target = os.environ if load_into is None else load_into
    for env_path in (_router_home() / ".env", Path.home() / ".env"):
        try:
            text = env_path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key and key not in target:
                target[key] = value.strip().strip("\"'")


_load_dotenv()

# ── Config ───────────────────────────────────────────────────────────────────

OLLAMA_URL = os.environ.get("LLM_ROUTER_OLLAMA_URL", "http://localhost:11434")


def _load_discovered_ollama_split() -> tuple[list[str], list[str]]:
    """Ollama models available right now, as ``(validated, unvalidated)``.

    Delegated to the shared resolver; this function used to own the logic and was
    evaluated once at import, while chain_builder had a second, worse copy that
    the draft path actually used. Two answers to one question, and the hot path
    used the hardcoded one. Both now call `llm_router.model_discovery`.

    P0.15 (DISC-PROMOTE-1): the list is then split by the promote gate. A model
    the user configured or that was installed when this version first ran is
    validated; any other is placed after them and kept out of code work (see
    OLLAMA_CODE_MODELS). `LLM_ROUTER_PROMOTE_GATE=off` makes every model validated.
    """
    try:
        # No synchronous probe: this runs at import, on the host's critical path. A
        # stale or missing cache is refreshed by a detached child for the next prompt
        # (llm_router.model_discovery, "Hook path"); an older llm_router without the
        # no-wait variant keeps the probing call.
        try:
            from llm_router.model_discovery import available_ollama_models_nowait
        except ImportError:
            from llm_router.model_discovery import available_ollama_models
            return available_ollama_models(), []
        # Only the real hook process starts the refresh child; a test that imports
        # this file as a module must not.
        discovered = available_ollama_models_nowait(refresh=__name__ == "__main__")
    except Exception:                                        # noqa: BLE001
        return [], []
    try:
        from llm_router.model_discovery import order_for_chain
        front, tail = order_for_chain([f"ollama/{m}" for m in discovered], "query", critical=False)
    except ImportError:                                      # older llm_router without the gate
        return discovered, []
    except Exception:                                        # noqa: BLE001
        return [], []                                        # gate failed: fail closed, name nothing
    return [m.removeprefix("ollama/") for m in front], [m.removeprefix("ollama/") for m in tail]


_DISCOVERED_OLLAMA_VALIDATED, _DISCOVERED_OLLAMA_UNVALIDATED = _load_discovered_ollama_split()
# The local model is the USER's: their LLM_ROUTER_OLLAMA_MODEL setting when installed,
# else the first discovered model, else none (local is skipped). Nothing here names one.
# prefer_first only moves it to the front of the list it is already in, so the promote
# gate's validated/unvalidated split is untouched.
try:
    from llm_router.model_discovery import local_model as _local_model
    from llm_router.model_discovery import prefer_first as _prefer_first
    from llm_router.model_discovery import user_local_model_setting as _user_setting
except Exception:                                            # noqa: BLE001 - older llm_router
    _local_model = lambda installed=None, **_k: (list(installed)[0] if installed else None)  # noqa: E731
    _prefer_first = lambda models, setting="": list(models)  # noqa: E731
    _user_setting = lambda: ""                               # noqa: E731
_DISCOVERED_OLLAMA_VALIDATED = _prefer_first(_DISCOVERED_OLLAMA_VALIDATED, _user_setting())
_DISCOVERED_OLLAMA_UNVALIDATED = _prefer_first(_DISCOVERED_OLLAMA_UNVALIDATED, _user_setting())
_DISCOVERED_OLLAMA = _DISCOVERED_OLLAMA_VALIDATED + _DISCOVERED_OLLAMA_UNVALIDATED
# The single local model (tracking / "which model would answer"); None = no local model.
OLLAMA_MODEL = _local_model(_DISCOVERED_OLLAMA_VALIDATED)
# 4s was the old default and no local model could ever meet it: measured p50s on
# this machine are 11.4s (lfm2.5:8b), 15.8s (qwen3-coder:30b) and 28.5s (qwen3.8),
# and even "Say OK." took 6.6s warm. Every DIRECT attempt therefore aborted at
# exactly 4s and fell through to Claude — 86 of 246 real prompts in one week.
# Measured on 376 real prompts, the context-dependent gate lets 52.1% through, so
# the timeout — not the gate — is what was stopping those from routing.
# 45s clears the slowest local model with headroom for a cold load (Ollama.app
# serves one slot, so a queued request waits for the one ahead of it).
OLLAMA_TIMEOUT = int(os.environ.get("LLM_ROUTER_OLLAMA_TIMEOUT", "45"))

# When this process started, and how long Claude Code will wait for it. Every
# sub-budget below is derived from these two, because the failure they prevent is
# not "a model was slow" but "the hook was killed and its output discarded" —
# which the user sees as no routing at all, never as an error.
#
# Measured 2026-09-14: the per-model timeout (45s) and the agent-loop budget (90s)
# were both set without reference to the hook's own timeout (60s in
# ~/.claude/settings.json). A qwen3.8 call that hit timeout_45s left 15s for a
# fallback that needs 10.5s, so the chain finished at ~56s and any variance killed
# the turn. Two runs of the identical configuration then scored 17% and 53%.
_HOOK_STARTED_AT = time.monotonic()


def _hook_budget_s() -> float:
    """Wall-clock this hook may use before Claude Code discards its output.

    Defaults to 55s: 5s under the 60s `timeout` registered in settings.json, so
    the process exits with an answer rather than being killed holding one.
    """
    raw = os.environ.get("LLM_ROUTER_HOOK_BUDGET_S", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else 55.0
    except ValueError:
        return 55.0


def _hook_deadline() -> float:
    """The single monotonic instant every local-execution budget answers to."""
    return _HOOK_STARTED_AT + _hook_budget_s()
CONFIDENCE_THRESHOLD = int(os.environ.get("LLM_ROUTER_CONFIDENCE_THRESHOLD", "2"))  # v7.5.0: Aggressive routing — route more with lower threshold
# P0.7-c (plan v16): the hook's LLM classifier layers (2: Ollama, 3: cloud API)
# are controlled ONLY by LLM_ROUTER_HOOK_LLM_LAYER, default off.
#
# Before this, an auto-detect set
#     DISABLE_LLM_CLASSIFIERS = _ollama_reachable or not _has_api_key
# when LLM_ROUTER_CLASSIFY_LOCAL_ONLY / LLM_ROUTER_DISABLE_LLM_CLASSIFIERS were
# unset: the layer was off exactly when Ollama was reachable, and on — sending
# the prompt to a cloud API — when it was not (docs/BUGS.md #8). It also cost a
# 0.5 s /api/tags probe at every hook start.
#
# Default off, deliberately, rather than the "switch it on" the gap analysis
# asked for: the hook latency NFR, and the round-2 kill of the v7 LLM classifier
# (Clambda2 10.70 vs rules 9.58, under-route 79/91 vs 47/91, n=91,
# $PP/eval/results/tune_round2_20261007T151100.json). It stays off until a D-19
# candidate passes its own pre-registration.
#
# LLM_ROUTER_DISABLE_LLM_CLASSIFIERS is no longer read. With the layer on,
# layer 3 (cloud API) additionally needs LLM_ROUTER_CLASSIFY_LOCAL_ONLY=false:
# a prompt leaves the machine for classification only on an explicit opt-in.
_HOOK_LLM_LAYER_ON = os.environ.get("LLM_ROUTER_HOOK_LLM_LAYER", "off").strip().lower() in (
    "1", "true", "yes", "on",
)
DISABLE_LLM_CLASSIFIERS = not _HOOK_LLM_LAYER_ON
_API_CLASSIFIERS_ALLOWED = os.environ.get(
    "LLM_ROUTER_CLASSIFY_LOCAL_ONLY", ""
).strip().lower() in ("0", "false", "no", "off")

# ── Flexible Routing Policy (v7.5.0) ──────────────────────────────────────────
# Load active policy to customize routing behavior per user

_ACTIVE_POLICY = None


def _get_active_policy():
    """Load and cache the active routing policy."""
    global _ACTIVE_POLICY
    if _ACTIVE_POLICY is not None:
        return _ACTIVE_POLICY

    try:
        # Avoid circular imports by importing here
        from llm_router.policy import get_active_policy as get_policy
        _ACTIVE_POLICY = get_policy()
        return _ACTIVE_POLICY
    except Exception as exc:
        # Fail-open when the policy system is unavailable, but surface why so a
        # misconfigured/broken policy is not indistinguishable from "no policy"
        # (CHZ-AUD-029).
        _debug_log(f"[_get_active_policy] policy load failed, defaulting to none: {exc!r}")
        return None


def _policy_skip_prompt(text: str) -> bool:
    """Check if prompt should skip routing based on active policy."""
    policy = _get_active_policy()
    if policy:
        return policy.skip_prompt(text)
    return False


def _policy_confidence_threshold() -> int:
    """Get confidence threshold from active policy or environment."""
    policy = _get_active_policy()
    if policy:
        return policy.confidence_threshold
    return CONFIDENCE_THRESHOLD

# API keys for cheap fallback (read from env or .env files)
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")

# Claude Code subscription mode — Claude models used via subscription, never API.
# NEW ROUTING PHILOSOPHY (v7.3+): Always route through MCP first for cost minimization.
# Claude subscription is a FALLBACK, not the first choice.
#
# Routing strategy by complexity:
#   simple   → Route via llm_query  (Ollama → Codex → Gemini Flash → Groq)
#             Claude Haiku available as fallback at <99% pressure
#   moderate → Route via llm_route  (Ollama → Codex → Gemini Pro → Claude Sonnet)
#             Find cheapest suitable option; Claude Sonnet last resort
#   complex  → Route via llm_route  (Ollama → Codex → o3 → Claude Opus)
#             Quality-first; Claude Opus fallback when others unavailable
#
# Hard cap enforcement at ≥99% pressure:
#   ALL → Route external only, block Claude entirely to protect quota limits
#
# Cost impact: Reduces Claude subscription usage by 50-90% for simple/moderate tasks
# while maintaining quality for complex work.
try:
    from llm_router.claude_subscription import is_enabled as _claude_subscription_enabled
except ImportError:  # llm_router is not importable on this host: the variable alone decides
    def _claude_subscription_enabled() -> bool:
        _v = os.environ.get("LLM_ROUTER_CLAUDE_SUBSCRIPTION", "").strip().lower()
        return _v in ("1", "t", "true", "y", "yes", "on")  # empty = unset; no login auto-detect here

_CC_MODE = _claude_subscription_enabled()


# Age (seconds) of the reading the last _get_pressure() call served, or None
# when it served nothing from usage.json. Read by _stale_pressure_note().
_PRESSURE_AGE_S: float | None = None

_UNKNOWN_PRESSURE = {"session": 0.0, "sonnet": 0.0, "weekly": 0.0}


def _quota_max_age_seconds() -> float:
    """Age past which a usage.json reading is UNKNOWN, not merely stale.

    Serving the cached value while a detached refresh runs is fine for
    minutes-to-hours; a days-old 99% must not downgrade or override like a
    fresh one (review finding on #271). Default 6 h, env-overridable.
    """
    try:
        return float(os.environ.get("LLM_ROUTER_QUOTA_MAX_AGE", "21600"))
    except ValueError:
        return 21600.0


def _stale_pressure_note() -> str:
    """Marker for downgrade/override branches fed by data older than the TTL."""
    age = _PRESSURE_AGE_S
    try:
        ttl = int(os.environ.get("LLM_ROUTER_QUOTA_TTL", "300"))
    except ValueError:
        ttl = 300
    if age is None or age < ttl:
        return ""
    return f" [⚠️ STALE USAGE DATA {int(age // 60)}min old]"


def _get_pressure() -> dict[str, float]:
    """Read per-bucket Claude subscription pressure from usage.json or SQLite.

    Returns keys: session (5h window), sonnet (weekly Sonnet), weekly (all models)
    as fractions 0.0–1.0.

    Staleness handling (v7.5+ TTL-based):
    - Always validate cache age against TTL (default 300s)
    - Removed session_pct >= 70% gate — refresh regardless of pressure level
    - If cache fresh (age < TTL): use directly
    - If cache stale (age >= TTL): attempt inline refresh before routing
    - If no cache or OAuth fails: use conservative fallback (0.0)
    """
    global _PRESSURE_AGE_S
    _PRESSURE_AGE_S = None
    usage_path = _router_home() / "usage.json"
    ttl_seconds = int(os.environ.get("LLM_ROUTER_QUOTA_TTL", "300"))

    def _frac(d: dict, key: str) -> float:
        v = float(d.get(key, 0.0))
        return v / 100.0 if v > 1.0 else v  # normalise: percent→fraction

    try:
        raw = json.loads(usage_path.read_text(encoding="utf-8"))
        age_s = time.time() - float(raw.get("updated_at", 0))
        if age_s != age_s or age_s in (float("inf"), float("-inf")):
            # NaN / inf updated_at: no usable age, so the reading is UNKNOWN.
            return dict(_UNKNOWN_PRESSURE)
        is_fresh = age_s < ttl_seconds

        # KPI G1 (2026-10-05): this branch used to call _fetch_usage_inline()
        # HERE, synchronously — a keychain read plus an OAuth HTTPS
        # round-trip inline in the hook that gates every prompt. Measured on
        # real usage (~/.llm-router/hook_latency.jsonl, n=64/21h): p50 124ms
        # but p95 2910ms, and 13 of 15 runs over 1s followed a >300s gap
        # since the previous auto-route invocation (cache had gone stale) —
        # P(slow | gap>300s)=54% vs P(slow | gap<=300s)=5%.
        #
        # Fix: never block routing on the refresh. Use the stale cached
        # value immediately (fail-safe direction unchanged — a stale number
        # is still a real, known number; it is never zeroed or inflated just
        # because it aged past the TTL) and kick off the SAME refresh out of
        # process via the existing usage-refresh hook, deduped against an
        # already-in-flight or hung child by the shared spawn marker (see
        # _claim_usage_refresh_spawn — mirrors session-start.py's own
        # non-blocking refresh and shares its marker file, so the two hooks
        # cannot pile up concurrent keychain/OAuth calls between them).
        if not is_fresh and _claim_usage_refresh_spawn():
            _spawn_background_usage_refresh()

        # Older than the max age: UNKNOWN, not a stale number to act on.
        # (The refresh was already kicked off above.)
        if age_s > _quota_max_age_seconds():
            return dict(_UNKNOWN_PRESSURE)

        # Cache is fresh, or stale with a refresh now running in the
        # background — either way, the cached values are what routing sees.
        _PRESSURE_AGE_S = age_s
        return {
            "session": _frac(raw, "session_pct"),
            "sonnet":  _frac(raw, "sonnet_pct"),
            "weekly":  _frac(raw, "weekly_pct"),
        }
    except Exception:
        pass

    # SQLite fallback — reads most recent claude_usage row
    db_path = _router_home() / "usage.db"
    try:
        conn = _priv_sqlite(str(db_path), timeout=1)
        row = conn.execute(
            "SELECT messages_used, messages_limit FROM claude_usage ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if row and row[1] and row[1] > 0:
            p = min(1.0, row[0] / row[1])
            return {"session": p, "sonnet": p, "weekly": p}
    except Exception:
        pass

    return {"session": 0.0, "sonnet": 0.0, "weekly": 0.0}


_CRITICAL_PRESSURE_THRESHOLD = 0.95  # fraction (0.0-1.0), NOT a 0-100 percent


def _critical_pressure_reading(pressure: dict) -> tuple[str, float] | None:
    """Return (bucket, fraction) for the first bucket at/above CRITICAL pressure.

    `pressure` is `_get_pressure()`'s output: keys "session"/"weekly"/"sonnet"
    as FRACTIONS 0.0-1.0 — NOT "session_pct"/"weekly_pct" (that `_pct`,
    0-100 dialect belongs to usage.json and the statusline; reading it here
    is the bug this function replaces — the lookup always missed and the
    override never fired).

    Checks "session" then "weekly", in the same unit the values are already
    in (fractions), against `_CRITICAL_PRESSURE_THRESHOLD`. A missing/None
    reading means "unknown", never 0 — treating an unavailable reading as 0
    would fail-open into silently never overriding, which is exactly how
    this went dead. Returns None when neither bucket is known to be critical.
    """
    for bucket in ("session", "weekly"):
        value = pressure.get(bucket)
        if value is not None and value >= _CRITICAL_PRESSURE_THRESHOLD:
            return bucket, value
    return None


def _apply_pressure_downgrade(complexity: str, pressure: dict[str, float]) -> tuple[str, str]:
    """Downgrade complexity when subscription budget pressure is high.

    When Sonnet or weekly quota is ≥95% exhausted, reduce task complexity to stay
    within cheaper model tiers (simple → Haiku, moderate → Sonnet fallback).

    Args:
        complexity: Original complexity level ('simple', 'moderate', 'complex')
        pressure: Dict with 'sonnet' and 'weekly' keys (fractions 0.0–1.0)

    Returns:
        (downgraded_complexity, suffix_message) tuple. suffix_message is empty string
        if no downgrade occurred.
    """
    sonnet_pct = pressure.get("sonnet", 0.0)
    weekly_pct = pressure.get("weekly", 0.0)

    if sonnet_pct >= 0.95 or weekly_pct >= 0.95:
        if complexity == "complex":
            return "moderate", " [⬇ sonnet-exhausted: complex→moderate]" + _stale_pressure_note()
        if complexity == "moderate":
            return "simple", " [⬇ sonnet-exhausted: moderate→simple]" + _stale_pressure_note()
    elif sonnet_pct >= 0.85:
        if complexity == "complex":
            return "moderate", " [⬇ sonnet-high: complex→moderate]" + _stale_pressure_note()

    return complexity, ""


def _usage_json():
    return str(_router_home() / "usage.json")
# Inline refresh fires when data is stale AND last known session ≥ this threshold.
# Below this threshold, stale data is safe to use (pressure is low, risk of hitting
# limits is small). At 70%+ the window is closing fast enough to justify the ~300ms
# OAuth round-trip to get fresh data before every routing decision.
_INLINE_REFRESH_PRESSURE_FLOOR = 0.70
# Minimum interval between refreshes (avoid hammering the API on every prompt).
# Now the default cooldown for the DETACHED refresh spawn below — previously
# unused here, since the refresh used to run inline on every stale read with
# no throttle of its own beyond the TTL check.
_INLINE_REFRESH_MIN_INTERVAL_SEC = 120  # 2 minutes


def _usage_refresh_spawn_file() -> str:
    """Marker whose mtime gates a new detached refresh spawn.

    Same filename, under the same router state dir, as session-start.py's
    own non-blocking refresh marker — sharing it means a SessionStart
    refresh and an auto-route refresh within the same cooldown window don't
    both hit the keychain + OAuth endpoint. Touched on claim, never
    explicitly released: staleness past the cooldown IS the release, so a
    child that hangs or is killed can't wedge future refreshes (see
    ``_claim_usage_refresh_spawn``).
    """
    return str(_router_home() / "usage_refresh_spawn.txt")


def _usage_refresh_marker_age() -> float | None:
    """Seconds since the spawn marker was last touched, or None if absent."""
    try:
        age = time.time() - os.path.getmtime(_usage_refresh_spawn_file())
    except OSError:
        return None
    # A future-dated marker (clock skew, restored backup) has negative age and
    # would sit "inside the cooldown" until the clock catches up: treat it as
    # expired.
    return age if age >= 0 else float("inf")


def _claim_usage_refresh_spawn(cooldown_s: float | None = None) -> bool:
    """Atomically claim the right to start ONE detached refresh child.

    Mirrors session-start.py's ``_claim_usage_refresh_spawn``: a
    non-blocking ``flock`` on a sibling ``.lock`` file (via
    ``llm_router.file_lock.exclusive_lock``) serializes the
    check-then-touch of the marker across threads AND processes, so two
    prompts arriving at the same instant cannot both see "no refresh
    running" and both spawn one. ``timeout=0`` — auto-route must never
    block here, win or lose the race. Any failure (can't import, can't
    lock, read-only state dir, ...) means no claim, never a blocking wait.

    ``cooldown_s`` defaults to ``_INLINE_REFRESH_MIN_INTERVAL_SEC`` read at
    call time (not bound at def time) so a test can monkeypatch the module
    constant and see it take effect without passing the argument.
    """
    if cooldown_s is None:
        cooldown_s = _INLINE_REFRESH_MIN_INTERVAL_SEC
    path = _usage_refresh_spawn_file()

    def _claim_without_lock() -> bool:
        try:
            age = _usage_refresh_marker_age()
            if age is not None and age < cooldown_s:
                return False
            os.makedirs(str(_router_home()), exist_ok=True)
            with _priv_open(path, "w") as f:
                f.write(str(time.time()))
            return True
        except Exception:
            return False

    try:
        from llm_router.file_lock import exclusive_lock
    except Exception:
        # Without the lock helper, degrade to the plain cooldown check
        # rather than failing closed (an import failure here is permanent on
        # this install, so failing closed would switch the refresh off for
        # good — the cooldown file alone still prevents most overlap).
        return _claim_without_lock()
    try:
        os.makedirs(str(_router_home()), exist_ok=True)
        with exclusive_lock(Path(path + ".lock"), timeout=0.0) as locked:
            if not locked:
                return False
            age = _usage_refresh_marker_age()
            if age is not None and age < cooldown_s:
                return False
            with _priv_open(path, "w") as f:
                f.write(str(time.time()))
            return True
    except Exception:
        return False


def _usage_refresh_script_path() -> Path | None:
    """Locate the sibling usage-refresh hook next to this file.

    install_hooks copies this repo's ``hooks/`` to ``~/.claude/hooks/`` with
    an ``llm_router-`` prefix, so an installed auto-route runs as
    ``llm_router-auto-route.py`` beside ``llm_router-usage-refresh.py``; in
    the in-repo source tree (tests, dev checkouts) the sibling is the
    unprefixed ``usage-refresh.py``. Both names are tried. Neither existing
    means no detached refresh can be spawned — fails closed to "no
    refresh", never to blocking the hook on one.
    """
    here = Path(__file__).resolve().parent
    for name in ("llm_router-usage-refresh.py", "usage-refresh.py"):
        candidate = here / name
        if candidate.exists():
            return candidate
    return None


# usage-refresh.py reads exactly these LLM_ROUTER_* vars (grep it): the state
# dir and the tool-name tier. Never LLM_ROUTER_*TOKEN / *SECRET* vars.
_REFRESH_CHILD_ROUTER_ENV = ("LLM_ROUTER_HOME", "LLM_ROUTER_SLIM")
# Beyond the allowlist (HOME/USER/PATH reach the macOS keychain),
# usage-refresh does an HTTPS call via urllib, which honours these proxy / CA
# variables.
_REFRESH_CHILD_NET_ENV = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
)


def _refresh_child_env() -> dict[str, str] | None:
    """Minimal env for the detached refresh child (None = inherit, if the
    allowlist helper is unavailable — same fallback as llm_router.file_lock)."""
    try:
        from llm_router.safe_subprocess import get_delegated_env
    except Exception as _env_exc:  # noqa: BLE001
        # Inherit (the pre-allowlist behaviour) but leave a count of it.
        try:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-USAGE-REFRESH-ENV", _env_exc)
        except Exception:  # noqa: BLE001
            _debug_log("usage refresh env helper unavailable")
        return None
    extra = {
        k: v for k, v in os.environ.items()
        if k in _REFRESH_CHILD_ROUTER_ENV or k in _REFRESH_CHILD_NET_ENV
    }
    return get_delegated_env(extra=extra)


def _spawn_background_usage_refresh() -> None:
    """Fire-and-forget the EXISTING usage-refresh hook with no stdin payload
    — the same invocation the statusline already uses to refresh out of
    band (see ``statusline-command.sh``, which backgrounds
    ``"$REFRESH_SCRIPT" </dev/null ...``). That script's
    ``_oauth_refresh_and_write()`` does the keychain read, the OAuth call,
    and the atomic ``usage.json`` write — with its own 429 backoff — so it
    is reused here rather than reimplemented, leaving exactly one refresh
    code path to keep correct.

    Never blocks and never raises. The child's stdin/stdout/stderr are all
    redirected to ``/dev/null``: stdin so it can't wait on a hook payload
    that will never arrive (no payload is exactly what selects the
    background-refresh branch in usage-refresh.py's ``main()``),
    stdout/stderr so a slow or failing child can never bleed into THIS
    hook's own stdout, which the host parses as the routing decision.
    """
    # The detached child writes usage.json/errors into LLM_ROUTER_HOME after
    # the caller exits. LLM_ROUTER_NO_DETACHED_SPAWN (set by the hook tests)
    # disables it, and the model-discovery probe child too, so a temporary
    # HOME is not written after cleanup.
    no_bg_refresh = os.environ.get("LLM_ROUTER_NO_DETACHED_SPAWN", "")
    if no_bg_refresh and no_bg_refresh.lower() not in ("0", "off", "false", "no"):
        return
    script = _usage_refresh_script_path()
    if script is None:
        return
    try:
        from llm_router.install_hooks import is_frozen
        frozen = is_frozen()
    except Exception:
        frozen = False
    argv = [sys.executable, "run-hook", str(script)] if frozen else [sys.executable, str(script)]
    try:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_refresh_child_env(),
        )
    except Exception as _spawn_exc:  # noqa: BLE001 — never break a turn
        # Fail-open, NOT silent (failopen ratchet): a refresh that cannot be
        # started means pressure keeps serving a stale number.
        try:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-USAGE-REFRESH-SPAWN", _spawn_exc)
        except Exception:  # noqa: BLE001
            _debug_log("usage refresh spawn failed")


def _read_claude_oauth(timeout, env=None):
    """Claude OAuth info via claude_creds (the one keychain/credentials reader), or None.

    Prefers the importable package; else the stdlib-only copy the installer drops
    next to the hooks, else the in-repo source. Never raises.
    """
    try:
        from llm_router import claude_creds as _cc
    except ImportError:
        _cc = None
        try:
            import importlib.util as _ilu
            from pathlib import Path as _P
            _here = _P(__file__).resolve().parent
            for _cand in (_here / "llm_router_claude_creds.py", _here.parent / "claude_creds.py",
                          _here.parents[1] / "src" / "llm_router" / "claude_creds.py"):
                if _cand.exists():
                    _spec = _ilu.spec_from_file_location("llm_router_claude_creds", _cand)
                    _cc = _ilu.module_from_spec(_spec)
                    _spec.loader.exec_module(_cc)
                    break
        except Exception:  # noqa: BLE001 -- a broken support module must not kill the hook
            _cc = None
    if _cc is None:
        return None
    try:
        return _cc.read_oauth(timeout=timeout, env=env)
    except Exception:  # noqa: BLE001 -- read_oauth does not raise; belt and braces
        _cc = None
    return None


def _fetch_usage_inline() -> dict | None:
    """Live OAuth refresh of Claude subscription data — called when usage.json is stale.

    Uses the macOS Keychain (security command) to get the OAuth access token,
    then calls the Anthropic usage API. Writes fresh data to usage.json atomically.
    Returns the parsed data dict, or None on any failure (network, no token, etc.).
    """
    try:
        # Filter environment to exclude API keys and sensitive tokens
        safe_env = {k: v for k, v in os.environ.items() 
                   if not any(x in k.upper() for x in ("KEY", "TOKEN", "SECRET", "PASS", "AUTH"))}

        creds = _read_claude_oauth(4, safe_env)
        token = (creds or {}).get("accessToken", "")
        if not token:
            return None
    except Exception:
        return None

    try:
        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
            },
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return None

    try:
        s = float(data.get("five_hour",       {}).get("utilization", 0.0))
        w = float(data.get("seven_day",        {}).get("utilization", 0.0))
        n = float(data.get("seven_day_sonnet", {}).get("utilization", 0.0))
        result = {
            "session_pct": round(s, 1),
            "weekly_pct":  round(w, 1),
            "sonnet_pct":  round(n, 1),
            "updated_at":  time.time(),
            # 0-1 fraction, like session-start / session-end / usage-refresh.
            # (Was written as raw 0-100, which made a real 1% read as 100%.)
            "highest_pressure": round(max(s, w, n) / 100.0, 4),
        }
        state_dir = str(_router_home())
        os.makedirs(state_dir, exist_ok=True)
        tmp = _usage_json() + ".tmp"
        with _priv_open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, _usage_json())
        return result
    except Exception:
        return None


def _is_pressure_stale(max_age_seconds: int = 1800) -> bool:
    """Return True if usage.json is missing or older than max_age_seconds (default 30 min).

    Three hooks read usage.json without checking freshness. Stale data causes
    routing decisions based on hours-old quota — either over-routing externally
    (quota refreshed but data says high) or under-routing (quota spiked but data
    says low). A 30-minute threshold balances accuracy vs. noise.
    """
    usage_path = _router_home() / "usage.json"
    if not usage_path.exists():
        return True
    return (time.time() - usage_path.stat().st_mtime) > max_age_seconds


# v7.6: `quota_snapshots.claude_{session,weekly,sonnet}_pct` were declared NOT
# NULL, which is why the schema below drops that constraint on an upgrade.
# CREATE TABLE IF NOT EXISTS is a no-op on a database that already has the
# table with the OLD (NOT NULL) definition — SQLite does not retroactively
# relax a constraint just because the CREATE statement changed — so
# `_ensure_quota_snapshots_pct_nullable` below rebuilds the table in place the
# first time this hook runs against an old database. Existing rows keep
# whatever value they already hold (including any historical 0.0s): this is a
# constraint fix, not a backfill.
_QUOTA_SNAPSHOTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS quota_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT DEFAULT (datetime('now')),
    session_id TEXT NOT NULL,
    prompt_sequence INTEGER NOT NULL,
    prompt_hash TEXT,
    claude_session_pct REAL,
    claude_weekly_pct REAL,
    claude_sonnet_pct REAL,
    openai_spent_usd REAL NOT NULL DEFAULT 0,
    gemini_spent_usd REAL NOT NULL DEFAULT 0,
    ollama_available INTEGER NOT NULL DEFAULT 1,
    cache_age_seconds REAL NOT NULL,
    was_cache_fresh INTEGER NOT NULL,
    routing_decision_id INTEGER,
    final_model TEXT,
    final_provider TEXT,
    complexity_requested TEXT,
    complexity_used TEXT,
    was_downgraded INTEGER DEFAULT 0
)
"""

_QUOTA_SNAPSHOTS_PCT_COLUMNS = (
    "claude_session_pct", "claude_weekly_pct", "claude_sonnet_pct",
)


def _ensure_quota_snapshots_pct_nullable(conn) -> None:
    """Rebuild ``quota_snapshots`` once so the pct columns accept NULL.

    A quota reading that could not be obtained must be stored as NULL
    (unknown), never as 0.0 (a fabricated "0% pressure"). The original schema
    declared these columns NOT NULL, which made that impossible and forced
    every unavailable reading to be written as a fail-open zero. This checks
    `PRAGMA table_info` and, only if the legacy NOT NULL constraint is still
    present, renames the old table, recreates it with nullable pct columns,
    and copies every existing row across unchanged (no value is rewritten —
    see the module docstring above for why that matters).
    """
    conn.execute(_QUOTA_SNAPSHOTS_SCHEMA_SQL)  # no-op if the table already exists
    rows = conn.execute("PRAGMA table_info(quota_snapshots)").fetchall()
    if not rows:
        return  # unreachable after the CREATE above, but keeps this defensive
    notnull_by_name = {r[1]: r[3] for r in rows}  # (cid, name, type, notnull, ...)
    if not any(notnull_by_name.get(c) for c in _QUOTA_SNAPSHOTS_PCT_COLUMNS):
        return  # already nullable — nothing to do
    conn.execute("ALTER TABLE quota_snapshots RENAME TO quota_snapshots_pre_nullable_pct")
    conn.execute(_QUOTA_SNAPSHOTS_SCHEMA_SQL)
    columns = ", ".join(r[1] for r in rows)
    conn.execute(
        f"INSERT INTO quota_snapshots ({columns}) "
        f"SELECT {columns} FROM quota_snapshots_pre_nullable_pct"
    )
    conn.execute("DROP TABLE quota_snapshots_pre_nullable_pct")


def _log_quota_snapshot_sync(
    session_id: str,
    prompt_sequence: int,
    prompt_hash: str | None,
    pressure: dict,
    routing_decision_id: int | None,
    final_model: str | None,
    final_provider: str | None,
    complexity_requested: str | None,
    complexity_used: str | None,
    was_downgraded: bool,
    db_path: str,
) -> None:
    """Log per-prompt quota state to quota_snapshots table for audit trail.

    Inline implementation for hook scripts (stdlib-only, no imports needed).
    Captures the quota pressure at the moment a prompt arrived.

    `pressure` is whatever `_get_pressure()` returned: keys "session",
    "weekly", "sonnet" (fractions 0.0-1.0), NOT "session_pct"/"weekly_pct"/
    "sonnet_pct" — those are the *usage.json* dialect (0-100 percentages),
    used by the statusline and by session-start/session-end. Reading the
    wrong key here previously meant `.get(..., 0.0)` always missed and every
    row stored a fabricated 0.0 regardless of real pressure. `.get()` is
    called with NO default below: a genuinely unavailable reading (key
    missing from `pressure`) must store NULL, not silently become 0.0.
    """
    try:
        conn = _priv_sqlite(db_path, timeout=5)
        try:
            _ensure_quota_snapshots_pct_nullable(conn)
            conn.execute(
                """INSERT INTO quota_snapshots (
                    session_id, prompt_sequence, prompt_hash,
                    claude_session_pct, claude_weekly_pct, claude_sonnet_pct,
                    openai_spent_usd, gemini_spent_usd, ollama_available,
                    cache_age_seconds, was_cache_fresh,
                    routing_decision_id, final_model, final_provider,
                    complexity_requested, complexity_used, was_downgraded
                ) VALUES (?,?,?, ?,?,?, ?,?,?, ?,?, ?,?,?, ?,?,?)""",
                (
                    session_id,
                    prompt_sequence,
                    prompt_hash,
                    pressure.get("session"),
                    pressure.get("weekly"),
                    pressure.get("sonnet"),
                    0.0,  # openai_spent_usd (would need separate query to usage table)
                    0.0,  # gemini_spent_usd (would need separate query to usage table)
                    1,    # ollama_available
                    pressure.get("cache_age_seconds", 0.0),
                    1 if pressure.get("is_fresh", False) else 0,
                    routing_decision_id,
                    final_model,
                    final_provider,
                    complexity_requested,
                    complexity_used,
                    1 if was_downgraded else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as _exc:  # noqa: BLE001 — a quota snapshot must never break routing
        # T-14: still fail-open, but no longer SILENT. A failed write here loses
        # a quota snapshot and reported nothing: no error, no log, no counter. 92
        # persistence sites had this shape; this is one of the ones that loses
        # data a user would notice missing.
        try:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-QUOTA-SNAPSHOT-WRITE", _exc)
        except Exception:  # noqa: BLE001
            pass


# ── Skip Patterns (truly local operations) ───────────────────────────────────

# v7.5.0: Aggressive routing — only skip system commands that shouldn't be routed.
# Everything else (including "yes", git commands, shell one-liners) gets assessed
# by the classifier so Ollama can handle coordination/execution tasks cheaply.
SKIP_PATTERNS = re.compile(
    r"^/(?:help|clear|login|doctor|config|permissions|status|mcp|bug|"
    r"claw|loop|checkpoint|save-session|resume-session|sessions|skill)\b",
    re.IGNORECASE,
)

# ── Enterprise-profile detection ─────────────────────────────────────────────
# G-039 closure. The self-reference bypass below is a documented escape
# hatch for developer / dev-workstation use. Under an enterprise
# deployment it becomes a *governed bypass* — a llm_router-flavoured prompt
# could otherwise route as un-audited. We inline the check (instead of
# ``from llm_router.profile import is_enterprise``) because this hook stays
# stdlib-only so it can run in a fresh subprocess without importing the
# llm_router package. Mirrors ``llm_router.profile`` PROFILE_ENV + the
# enterprise-alias set verbatim.
_ENTERPRISE_PROFILE_VALUES = {"enterprise", "prod", "production"}


def _is_enterprise_profile() -> bool:
    """Loop-5 #1 — primary env is ``LLM_ROUTER_DEPLOYMENT_PROFILE``; legacy
    ``LLM_ROUTER_PROFILE`` is read as fallback during the deprecation window.
    Mirrors ``llm_router.profile.resolve_profile`` resolution order exactly."""
    primary = (os.environ.get("LLM_ROUTER_DEPLOYMENT_PROFILE") or "").strip().lower()
    if primary:
        return primary in _ENTERPRISE_PROFILE_VALUES
    legacy = (os.environ.get("LLM_ROUTER_PROFILE") or "").strip().lower()
    return legacy in _ENTERPRISE_PROFILE_VALUES


# ── Self-Reference Bypass ────────────────────────────────────────────────────
# When the user is debugging llm_router itself, routing creates a circular
# dependency: the broken router blocks the tools needed to repair it.
# Match prompts that reference llm_router internals (paths, log files, hook
# names, env vars) OR mention llm_router near a debugging-context word.
# A match exits the hook cleanly — no pending state, no banner, no block.
# Under enterprise profile the bypass is refused (G-039); see ``main()``.
_SELF_REFERENCE_RE = re.compile(
    r"(?:"
    r"\.llm_router[/\\]"
    r"|enforcement\.log"
    r"|auto-route-debug"
    r"|pending_route_"
    r"|MANDATORY[\s_-]+ROUTE"
    r"|LLM_ROUTER_ENFORCE"
    r"|llm_router[-_](?:enforce|auto-route|hook|session-start|session-end|agent-route|subagent-start|router|status-bar)"
    r"|llm_router.{0,80}(?:stuck|block|deadlock|hang|frozen|enforce|debug|broken|kill|fix|bypass|wedge|hung|stopped|self-reference|welcome|banner|render|hook|install|show|display|session-start|ascii|greeting|visible|invisible|hidden|see|route|routed|routing|indicator|prefix|emoji|symbol)"
    r"|(?:stuck|block|deadlock|hang|frozen|enforce|debug|broken|kill|fix|bypass|wedge|hung|stopped|self-reference|welcome|banner|render|hook|install|show|display|session-start|ascii|greeting|visible|invisible|hidden|see|route|routed|routing|indicator|prefix|emoji|symbol).{0,80}llm_router"
    r")",
    re.IGNORECASE | re.DOTALL,
)

# ── Build Task Patterns (code fast-path) ─────────────────────────────────────
#
# When a prompt clearly asks for write/edit/fix/implement work, we can skip the
# slower classifier layers and route straight to llm_code. This keeps auto-route
# aligned with the repo rule that coding work still routes through llm_* tools.
# ── Content Generation Detection (v7.4.0+) ────────────────────────────────────
#
# When a prompt involves creating written content (narratives, design specs, cards,
# documentation), route via llm_generate FIRST, then integrate result locally.
# This prevents the routing miss where "add content to file" skips generation routing.
#
# Pattern: "write/create/draft X" → route llm_generate
# Pattern: "add card/section Y to file Z" → route llm_generate then integrate
#

_CONTENT_GENERATION_VERBS = re.compile(
    r"\b(write|draft|compose|create.*content|author|"
    r"rewrite|improve.*wording|refactor.*text|edit.*copy|"
    r"add.*card|add.*section|add.*paragraph|add.*slide|add.*visualization)\b",
    re.IGNORECASE,
)

_CONTENT_FILE_PATTERNS = re.compile(
    r"(?:to|in|at)\s+(?:\w+/)*\w+\.(?:md|txt|rst|html|json|yaml|yml)(?:\s|$|,)",
    re.IGNORECASE,
)

_DECOMPOSITION_PATTERNS = re.compile(
    r"(?:write|generate|create|add).*(?:card|section|paragraph|narrative|blueprint|spec).*"
    r"(?:to|in)\s+\w+\.(?:md|blueprint|carousel)",
    re.IGNORECASE,
)


def _is_content_generation_task(prompt: str) -> bool:
    """Return True when the prompt involves creating written content.
    
    Detects patterns like:
    - "write narrative about X"
    - "add carousel card about Y to file.md"
    - "create design spec for Z"
    - "draft documentation for module"
    
    These should route via llm_generate FIRST, then integrate locally.
    """
    has_generation_verb = bool(_CONTENT_GENERATION_VERBS.search(prompt))
    
    # Simple generation: just the verb
    if has_generation_verb and not _CONTENT_FILE_PATTERNS.search(prompt):
        return True
    
    # Decomposition pattern: "add X to file.md" = generate + integrate
    if _DECOMPOSITION_PATTERNS.search(prompt):
        return True
    
    return False


# ── Introspection fast-path ──────────────────────────────────────────────────
#
# Prompts that ask LLM Router about its OWN local state ("show me my routing
# distribution today", "list my recent commits", "how many sidecars are in
# ~/.llm-router") need read-only Bash + SQL — they CAN'T be answered by any
# routed LLM (the cheap model has no access to ``~/.llm-router/usage.db``).
# Without this guard the classifier coerces "show me" into the generic
# ``query`` bucket, the enforcer blocks Bash, and the user can't reach
# their own data.
#
# Patterns intentionally narrow — they must imply the user is asking
# about LOCAL state, not external knowledge:
#
# * Possessive markers: "my", "our", "the local", "this session's"
# * Explicit local references: ~/.llm-router, usage.db, routing_decisions, etc.
# * Tool-introspection verbs paired with self-referential targets

_INTROSPECT_POSSESSIVE = re.compile(
    r"\b(my|our|this session'?s|today'?s|recent|last|current)\b",
    re.IGNORECASE,
)
_INTROSPECT_VERBS = re.compile(
    r"\b(show me|list|how many|what'?s in|count|tally|summarise|summarize|"
    r"dump|inspect|tell me about|let me see|give me|what did i)\b",
    re.IGNORECASE,
)
_INTROSPECT_LOCAL_TARGETS = re.compile(
    # Use ``(?<!\w)/(?!\w)`` style so underscore-suffixed identifiers like
    # ``routing_decisions`` match via ``routing`` — ``\b`` treats
    # underscore as a word character and would otherwise miss them.
    # Singular ``route`` covered alongside ``routes`` / ``routing``.
    r"(?<!\w)("
    r"routing(?:_decisions)?|routes?|routings|decisions|"
    r"usage\.?db|sidecars?|lineage(?:\.db)?|enforcement[\s.]?log|"
    r"llm_router|hooks?|migrations?|policies?|policy file|"
    r"git|commits?|branches?|status|diff"
    r")(?!\w)",
    re.IGNORECASE,
)
_INTROSPECT_PATH = re.compile(r"~/\.llm_router|\.llm_router/|usage\.db|lineage\.db")


def _is_introspection_task(prompt: str) -> bool:
    """Return True when the prompt asks about LOCAL LLM Router / project state.

    Requires two independent signals so generic "show me X" prompts about
    external knowledge ("show me a Python example of decorators") still
    route normally. Either of:

    * An introspection verb + local target keyword
      ("show me the routing decisions", "list my hooks")
    * A direct path reference (``~/.llm-router``, ``usage.db``) — strong enough
      on its own; nobody asks the cloud about a path they didn't type
    * A possessive + local target
      ("my recent commits", "today's routings")
    """
    if _INTROSPECT_PATH.search(prompt):
        return True
    has_verb = bool(_INTROSPECT_VERBS.search(prompt))
    has_target = bool(_INTROSPECT_LOCAL_TARGETS.search(prompt))
    has_possessive = bool(_INTROSPECT_POSSESSIVE.search(prompt))
    return (has_verb and has_target) or (has_possessive and has_target)


# ── Coordination detection (multi-agent orchestration) ────────────────────────
#
# Prompts that ask LLM Router to conduct OTHER agents ("coordinate three agents
# to build, test, and deploy") are plans, not payloads — routing the raw
# prompt to a single model produces a monolithic answer instead of an
# orchestration. These are advisory-only: the route indicator surfaces the
# classification, but direct execution NEVER fires for them (the direct
# path cannot spawn subagents, so a direct answer would be a fabricated
# claim of parallel work).
#
# Two-signal requirement mirrors ``_is_introspection_task``: an
# orchestration verb alone ("spawn a process") or an agent noun alone
# ("what is an agent?") must NOT trigger — only the pairing does.

_COORDINATE_VERBS = re.compile(
    r"\b(coordinate|orchestrate|delegate(?:\s+to)?|dispatch|spawn|"
    r"spin[\s-]?up|kick[\s-]?off|stand[\s-]?up|"
    r"fan[\s-]?out|parallel(?:ize|ise)|split\s+(?:the\s+)?work|"
    r"divide\s+(?:the\s+)?(?:work|tasks?))\b",
    re.IGNORECASE,
)
_COORDINATE_TARGETS = re.compile(
    r"\b(agents?|sub[\s-]?agents?|workers?|swarm|teammates?|"
    r"specialists?|assistants?)\b",
    re.IGNORECASE,
)

# Golden-probe finding (routing-golden-v1, 2026-09-28): the verb+target pair
# above only catches literal "spawn agents"-style prompts — 11 of 12
# constructed `coordinate` cases in that probe were routed and answered by a
# local model anyway, because they don't mention "agents" at all. They fall
# into three shapes a stateless routed model structurally cannot answer:
#
#   1. SESSION-STATE reference — "this session", "we discussed", "where we
#      left off", "yesterday's session". The answer lives in the
#      conversation itself, which the routed model never sees.
#   2. RECENT-HISTORY reference — "my last three commits", "the last three
#      PRs I opened", "before my last edit". Resolving "last three" means
#      reading the user's actual git/GitHub state; a routed model would
#      have to fabricate which commits/PRs those are.
#   3. CONTINUATION anaphora — "do the same thing for the rest of the
#      modules" — "the same thing" points at an antecedent action only
#      visible earlier in the conversation.
#   4. CROSS-SYSTEM / MULTI-STEP orchestration — "coordinate ... across the
#      auth service, the billing service, and the frontend repo", "merge
#      them and redeploy", "roll out ... to every environment ... and
#      report back after each". Multiple real operations chained with
#      "and", not a single answerable question.
#   5. AMBIENT status/continuation checks — bare "status?", "keep going",
#      "check the running agent". These ask about ongoing/background work;
#      nothing in the bare text is enough for even a routed model with
#      context to answer, since there IS no text-only context to hand it.
#
# Each pattern below is its own, narrowly-scoped signal (not merged into one
# giant alternation) so a future false-positive can be traced to, and fixed
# in, exactly one of them.

_COORDINATE_SESSION_RE = re.compile(
    # Bare "this/that/our session" is ambiguous with introspection ("what did
    # I route this session" is a LOCAL routing-state question, not a
    # reference to conversation content) — so "session" only counts here
    # when it carries an explicit possessive, either on the session itself
    # ("this session's approach") or on what precedes it ("yesterday's
    # session"). "conversation" has no such local-state reading, so it
    # counts bare.
    r"\b(?:this|that|our)\s+session's\b|"
    r"\b(?:this|that|our|yesterday|previous|earlier|prior|last)'s\s+"
    r"(?:session|conversation)\b|"
    r"\b(?:this|that|our)\s+conversation\b|"
    r"\bwe (?:discussed|decided|agreed(?:\s+on)?)\b|"
    r"\bwhere we left off\b",
    re.IGNORECASE,
)

_COORDINATE_HISTORY_RE = re.compile(
    r"\b(?:my|the) last (?:\d+|one|two|three|four|five|few|couple(?:\s+of)?)\s+"
    r"(?:commits?|prs?|pull requests?|edits?|changes?|files?)\b|"
    r"\bbefore my last (?:edit|change|commit)\b|"
    r"\b(?:prs?|pull requests?) (?:i|I) (?:opened|made|created|submitted)\b|"
    # "the last things we('ve) worked on" — same history reference, but
    # without a numeric/noun quantifier (real-traffic shape, tune half,
    # 2026-09-28: "can you bring the last things we've worked on").
    r"\bthe last things? we(?:'ve| have)? work(?:ed)? on\b",
    re.IGNORECASE,
)

_COORDINATE_SAME_THING_RE = re.compile(
    r"\b(?:the\s+)?same (?:thing|fix|change|approach|logic|pattern)\b", re.IGNORECASE
)
_COORDINATE_REMAINDER_RE = re.compile(
    r"\b(?:the\s+)?(?:rest|other|others|remaining)\b", re.IGNORECASE
)

_COORDINATE_CROSS_SYSTEM_RE = re.compile(
    r"\b(?:coordinate|orchestrate)\b(?:(?!\.).){0,80}?\bacross\b(?:(?!\.).){0,120}?"
    r"\b(?:services?|repos?|repositories?|teams?|environments?)\b",
    re.IGNORECASE | re.DOTALL,
)

# F78: was an unanchored "<op> ... and ... <op>" search, so "push the fix and deploy"
# (a work request naming its own object) was claimed. Written for "merge them and
# redeploy" (da31df7e, #297): a chained operation on an unresolved pronoun, whose
# referent lives only in the session, plus the object-less "push and create a release"
# (tests/test_coordination_fastpath.py pins it). Now a whole-prompt allow-list of exactly that
# shape; any named object, filler or extra word falls through to normal routing.
_MULTISTEP_PRON = r"(?:it|them|this|that|these|those)"
_COORDINATE_MULTISTEP_RE = re.compile(
    r"^(?:(?:merge|deploy|redeploy|release|rebase|push|publish)(?:\s+" + _MULTISTEP_PRON + r")?"
    r"|roll(?:ing)?\s+" + _MULTISTEP_PRON + r"\s+out)\s+and\s+(?:then\s+)?"
    r"(?:(?:redeploy|deploy|merge|release|resolve)(?:\s+" + _MULTISTEP_PRON + r")?"
    r"|create\s+(?:a\s+|the\s+)?release|report\s+back)[\s.!]*$",
    re.IGNORECASE,
)

# Bare ambient status/continuation checks. Gated to <=6 WORDS (not just a
# regex anchor) so a substantive prompt that happens to open with "status"
# or "continue" ("continue refactoring the parser to support OAuth") is
# never caught — only content-free fragments are.
_COORDINATE_AMBIENT_RE = re.compile(
    r"^(?:status\??|(?:what'?s|what\s+is)\s+(?:the\s+)?status\??|"
    r"any\s+(?:updates?|progress)\??|how'?s\s+it\s+going\??|"
    r"keep\s+(?:on\s+)?going\.?|"
    r"check\s+(?:on\s+|in\s+on\s+)?(?:the\s+)?(?:running\s+)?agents?\.?|"
    r"check\s+(?:the\s+)?agent'?s?\s+(?:status|progress)\.?|"
    # Real-traffic additions (tune half, 2026-09-28): a bare re-check
    # ("please check again") and a bare is-anything-happening ping ("are
    # you running anything?") — both content-free, no named target.
    r"(?:please\s+)?check\s+(?:it\s+)?again\.?|"
    r"are\s+you\s+running(?:\s+anything)?\??)$",
    re.IGNORECASE,
)

# ── Held-out finding (2026-09-28, real traffic): the patterns above were
# tuned against a 10-example CONSTRUCTED set and scored 0/63 recall on a
# hand-labelled sample of this machine's own real short prompts (via
# scripts/groundtruth/extract_corpus.py + triage.py, scrubbed). Real
# session-status/continuation prompts almost never use the constructed set's
# vocabulary ("keep going, report when the spike is done", "what's left for
# me", "did you update the readme", "merge it when tests pass") — they are
# terse and conversational, not the clean sentences a model writes when
# asked to construct examples.
#
# scripts/groundtruth/triage.py already solves an adjacent problem — "can
# this prompt stand alone without conversation history" — and its
# SESSION_BOUND / CONTINUATION / DEICTIC regexes were themselves tuned
# against this same real-traffic shape (see that module's docstring). The
# three patterns below are ported from it (not imported: that script lives
# outside the installable package and the plugin bundle ships only
# hooks/*.py), because reusing empirically-validated patterns beats
# re-deriving new ones from a handful of constructed examples — the exact
# mistake being fixed here.
#
# Gated to <=12 words (the shape this was measured on); a long prompt that
# happens to contain "what's left" or open with "so" is essentially never
# one of these bare shapes.

# Status/progress query with no independently resolvable subject: "what's
# left", "what do we have left", "next steps", "did you push", "current
# state", "phase/attempt/slice/option #N" (a session-local milestone name,
# not a lookup), "where we/things at", "status of X", "the audit's
# findings" (a specific-but-unnamed prior artefact).
_COORDINATE_STATUS_RE = re.compile(
    # "did/have/has (you/we)" only — NOT "do" and NOT "I". "did you push" /
    # "have we finished" are reliably session-status questions on real
    # traffic; "do I"/"do we" are not ("how DO I run this app?", "what DO
    # we need to configure?" are ordinary, self-contained how-to questions
    # and were a real regression here, caught by test_context_aware_routing
    # .py's existing "how do I run this app" pin).
    r"\b(?:did|have|has)\s+(?:you|we)\b"
    r"|\byou\s+(?:already|just|earlier|previously|forgot|missed)\b"
    # "the current state" excludes a following "of <topic>" here too — pre-
    # existing gap found while adding the generalized status patterns
    # below: this branch's "the current state" lacked the same "(?!of)"
    # guard the standalone "current state" alternative already had, so
    # "what's the current state OF quantum computing research" (a research
    # question) matched via THIS branch instead. Same fix, same reason.
    r"|\bwhat(?:'s|\s+is|\s+are|\s+has|s)?\s+(?:left|next|missing|the\s+status|"
    r"up\s+with|remain\w*|the\s+current\s+state(?!\s+of\b))\b"
    r"|\b(?:anything|something|what|how\s+much|how\s+many)\s+(?:else\s+|more\s+)?"
    r"(?:is\s+|do\s+we\s+|we\s+)?(?:have\s+)?(?:left|remain\w*|missing|to\s+(?:do|cover|go))\b"
    # "current state" excludes a following "of <topic>" — "the current
    # state" (bare, session-referential) vs "current state of AI in 2026"
    # (a research topic; regression caught by test_gaps_phase1.py's
    # existing temporal-research pin).
    r"|\b(?:next\s+steps?|current\s+state(?!\s+of\b)|the\s+status|status\s+(?:of|on)|"
    r"so\s+far|until\s+now|till\s+now|where\s+(?:we|things)\s+at)\b"
    r"|\b(?:attempt|round|run|phase|step|slice|task|iteration|option)\s*#?\s*\d+\b"
    # Real-traffic additions (tune half, 2026-09-28) — a possessive status
    # ("the loop guard PR's status", not "status of/the status"); "how's X
    # going/doing/coming along" with a named subject in between; "is/was X
    # done/finished/..." and "did X land/ship/..." with a named subject
    # (the bare-pronoun forms, "is it done?", are already covered by
    # ``_COORDINATE_DEICTIC_RE``); an explicit "still waiting/pending/...";
    # a bare "the PR/build/... failed" report; and "what are you
    # proposing/suggesting/recommending" (references Claude's own prior
    # turn, not external knowledge).
    r"|\b[\w.-]+'s\s+status\b"
    r"|\bhow(?:'s|\s+is|\s+are)\b(?:(?!\.).){0,40}?\b(?:going|doing|coming\s+along)\b"
    r"|\b(?:is|was)\s+(?:the\s+|this\s+|that\s+)?[\w.'-]+(?:\s+[\w.'-]+){0,4}\s+"
    r"(?:done|finished|complete[d]?|ready|live|merged|landed|shipped|successful)\b"
    r"|\bdid\s+(?:the\s+|this\s+|that\s+)?[\w.'-]+(?:\s+[\w.'-]+){0,4}\s+"
    r"(?:land|ship|merge|finish|complete|go\s+out|go\s+live)\b"
    r"|\bstill\s+(?:waiting|pending|open|broken|failing|blocked)\b"
    r"|\bthe\s+(?:pr|build|deploy(?:ment)?|run|job|test|suite|pipeline)\s+"
    r"(?:failed|broke|is\s+down|is\s+broken)\b"
    r"|\bwhat\s+(?:are\s+you|do\s+you)\s+(?:proposing|suggesting|recommending)\b",
    re.IGNORECASE,
)

# An explicit continuation phrase ANYWHERE in a short prompt, not just as
# the opening word(s) — real-traffic miss (tune half, 2026-09-28):
# "don't wait between tasks, just keep going" and "merge 89 when green and
# keep going" both say "keep going" mid-sentence, not at position 0, so
# ``_COORDINATE_CONTINUATION_OPENER_RE`` (anchored to the start) never saw
# it. Gated to the same <=12-word window as the other real-traffic checks.
_COORDINATE_EXPLICIT_CONTINUE_RE = re.compile(
    r"\bkeep\s+(?:on\s+)?going\b|\bcarry\s+on\b|\bkeep\s+at\s+it\b",
    re.IGNORECASE,
)

# Opens with an acknowledgement/discourse filler ("ok", "yes", "now", "so",
# "let's", "keep going", ...). Ambient UNLESS the remainder both names a
# concrete, independently-resolvable target (see _COORDINATE_CONCRETE_
# ANCHOR_RE below) and is long enough to be a real task on its own —
# mirrors triage.CONTINUATION's own remainder check.
_COORDINATE_CONTINUATION_OPENER_RE = re.compile(
    r"^(?:ok(?:ay)?|yes|yep|no|nope|sure|go|going|continue|cont|next|proceed|"
    r"do\s+it|do\s+also|done|carry\s+on|keep\s+(?:on\s+)?going|now|then|also|"
    r"and|but|so|"
    r"great|perfect|cool|nice|good|thanks|thank\s+you|stop|wait|hold\s+on|"
    r"again|more|another|let'?s|lets)\b[\s,.:;!?-]*",
    re.IGNORECASE,
)

# A bare, unresolved pronoun/deictic subject with nothing else anchoring it:
# "it", "them", "the rest", "the same", "the plan", "the audit/report/demo/
# findings" (a specific-but-unnamed prior artefact), and "this"/"that"/
# "these"/"those" ONLY when used as a standalone pronoun (followed by a
# copula/auxiliary, punctuation, or end-of-string — "this IS...", "is that
# it?") rather than as an ordinary determiner introducing a same-sentence
# noun ("this LOOP", "that ORDER", "a function THAT serializes..."), which
# real traffic (tune half, 2026-09-28) showed is by far the more common use
# and cost precision for no matching recall gain when included unconditionally.
_COORDINATE_DEMONSTRATIVE_BARE_RE = re.compile(
    r"(?<![\w-])(?:this|that|these|those)(?=\s*(?:is\b|was\b|were\b|should\b|"
    r"would\b|needs?\b|means?\b|works?\b|worked\b|helps?\b|happens?\b|"
    r"happened\b|breaks?\b|broke\b|fail(?:s|ed)?\b|'s\b|,|\.|\?|!|$))",
    re.IGNORECASE,
)
_COORDINATE_DEICTIC_RE = re.compile(
    r"(?<![\w-])(?:it|its|it'?s|them|there"
    r"|the\s+rest|the\s+same|the\s+above|the\s+below"
    # Determiner set widened from "the|our|your" to also cover "this/that/
    # these/those" ("use this plan and start work"), and the noun set
    # widened with "draft(s)"/"recommendation(s)" — both real-traffic misses
    # (tune half, 2026-09-28): "why those drafts weren't used", "do as your
    # recommendations".
    r"|(?:the|our|your|this|that|these|those)\s+(?:plan|audit|report|"
    r"presentation|demo|results?|findings?|drafts?|recommendations?))"
    r"(?![\w-])",
    re.IGNORECASE,
)

# A concretely-resolvable target: a multi-segment path, a filename with a
# code/doc extension, a src/tests/docs path, a PR/issue number, or a version
# tag. Its presence means the prompt names something a tool-capable agent —
# routed or not — can look up directly, so a bare deictic/continuation
# elsewhere in the SAME prompt no longer makes it unanswerable. Deliberately
# does NOT include a bare number on its own ("101", "76") — measured on the
# tune half of a real-prompt sample: an unrelated number (a percentage, a
# score threshold) elsewhere in the sentence falsely anchored a genuinely
# unresolved "it"/"that". Also excludes a chat UI's own image-attachment
# marker ("[Image #6]") from the PR/issue-number alternative — real-traffic
# miss (tune half, 2026-09-28): "are you sure you fixed it????? it happens
# again [Image #6]" falsely anchored on "#6" and suppressed the genuinely
# bare "it".
_COORDINATE_CONCRETE_ANCHOR_RE = re.compile(
    r"(?:/[\w.@-]+){2,}"
    r"|\b[\w-]+\.(?:py|ts|tsx|js|jsx|md|json|ya?ml|toml|sh|sql|rs|go|txt|cfg|ini)\b"
    r"|\b(?:src|tests?|scripts?|docs?)/[\w./-]+"
    r"|(?<!\bimage\s)#\d{1,6}\b"
    r"|\bv?\d+\.\d+(?:\.\d+)?\b"
    r"|\bREADME\b|\bCHANGELOG\b|\bPLAN\.\w+\b",
    re.IGNORECASE,
)

# An operational verb applied to a bare pronoun with no named object of its
# own: "merge it", "merge it when tests pass", "merge them and redeploy".
# Deliberately narrow — just the verbs actually seen needing this in the
# golden probe and the defect report. "commit it" / "push it" / "tag it" are
# NOT included: real traffic showed these are ordinary git shorthand for
# "whatever is currently staged", not a reference needing conversation
# history (measured on the tune half of a real-prompt sample, 2026-09-28 —
# including "commit/push it" cost 7 points of precision for one recall gain
# that _COORDINATE_MULTISTEP_RE already covered).
_COORDINATE_BARE_OP_PRONOUN_RE = re.compile(
    r"\b(?:merge|deploy|redeploy)\s+(?:it|this|that|them|these|those)\b",
    re.IGNORECASE,
)

# F75: the bare-pronoun operational verb used to be claimed ANYWHERE in the prompt
# ("ok thanks. now deploy it", "deploy it now", "ok merge it" were swallowed: they are
# work requests). It is now a whole-prompt allow-list for the one shape that is
# genuinely a deferred session instruction: "<op> <pronoun> <wait-clause>" where the
# wait clause ("once the checks are green", "and let me know when it's live") is built
# only from a closed vocabulary. Everything else falls through to normal classification.
_DEFERRED_OP_RE = re.compile(
    r"^(?:merge|deploy|redeploy)\s+(?:it|this|that|them|these|those)\s+"
    r"(?:(?:once|when|whenever|after|if|as\s+soon\s+as)\b|and\s+(?:let|tell)\s+me\b|"
    r"and\s+report\s+back\b)(?P<tail>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_DEFERRED_TAIL_TOKENS = frozenset((
    "a an the it it's its them they is are was be been get gets got when once after if "
    "as soon as and or let me know tell report back keep going green red pass passes "
    "passed passing clean ready done finished complete completed live merged deployed "
    "checks check tests test ci build suite pipeline everything all lands land "
    "up in with have has you we i i'm").split())


def _is_deferred_op(prompt: str) -> bool:
    m = _DEFERRED_OP_RE.match(prompt.strip())
    if not m:
        return False
    toks = _AMBIENT_TOKEN_RE.findall(m.group("tail").replace("\u2019", "'").lower())
    return all(t in _DEFERRED_TAIL_TOKENS for t in toks)

# "commit"/"push" specifically. Their presence suppresses the generic
# deictic check below: "commit it", "push it once the check passes", "commit
# these too once the suite is clean" read as ambiguous in isolation, but
# real traffic showed these are routine shorthand for "the currently
# staged/discussed changes" — not a reference that needs conversation
# history the way "what's left" or "merge it when tests pass" does.
# Deliberately narrower than the full operational-verb set: "merge"/
# "deploy"/"redeploy" are NOT here, because their bare-pronoun form ("merge
# it") is exactly the ambient shape ``_COORDINATE_BARE_OP_PRONOUN_RE`` above
# is meant to catch, and it is checked unconditionally before this branch.
_COORDINATE_OP_VERB_RE = re.compile(r"\b(?:commit|push)\b", re.IGNORECASE)

# States a real, self-sufficient task ("write the plan doc", "explain the
# tradeoffs") — used only to decide whether a continuation opener's
# remainder is a real task or still just filler.
#
# 2026-09-28 real-traffic follow-up: this list was missing some ordinary
# operational verbs, so an opener + real instruction using one of them
# ("push and create a release", "then start §5") fell through to the
# thin-remainder branch and was swept into coordinate — a precision
# regression, not a recall gain. Added "release" and "start" — the two
# verbs actually seen doing this on the tune half.
#
# A broader first pass also added ~30 more operational verbs (use, resolve,
# fix, run, deploy, ...), reasoning by analogy rather than evidence. Scored
# against the (disjoint) holdout half, it COST 3 points of recall: real
# continuation prompts that name a session-local verb-shaped word — "let's
# resolve 45" (a bare task number, not a resolved reference), "continue
# with the next slice and use agenticgraphs with llm-router" (the real ask
# is "continue with the next slice"; "use agenticgraphs" is incidental) —
# were reclassified as real tasks and dropped out of coordinate. Reverted
# to only the two verbs the tune half actually required; "check", "run",
# and "continue" are deliberately still excluded ("check again" is an
# ambient recheck handled by ``_COORDINATE_AMBIENT_RE``; "run" collides
# with "re-run", a real continuation shape, since ``\brun\b`` also matches
# inside it with no word boundary to stop it; "continue" IS the
# continuation signal, not a real task).
#
# The negative lookbehinds guard the pre-existing "list"/"draft"/"design"/
# "score" words, which are also ordinary nouns: "what's THE SCORE" was a
# real miss (tune half, 2026-09-28) because "score" matched as a verb.
# Requiring the match NOT be immediately preceded by a determiner rules out
# the noun reading without dropping the words entirely.
_COORDINATE_IMPERATIVE_OBJECT_RE = re.compile(
    r"(?<!\bthe\s)(?<!\ba\s)(?<!\ban\s)(?<!\bthis\s)(?<!\bthat\s)"
    r"(?<!\bmy\s)(?<!\byour\s)(?<!\bour\s)(?<!\bits\s)"
    r"\b(?:write|create|build|implement|generate|summar\w+|translate|"
    r"classify|explain|compare|analy[sz]e|calculate|compute|convert|extract|"
    r"list|rewrite|draft|design|recommend|evaluate|rank|score|solve|prove|"
    r"release|start)\b",
    re.IGNORECASE,
)


# F69: short acknowledgement / confirmation prompts that report an owner action
# ("ok", "done", "yeah I reconnected the mcp", "copied the hooks", "yes, go ahead",
# "thanks"). The next step after one of these is always local work, never a routable
# Q&A, so they must not context-inherit a Q&A class (observed 2026-10-18: "Yeah, I
# reconnected the mcp" inherited analyze/moderate and held Bash, violation 1/4).
_ACK_WORD = (r"(?:ok(?:ay)?|yeah|yep|yup|yes|sure|done|thanks?(?:\s+you)?|thx|great|"
             r"cool|nice|perfect|alright|got\s+it|right|good|sounds\s+good|looks\s+good)")
_ACK_ONLY_RE = re.compile(
    rf"^(?:{_ACK_WORD}|go\s+ahead|do\s+it|proceed|please\s+do|that\s+works)"
    rf"(?:[\s,.!;-]+(?:{_ACK_WORD}|go\s+ahead|do\s+it|proceed|please\s+do|that\s+works))*"
    r"[\s.!]*$",
    re.IGNORECASE,
)
_ACK_LEAD_RE = re.compile(rf"^(?:{_ACK_WORD}[\s,.!;-]+)+", re.IGNORECASE)
_ACK_REPORT_RE = re.compile(
    r"^(?:(?:i|we)(?:'ve|\s+have|\s+just|\s+already)?\s+"
    r"(?:\w+ed|ran|did|made|got|sent|set|put|built|wrote|took|pasted|restarted)"
    r"|\w+ed)\b",
    re.IGNORECASE,
)
_ACK_NEW_REQUEST_RE = re.compile(
    r"\b(?:why|what|how|when|where|which|who|now|then|next|also|please|can you|could you|would you|will you|and (?:then )?\w+e)\b",
    re.IGNORECASE,
)
# A report followed by a second clause or a request verb is "report, then ask"
# ("I fixed it, write the tests"): it must keep routing (review of #591, round 1).
_ACK_SECOND_CLAUSE_RE = re.compile(
    r"[,;\u2014]|\s-+\s|\s(?:so|and|then|but|while|because)\s", re.IGNORECASE)
_ACK_REQUEST_VERB_RE = re.compile(
    r"\b(?:write|fix|find|add|review|refactor|rewrite|summari[sz]e|explain|check|run|"
    r"update|make|create|implement|debug|translate|test|ship|migrate|deploy|show|tell|"
    r"list|build|generate|remove|delete|merge|push|commit|open|read|look|help|draft|"
    r"design|plan|document|optimi[sz]e|convert|split|outline|prepare)\b",
    re.IGNORECASE,
)
# The verb list cannot be complete, so the report path is shape-bound too: the
# report must be the whole prompt. A sentence break with more text after it
# ("I merged it: draft the notes", "I updated the schema. Design the plan") or a
# report longer than a short object is "report, then ask" (#591 review round 2).
_ACK_CLAUSE_BREAK_RE = re.compile(r"[:.!]\s+\S|\n")
# The whole report, as an allow-list (#591 review round 3: "I merged it triage
# bugs" passed the start-anchored _ACK_REPORT_RE): a past-tense owner action, then
# at most one short object and one short place, then the end. Anything after that
# is a request. A false reject only costs a routing check; a false accept skips one.
_ACK_TOKEN = r"[\w./:@+~-]+"
_ACK_REPORT_WHOLE_RE = re.compile(
    r"^(?:(?:i|we)(?:'ve|\s+have|\s+just|\s+already)?\s+)?"
    r"(?!\w*(?:eed|mbed)\b|need|want)"  # "embed it", "speed it": imperatives, not reports
    # F75: failure-status fragments ("Failed in CI", "Crashed on prod") carry an implicit
    # "please debug"; shed/shred are base-form imperatives that end in -ed.
    r"(?!(?:fail|crash|error|hang|stall|block|expir|die)\w*\b|shr?ed\b)"
    r"(?:\w+ed|ran|did|made|got|sent|set|put|built|wrote|took|pasted|restarted)"
    r"(?:\s+(?:it|them|this|that|everything|all|"
    rf"(?:the|my|our|your|a|an|those|these)\s+{_ACK_TOKEN}|"
    r"[\w/:@+-]*[./\d_][\w./:@+-]*))?"
    # the place is a determiner + word, a path/ref token, or a known place; never a
    # bare word ("I merged it to brainstorm" is a request)
    r"(?:\s+(?:in|on|to|into|from|for|at|with|via)\s+(?:(?:the|my|our|a|an)\s+[\w./:@+~-]+|"
    r"[\w/:@+~-]*[./\d_~][\w./:@+~-]*|main|master|prod|production|staging|origin|ci|"
    r"github|clipboard|terminal|chrome|mcp))?"
    r"(?:\s+(?:again|already|now|too|locally))?"
    r"[\s.!]*$",
    re.IGNORECASE,
)
_ACK_REPORT_MAX_WORDS = 6
_ACK_MAX_WORDS = 10

# F69: a prompt that is just a pasted shell command ("llm-router summary`", with or
# without a stray backtick) is operational: the next step is running it locally.
_CMD_EXECUTABLES = frozenset({
    "llm-router", "git", "gh", "uv", "uvx", "pytest", "python", "python3", "pip", "ls",
    "cat", "npm", "npx", "pnpm", "yarn", "node", "make", "docker", "kubectl", "brew",
    "cd", "grep", "rg", "find", "sed", "head", "tail", "curl", "launchctl", "ruff",
    "mypy", "cargo", "go", "codex", "claude", "sudo", "export", "echo", "tmux", "ssh",
})
# F82: local process/file commands accepted only behind a pasted shell escape ("!"), where
# the owner's intent to run it locally is explicit; bare "kill 1" / "touch x" keep routing.
_CMD_BANG_EXECUTABLES = frozenset({
    "kill", "pkill", "killall", "ps", "lsof", "pwd", "mkdir", "touch", "mv", "cp", "chmod",
    "wc", "diff", "tree", "du", "df", "whoami", "jq", "tar", "unzip",
})
_CMD_PROSE_WORDS_RE = re.compile(
    r"(?<![\w-])(?:why|what|how|when|where|which|who|is|are|was|were|does|do|did|the|a|an|my|"
    r"it|its|i|we|you|to|not|fails?|failed|please|can|could|should|would|will|"
    r"now|then|next|also|summari[sz]e|explain|write|fix|refactor|rewrite|translate|"
    r"implement|describe|tell)(?![\w-])",
    re.IGNORECASE,
)
# Publishing/mutating shared-state commands keep the older executable-coordination
# handling (directive + pending route so llm_act can run them; see
# tests/test_coordination_introspection_not_routed.py), so they are not claimed here.
_CMD_SHARED_STATE_RE = re.compile(
    r"(?<![\w-])(?:push|merge|deploy|release|commit|publish|tag|rebase|reset|"
    r"(?:--)?force|delete|destroy|upload|apply|rm)(?![\w-])", re.IGNORECASE)
_CMD_MAX_WORDS = 12
# F83/F89: a pipe (or &&, ;) into a shell/interpreter runs arbitrary downloaded text
# ("curl x | sh"), so it is never command-shaped, bare or behind "!" (command-shaped
# exempts the whole turn). F89: wrapper commands (sudo -E bash, doas sh, busybox sh) and a
# later `&&` / `;` segment ("curl -o f x && bash f") are covered the same way.
_CMD_SEGMENT_SPLIT_RE = re.compile(r"\|\|?|&&?|;")
_CMD_SHELL_NAME_RE = re.compile(
    r"(?:(?:ba|z|k|da|fi|c|tc|a)?sh|python[\d.]*|perl|ruby|node|php|eval|source|xargs|env|exec)",
    re.IGNORECASE)
_CMD_WRAPPERS = frozenset((
    "sudo doas busybox command nohup time nice setsid stdbuf timeout su chroot "
    "ionice systemd-run flock runuser pkexec unshare nsenter").split())


def _cmd_pipes_into_shell(t: str) -> bool:
    for i, seg in enumerate(_CMD_SEGMENT_SPLIT_RE.split(t)):
        toks = seg.split()
        if not toks:
            continue
        base = [x.rsplit("/", 1)[-1] for x in toks]
        # a wrapper makes every later token a candidate ("sudo -u root sh"); otherwise
        # only the segment's own command word can be a shell, and the leading segment
        # is the command being pasted, so only later segments count
        wrapped = base[0] in _CMD_WRAPPERS
        if (i > 0 or wrapped) and any(
                _CMD_SHELL_NAME_RE.fullmatch(x) for x in (base if wrapped else base[:1])):
            return True
    return False


# F71: the "ambient" continuation paths in ``_is_coordination_task`` (an ack-style
# opener, or a bare deictic with no anchor) used to be deny-lists: "starts with ok/
# done/..., remainder has no real-task verb" or "contains it/that, no commit/push".
# They swallowed real work ("ok add a docstring to foo", "done, review the diff",
# "Set it to prod", "ran pytest, 3 failures, fix them") because no verb list is
# complete. Like F69's report path they are now whole-prompt allow-lists: EVERY token
# must come from a closed vocabulary of function words / acknowledgement fillers /
# continuation words, so any content verb or noun falls through to normal
# classification. A false reject costs a routing check; a false accept skips one.
_AMBIENT_BASE_TOKENS = frozenset((
    "a an the this that these those it its it's them there they their you your our we us "
    "i me my is are was were be been am do does did done doesn't don't didn't weren't "
    "wasn't isn't aren't can could should would will may might just still also again "
    "too now then so and or but not no yes yep yeah yup ok okay sure please thanks thank "
    "thx great cool nice perfect alright good right go going continue proceed ahead keep "
    "on with to of for in at as if when what what's whats why how which who where next "
    "first second third last one two three rest same other others more another all both "
    "any every each only up out off over back about from by get started skip "
    "sounds looks got stop wait hold let let's lets cont carry left else anything "
    "something lot much very many").split())
# Words that are also imperative verbs / nouns ("list it", "check it", "report the
# bug") are allowed only right after the word that makes them a noun or a question
# ("the list", "can you check on it"), never in imperative position.
_AMBIENT_AFTER_DET = frozenset("the this that these those your our my".split())
_AMBIENT_NOUNS = frozenset("list score status".split())
_AMBIENT_DEICTIC_NOUNS = _AMBIENT_NOUNS | frozenset((
    "plan audit report presentation demo result results finding findings draft drafts "
    "recommendation recommendations").split())
# "continue the plan", "carry on with the work": the opener's remainder may also name the
# session's own plan/work/queue (live 2026-10-18: "continue the plan" was query/simple).
_AMBIENT_CONTINUE_NOUNS = _AMBIENT_NOUNS | frozenset("plan work queue backlog".split())
_AMBIENT_AFTER_MODAL = {"check": frozenset(("you", "to"))}
# "use this plan and get started": "use" only when a determiner follows ("use it" is not).
_AMBIENT_BEFORE_DET = {"use": _AMBIENT_AFTER_DET}
# The bare-deictic path also takes a few status verbs ("why is it failing again?").
_AMBIENT_DEICTIC_TOKENS = _AMBIENT_BASE_TOKENS | frozenset((
    "fixed failing failed fail fails used work works working worked happens happen "
    "happened image").split())
_AMBIENT_IMAGE_MARKER_RE = re.compile(r"\[image\s*#?\d+\]", re.IGNORECASE)
_AMBIENT_TOKEN_RE = re.compile(r"[\w'\u2019-]+")


def _ambient_tokens_within(text: str, vocab: frozenset,
                           nouns: frozenset = _AMBIENT_NOUNS) -> bool:
    """True when every word of ``text`` is in ``vocab`` or is a noun right after a
    determiner / a modal-led verb (see above). Empty text is True: a bare opener
    ("ok") is a pure acknowledgement."""
    cleaned = _AMBIENT_IMAGE_MARKER_RE.sub(" ", text).replace("\u2019", "'").lower()
    prev = ""
    toks = _AMBIENT_TOKEN_RE.findall(cleaned)
    for i, tok in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        ok = (tok in vocab
              or (tok in _AMBIENT_BEFORE_DET and nxt in _AMBIENT_BEFORE_DET[tok])
              or (tok in nouns and prev in _AMBIENT_AFTER_DET)
              or (tok in _AMBIENT_AFTER_MODAL and prev in _AMBIENT_AFTER_MODAL[tok]))
        if not ok:
            return False
        prev = tok
    return True


# F83: allow-list for the text BEFORE a mid-sentence "keep going": only a deferred
# merge/push/deploy-style op on an unnamed or numbered target ("merge it when green and",
# "merge 89 when green and", "don't wait between tasks, just"). Anything else
# ("fix the bug and keep going") is a request and routes.
_CONTINUE_PREFIX_TOKENS = _AMBIENT_BASE_TOKENS | frozenset((
    "merge push deploy release ship land tag when once if green checks ci pass passes "
    "passing ready clean finished complete between tasks task wait don't dont "
    "keep going").split())
_CONTINUE_PREFIX_NOUNS = frozenset("pr prs branch branches checks".split())


def _continue_prefix_ok(prefix: str) -> bool:
    cleaned = re.sub(r"(?<![\w#])#?\d+\b", " ", prefix)
    return _ambient_tokens_within(cleaned, _CONTINUE_PREFIX_TOKENS, _CONTINUE_PREFIX_NOUNS)


# F75: _COORDINATE_STATUS_RE matches ANYWHERE, so "ok thanks, what's next? add tests"
# was claimed on "what's next" although the second clause is a request. When the prompt
# has more than one clause, EVERY clause must itself be a status shape or pure
# filler/continuation; one request clause sends the whole prompt to normal routing.
_STATUS_CLAUSE_SPLIT_RE = re.compile(r"[?.!;:,\u2014\n]+|\s-+\s")
# F78: punctuation was the only clause boundary, so the unpunctuated "what's next add
# tests" / "what's next fix it" / "what's next and fix bug in parser" were claimed.
# A BARE status phrase (the match names no subject of its own) must now be the whole
# clause: everything around it comes from the base filler vocabulary. Subject-bearing
# shapes ("status of X", "did you push X", "is X done") keep their old behaviour
# (their free-text subject cannot be allow-listed); one request clause still routes.
_STATUS_BARE_RE = re.compile(
    r"what(?:'s|\s+is|\s+are|\s+has|s)?\s+(?:left|next|missing|remain\w*|"
    r"the\s+status|the\s+current\s+state)"
    r"|(?:anything|something|what|how\s+much|how\s+many)\s+(?:else\s+|more\s+)?"
    r"(?:is\s+|do\s+we\s+|we\s+)?(?:have\s+)?(?:left|remain\w*|missing|to\s+(?:do|cover|go))"
    r"|next\s+steps?|current\s+state|the\s+status|so\s+far|until\s+now|till\s+now"
    r"|where\s+(?:we|things)\s+at",
    re.IGNORECASE,
)
_STATUS_FILLER_TOKENS = _AMBIENT_BASE_TOKENS | frozenset("here yet today currently".split())
# "what's left before we can ship?" (real-traffic pin in test_coordination_fastpath.py)
_STATUS_BEFORE_SHIP_RE = re.compile(
    r"\bbefore\s+(?:we|i)\s+(?:can\s+)?(?:ship|release|merge|deploy|launch|finish)"
    r"(?:\s+(?:it|this))?\b", re.IGNORECASE)
_STATUS_SUBJECT_TAIL_RE = re.compile(r"\s+(?:of|on)\b", re.IGNORECASE)


# F83: subject-bearing status shapes ("status of X", "did you push X", "you already ...")
# have a free-text subject that cannot be allow-listed, but a request must not hide in it:
# at most one determiner-led noun phrase ("did you push the fix the tests" has two), no
# request verb after the subject's first word ("status of X add tests").
_STATUS_SUBJECT_OPEN_RE = re.compile(
    r"(?:did|have|has)\s+(?:you|we)\b|you\s+(?:already|just|earlier|previously|forgot|missed)\b"
    r"|status\s+(?:of|on)\b", re.IGNORECASE)
_STATUS_DONE_SHAPE_RE = re.compile(r"(?:is|was|did)\b", re.IGNORECASE)
_STATUS_SUBJECT_DETS = frozenset("the this that these those a an my our your its their".split())
_STATUS_REQUEST_VERBS = frozenset((
    "add fix write create make implement update remove delete rename refactor rewrite "
    "review generate install document explain summarize summarise draft change patch "
    "revert investigate debug resolve rebase bump migrate "
    "please try").split())


def _status_subject_ok(tail: str, skip: int = 1) -> bool:
    toks = _AMBIENT_TOKEN_RE.findall(tail.replace("\u2019", "'").lower())
    if sum(1 for t in toks if t in _STATUS_SUBJECT_DETS) > 1:
        return False
    # "pending review" / "awaiting review" name the state, they do not request one
    return not any(t in _STATUS_REQUEST_VERBS
                   and not (i and toks[i - 1] in ("pending", "awaiting", "for", "code"))
                   for i, t in enumerate(toks) if i >= skip)


# F89: "status of/on X" is an allow-list, not a verb deny-list: no verb list is complete
# ("status of X push it", "...ship it", "...commit"). After "of/on" the subject is ONE
# determiner-led noun phrase of 1-3 words ("the deploy run"), or ONE bare word optionally
# followed by a number ("X", "PR 89"); only a closing politeness/time token may follow, and
# no object pronoun ("push it"), second determiner, or action verb ending a multi-word
# phrase ("the build ship"; a pin: "status on the loop guard PR" is 3 words and stays).
# Anything longer or odder is a false reject (one routing check); "status of the tests" stays coordination.
_STATUS_CLOSING_TOKENS = frozenset("please pls thanks thx thank you yet now today currently".split())
_STATUS_OBJECT_PRONOUNS = frozenset("it them they him her me us".split())
_STATUS_ACTION_ENDINGS = frozenset((
    "push deploy merge ship commit release publish optimize optimise handle do check test "
    "build launch start stop restart kill rerun retry rebuild redeploy").split())
_STATUS_OF_TAIL_RE = re.compile(r"status(?:\s+(?:of|on))?$", re.IGNORECASE)


def _status_of_subject_ok(tail: str) -> bool:
    toks = _AMBIENT_TOKEN_RE.findall(tail.replace("\u2019", "'").lower())
    if toks and toks[0] in ("of", "on"):
        toks = toks[1:]
    while toks and toks[-1] in _STATUS_CLOSING_TOKENS:
        toks.pop()
    if not toks:
        return True
    if toks[0] in _STATUS_SUBJECT_DETS:
        body, shape = toks[1:], 1 <= len(toks) - 1 <= 3
    else:
        body, shape = toks, len(toks) == 1 or (len(toks) == 2 and toks[1].isdigit())
    if len(body) > 1 and body[-1] in _STATUS_ACTION_ENDINGS:
        return False
    return (shape and not any(t in _STATUS_SUBJECT_DETS or t in _STATUS_OBJECT_PRONOUNS
                              for t in body)
            and _status_subject_ok(" ".join(toks)))


def _status_clause_ok(seg: str) -> bool:
    ms = list(_COORDINATE_STATUS_RE.finditer(seg))
    if not ms:
        return _ambient_tokens_within(seg, _AMBIENT_BASE_TOKENS)
    rest, last = [], 0
    for m in ms:
        if _STATUS_SUBJECT_OPEN_RE.match(m.group(0)) or _STATUS_SUBJECT_TAIL_RE.match(seg, m.end()):
            if _STATUS_OF_TAIL_RE.search(m.group(0)):
                return _status_of_subject_ok(seg[m.end():])
            return _status_subject_ok(seg[m.end():])
        if _STATUS_DONE_SHAPE_RE.match(m.group(0)):
            # F83: "is it done now fix the bug": a complete status shape, tail must be filler
            return _ambient_tokens_within(seg[ms[-1].end():], _STATUS_FILLER_TOKENS)
        if not _STATUS_BARE_RE.fullmatch(m.group(0)):
            return _status_subject_ok(seg[m.start():], skip=0)
        rest.append(seg[last:m.start()])
        last = m.end()
    rest.append(seg[last:])
    tail = _STATUS_BEFORE_SHIP_RE.sub(" ", " ".join(rest))
    return _ambient_tokens_within(tail, _STATUS_FILLER_TOKENS)


def _status_segments_ok(stripped: str) -> bool:
    segs = [x.strip() for x in _STATUS_CLAUSE_SPLIT_RE.split(stripped) if x.strip()]
    return all(_status_clause_ok(x) for x in segs)


# F74: a prompt that is ONLY a URL into the user's own repo/CI means "look at this
# here" (live 2026-10-18: a bare Actions job URL was routed research/moderate and
# held a read-only `gh run view`). "Own" = owner/repo equals one of the current
# checkout's git remotes, read from .git/config (no network, no subprocess). Any
# other word in the prompt, or a third-party URL, keeps normal routing.
_OWN_URL_RE = re.compile(
    r"^[<`(\[]?https?://(?:www\.)?github\.com/(?P<o>[\w.-]+)/(?P<r>[\w.-]+)"
    r"/(?:actions|pull|pulls|issues|commit|commits|tree|blob)(?:/[^\s<>`)\]]*)?[>`)\]]?[.,]?$",
    re.IGNORECASE,
)
_REMOTE_URL_RE = re.compile(
    # [ \t]* not \s*: \s also eats newlines, which made a blank-line config quadratic (rv-601)
    r"^[ \t]*url[ \t]*=[ \t]*\S*github\.com[:/](?P<o>[\w.-]+)/(?P<r>[\w.-]+?)(?:\.git)?/?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_OWN_REMOTES_CACHE: dict = {}


def _own_repo_remotes(cwd: str) -> frozenset:
    """{(owner, repo)} lower-cased, from the git config of ``cwd``'s checkout."""
    if cwd in _OWN_REMOTES_CACHE:
        return _OWN_REMOTES_CACHE[cwd]
    found: set = set()
    try:
        d = os.path.abspath(cwd)
        for _ in range(12):
            g = os.path.join(d, ".git")
            if os.path.isdir(g):
                break
            if os.path.isfile(g):  # linked worktree: "gitdir: <common>/worktrees/<n>"
                with open(g, encoding="utf-8", errors="replace") as fh:
                    line = fh.read().strip()
                if line.startswith("gitdir:"):
                    gd = line[7:].strip()
                    if not os.path.isabs(gd):
                        gd = os.path.join(d, gd)
                    cd = os.path.join(gd, "commondir")
                    if os.path.isfile(cd):
                        with open(cd, encoding="utf-8", errors="replace") as fh:
                            gd = os.path.join(gd, fh.read().strip())
                    g = os.path.normpath(gd)
                    break
            parent = os.path.dirname(d)
            if parent == d:
                g = ""
                break
            d = parent
        else:
            g = ""
        cfg = os.path.join(g, "config") if g else ""
        if cfg and os.path.isfile(cfg):
            with open(cfg, encoding="utf-8", errors="replace") as fh:
                for m in _REMOTE_URL_RE.finditer(fh.read(65536)):
                    found.add((m.group("o").lower(), m.group("r").lower()))
    except OSError:
        pass  # unreadable git config: no remotes known, URL keeps normal routing
    _OWN_REMOTES_CACHE[cwd] = frozenset(found)
    return _OWN_REMOTES_CACHE[cwd]


def _is_own_repo_url(stripped: str) -> bool:
    if "github.com" not in stripped.lower() or len(stripped) > 300 or any(c.isspace() for c in stripped):
        return False
    m = _OWN_URL_RE.match(stripped)
    if not m:
        return False
    repo = m.group("r")
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    own = (m.group("o").lower(), repo.lower())
    dirs = [os.getcwd()]
    pd = os.environ.get("CLAUDE_PROJECT_DIR")
    if pd:
        dirs.append(pd)
    return any(own in _own_repo_remotes(d) for d in dirs)


def _is_command_shaped(prompt: str) -> bool:
    """True when the whole prompt is one shell-command line: first token is a
    known executable (or a ./ ~/ / path), optional ``$ `` prefix, optional wrapping
    or stray backticks, and no prose words. A real question that mentions a
    command ("why does git rebase fail?") never matches: '?' or a prose word rejects."""
    t = prompt.strip().strip("`").strip()
    bang = False
    if t.startswith("$ "):
        t = t[2:].lstrip()
    elif t.startswith("!"):
        # F82: a pasted shell escape (" ! kill 65369", "!git status") arrives as text
        t = t[1:].lstrip()
        bang = True
    if not t or "?" in t or "\n" in t or len(t.split()) > _CMD_MAX_WORDS:
        return False
    if _cmd_pipes_into_shell(t):
        return False
    first = t.split()[0]
    if (first not in _CMD_EXECUTABLES and not (bang and first in _CMD_BANG_EXECUTABLES)
            and not first.startswith(("./", "~/", "/"))):
        return False
    return not (_CMD_PROSE_WORDS_RE.search(t) or _CMD_SHARED_STATE_RE.search(t))


def _is_acknowledgement(prompt: str) -> bool:
    """True for a short, non-question acknowledgement or past-tense owner-action
    report. Genuine follow-up questions ("why?", "and the tests?") never match:
    '?' rejects them, and a report must open with a past-tense verb."""
    stripped = prompt.strip()
    if not stripped or "?" in stripped or len(stripped.split()) > _ACK_MAX_WORDS:
        return False
    if _ACK_ONLY_RE.match(stripped):
        return True
    rest = _ACK_LEAD_RE.sub("", stripped, count=1).strip()
    if (not rest or len(rest.split()) > _ACK_REPORT_MAX_WORDS
            or _ACK_CLAUSE_BREAK_RE.search(rest) or _ACK_NEW_REQUEST_RE.search(rest)
            or _ACK_SECOND_CLAUSE_RE.search(rest) or _ACK_REQUEST_VERB_RE.search(rest)):
        return False
    return bool(_ACK_REPORT_RE.match(rest) and _ACK_REPORT_WHOLE_RE.match(rest))


def _is_coordination_task(prompt: str) -> bool:
    """Return True when the prompt needs Claude's own session/local state
    rather than a stateless routed model — multi-agent orchestration, or one
    of the session-state / recent-history / continuation / cross-system /
    ambient-status shapes documented above.

    The original verb+target pairing requires BOTH signals so that "spawn a
    background process" (code) and "what's a subagent?" (query) still route
    normally. The newer shapes are each independently sufficient — they were
    added because the golden probe showed the verb+target pair alone misses
    the large majority of real "stay on Claude" prompts.
    """
    if _COORDINATE_VERBS.search(prompt) and _COORDINATE_TARGETS.search(prompt):
        return True
    if _COORDINATE_SESSION_RE.search(prompt):
        return True
    if _COORDINATE_HISTORY_RE.search(prompt):
        return True
    if _COORDINATE_SAME_THING_RE.search(prompt) and _COORDINATE_REMAINDER_RE.search(prompt):
        return True
    if _COORDINATE_CROSS_SYSTEM_RE.search(prompt):
        return True
    if _COORDINATE_MULTISTEP_RE.match(prompt.strip()):
        return True
    if _is_deferred_op(prompt):
        return True
    stripped = prompt.strip()
    words = stripped.split()
    if _is_own_repo_url(stripped):
        return True
    if len(words) <= 6 and _COORDINATE_AMBIENT_RE.match(stripped):
        return True
    if _is_acknowledgement(stripped) or _is_command_shaped(stripped):
        return True

    # Real-traffic shapes (see the block comment above _COORDINATE_STATUS_RE):
    # gated to <=12 words, matching what they were measured on. Excludes
    # introspection-shaped prompts ("what did I route this session") —
    # _COORDINATE_STATUS_RE's "did/do/have/has (you/we/i)" sub-pattern
    # (ported from triage.py, tuned on real traffic where that shape is
    # almost always a session-status question) also matches local-routing-
    # state questions, which must stay on the introspection fast-path
    # instead (checked later in classify_prompt, but this function is
    # called standalone by tests too, so the exclusion lives here).
    if len(words) <= 12 and not _is_introspection_task(stripped):
        ec = _COORDINATE_EXPLICIT_CONTINUE_RE.search(stripped)
        # F78: what FOLLOWS the phrase must be filler too: "keep going and fix the lint
        # errors" / "carry on with the plan but rename the module" are work requests.
        # F83: and what PRECEDES it: "fix the bug and keep going" is a work request.
        if (ec and _continue_prefix_ok(stripped[:ec.start()])
                and _ambient_tokens_within(stripped[ec.end():], _AMBIENT_BASE_TOKENS,
                                           _AMBIENT_CONTINUE_NOUNS)):
            return True
        if _COORDINATE_STATUS_RE.search(stripped) and _status_segments_ok(stripped):
            return True
        opener = _COORDINATE_CONTINUATION_OPENER_RE.match(stripped)
        if opener:
            # F71: whole-remainder allow-list, not "no real-task verb found".
            # D-222 (F83): "Proceed with the plan" is coordination like "continue the
            # plan" (F71 had pinned it as a request), so every opener may name the
            # plan/work/queue/backlog.
            if _ambient_tokens_within(stripped[opener.end():], _AMBIENT_BASE_TOKENS,
                                      _AMBIENT_CONTINUE_NOUNS):
                return True
        elif (not _COORDINATE_OP_VERB_RE.search(stripped)
                and not _COORDINATE_CONCRETE_ANCHOR_RE.search(stripped)
                and (_COORDINATE_DEICTIC_RE.search(stripped)
                     or _COORDINATE_DEMONSTRATIVE_BARE_RE.search(stripped))
                and _ambient_tokens_within(stripped, _AMBIENT_DEICTIC_TOKENS,
                                       _AMBIENT_DEICTIC_NOUNS)):
            return True
    return False


# ── Benchmark prompt fast-paths (Plan 07 Phase 3 C) ───────────────────────────
#
# Templated benchmark prompts (RouterArena, MMLU, HELM, etc.) have stable
# prefixes. Pattern-matching them is O(constant) and free — skips the LLM
# classifier chain entirely. The fast-path emits the same classification
# dict shape as other fast-paths plus a `subject` field for forward-
# compatibility with the Phase 3 B classifier output.
#
# Each entry is a (compiled regex, classification dict) pair. The regex is
# anchored at start-of-string (case-sensitive) — templated prompts use
# consistent casing; lowercase variants are likely user-written and should
# fall through to the heuristic / Ollama classifier.

_BENCHMARK_PREFIXES: list[tuple[re.Pattern, dict]] = [
    (re.compile(r"^Generate an executable Python function"),
     {"task_type": "code", "subject": "code",
      "complexity": "moderate", "method": "benchmark-fp"}),

    (re.compile(r"^Please read the following context and answer the question"),
     {"task_type": "query", "subject": "narrative",
      "complexity": "moderate", "method": "benchmark-fp"}),

    (re.compile(r"^Please read the following multiple-choice questions"),
     {"task_type": "query", "subject": "general",
      "complexity": "moderate", "method": "benchmark-fp"}),

    (re.compile(r"^Translate the following sentence"),
     {"task_type": "generate", "subject": "general",
      "complexity": "simple", "method": "benchmark-fp"}),

    (re.compile(r"^Read the following passage and answer the question by choosing"),
     {"task_type": "query", "subject": "cloze",
      "complexity": "moderate", "method": "benchmark-fp"}),

    (re.compile(r'^Consider the word "'),
     {"task_type": "query", "subject": "cloze",
      "complexity": "simple", "method": "benchmark-fp"}),

    (re.compile(r"^You are given a question about chess moves"),
     {"task_type": "analyze", "subject": "reasoning",
      "complexity": "moderate", "method": "benchmark-fp"}),
]


def benchmark_fast_path(prompt: str) -> dict | None:
    """Return a classification dict if the prompt matches a known benchmark
    template, else None.

    Strips leading whitespace before matching so prompts with embedded
    newlines / indentation still trigger. The patterns are case-sensitive
    on purpose — templated harnesses use consistent casing, and lowercase
    matches are likely user-written prose.
    """
    if not prompt:
        return None
    stripped = prompt.lstrip()
    if not stripped:
        return None
    for pattern, classification in _BENCHMARK_PREFIXES:
        if pattern.match(stripped):
            # Return a copy so callers can mutate without poisoning the table.
            return dict(classification)
    return None


#
# Criteria: must have BOTH a build verb AND a build object to avoid false positives.
# "implement" alone might be "how do I implement X?" → still route to query.
# "implement the budget oracle in budget.py" → clearly a coding task → don't route.

_BUILD_VERBS = re.compile(
    r"\b(implement|build|write|create|add|fix|refactor|update|modify|edit|scaffold|"
    r"migrate|port|integrate|wire|connect|code|develop|finish|complete|continue "
    r"implement|phase \d|start phase|begin phase)\b",
    re.IGNORECASE,
)
_BUILD_OBJECTS = re.compile(
    r"\b(function|class|module|file|test|hook|endpoint|migration|script|"
    r"the code|\.py\b|\.ts\b|\.go\b|budget\.py|discover\.py|scorer\.py|"
    r"chain_builder\.py|router\.py|types\.py|config\.py|phase \d|"
    r"todo list|task list|checklist)\b|"
    r"\b(in (?:src|tests|hooks|the)[\s/])",
    re.IGNORECASE,
)


def _is_build_task(prompt: str) -> bool:
    """Return True when the prompt clearly asks for code implementation work.

    Requires both a build verb AND a build object — prevents false positives
    like "how do I implement X?" which still routes to llm_query.
    """
    return bool(_BUILD_VERBS.search(prompt)) and bool(_BUILD_OBJECTS.search(prompt))


# ── Session Type Tracking ─────────────────────────────────────────────────────
# Written to ~/.llm-router/session_{id}.json when Claude's first tool call in
# a session is a file edit (Edit/Write/MultiEdit). Once a session is marked
# "coding", enforce-route.py skips all enforcement for the rest of the session.

def _session_type_path(session_id: str) -> "Path":
    return _router_dir() / f"session_{_safe_sid(session_id)}.json"


def _write_json_atomic(path: Path, data: dict) -> None:
    """Write JSON to *path* via a same-directory temp file + atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp_path, path)
        # Secure the file (may contain routing analysis or session metadata)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def mark_session_coding(session_id: str) -> None:
    """Mark this session as a coding session to disable enforcement."""
    if not session_id:
        return
    try:
        _write_json_atomic(
            _session_type_path(session_id),
            {"session_type": "coding", "marked_at": time.time()},
        )
    except OSError:
        pass


# ── Signal Patterns ──────────────────────────────────────────────────────────

SIGNALS: dict[str, dict[str, re.Pattern]] = {
    "image": {
        "intent": re.compile(
            r"\b(?:generate (?:an? )?(?:image|picture|photo|illustration|graphic|logo|"
            r"icon|banner|thumbnail|avatar|mockup|diagram)|"
            r"create (?:an? )?(?:image|picture|illustration|logo|"
            r"icon|graphic|banner|thumbnail|avatar|mockup|diagram)|"
            r"draw (?:a |an |the |me )?|design (?:a |an )?(?:visual|poster|flyer|card|cover)|"
            r"make (?:a |an )?(?:image|picture|photo|illustration)|"
            r"render|visualize|sketch)\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:artwork|portrait|landscape|scenery|sunset|sunrise|mountain|ocean|forest|city|"
            r"pixel art|wallpaper|infographic|logo|mockup|brand(?:ing)?|"
            r"meme|sticker|sprite|texture|concept art|"
            r"photorealistic|cartoon|anime|watercolor|oil painting|abstract|"
            r"dall-?e|midjourney|stable diffusion|flux)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:in the style of|aesthetic|color palette|aspect ratio|"
            r"resolution|4k|hd|minimalist|flat design|artistic)\b",
            re.IGNORECASE,
        ),
    },
    "query": {
        "intent": re.compile(
            r"\b(?:what does|what(?:'s| is)|how does|explain (?:what|how)|"
            r"define|definition of|describe (?:what|how)|summarize how)\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:rest api|api|foreign key|database index(?:es)?|index(?:es)?|sql|"
            r"os\.path\.join|json|yaml|regex|http|oauth|jwt)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:quick|simple|brief|short|definition|overview|eli5)\b|\?$",
            re.IGNORECASE,
        ),
    },
    "research": {
        "intent": re.compile(
            r"\b(?:research|look up|look into|search for|find out|investigate|discover|"
            r"find (?:the |current |recent )?(?:latest|current|recent|newest|"
            r"best practices?|guidance|recommendations?)|"
            r"what(?:'s| is) (?:the )?(?:latest|newest|most recent|current)|"
            r"what happened|who (?:won|raised|acquired|launched|announced|released|founded|created)|"
            r"how (?:much|many) (?:did|has|have|does|were|are|is|was)|"
            r"market analysis|competitive analysis|benchmark|survey|report on|"
            r"check (?:the |if |whether ))\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:funding|fundraise|raised|investment|investor|valuation|ipo|"
            r"series [a-f]|seed round|venture capital|vc|startup|unicorn|"
            r"acquisition|merger|m&a|revenue|growth|market share|"
            r"industry|sector|economy|stock|earnings|quarterly|"
            r"news|announcement|launch|release|update|"
            r"trend|trending|viral|popular|emerging|"
            r"report|study|survey|statistics|data|ranking|ranked|"
            r"regulation|policy|law|legislation|bill|ruling|"
            r"election|political|geopolitical|conflict|"
            r"climate|weather|disaster|pandemic|outbreak|"
            r"sports|championship|tournament|olympics|"
            r"award|prize|winner|nominee|"
            r"company|companies|brand|corporation|firm|"
            r"ceo|founder|executive|leader|"
            r"price|pricing|cost|rate|fee|salary|compensation|"
            r"ai|artificial intelligence|machine learning|llm|gpt|"
            r"crypto|bitcoin|ethereum|blockchain|nft|"
            r"real estate|housing|mortgage|rent)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:top \d+|best \d+|worst \d+|biggest \d+|largest \d+|"
            r"latest|recent|this (?:week|month|year|quarter)|"
            r"in (?:january|february|march|april|may|june|july|august|"
            r"september|october|november|december)|"
            r"in 20\d{2}|today|yesterday|last (?:week|month|year)|"
            r"currently|right now|as of|breaking|"
            r"list of|ranked|ranking|leaderboard|comparison|"
            r"around the world|globally|worldwide)\b",
            re.IGNORECASE,
        ),
    },
    "code": {
        "intent": re.compile(
            r"\b(?:implement|refactor|write (?:a |the )?(?:function|class|module|api|"
            r"endpoint|script|program|test|hook|component|service)|"
            r"build (?:a |the )?(?:app|service|tool|cli|library|package|component|feature)|"
            r"scaffold|boilerplate|port .+ to|migrate|"
            # "fix the X" / "fix for the X" / "patch the X" — broad enough
            # to catch implementation prompts like "fix the auto-route
            # classifier" or "continue with the fix for the branch"
            # without requiring a trailing bug/error/issue noun. The
            # required determiner (the/this/a/for the/...) filters out
            # bare-noun usage like "the fix was hard" (no determiner
            # follows "fix").
            r"(?:fix|patch|repair|resolve)\s+"
            r"(?:the\s+|this\s+|a\s+|an\s+|for\s+the\s+|for\s+a\s+|for\s+an\s+|"
            r"my\s+|our\s+|these\s+|those\s+)\w+|"
            r"fix (?:the |this |a )?(?:\w+ ){0,4}(?:bug|error|issue|crash|failing test|exception)|"
            r"add (?:a |the )?(?:\w+ ){0,4}(?:feature|method|test|endpoint|route|handler|"
            r"middleware|support|integration|login|validation|form|field|button|column|"
            r"index|migration|config|option|flag|component|hook|logging|logger)|"
            # Deletion/removal of code artefacts — anchored to a code noun so it
            # doesn't catch "remove me from the mailing list".
            r"(?:remove|delete|drop|strip)\s+(?:the |this |these |all |any |unused |"
            r"deprecated |dead )?(?:\w+ ){0,3}(?:import|imports|logging|log|logger|call|"
            r"calls|function|method|dependency|dependencies|code|line|lines|file|test|"
            r"tests|endpoint|route|handler|variable|field|column|comment|comments)|"
            # "wire up the X button/handler/…", "hook up the …"
            r"(?:wire|hook)\s+up\s+(?:the |this |a )?(?:\w+ ){0,3}(?:button|handler|"
            r"endpoint|event|listener|callback|session|form|api|service|component|route)|"
            r"(?:rename|replace|extract|inline|move)\s+(?:the |this |a )?(?:\w+ ){0,3}"
            r"(?:function|method|class|variable|module|file|component|import|endpoint|handler)|"
            r"update (?:the |this )?(?:\w+ ){0,4}(?:code|logic|function|implementation|client|"
            r"api client|service|handler|middleware|endpoint)|"
            r"modify (?:the |this )|extend (?:the |this )|"
            # Relaxed so intervening adjectives are allowed ("optimize the slow
            # database query").
            r"(?:optimize|improve|speed up) (?:the |this )?(?:\w+ ){0,4}(?:code|query|"
            r"performance|function|latency|throughput|speed|render|load time)|"
            r"set up|configure|install|bootstrap|initialize|"
            # "design a distributed rate limiter" / "design the caching layer" —
            # architecting a concrete software component is code work, not
            # research (audit §2.6). Anchored to engineering nouns so it doesn't
            # catch "design a poster" (that stays image/generate).
            r"design (?:a |an |the )?(?:distributed |scalable |high[- ]performance |"
            r"fault[- ]tolerant |real[- ]time )?(?:system|service|api|schema|algorithm|"
            r"data structure|rate limiter|cache|caching layer|queue|scheduler|parser|"
            r"load balancer|module|component|microservice|pipeline|protocol|database)|"
            r"create (?:\w+ ){0,5}(?:function|class|module|component|hook|test|script|program|service|tool))\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:function|class|method|constructor|interface|enum|struct|"
            r"module|package|library|dependency|"
            r"endpoint|route|handler|middleware|controller|resolver|client|api client|"
            r"database|schema|migration|orm|"
            # Testing vocabulary — when a prompt is "build tests for X",
            # this is implementation work, not analysis work. The 5 QA
            # pillars and the bench harness corpus both trigger here.
            r"tests?|spec|coverage|assertion|mock|fixture|"
            r"qa|quality assurance|test suite|regression test|"
            r"unit test|integration test|functional test|e2e test|"
            r"non[- ]functional|integrity|usability|"
            r"algorithm|data structure|linked list|hash map|binary tree|"
            r"authentication|authorization|jwt|oauth|login|dashboard|"
            r"cache|queue|worker|cron|webhook|retry|rate limit(?:er|ing)?|429|response(?:s)?|"
            r"distributed system|load balancer|circuit breaker|connection pool|message broker|"
            r"dockerfile|ci/cd|pipeline|github actions|"
            r"linter|formatter|type checker|compiler|bundler)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:in (?:python|typescript|javascript|rust|go|java|kotlin|swift|c\+\+|ruby|php)|"
            r"using (?:react|vue|angular|express|django|flask|fastapi|spring|nextjs)|"
            r"with (?:tests|types|error handling|logging|documentation)|"
            r"async|sync|concurrent|parallel|recursive|iterative)\b",
            re.IGNORECASE,
        ),
    },
    "analyze": {
        "intent": re.compile(
            r"\b(?:analyze|evaluate|assess|review (?:the |this |my )|"
            r"critique|debug|diagnose|"
            r"explain why|root cause|investigate|audit|"
            r"compare (?:and contrast|\w[^.]{0,80}? (?:to|with|vs|versus)|\w[^.]{0,60}? and [^.]{0,60})|"
            r"pros and cons|trade-?offs?|advantages|disadvantages|"
            r"deep dive|what do you think|what(?:'s| is) (?:your |the )?(?:opinion|take|assessment)|"
            r"help me understand|break down|walk me through|"
            r"should (?:I|we)|which (?:is|should|would) (?:be )?(?:better|best|preferred)|"
            r"why (?:did|does|is|was|would|should)|"
            r"what went wrong|what caused|how to improve|"
            r"is (?:it |.{1,30} )?worth|does it make sense)\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:performance|bottleneck|latency|throughput|efficiency|"
            r"security|vulnerability|risk|threat|exposure|"
            r"architecture|system design|design pattern|approach|strategy|"
            r"cost-benefit|roi|impact|outcome|"
            r"quality|reliability|scalability|maintainability|"
            r"trade-?off|decision|choice|option|alternative|"
            r"root cause|failure|incident|outage|regression|"
            r"error|exception|stack trace|traceback|crash|panic|segfault|"
            r"metric|kpi|benchmark|baseline|target|queue|stream(?:s)?|broker|"
            r"replication|logical replication|cdc|background jobs|"
            r"code review|pull request|diff|changeset)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:step by step|in detail|thoroughly|comprehensively|"
            r"with examples|with evidence|with data|"
            r"strengths and weaknesses|swot|"
            r"short-term|long-term|immediate|strategic)\b",
            re.IGNORECASE,
        ),
    },
    "generate": {
        "intent": re.compile(
            r"\b(?:write (?:(?:me |us )?(?:a |an |the )?)?(?:blog|article|email|letter|story|poem|"
            r"tweet|post|description|pitch|proposal|speech|script|outline|copy|"
            r"hero section|faq(?: answers)?|headline|messaging|onboarding copy|"
            r"welcome modal copy|landing page copy|website copy|"
            r"summary|bio|resume|cover letter|announcement|press release|"
            r"newsletter|report|whitepaper|message|response|reply|comment|"
            r"review|testimonial|caption|title|headline|tagline|slogan|"
            r"prompt|template|checklist|guide|tutorial)|"
            r"draft (?:a |an |the |me )?|compose|brainstorm|come up with|"
            r"generate (?:a |an |some )?(?:text|content|copy|ideas|names|titles|"
            r"haiku|poems?|songs?|lyrics|jokes?|limericks?|sonnets?|verse|riddles?|"
            r"stor(?:y|ies)|slogans?|taglines?)|"
            # "write/compose a haiku|poem|song|…" creative-verse forms
            r"(?:write|compose) (?:me |us )?(?:a |an |the )?(?:haiku|poem|song|lyrics|"
            r"limerick|sonnet|verse|riddle|joke)|"
            r"rewrite|translate|paraphrase|rephrase|"
            r"edit (?:the |this )?(?:text|copy|content|writing)|"
            r"make (?:it |this )?(?:sound|more|less )|"
            r"summarize (?:this|the|a )|"
            r"create (?:a |an )?(?:list|outline|plan|agenda|schedule|copy|"
            r"hero section|faq(?: answers)?|headline|messaging|welcome modal copy|"
            r"landing page copy|website copy))\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:blog post|article|essay|email|newsletter|"
            r"marketing copy|ad copy|social media|content strategy|hero section|"
            r"welcome modal|onboarding copy|landing page|website copy|faq answers?|"
            r"pricing page|launch email|"
            r"creative writing|fiction|non-fiction|narrative|"
            r"haiku|poem|poetry|song|lyrics|sonnet|limerick|verse|"
            r"documentation|readme|changelog|release notes|"
            r"presentation|slide deck|pitch deck|"
            r"contract|agreement|terms of service|privacy policy|"
            r"recipe|itinerary|playlist|agenda)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:formal|informal|casual|professional|friendly|persuasive|"
            r"concise|verbose|detailed|brief|"
            r"bullet points|numbered list|markdown|html|"
            r"for (?:an? )?(?:audience|reader|customer|client|user)|"
            r"word count|characters|paragraphs|sections|tone|voice)\b",
            re.IGNORECASE,
        ),
    },
    "coordination": {
        # Intent: only words that are *strongly* coordination-signal in
        # isolation. Removed `continue`, `proceed`, `verify`, `check`,
        # `test`, `update`, `execute`, `run`, `build`, `compile`, `is`,
        # `are`, `does`, `please`, `thanks` — they fire false positives
        # on substantive prompts. The remaining set is git/deploy verbs
        # plus short single-token acknowledgements.
        "intent": re.compile(
            r"\b(?:push|pull|deploy|release|publish|go ahead|"
            r"yes|ok|y|n|"
            r"commit|merge|sync|fetch|rebase)\b",
            re.IGNORECASE,
        ),
        "topic": re.compile(
            r"\b(?:git|github|push|pull|commit|merge|branch|"
            r"release|deploy|publish|pypi|pipeline|ci|test(?:s)?|"
            r"script|build|version|setup|install|initialize|"
            r"verification|approval|confirmation)\b",
            re.IGNORECASE,
        ),
        "format": re.compile(
            r"\b(?:quick|just|go|proceed|now|asap|ready|done|finished|complete)\b",
            re.IGNORECASE,
        ),
    },
}

# Coordination prompts are short by nature — "y", "proceed", "push to
# main", "yes go ahead". Substantive work prompts that *contain*
# coordination words ("Continue refactor of X", "please update the
# parser to handle Y") are typically much longer. Above this threshold,
# the coordination score is forced to zero so the substantive
# classifier wins.
COORDINATION_MAX_LEN = 150

# ── Complexity Patterns ──────────────────────────────────────────────────────

COMPLEXITY_DEEP_REASONING = re.compile(
    # Formal academic / mathematical triggers (original)
    r"\b(?:prove (?:that|mathematically|formally)|"
    r"mathematical(?:ly)? (?:prove|derive|show)|"
    r"formal proof|theorem|lemma|axiom|corollary|"
    r"derive from first principles?|first[- ]principles?\b|"
    r"from (?:the )?fundamentals?|foundational(?:ly)?|"
    r"philosophical(?:ly)? (?:analyze|examine|argue|discuss|analysis)|"
    r"what does it mean (?:fundamentally|philosophically|at its core)|"
    r"synthesize (?:the )?research|comprehensive literature review|"
    r"rigorous(?:ly)? (?:analyze|prove|derive|examine|analysis)|"
    r"formal(?:ly)? (?:specify|verify|prove)|"
    r"mathematical induction|(?:proof |by )(?:induction|deduction|contradiction)|reductio ad absurdum|"
    # Natural-language chain-of-thought triggers (new — catches everyday deep-think requests)
    r"step[- ]by[- ]step|think (?:this )?through|reason (?:through|about|carefully)|"
    r"chain[- ]of[- ]thought|think (?:carefully|deeply|step[- ]by[- ]step)|"
    r"walk me through (?:the )?(?:reasoning|logic|steps|derivation)|"
    r"explain (?:your )?reasoning|show (?:your )?work|"
    r"think (?:out )?loud|reason (?:out )?loud|"
    r"let me (?:reason|think)|think aloud|"
    # Explicit deep-dive triggers
    r"deep[- ]dive|root[- ]cause analysis|"
    r"understand (?:why|how exactly)|exactly (?:why|how)|"
    r"what is (?:the )?(?:root cause|underlying reason)|"
    r"trace (?:through|the (?:logic|reasoning|chain)))\b",
    re.IGNORECASE,
)

COMPLEXITY_COMPLEX = re.compile(
    r"\b(?:architect|design system|from scratch|end-to-end|comprehensive|"
    r"novel approach|research paper|synthesis|multi-step|workflow|pipeline|"
    r"in-depth|thorough|detailed plan|full implementation|production|"
    r"scalable|distributed|microservice|security audit|"
    r"compare multiple|across all|entire|complete)\b",
    re.IGNORECASE,
)

COMPLEXITY_SIMPLE = re.compile(
    r"\b(?:quick|simple|short|one-liner|brief|"
    r"summarize|tldr|eli5|just|only|small|tiny|minor)\b",
    re.IGNORECASE,
)

# ── Scoring Engine ───────────────────────────────────────────────────────────

INTENT_WEIGHT = 3
TOPIC_WEIGHT = 2
FORMAT_WEIGHT = 1

LAYER_WEIGHTS = {
    "intent": INTENT_WEIGHT,
    "topic": TOPIC_WEIGHT,
    "format": FORMAT_WEIGHT,
}


# The hook's OWN scorer, and NOT a duplicate of llm_router.classify.
#
# Delegating it to classify._score_categories was tried on 2026-09-15 and
# reverted: they disagree on 150 of 150 real prompts, because this version
# scores a `coordination` category the shared engine does not have at all, with
# a length gate on top. Four tests caught it in the same minute.
#
# classify_complexity above IS a delegation, verified 1000/1000 against the
# implementation it replaced. Same file, same shape, different answer: two
# functions looking alike is not evidence they do the same thing, and only the
# measurement settles which is which.
def score_categories(text: str) -> dict[str, int]:
    """Score each category using three signal layers."""
    scores: dict[str, int] = {}
    for category, layers in SIGNALS.items():
        total = 0
        for layer_name, weight in LAYER_WEIGHTS.items():
            pattern = layers.get(layer_name)
            if pattern:
                matches = pattern.findall(text)
                unique = len({m.lower() if isinstance(m, str) else m[0].lower() for m in matches})
                total += unique * weight
        scores[category] = total
    # Length gate: long prompts cannot be coordination, regardless of
    # which short coordination words happen to appear in them.
    if len(text) > COORDINATION_MAX_LEN:
        scores["coordination"] = 0
    return scores


# ── Conversational vs executable "coordination" prompts ─────────────────────
#
# The heuristic "coordination" bucket (score_categories, no trailing "e") is
# meant for EXECUTABLE git/deploy/command asks and stays enforced for those
# (test_enf_coordination_bash_names_llm_act.py). But its topic layer carries
# weak words (`test(s)`, `build`, `setup`, `version`, ...) and its format layer
# carries `now`/`just`/`done`, so a conversational planning prompt scores it with
# no command in it at all: "If the OKF works now, we need to rerun the tests to
# understand how many prompts are routed ..." scores coordination=3 from
# `tests` + `now` alone and was held on Bash (live, 2026-10-02).
#
# The narrowest signal that separates the two, reusing the bucket's own intent
# layer. Precedence (first match wins):
#   1. a backticked span, or a polite request for an intent verb ("can you push
#      this") -> executable;
#   2. a pure question (trailing "?") -> conversational ("should we push now?");
#   3. any executable signal -- an intent-layer verb (git/deploy: push, deploy,
#      release, commit, merge, ...) or a shell-tool invocation (`git x`, `pytest x`)
#      -> executable, even behind a plan opener: "we need to deploy this now",
#      "we have to run git push now" are still asks to run something, and must keep
#      the llm_act delegate redirect;
#   4. otherwise -> conversational. This covers both a plan opener ("we need to
#      ...", "plan ...") and the case where the bucket scored from topic/format
#      words alone, e.g. the live 2026-10-02 prompt ("... rerun the tests to
#      understand ..."): `rerun`/`run` are NOT in the intent layer (the bucket
#      removed them as false-positive prone), and "run" only counts here when it
#      carries a shell-tool target ("run git push", "pytest -q"), so it stays
#      conversational without reopening the gap.
# Plan openers therefore need no pattern of their own: after step 3 they and the
# topic-only fallback give the same answer. The classification itself is NOT
# changed (task_type stays "coordination"), only whether the hook issues a
# directive / pending hold.
_COORD_BACKTICK_RE = re.compile(r"`[^`\n]+`")
_COORD_SHELL_TOOL_RE = re.compile(
    r"\b(?:git|gh|npm|npx|pnpm|yarn|pip3?|uv|pytest|docker|kubectl|cargo|ruff)\s+[\w.\-/]+",
    re.IGNORECASE,
)
_COORD_POLITE_IMPERATIVE_RE = re.compile(
    r"^\W*(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:go ahead and\s+)?"
    r"(?:push|pull|deploy|release|publish|commit|merge|sync|fetch|rebase)\b",
    re.IGNORECASE,
)
_COORD_PURE_QUESTION_RE = re.compile(r"\?\s*$")


def _is_conversational_coordination(prompt: str) -> bool:
    """True when a "coordination"-bucket prompt names no concrete command to run."""
    text = prompt.strip()
    if _COORD_BACKTICK_RE.search(text) or _COORD_POLITE_IMPERATIVE_RE.match(text):
        return False
    if _COORD_PURE_QUESTION_RE.search(text):
        return True
    return not (SIGNALS["coordination"]["intent"].search(text)
                or _COORD_SHELL_TOOL_RE.search(text))


# ── LLM Classifiers ─────────────────────────────────────────────────────────

CLASSIFY_PROMPT = (
    "Classify this user prompt into exactly ONE category. "
    "Reply with ONLY the category name, nothing else.\n\n"
    "Categories:\n"
    "- research: Current events, news, facts, market data, trends, real-world lookups, statistics\n"
    "- generate: Writing, drafting, content creation, brainstorming, emails, articles, summaries\n"
    "- analyze: Evaluation, debugging, comparison, deep reasoning, trade-offs, code review\n"
    "- code: Programming, implementation, building software, fixing bugs, refactoring\n"
    "- query: Simple factual questions, definitions, explanations, how things work\n"
    "- image: Image/visual generation, design, artwork creation\n"
    "- coordination: Execution coordination, approvals, git commands, deployments, verification\n\n"
    "User prompt: {prompt}\n\n"
    "Category:"
)

VALID_CATEGORIES = {"research", "generate", "analyze", "code", "query", "image", "coordination"}


def _extract_category(raw: str) -> str | None:
    """Extract a valid category name from LLM response text."""
    for word in re.split(r"[\s,.\n/<>]+", raw.lower()):
        cleaned = word.strip("*`'\"()-")
        if cleaned in VALID_CATEGORIES:
            return cleaned
    return None


# Models are loaded dynamically from _DISCOVERED_OLLAMA (set near the top of this file).
# OLLAMA_MODELS and OLLAMA_CODE_MODELS both use the same discovered list; there is no
# longer a separate hard-coded "code specialization" list because we cannot know which
# local models are code-focused without discovery metadata.
OLLAMA_MODELS = _DISCOVERED_OLLAMA          # empty = no local model; classify_with_ollama skips local
# Code work is a critical chain (D-60c): only validated models, never an unvalidated one.
OLLAMA_CODE_MODELS = _DISCOVERED_OLLAMA_VALIDATED


def _ollama_open(req, base_url, timeout):
    """LC-12h: a request that carries prompt text goes to a loopback Ollama direct (no HTTP proxy env, no redirect);
    a remote daemon, or a host without the llm_router package, keeps urlopen and so the user's proxy policy."""
    try:
        from llm_router.local_privacy import open_url
    except ImportError:
        return urllib.request.urlopen(req, timeout=timeout)
    return open_url(req, base_url=base_url, timeout=timeout)


def classify_with_ollama(text: str) -> str | None:
    """Classify using local Ollama. Tries primary model, falls back to smaller.

    Uses the chat API with think=False to disable thinking mode on reasoning
    models (qwen3.5, etc.) — otherwise they waste the token budget on CoT.
    
    Automatically uses qwen3-coder-next for code-looking text, the discovered local model for others.
    """
    # Detect if this looks like a code task
    code_indicators = re.compile(
        r"\b(refactor|debug|implement|fix|bug|function|class|method|test|import|module)\b",
        re.IGNORECASE
    )
    is_code_task = code_indicators.search(text[:500])
    
    # Select model priority: code-specialized for code tasks, general for others
    models_to_try = OLLAMA_CODE_MODELS if is_code_task else OLLAMA_MODELS
    ollama_url = OLLAMA_URL
    try:
        from llm_router.toolkit.adapters import ollama as _oa
        _one = _oa.get_local_model()
        if _one:   # strictly one local model, on its own server, behind the resident guard
            models_to_try, ollama_url = [_one], _oa.main_url()
            _oa.check_resident(_one)
    except Exception as exc:   # LocalModelConflict or import failure: classification is optional
        if type(exc).__name__ == "LocalModelConflict":
            _debug_log(f"[classify_with_ollama] refused: {exc}")
            return None
    
    for model in models_to_try:
        try:
            body = json.dumps({
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a task classifier. Reply with ONLY a single category name, nothing else.",
                    },
                    {
                        "role": "user",
                        "content": CLASSIFY_PROMPT.format(prompt=text[:500]),
                    },
                ],
                "stream": False,
                "think": False,
                "options": {"temperature": 0, "num_predict": 10},
            }).encode()
            req = urllib.request.Request(
                f"{ollama_url}/api/chat",
                data=body,
                headers={"Content-Type": "application/json"},
            )
            with _ollama_open(req, ollama_url, OLLAMA_TIMEOUT) as resp:
                result = json.loads(resp.read())
                content = result.get("message", {}).get("content", "")
                category = _extract_category(content)
                if category:
                    return category
        except Exception as exc:
            # Fail-open to the next model / caller (classification is optional),
            # but stop hiding the failure — record why this model was skipped so
            # "worked" vs "silently failed" is diagnosable (CHZ-AUD-029).
            _debug_log(f"[classify_with_ollama] model={model} failed: {exc!r}")
            continue
    return None


def classify_with_openai(text: str) -> str | None:
    """Classify using GPT-4o-mini. ~$0.0001 per call."""
    if not OPENAI_API_KEY:
        return None
    try:
        body = json.dumps({
            "model": "gpt-4o-mini",
            "messages": [
                {"role": "system", "content": "You are a task classifier. Reply with ONLY a single category name."},
                {"role": "user", "content": CLASSIFY_PROMPT.format(prompt=text[:500])},
            ],
            "temperature": 0,
            "max_tokens": 10,
        }).encode()
        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {OPENAI_API_KEY}",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read())
            content = result["choices"][0]["message"]["content"]
            return _extract_category(content)
    except Exception:
        return None


def classify_with_gemini(text: str) -> str | None:
    """Classify using Gemini Flash. Free tier / near-free."""
    if not GEMINI_API_KEY:
        return None
    try:
        body = json.dumps({
            "contents": [{"parts": [{"text": CLASSIFY_PROMPT.format(prompt=text[:500])}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 10},
        }).encode()
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read())
            content = result["candidates"][0]["content"]["parts"][0]["text"]
            return _extract_category(content)
    except Exception:
        return None


# ── Complexity Classifier ────────────────────────────────────────────────────


def classify_complexity(text: str, task_type: str) -> str:
    """Delegates to the shared engine. Kept as a name, not an implementation.

    This was an AST-extracted copy of `llm_router.classify`, and the copy is what
    made the two drift. HOOK_LIVE_POLICY reproduces the old local behaviour
    EXACTLY — 1000 of 1000 comparisons over 200 real prompts x 5 task types — so
    this delegation changes no routing.

    Not HOOK_POLICY, despite the name: that one applies `apply_complexity_floor`,
    which the hook never did, and would push 26% of prompts to a more expensive
    tier. `tests/test_hook_classifier_equivalence.py` pins both facts.
    """
    from llm_router.classify import HOOK_LIVE_POLICY, complexity_for

    return complexity_for(text, policy=HOOK_LIVE_POLICY, task_type=task_type).value
def _classify_prompt_rules(text: str) -> dict | None:
    """Classify using heuristic scoring → Ollama → cheap API → weak heuristic → auto."""
    stripped = text.strip()

    if not stripped or len(stripped) < 8:
        return None
    if SKIP_PATTERNS.search(stripped):
        return None

    # Coordination fast-path: multi-agent orchestration prompts are plans,
    # not payloads. Checked BEFORE the build/content fast-paths because
    # "coordinate three agents to build X" contains build vocabulary but
    # is orchestration, not a direct code task — the two-signal detector
    # (verb + agent target) is higher precision than the single-signal
    # build/generate detectors. The classification is ADVISORY-ONLY —
    # direct execution must never fire for ``task_type == coordinate``
    # (the direct path has no subagents; a direct answer would fabricate
    # parallel work). The route indicator still surfaces the bucket and
    # it is logged for telemetry like every other classification.
    if _is_coordination_task(stripped):
        return {
            "task_type": "coordinate",
            "complexity": classify_complexity(text, "analyze"),
            "method": "coordination-fast-path",
        }

    # Build task fast-path: deterministic llm_code routing for obvious coding work.
    if _is_build_task(stripped):
        return {
            "task_type": "code",
            "complexity": classify_complexity(text, "code"),
            "method": "build-fast-path",
        }

    # Content generation detection (v7.4.0+): Suggest routing for create/write/add tasks
    if _is_content_generation_task(stripped):
        return {
            "task_type": "generate",
            "complexity": classify_complexity(text, "generate"),
            "method": "content-generation-fast-path",
            "suggestion": "content-generation-decomposition",
        }

    # Introspection fast-path: questions about LOCAL LLM Router / project
    # state need read-only Bash + SQL — they're impossible to satisfy by
    # routing to an LLM that has no access to ``~/.llm-router``. We still
    # emit the classification (visible in the route indicator + logged
    # for telemetry) but enforce-route.py recognises ``task_type ==
    # introspect`` and lets native tools through without enforcement.
    if _is_introspection_task(stripped):
        return {
            "task_type": "introspect",
            "complexity": "simple",
            "method": "introspection-fast-path",
        }

    # Benchmark prompt fast-path (Plan 07 Phase 3 C): RouterArena / MMLU /
    # HELM templates have stable prefixes — match them O(constant) instead
    # of paying for the heuristic/Ollama/API classifier chain.
    bench = benchmark_fast_path(stripped)
    if bench is not None:
        return bench

    # Layer 1: Heuristic scoring (instant, free)
    scores = score_categories(text)
    best_category = max(scores, key=scores.get)
    best_score = scores[best_category]

    if best_score >= CONFIDENCE_THRESHOLD:
        return {
            "task_type": best_category,
            "complexity": classify_complexity(text, best_category),
            "method": "heuristic",
            "score": best_score,
        }

    # Layer 2: Ollama local LLM (free, 1-3s)
    if not DISABLE_LLM_CLASSIFIERS and len(stripped) >= 10:
        ollama_result = classify_with_ollama(text)
        if ollama_result:
            return {
                "task_type": ollama_result,
                "complexity": classify_complexity(text, ollama_result),
                "method": "ollama",
            }

    # Layer 3: Cheap API model (Gemini Flash first — free tier, then GPT-4o-mini)
    if not DISABLE_LLM_CLASSIFIERS and _API_CLASSIFIERS_ALLOWED and len(stripped) >= 10:
        api_result = classify_with_gemini(text) or classify_with_openai(text)
        if api_result:
            return {
                "task_type": api_result,
                "complexity": classify_complexity(text, api_result),
                "method": "api",
            }

    # Layer 4: Weak heuristic match (score > 0 but below threshold)
    if best_score > 0:
        return {
            "task_type": best_category,
            "complexity": classify_complexity(text, best_category),
            "method": "heuristic-weak",
            "score": best_score,
        }

    # Layer 5: Question / unknown — treat as query so cheap model (Haiku) handles it.
    # This ensures codebase questions, "why doesn't X work", meta-questions, etc.
    # are routed instead of silently falling through to the top-tier model.
    if len(stripped) >= 8:
        return {
            "task_type": "query",
            "complexity": classify_complexity(text, "query"),
            "method": "fallback",
        }

    return None


def _engine_reuse_fields(text: str, decision) -> dict:
    from llm_router import engine

    return engine.reuse_fields(text, decision)


def engine_decision(text: str):
    """The one engine's Decision for this prompt (PLAN v16 P1.6, door ``hook``).

    Sync L1 + L3 + cache only: the hook never waits on an LLM (D-13). Same Decision
    as every other door for the same text."""
    from llm_router import engine

    return engine.decide(text, door="hook")


def _classify_prompt_engine(text: str) -> dict | None:
    """LLM_ROUTER_ENGINE_MODE=decide: classify with the one engine; deterministic fast paths run first.

    Fast paths (not classification: each carries semantics that downstream hooks read, and
    the engine's L1 has no such rule yet): too short or a skip pattern -> None (do not
    route); coordination plans -> ``coordinate`` (advisory only, never direct execution);
    build tasks -> ``code``; content generation -> ``generate``; local-state questions ->
    ``introspect`` (enforce-route lets native tools through); benchmark templates; and the
    hook's executable git/deploy ``coordination`` bucket. Everything else is
    ``engine.decide``: sync L1 + L3 + cache, no Ollama, no cloud API (D-13). The residual
    disagreement with the other doors is exactly the prompts these paths take
    (``scripts/door_agreement.py``); moving build/content/coordination into the engine's L1
    is an engine-policy change for every door at once, so it is not made here.

    Complexity for every path is the engine's, except the ``coordination`` bucket, which is
    at least ``moderate``."""
    stripped = text.strip()

    if not stripped or len(stripped) < 8:
        return None
    if SKIP_PATTERNS.search(stripped):
        return None

    d = engine_decision(text)

    # Coordination fast-path: multi-agent orchestration prompts are plans,
    # not payloads. Checked BEFORE the build/content fast-paths because
    # "coordinate three agents to build X" contains build vocabulary but
    # is orchestration, not a direct code task. The classification is
    # ADVISORY-ONLY: direct execution must never fire for ``task_type ==
    # coordinate`` (the direct path has no subagents; a direct answer would
    # fabricate parallel work).
    if _is_coordination_task(stripped):
        return {"task_type": "coordinate", "complexity": d.complexity, "method": "coordination-fast-path"}

    # Build task fast-path: deterministic llm_code routing for obvious coding work.
    if _is_build_task(stripped):
        return {"task_type": "code", "complexity": d.complexity, "method": "build-fast-path"}

    # Content generation detection (v7.4.0+): Suggest routing for create/write/add tasks
    if _is_content_generation_task(stripped):
        return {
            "task_type": "generate",
            "complexity": d.complexity,
            "method": "content-generation-fast-path",
            "suggestion": "content-generation-decomposition",
        }

    # Introspection fast-path: questions about LOCAL LLM Router / project state need
    # read-only Bash + SQL; enforce-route recognises ``introspect`` and lets native tools
    # through without enforcement.
    if _is_introspection_task(stripped):
        return {"task_type": "introspect", "complexity": "simple", "method": "introspection-fast-path"}

    # Benchmark prompt fast-path (Plan 07 Phase 3 C): RouterArena / MMLU / HELM templates
    # have stable prefixes.
    bench = benchmark_fast_path(stripped)
    if bench is not None:
        return bench

    # The hook's own ``coordination`` bucket (executable git / deploy / command asks, no
    # trailing "e"): enforce-route keeps it enforced and names llm_act for it
    # (test_enf_coordination_bash_names_llm_act). The engine has no such category, so the
    # hook scorer's winning bucket stays a gate, exactly as before.
    scores = score_categories(text)
    best_category = max(scores, key=scores.get)
    if best_category == "coordination" and scores[best_category] > 0:
        # At least ``moderate``: enforce-route's llm_act redirect fires only for
        # moderate/complex, and the old policy gave this bucket ``moderate`` unless the
        # prompt was long. The engine's length curve says ``simple`` below 400 chars,
        # which would stop holding Bash for "run git push now".
        cx = d.complexity if d.complexity != "simple" else "moderate"
        return {"task_type": "coordination", "complexity": cx,
                "method": "heuristic" if scores[best_category] >= CONFIDENCE_THRESHOLD else "heuristic-weak",
                "score": scores[best_category]}

    # Telemetry labels keep their old vocabulary: an abstain with some signal was
    # "heuristic-weak", with none "fallback" (the old layer 5, now an abstain).
    method = "heuristic" if not d.abstain else ("heuristic-weak" if d.confidence else "fallback")
    # W0-1: the engine's own layer / confidence, stamped on the routing_decisions row.
    return {"task_type": d.task_type, "complexity": d.complexity, "method": method,
            "abstain": d.abstain, "layer": d.layer, "confidence": d.confidence}


def classify_prompt(text: str) -> dict | None:
    """The hook's classification. PLAN v16 P1.6 / D-72: the rules above route (unchanged); the one
    engine runs AFTER them, L1 only, in shadow (``engine.shadow``: logged beside the rules class,
    never raises, no cache or model load). ``LLM_ROUTER_ENGINE_MODE=decide`` makes the engine
    decide (``_classify_prompt_engine``), ``off`` skips the engine call."""
    try:
        from llm_router import engine

        decides = engine.decides()
    except Exception as exc:  # noqa: BLE001 — an engine import error must never stop the rules
        from llm_router import failopen as _fo

        _fo.record("LR-FO-ENGINE-SHADOW", exc)
        return _classify_prompt_rules(text)
    if decides:
        return _classify_prompt_engine(text)
    result = _classify_prompt_rules(text)
    if result is not None:
        engine.shadow(text, door="hook", rules_task=result.get("task_type"),
                      rules_complexity=result.get("complexity"), l1_only=True)
    return result


# ── MCP Capability Map ───────────────────────────────────────────────────────
#
# Known non-llm_router MCP servers and the intent patterns that match them.
# When the user's prompt matches one of these patterns AND that server's tools
# are available in the current session, we skip issuing an llm_* routing
# directive — Claude should use that MCP server's tools directly.
#
# Pattern order matters: more specific servers are checked first.
_MCP_INTENT_PATTERNS: list[tuple[re.Pattern, list[str]]] = [
    # Obsidian / note-taking
    (re.compile(
        r"\b(?:obsidian|vault|note(?:s)?|zettelkasten|journal entry|"
        r"create (?:a )?note|add (?:a )?note|write (?:a )?note|"
        r"open (?:a )?note|find (?:a )?note|search (?:my )?notes|"
        r"daily note|weekly note|meeting note)\b",
        re.IGNORECASE,
    ), ["obsidian", "mcp-obsidian", "obsidian-mcp"]),

    # GitHub / git hosting
    (re.compile(
        r"\b(?:github|gitlab|gitea|"
        r"open (?:an? )?(?:issue|pr|pull request)|"
        r"create (?:an? )?(?:issue|pr|pull request|gist)|"
        r"list (?:issues|prs|pull requests)|"
        r"search (?:issues|repos|repositories)|"
        r"merge (?:pr|pull request)|close (?:issue|pr))\b",
        re.IGNORECASE,
    ), ["github", "gitlab"]),

    # Google Calendar / scheduling
    (re.compile(
        r"\b(?:calendar|gcal|google calendar|"
        r"(?:schedule|create|add|book) (?:a )?(?:meeting|event|appointment)|"
        r"(?:my )?(?:meetings?|events?) (?:today|tomorrow|this week)|"
        r"free (?:time|slot)|available (?:time|slot)|"
        r"invite .+ to|block (?:time|calendar))\b",
        re.IGNORECASE,
    ), ["google-calendar", "gcal", "calendar"]),

    # Gmail / email
    (re.compile(
        r"\b(?:gmail|"
        r"(?:send|compose|draft|write|reply to) (?:an? )?(?:email|message)|"
        r"(?:check|read|open) (?:my )?(?:email|inbox|messages)|"
        r"email .+ about|forward (?:this|the) email)\b",
        re.IGNORECASE,
    ), ["gmail", "google-mail"]),

    # Slack
    (re.compile(
        r"\b(?:slack|"
        r"(?:send|post|message) (?:in|to|on) (?:#\w+|\w+ channel)|"
        r"(?:check|read) (?:slack|#\w+|the channel)|"
        r"dm .+|direct message .+)\b",
        re.IGNORECASE,
    ), ["slack"]),

    # Linear / Jira / project management
    (re.compile(
        r"\b(?:linear|jira|"
        r"(?:create|open|close|update) (?:a )?(?:ticket|issue|task|story|epic)|"
        r"(?:assign|move) (?:ticket|issue|task)|"
        r"sprint backlog|project board)\b",
        re.IGNORECASE,
    ), ["linear", "jira", "atlassian"]),

    # Notion
    (re.compile(
        r"\b(?:notion|"
        r"(?:create|add|update) (?:a )?(?:notion )?(?:page|database|block)|"
        r"(?:search|find) (?:in )?notion)\b",
        re.IGNORECASE,
    ), ["notion"]),
]


def _build_mcp_capability_map(tools: list[dict]) -> dict[str, list[str]]:
    """Parse available tools into a server → [tool_names] map.

    Only non-llm_router MCP servers are included — llm_* tools are handled
    by the standard routing path. Returns empty dict if no external MCP servers.
    """
    servers: dict[str, list[str]] = {}
    for tool in tools:
        name = tool.get("name", "") if isinstance(tool, dict) else str(tool)
        if not name.startswith("mcp__"):
            continue
        parts = name.split("__", 2)  # ["mcp", "server-name", "tool-name"]
        if len(parts) != 3:
            continue
        server = parts[1]
        if server in ("llm_router", "llm_router"):
            continue  # skip our own tools
        servers.setdefault(server, []).append(parts[2])
    return servers


def _match_mcp_server(prompt: str, capability_map: dict[str, list[str]]) -> str | None:
    """Return the MCP server name if the prompt clearly targets an available server.

    Checks intent patterns in order. Returns the first matching server that is
    actually available in capability_map, or None if no match.
    """
    if not capability_map:
        return None
    available = set(capability_map.keys())
    for pattern, server_hints in _MCP_INTENT_PATTERNS:
        if not pattern.search(prompt):
            continue
        for hint in server_hints:
            # Accept partial matches: "obsidian" matches "mcp-obsidian", etc.
            for server in available:
                if hint in server or server in hint:
                    return server
    return None


# ── Tool Mapping ─────────────────────────────────────────────────────────────

# RED8-06: the canonical task->tool map now lives in llm_router.tool_surface, which
# is dependency-free and loadable by path — the same reason this copy existed.
# Three copies drifted apart on their FALLBACK (llm_route here, llm_analyze in
# agent-route), so the same ambiguous prompt reached a router on one path and a
# no-tools completion door on the other.
def _load_task_tool_map():
    try:
        from llm_router.tool_surface import TASK_TOOL_MAP as _m, tool_for_task as _f
        return _m, _f
    except Exception:  # noqa: BLE001 — hook must survive a partial install
        _fallback = {
            "research": "llm_research", "generate": "llm_generate",
            "analyze": "llm_analyze", "code": "llm_code", "query": "llm_query",
            "image": "llm_image", "coordination": "llm_query", "auto": "llm_route",
        }
        return _fallback, (lambda t: _fallback.get(t, "llm_route"))


TOOL_MAP, tool_for_task = _load_task_tool_map()

def _router_dir():
    return _router_home()
def _enforcement_log_path():
    return _router_dir() / "enforcement.log"


def _safe_sid(session_id: str) -> str:
    """CHZ-ST-001/CHZ-SEC-08: neutralize path traversal in a session_id.

    Every per-session state file is named ``<prefix>_{session_id}.<ext>`` under
    ``~/.llm-router``. An unsanitized session_id like ``../../../tmp/evil`` escaped
    the state dir and enabled an arbitrary file write. This mirrors
    ``session_store._sanitize`` (a single shared rule): keep only
    ``[A-Za-z0-9._-]`` — crucially mapping ``/`` to ``_`` — so no path
    separator survives into the filename.
    """
    return re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "") or "unknown"
_PENDING_ROUTE_TTL_SEC = 3600  # 1h TTL — survives context compaction; auto-route resets on each new prompt



def _zero_claude_enabled() -> bool:
    """Return True when automatic native Claude turns must be prevented."""
    env_value = os.environ.get("LLM_ROUTER_ZERO_CLAUDE", "").strip().lower()
    if env_value:
        return env_value in ("1", "true", "yes", "on", "zero_claude", "strict_zero")

    config_path = _router_dir() / "routing.yaml"
    try:
        content = config_path.read_text(encoding="utf-8")
    except OSError:
        return False

    mode_match = re.search(r"^\s*mode\s*:\s*(\S+)\s*$", content, re.MULTILINE | re.IGNORECASE)
    if mode_match and mode_match.group(1).lower() in ("zero_claude", "strict_zero"):
        return True
    bool_match = re.search(r"^\s*zero_claude\s*:\s*(\S+)\s*$", content, re.MULTILINE | re.IGNORECASE)
    return bool(bool_match and bool_match.group(1).lower() in ("1", "true", "yes", "on"))


def _coverage_unobserved(reason_name: str) -> None:
    """Record that this prompt produced NO routing directive.

    I-1: six sys.exit(0) sites left no trace, so a run where nearly everything
    bypassed was indistinguishable from a clean one. Best-effort by design --
    an observability call that can raise would take down the turn it observes.
    """
    try:
        from llm_router.coverage import Reason, record_unobserved

        record_unobserved(Reason[reason_name])
    except Exception as _exc:  # noqa: BLE001
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-COVERAGE-UNOBSERVED", _exc)
        pass


def _coverage_observed(tool: str) -> None:
    """Record that this prompt produced a routing directive."""
    try:
        from llm_router.coverage import record_observed

        record_observed(tool)
    except Exception as _exc:  # noqa: BLE001
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-COVERAGE-OBSERVED", _exc)
        pass


def _block_zero_claude(reason: str, task_type: str = "unknown", complexity: str = "unknown") -> None:
    """Fail closed rather than letting a routed prompt invoke Claude."""
    message = (
        f"ZERO_CLAUDE BLOCKED ({task_type}/{complexity}): {reason}\n\n"
        "Claude was not invoked, so this turn does not consume Claude Code model quota. "
        "To intentionally use Claude, resubmit the prompt prefixed with `claude:`."
    )
    # Recorded HERE, not at the call sites: this function exits, so a
    # _coverage_* call placed after a call to it never runs. A block is an
    # OBSERVED outcome -- the router made and enforced a decision.
    _coverage_observed("zero_claude_block")
    json.dump({"decision": "block", "reason": message}, sys.stdout)
    sys.exit(0)

# ── Context-Aware Routing (v2.5) ─────────────────────────────────────────────
# Short continuation prompts inherit the prior turn's classification so the
# full Ollama/API classifier chain isn't re-invoked for "ok do it" / "yes" etc.
_LAST_ROUTE_TTL = 1800  # 30 minutes — reuse context within same working session

_STRICT_ACK_RE = re.compile(
    r"^(?:yes|no|ok|okay|sure|yep|nope|y|n|"
    r"continue|proceed|go ahead|do it|do that|"
    r"sounds good|great|perfect|agreed|correct|right|"
    r"wait|hmm|actually|and|also|but|"
    r"stop|skip|cancel)\s*[!?.]*$",
    re.IGNORECASE,
)

# Short follow-up prompts that the strict single-word _STRICT_ACK_RE
# misses: "ok do it", "yes continue with 3", "now do the next one".
# These are conversational follow-ups that presume the current session's
# context — routing them spends quota classifying something Claude
# already has full context for. Only fires when the prompt is short AND
# starts with an acknowledgment / discourse marker, so genuine new
# tasks (regardless of prefix) still route normally.
_SHORT_FOLLOWUP_PREFIX = re.compile(
    r"^\s*(?:ok(?:ay)?|yes|yeah|yep|sure|alright|right|cool|nice|"
    r"let'?s|let me|go|continue|next|now|then|and then|"
    r"more|keep going|carry on|please)\b(?:[,\s.!?]|$)",
    re.IGNORECASE,
)
_SHORT_FOLLOWUP_MAX_CHARS = 80
_NEGATIVE_RE = re.compile(
    r"^(?:no|nope|n|stop|skip|cancel|wait|nevermind|never mind)\s*[!?.]*$",
    re.IGNORECASE,
)

# CHZ-EXT-201 fix: a short prompt after a code turn only inherits the `code`
# context when it actually reads as a *follow-up* to that code — not merely
# because it is short. Word-count-only inheritance was the routing latch: any
# self-contained ≤15-word question ("what is a monad", "reverse a list in rust")
# inherited `code`, had direct execution disabled, never routed, and pinned
# last_route to `code` forever (measured: 2.32% sustained external execution,
# 0% from per-session turn 10). A follow-up is signalled by one of:
#   • anaphora / deixis pointing at prior work — "fix it", "why does that fail",
#     "the test is red", "explain why the dashboard doesn't update";
#   • an imperative edit/iterate verb that presumes an existing artifact —
#     "refactor this", "add a test", "revert that", "run it again";
#   • a discourse-marker prefix (handled via _SHORT_FOLLOWUP_PREFIX below).
# Self-contained factual/generative prompts match none of these and route.
_CODE_FOLLOWUP_SIGNAL_RE = re.compile(
    r"(?:"
    # anaphora / deixis as standalone tokens — point at prior work
    r"\b(?:it|its|it's|that|this|these|those|them|they|there|again|the\s+same)\b"
    r"|"
    # definite reference to a code artifact (allow one adjective: "the unused
    # import", "the failing test"); the *definite article* is the signal that it
    # refers to something already in play, unlike "remove duplicates" (indefinite)
    r"\bthe\s+(?:\w+\s+)?(?:test|tests|code|function|func|method|class|file|files|"
    r"bug|error|exception|stack\s*trace|traceback|build|compile|dashboard|diff|pr|"
    r"patch|commit|change|changes|refactor|import|imports|type|types|lint|ci)\b"
    r"|"
    # inherently-referential verbs: they only make sense against a prior action.
    # (Generic edit verbs like add/remove/fix are ambiguous — "remove duplicates
    # from a list" is self-contained — so they are NOT here; they route unless
    # paired with an anaphor/definite reference above.)
    r"^\s*(?:revert|undo|redo|re-?run|re-?try|re-?apply|rollback|roll\s+back)\b"
    r"|"
    r"\btry\s+again\b"
    r")",
    re.IGNORECASE,
)

# v6.12: Display/read-intent override. Short prompts that explicitly ask to
# *see* something must not inherit a `code` classification from prior context.
# Without this guard, "show me the report" after a code-heavy turn gets
# code-context-inherit → llm_code → external LLM that cannot read local files,
# which the user perceives as a 2-4 minute hang (see STUCK_PATTERNS_ANALYSIS.md).
# Matches an explicit display verb plus a display target (the/my/this/that/it,
# a known file extension, or a common artefact noun). Capped at 100 chars to
# avoid catching genuine code-generation requests phrased descriptively.
_DISPLAY_INTENT_MAX_CHARS = 100
_DISPLAY_INTENT_RE = re.compile(
    r"^\s*(?:show|display|view|read|see|cat|print|list|open)\s+"
    r"(?:me\s+|us\s+)?"
    r"(?:the\s+|my\s+|all\s+|that\s+|this\s+|it\b|"
    r"\S+\.(?:md|txt|json|yaml|yml|log|csv|html|sh|py|js|ts|sql|toml)\b|"
    r"(?:report|file|files|output|log|logs|results?|content|data|"
    r"status|diff|changes|summary|table|chart|graph|"
    r"history|memory|notes?|docs?|spec|specs|readme))",
    re.IGNORECASE,
)


def _pending_state_path(session_id: str) -> Path:
    return _router_dir() / f"pending_route_{_safe_sid(session_id)}.json"


def _read_pending_state(session_id: str) -> dict | None:
    path = _pending_state_path(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("issued_at", 0)) > _PENDING_ROUTE_TTL_SEC:
            path.unlink(missing_ok=True)
            return None
        return data
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _clear_pending_state(session_id: str) -> None:
    _pending_state_path(session_id).unlink(missing_ok=True)


def _log_unrouted_turn(session_id: str, pending: dict) -> None:
    expected_tool = pending.get("expected_tool", "llm_route")
    task_type = pending.get("task_type", "?")
    complexity = pending.get("complexity", "?")
    try:
        _router_dir().mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with _priv_open(_enforcement_log_path(), "a", encoding="utf-8") as f:
            # chz-surface-ok: enforcement LOG record — must keep the LOGICAL name so log
            # analysis groups by task type, not by whichever tier was active.
            f.write(
                f"[{ts}] NO_ROUTE session={session_id[:12]} "
                f"expected={expected_tool} task={task_type}/{complexity}\n"
            )
    except OSError:
        pass


def _consume_unresolved_pending(session_id: str) -> dict | None:
    pending = _read_pending_state(session_id)
    if pending is None:
        return None
    _log_unrouted_turn(session_id, pending)
    _clear_pending_state(session_id)
    return pending


def _consume_stale_pending_before_exit(session_id: str) -> None:
    """Drop a previous turn's pending-route state on a user-turn early exit.

    The hold in enforce-route.py keys on this state. Turns that end in an early
    ``sys.exit(0)`` before the normal consume (``claude:`` prefix, strict-ack
    continuation, llm_router self-reference) would otherwise leave a code turn's
    pending alive, and PreToolUse would hold tools on a turn that was never
    routed. Fail-open: a state-file error must never block the prompt.
    """
    if not session_id:
        return
    try:
        _consume_unresolved_pending(session_id)
    except Exception as exc:  # noqa: BLE001
        _debug_log(f"consume stale pending before early exit failed (fail-open): {exc}")


def _hold_policy():
    """``llm_router.hold_policy`` (BIND W2: which prompts may hold a tool), or None when it
    cannot be imported (hooks newer than the installed package); None leaves every prompt
    eligible, as before. The miss is counted, so a hook that silently stopped exempting
    shows in ``llm-router doctor``."""
    try:
        from llm_router import hold_policy
        return hold_policy
    except Exception as _exc:  # noqa: BLE001 -- a partial install must not cost a prompt its routing
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-HOLD-POLICY", _exc)
        return None


def _hold_event(event: str, session_id: str, **fields) -> None:
    """One text-free row in the hold ledger (``llm_router.hold_ledger``). Fail-open and
    counted: ``hold_ledger.record`` never raises, so only a missing module lands here."""
    try:
        from llm_router import hold_ledger
        hold_ledger.record(event, session_id, **fields)
    except Exception as _exc:  # noqa: BLE001 -- the metric never costs a prompt its routing
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-HOLD-LEDGER", _exc)


def _last_route_path(session_id: str) -> Path:
    return _router_dir() / f"last_route_{_safe_sid(session_id)}.json"


def _transcript_shard_path(session_id: str) -> Path:
    return _router_dir() / f"transcript_{_safe_sid(session_id)}.jsonl"


# CHZ-SEC-01/09: fallback secret patterns, used ONLY when the canonical
# secret_scrubber import is unavailable in an early-boot hook environment.
#
# T-16 / S-08. This comment used to claim the list was "kept in sync with
# secret_scrubber.SECRET_PATTERNS". It was not, and the claim was the damaging
# part: it told a maintainer there was nothing to check. Measured 2026-09-22, the
# fallback missed Slack tokens, JWTs, pk-/rk- prefixes and PEM blocks — three of
# which drifted because a previous fix widened the canonical table and left this
# copy alone.
#
# It is no longer maintained by hand. `_load_fallback_patterns()` below derives
# it from the canonical table when that is importable, and this literal is the
# last-resort floor for the case where it is not.
# `tests/security/test_m07_no_second_scrubber.py` asserts the two agree.
_FALLBACK_SECRET_RES = [
    re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}"),
    re.compile(r"sk-(?:proj-)?[a-zA-Z0-9_-]{20,}"),
    re.compile(r"AIza[a-zA-Z0-9\-_]{35,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"bearer\s+[a-zA-Z0-9._\-]+", re.IGNORECASE),
    re.compile(r"password[\"']?\s*[:=]\s*[\"']?[^\"'\s:;,]+", re.IGNORECASE),
    re.compile(r"secret[\"']?\s*[:=]\s*[\"']?[^\"'\s:;,]+", re.IGNORECASE),
    re.compile(r"api[_-]?key[\"']?\s*[:=]\s*[\"']?[a-zA-Z0-9]{20,}", re.IGNORECASE),
]


def _scrub_secrets_text(text: str) -> str:
    """Redact secrets from free text before persisting (delegates to canonical)."""
    if not text:
        return text
    try:
        from llm_router.secret_scrubber import scrub_text
        return scrub_text(text)
    except Exception:
        # T-16: prefer the canonical PATTERNS even when the canonical FUNCTION
        # could not be imported — the two failure modes are not the same, and
        # falling all the way back to a hand-maintained literal is what let the
        # copy drift four classes behind.
        for _re in _load_fallback_patterns():
            text = _re.sub("[REDACTED]", text)
        return text


def _load_fallback_patterns():
    """Canonical patterns if reachable, else the local floor. Never raises."""
    try:
        from llm_router.secret_scrubber import SECRET_PATTERNS

        return list(SECRET_PATTERNS.values())
    except Exception:  # noqa: BLE001 — the literal below is the point of a floor
        return _FALLBACK_SECRET_RES


def _private_opener(path: str, flags: int) -> int:
    """Create files at 0600 rather than the umask default.

    Defined locally rather than imported from llm_router.paths: this file is executed
    as a standalone script by path, so every package import here is wrapped in a
    try/except fallback. A one-line helper is not worth that fragility, and a
    failed import in a hook is a routing outage.
    """
    return os.open(path, flags, 0o600)


def _append_transcript_shard(session_id: str, prompt: str, draft: str) -> None:
    """Audit §2.5/P2: llm_router-answered turns never enter Claude Code's transcript
    (the prompt was blocked), so later routed turns cannot see them. Keep a
    rolling per-session shard (swept by ``llm-router gc`` via SHARD_PREFIXES) of
    the prompt + delivered draft. Best-effort: never breaks routing."""
    if not session_id or not (prompt or "").strip() or not (draft or "").strip():
        return
    try:
        _router_dir().mkdir(parents=True, exist_ok=True)
        # CHZ-SEC-01: scrub secrets from BOTH the prompt and the delivered draft
        # before persisting, using the canonical shared scrubber, and write at
        # 0600 (was full text at 0644).
        user_content = _scrub_secrets_text(prompt.strip())
        asst_content = _scrub_secrets_text(draft.strip())
        path = _transcript_shard_path(session_id)
        # 0600 AT CREATION, not created-then-tightened. The chmod below is
        # correct at rest and leaves a window: `open` uses the umask default
        # (0644 typically), so on first creation the shard held scrubbed prompt
        # and draft text while world-readable, and only narrowed afterwards.
        # Permissions are checked at open time, so a handle acquired in that
        # window survives the chmod. The chmod stays — an opener only applies on
        # creation, so it cannot repair shards written by older versions.
        with open(path, "a", encoding="utf-8", opener=_private_opener) as fh:
            fh.write(json.dumps({"role": "user", "content": user_content}) + "\n")
            fh.write(json.dumps({"role": "assistant", "content": asst_content}) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        pass


def _save_last_route(session_id: str, task_type: str, complexity: str, tool: str) -> None:
    if not session_id:
        return
    try:
        _write_json_atomic(
            _last_route_path(session_id),
            {
                "task_type": task_type,
                "complexity": complexity,
                "tool": tool,
                "saved_at": time.time(),
            },
        )
    except OSError:
        pass


def _load_last_route(session_id: str) -> dict | None:
    if not session_id:
        return None
    path = _last_route_path(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("saved_at", 0)) > _LAST_ROUTE_TTL:
            path.unlink(missing_ok=True)
            return None
        return data
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _is_short_followup(prompt: str) -> bool:
    """Return True for short conversational follow-ups beyond the existing
    single-word _STRICT_ACK_RE.

    Catches the pattern "ok do that" / "yes, continue with 3" / "now do
    the next one" — multi-word but unmistakably a follow-up to the
    current turn's context. The size cap + acknowledgment-prefix
    requirement keeps genuine new tasks from being silently bypassed.
    """
    stripped = prompt.strip()
    if len(stripped) > _SHORT_FOLLOWUP_MAX_CHARS:
        return False
    return bool(_SHORT_FOLLOWUP_PREFIX.match(stripped))


def _is_continuation(prompt: str) -> bool:
    """Return True if the prompt looks like a continuation of the prior task.

    Matches short affirmatives/negatives (yes/ok/go ahead/stop/…) that carry no
    new task signal of their own — these should inherit the prior route rather
    than re-triggering the full classifier chain.
    """
    stripped = prompt.strip()
    if _STRICT_ACK_RE.match(stripped):
        return True
    if _is_short_followup(stripped):
        return True
    
    # Catch only short, context-dependent conversational starters. Words such
    # as "now" and "also" frequently introduce a new substantive request.
    lower = stripped.lower()
    
    # Strip common conversational acknowledgments to find the "real" start
    clean_lower = re.sub(
        r'^(?:ok|okay|yes|no|sure|right|great|perfect|agreed|yep|nope|thanks|thank you|awesome)[,\.\s]+', 
        '', 
        lower
    ).strip()

    # Strong continuation prefixes — refer to prior context, always bypass.
    # ("what about X" presumes X was just discussed; "why did" presumes past action.)
    _STRONG_CONT = ("what about ", "why did ", "why was ", "why am i ", "what does this ")
    if clean_lower.startswith(_STRONG_CONT):
        words = stripped.split()
        if len(words) <= 20:
            return True

    # Weak continuation prefixes — only bypass if NOT introducing a new wh-question.
    # Fixes cost-leak bug 2026-05-26: "OK, so what kind of models do interact with bash"
    # would match "so " here, be ≤20 words, and bypass routing → Opus.
    # New rule: if a wh-question word follows the weak prefix, this is a NEW question
    # dressed in a discourse marker, not a continuation — let it route.
    _WEAK_CONT = ("and ", "then ", "so ", "but ", "actually ", "well ")
    if clean_lower.startswith(_WEAK_CONT):
        after_prefix = re.sub(
            r"^(?:and|then|so|but|actually|well)\s+",
            "", clean_lower, count=1,
        )
        starts_with_wh = re.match(
            r"^(?:what|why|how|when|where|which|who|whose)\b",
            after_prefix,
        ) is not None
        if not starts_with_wh:
            words = stripped.split()
            if len(words) <= 20:
                return True

    # Catch explicit references to the chat history or system mechanics
    if re.search(r'\b(last prompt|previous prompt|earlier|you just|we just|you used|why there was|blocked by hook|error message)\b', lower):
        return True

    # Also treat very short prompts (≤6 words) with minimal heuristic signal as continuations.
    # A single signal point (like a question mark) on a very short prompt usually
    # indicates a contextual follow-up ("How?", "Why not?").
    words = stripped.split()
    if 1 <= len(words) <= 6:
        scores = score_categories(stripped)
        if max(scores.values(), default=0) <= 1:
            return True
    return False


# ── Context-dependence gate (v0.7.0) ─────────────────────────────────────────
# A stateless cheap model has NO access to the user's files, repo, prior
# conversation, or current state. Pre-generating a draft for prompts that depend
# on any of that produces fabrication (it once invented a "previous session").
# Detect those prompts and SKIP direct pre-generation entirely — both removing the
# fabrication risk and saving the wasted local-model call. General-knowledge
# prompts (no local reference) are unaffected and still route normally.
_CONTEXT_DEP_RE = re.compile(
    # ── determiner (+ up to 2 modifier words) + a code/project noun ──────────
    # The optional "(\w+\s+){0,2}" tolerates adjectives so "the FAILING test",
    # "this PYTHON repo", "my BROKEN build" all match — the old pattern needed
    # the noun to immediately follow the determiner and so missed every prompt
    # with an adjective in between.
    r"\b(this|that|these|those|the|our|my|your)\s+(\w+\s+){0,2}"
    r"(code\s?base|code|repo(sitory)?|project|file|module|package|library|"
    r"function|class|method|test|suite|spec|script|bug|error|stack\s?trace|"
    r"diff|pr|branch|commit|readme|config|directory|folder|swarm|agent|hook|"
    r"session|dashboard|app|server|service|component|feature|build|parser|"
    r"endpoint|route|api|database|db|schema|query|migration|deployment|pipeline|"
    r"workflow|setup|environment|env|dependency|dependencies|import|variable|"
    r"output|log|crash|failure|exception|stacktrace|codebase)s?\b"
    # ── operational / modify-existing verbs that imply the LOCAL project ─────
    # "run", "start the server", "deploy", "fix", "refactor" almost always
    # refer to the user's actual project — a stateless model can't see it.
    # (Create-new verbs like "add"/"write a function" are intentionally NOT
    # here: those can be self-contained and a draft is still useful.)
    r"|\b(run|start|startup|launch|serve|deploy|install|build|compile|lint|"
    r"debug|fix|refactor|optimi[sz]e|rename|migrate|rerun|restart|reproduce|"
    r"profile|redeploy|rollback"
    # operational commands that act on EXISTING local/session state (processes,
    # runs, files the user already has) — a stateless model can neither see the
    # target nor perform the action. This closes G-ENF-1: "stop the rest" /
    # "kill the worktrees" were classified query/simple and hard-blocked Bash.
    r"|stop|kill|cancel|terminate|abort|halt|remove|delete|purge|prune|"
    r"resume|pause|retry|revert|undo|clean\s?up)\b"
    # ── prior-conversation references ───────────────────────────────────────
    r"|previous\s+session|prior\s+(session|conversation|turn|reply|message)"
    r"|earlier\s+(you|we|i)\b|last\s+(reply|message|session|turn|answer)"
    r"|you\s+(said|mentioned|wrote)|we\s+(discussed|talked|were|built)"
    r"|as\s+(above|before|discussed)|continue\s+(the|from|with|where)"
    r"|\b(loophole|llm_router)\b"
    # ── file paths and source-file extensions ───────────────────────────────
    r"|[\w./-]+\.(py|js|ts|tsx|jsx|go|rs|md|json|toml|ya?ml|sh|txt|cfg|ini)\b"
    r"|(~|\./|\.\./|/Users/|/home/)[\w./-]+",
    re.I,
)

# Bare deictic pronouns ("run IT", "what does THIS do", "why doesn't IT work")
# almost always point at something only Claude can see — a file just shown,
# prior output, current state. In a short prompt that's a strong context signal.
_DEICTIC_RE = re.compile(r"\b(it|this|that|these|those|here|them)\b", re.I)

# Definite anaphora that points at a set established in a PRIOR turn — "the rest",
# "the others", "the remaining", "the ones". In a short prompt this reliably means
# the user is referring to conversation state a stateless model can't see
# ("check the 5 and stop THE REST"). Kept tight (no "the N"/"the first") so
# general-knowledge prompts like "the 5 love languages" aren't over-caught.
_ANAPHORA_RE = re.compile(r"\bthe\s+(rest|remaining|others?|ones?)\b", re.I)

# Free / local model providers — the only ones a DRAFT may use (#3). A
# pre-generated draft routed to a paid API (gemini/openai) is wasted spend and
# made routing net-negative. Mirrors cost._FREE_PROVIDERS.
_FREE_DRAFT_PROVIDERS = frozenset({"ollama", "codex", "gemini_cli"})


def _privacy_target(chain) -> str:
    """Provider that decides whether session content may reach a draft chain.

    Every fallback model in the chain receives the same context, so the target is
    the first provider outside ``session_store.LOCAL_PROVIDERS`` (read at call
    time; D-91, D-95: codex and gemini_cli are not on-device), else "local".
    """
    from llm_router import session_store as _ss
    return next((m.provider for m in chain if m.provider not in _ss.LOCAL_PROVIDERS), "local")


def _free_tier_draft_chain(chain: list) -> list:
    """Keep only free/local-provider models so a draft never hits a paid API."""
    return [m for m in chain if getattr(m, "provider", None) in _FREE_DRAFT_PROVIDERS]


def _extract_turn_text(content) -> str:
    """Pull plain text out of a Claude Code transcript message ``content``.

    Content is a string (user turns) or a list of blocks (assistant turns);
    only ``text`` blocks contribute — tool_use/tool_result blocks are dropped.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p)
    return ""


_ASSISTANT_PERSIST_TURNS = 6

# Grounding moved to llm_router.grounding in 13.3.0 so the gateway can reach it —
# this file's hyphenated name makes it unimportable. Aliases keep the call sites
# and the existing tests unchanged.
from llm_router.grounding import (  # noqa: E402
    draft_is_relayable as _draft_is_relayable,
    grounding_violations as _grounding_violations,
)

_RESCUE_MIN_ASSISTANT_TURNS = 1   # what was concluded, not just what was asked
_RESCUE_MIN_CONTEXT_CHARS = 200   # a real exchange, not "hi" / "ok"

# S2-5b. The conditions above describe the SESSION. They say nothing about whether
# the conversation bears on the prompt in front of us, and on their own they
# rescued every gated prompt once any exchange existed — 100% of 376 real prompts,
# which is a bypass rather than a result. The quality check is what settled it:
# with one arena-demo exchange stored, "continue with U7" and "continue with U4"
# both produced confident, detailed, entirely invented documents. Neither U7 nor U4
# appeared anywhere in the context; the model anchored on the only material it had.
# S2-6 does not catch this — the fabrication is prose, not file paths.
#
# A rescue is legitimate on one of two grounds, never on mere history:
#   1. the prompt shares real subject matter with the conversation, or
#   2. the prompt is a pure continuation whose whole meaning is "what we just
#      agreed", where recency genuinely is the referent.
# An affirmation, a continuation verb, or both — and nothing else. The "nothing
# else" is the whole point: "continue" carries no specifics and means the previous
# turn, while "continue with U7" names a target the conversation never mentioned,
# and that is the prompt that fabricated a whole invented document.
_CONT_AFFIRM = r"(?:yes|yeah|yep|ok|okay|sure|alright|fine|please)"
_CONT_VERB = r"(?:go\s+ahead|go\s+on|do\s+it|do\s+that|continue|carry\s+on|proceed|next|keep\s+going|go)"
_CONTINUATION_ONLY_RE = re.compile(
    rf"^\s*(?:{_CONT_AFFIRM}\b[\s,.!]*)?"
    rf"(?:{_CONT_VERB}\b[\s,.!]*)?"
    r"(?:it|that|this|them|then|now|please)?[\s,.!]*$",
    re.I,
)

# Words that carry subject matter. Deliberately the same stopword discipline as OKF
# retrieval: prompts are mostly machinery ("please", "again", "check"), and matching
# on machinery is how everything matched everything.
_RESCUE_STOPWORDS = frozenset({
    "about", "again", "already", "also", "another", "anything", "because", "been",
    "before", "being", "bring", "check", "could", "current", "does", "doing", "done",
    "else", "even", "every", "first", "from", "give", "going", "have", "here", "into",
    "just", "keep", "last", "like", "make", "many", "more", "most", "much", "need",
    "next", "note", "only", "other", "over", "please", "really", "right", "same",
    "should", "show", "some", "still", "sure", "take", "tell", "than", "that", "them",
    "then", "there", "these", "they", "thing", "things", "think", "this", "those",
    "time", "usmuch", "very", "want", "well", "were", "what", "when", "where", "which",
    "while", "will", "with", "work", "worked", "working", "would", "your",
})

_RESCUE_MIN_SHARED_TERMS = 1


def _rescue_is_relevant(prompt: str, context: str) -> bool:
    """Whether *context* plausibly answers *prompt*, rather than merely existing."""
    p = prompt or ""
    # Every part of the continuation pattern is optional, so it also matches the
    # empty string; an empty prompt is not a continuation of anything.
    if p.strip() and _CONTINUATION_ONLY_RE.match(p):
        # A bare continuation refers to the previous turn by construction. One that
        # names an unexplained target does not — "continue with U7" is shaped like a
        # continuation and is exactly the prompt that fabricated, so the regex above
        # matches only continuations carrying no specifics of their own.
        return True
    ctx_terms = {
        w for w in re.findall(r"\b\w{4,}\b", (context or "").lower())
        if w not in _RESCUE_STOPWORDS
    }
    prompt_terms = {
        w for w in re.findall(r"\b\w{4,}\b", p.lower())
        if w not in _RESCUE_STOPWORDS
    }
    return len(prompt_terms & ctx_terms) >= _RESCUE_MIN_SHARED_TERMS


# P (2026-09-24): build_chain returns [] for "research" — web research belongs to
# Perplexity — so a research-TAGGED prompt never reached a local model. Replayed
# over 186 real prompts, 18 ended there and only one needed the web (current
# OpenRouter prices); the rest were repo questions and briefs. A draft goes to
# the web-only chain only when the prompt carries a web signal.
_WEB_SIGNAL_RE = re.compile(
    # Not "today"/"current"/years: in this workload they mostly point at local
    # state ("only 4 routings today") and dated file names, not the web.
    r"https?://|\b(latest|newest|news|price[sd]?|pricing|cost of|search the web|"
    r"web search|google|look up online|release notes|released|announce[sd]?)\b",
    re.IGNORECASE,
)


def _needs_web(prompt: str) -> bool:
    return bool(_WEB_SIGNAL_RE.search(prompt or ""))


def _local_agent_loop_enabled() -> bool:
    """Is the local tool-calling loop allowed to answer context-dependent prompts?

    ON BY DEFAULT since the two preconditions are met.

    SAFETY: writes no longer reach the tree unreviewed — `agent_writes.guard`
    defaults to `propose` (compute the diff, change nothing) and run_command
    defaults to an inspection allowlist. The loop can read the repo and propose a
    patch; it cannot quietly rewrite a file or run an arbitrary program.

    LATENCY: the loop runs inside UserPromptSubmit, before the user sees
    anything, and 15 iterations at a 60s per-call timeout is a 15-minute worst
    case. `_agent_loop_budget_s` bounds the whole loop, so a prompt is delayed by
    a known amount or not at all.

    Set LLM_ROUTER_LOCAL_AGENT_LOOP=off to go back to sending these prompts
    straight to Claude.
    """
    return os.environ.get("LLM_ROUTER_LOCAL_AGENT_LOOP", "").strip().lower() not in (
        "0", "off", "false", "no",
    )


def _agent_loop_budget_s() -> float:
    """Wall-clock seconds the local agent loop may spend before giving up.

    90s is chosen from measurement, not taste: on this machine a real multi-step
    repo question (read a file, find a value, answer) took 96-115s end to end and
    a single-step one took 2-9s. So 90s completes the common case and cuts the
    tail that would otherwise stall a prompt for minutes.
    """
    raw = os.environ.get("LLM_ROUTER_AGENT_LOOP_BUDGET_S", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else 90.0
    except ValueError:
        return 90.0


def _loop_deadline() -> float:
    """When the agent loop must stop — the earlier of its budget and the hook's.

    `_agent_loop_budget_s` keeps its documented meaning (how long the loop is
    worth running); this is the instant it actually has to be finished by, so a
    90s loop inside a 60s hook stops with an answer instead of being killed
    holding one.
    """
    return min(time.monotonic() + _agent_loop_budget_s(), _hook_deadline())


def _readonly_draft_deadline() -> float:
    """Deadline for the read-only Q&A draft loop, leaving the text chain a turn.

    NS3 (2026-09-27): this loop and `execute_chain` (the text-chain fallback
    invoked right after it, same hook invocation, same deadline) both used to
    read `_hook_deadline()` independently — no reservation between them. A
    stuck or cold-loading first model in the read-only loop could burn the
    ENTIRE hook budget and return nothing, at which point the text chain had
    zero seconds left and every model in it logged "out of hook budget before
    the call" without a single HTTP request being sent. Measured on
    `auto-route-debug.log`: 8 invocations show exactly this — a ~55s gap ending
    in "READ-ONLY DRAFT LOOP: nothing, text chain next" immediately followed by
    3x "DIRECT MODEL SKIPPED: ... out of hook budget before the call". Reserving
    one fallback's worth of time (`_FALLBACK_RESERVE_S`, the same constant
    `execute_chain` already reserves for its own trailing model) guarantees the
    text chain gets a real attempt instead of a foregone conclusion.
    """
    try:
        from llm_router.hooks.direct_executor import _FALLBACK_RESERVE_S
    except Exception:                                          # noqa: BLE001
        _FALLBACK_RESERVE_S = 18.0
    return max(time.monotonic() + 3.0, _hook_deadline() - _FALLBACK_RESERVE_S)


def _tool_loop_rescue(prompt: str, task_type: str) -> bool:
    """Third rescue arm for a context-dependent prompt: give it the tools.

    The context-dependent gate exists to stop a BLIND model answering about local
    state. A model holding read_file/search_files is not blind — it can resolve
    the reference the gate is protecting, which is why the gate sits in the wrong
    place relative to the tool branch.

    Measured before this arm existed: 348 context-dependent skips in the debug
    log, of which 0 ever reached the needs_tools branch at all. The agent loop's
    entire input population was being consumed by an upstream gate, which is why
    `needs_tools=True` appears 3 times in 1961 invocations and the loop had run
    once in its lifetime.
    """
    if not _local_agent_loop_enabled():
        return False
    try:
        from llm_router.hooks.chain_builder import needs_claude_tools
        return bool(needs_claude_tools(prompt, task_type))
    except Exception:
        return False


def _session_context_rescue(prompt: str, session_id: str) -> str | None:
    """Session context able to resolve *prompt*, or None to leave the gate closed.

    `_is_context_dependent` blocks ~48% of real prompts and is right to: they point
    at local state. Stage 1's OKF rescue covers the ones that NAME code, worth 1.3%.
    The remainder point rather than name — "commit this and show me the demo again"
    — and no document retrieval resolves "this". The conversation does. Measured on
    a real transcript, same prompt and model:

        without context: "I need more specific details... Could you clarify?"
        with context:    "'This' refers to the technical assessment submission for
                          the Head of AI role in the arena-demo repo..."

    Requires at least one prior ASSISTANT turn. A store holding only the user's own
    prompts records what was asked and never what was concluded, which is exactly
    the half "did that work?" and "commit this" refer to.

    `LLM_ROUTER_SESSION_RESCUE=off` disables it for operators who would rather not
    relay conversation to a local model at all.
    """
    if not session_id:
        return None
    if os.environ.get("LLM_ROUTER_SESSION_RESCUE", "on").strip().lower() in (
        "0", "off", "false", "no"
    ):
        return None
    try:
        from llm_router import session_store as _ss

        events = _ss.load_events(session_id, limit=200)
        assistant = [e for e in events if e.get("role") == "assistant"]
        if len(assistant) < _RESCUE_MIN_ASSISTANT_TURNS:
            return None
        ctx = _ss.build_session_context(
            session_id,
            max_tokens=_draft_context_budget(),
            task_type="",
            query=prompt,
            target_provider="ollama",
        )
        if not ctx or len(ctx.strip()) < _RESCUE_MIN_CONTEXT_CHARS:
            return None
        # S2-5b: and it must actually bear on THIS prompt. Without this the rescue
        # fires on every gated prompt in any warm session and the model answers
        # about whatever happens to be in the buffer.
        if not _rescue_is_relevant(prompt, ctx):
            return None
        return ctx
    except Exception:  # noqa: BLE001 — context is best-effort, never fatal
        return None

# S2-4. 800 was written into the call site while
# `RouterConfig.session_context_max_tokens_draft` — which documents itself as the
# "budget for hook-level direct/draft call injection" — sat unread. Changing the
# config did nothing; the only way to alter the budget was to edit the hook.
#
# The value is 3000 rather than 800 because 800 was set without reference to what
# the receiving model holds. Across this machine's 27 sessions with 5+ events the
# largest carry ~40k, ~12k and ~9k tokens of content, so 800 was 1-8% of a real
# working session. The ceiling was measured, not guessed: qwen3-coder:30b at
# default num_ctx processed a 4656-token prompt with prompt_eval_count=4656 and
# still recovered a marker planted after the filler, so a 4.6k prompt survives
# intact on the model this routes to. 3000 leaves room for the prompt, any OKF
# block, and the answer.
_DRAFT_CTX_DEFAULT = 3000
_DRAFT_CTX_MAX = 32000


def _draft_context_budget() -> int:
    """Token budget for session context injected into a DIRECT draft.

    Precedence: env → RouterConfig → default. Clamped, because 0 would silently
    disable context injection and a huge value would push the prompt out of the
    model's window — both failures that look like "context stopped working".
    """
    raw = os.environ.get("LLM_ROUTER_SESSION_CONTEXT_DRAFT_BUDGET", "").strip()
    value: int | None = None
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = None
    if value is None:
        # config_lite skips the pydantic-settings import (~31 ms) when no env var or
        # .env file can name the field; the answer is then RouterConfig's own default.
        try:
            from llm_router.config_lite import config_value
            value = int(config_value("session_context_max_tokens_draft")) or None
        except Exception:  # noqa: BLE001 — config is optional in early-boot hooks
            value = None
    if value is None or value <= 0:
        value = _DRAFT_CTX_DEFAULT
    return max(1, min(value, _DRAFT_CTX_MAX))


#: Tail window for the transcript read. Claude Code transcripts reach tens of MB over
#: a long session; the hook needs only the last few turns, and it runs on EVERY
#: prompt. 256 KB holds many turns of prose; a tool-heavy tail grows the window
#: (doubling) until enough turns are found, up to the whole file (D-171 A1).
_TRANSCRIPT_TAIL_BYTES = 256 * 1024
#: Turns the hook may need from one parse: the most any consumer keeps (persist 6,
#: draft history 6, last-assistant 2) plus one, because a trailing user turn equal
#: to the current prompt is dropped before the slice.
_CC_TURNS_NEEDED = max(_ASSISTANT_PERSIST_TURNS, 6, 2) + 1


#: Hard ceiling on the bytes one transcript read may scan. A tool-heavy tail (file reads,
#: screenshots: tens of KB a line) can hold no text turn for the last hundreds of MB; the
#: old window-doubling read re-read and re-parsed all of it, so `session_io` grew with the
#: session (F64, measured: 247 ms mean at a 100 MB tool-heavy transcript, flat 3 ms at
#: 100 MB of prose). History is best-effort context: turns older than this much tool noise
#: are dropped, not waited for.
def _scan_cap_bytes() -> int:
    """LLM_ROUTER_TRANSCRIPT_SCAN_CAP_MB (1..1024), default 32 MiB: measured ~0.86 ms per MiB
    when the cap is hit (rv-589, N=20: 32 MiB p50 27.5 ms), so 32 MiB keeps the worst case far
    inside the auto-route budget while covering long silent tool runs."""
    try:
        mb = int(os.environ.get("LLM_ROUTER_TRANSCRIPT_SCAN_CAP_MB", "") or 32)
    except ValueError:
        mb = 32
    return max(1, min(mb, 1024)) * 1024 * 1024


_TRANSCRIPT_SCAN_CAP_BYTES = _scan_cap_bytes()
#: A line that carries one of these block types and no ``"text"`` token cannot hold a text
#: block (``_extract_turn_text`` only keeps ``type == "text"`` blocks), so it is skipped
#: before the JSON parse. A plain-string user turn has none of them unescaped.
_CC_NO_TEXT_MARKERS = (b'"tool_result"', b'"tool_use"', b'"image"')


def _parse_cc_line(raw: bytes):
    """One transcript line -> {"role","content"} or None (not a text turn)."""
    if b'"text"' not in raw and any(m in raw for m in _CC_NO_TEXT_MARKERS):
        return None
    line = raw.decode("utf-8", "replace").strip()
    if not line:
        return None
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return None
    msg = entry.get("message") or {}
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return None
    text = _extract_turn_text(msg.get("content")).strip()
    if not text:
        return None
    return {"role": role, "content": text}


def _read_cc_turns(transcript_path: str, need: int = _CC_TURNS_NEEDED) -> list[dict]:
    """The last ``need`` user/assistant text turns of the CC transcript (fewer if the
    file holds fewer), oldest first, read from the END of the file.

    The old read took ``readlines()`` of the whole file and parsed every line on
    every prompt, twice: 3.3 ms per MB, 167 ms at 50 MB (D-171 A1, measured). This
    reads a tail window and parses lines backwards until ``need`` turns are found.
    A window with too few turns does not restart: the next (doubled) chunk is read
    from just before the one already scanned, so every byte is read and parsed at
    most once (F64: the restart re-did all of it per doubling), and at most
    ``_TRANSCRIPT_SCAN_CAP_BYTES`` are scanned. Within the cap the result equals the
    full parse's last ``need`` turns whatever the shape of the tail. The line cut by
    the start of the scanned region is partial and is dropped. Missing/unreadable
    file -> []. Never raises.
    """
    if not transcript_path or need <= 0:
        return []
    try:
        with open(transcript_path, "rb") as fh:
            pos = fh.seek(0, 2)
            window = _TRANSCRIPT_TAIL_BYTES
            scanned = 0
            carry = b""  # head of the line that straddles the chunk read last (its start is earlier)
            found: list[dict] = []
            while pos > 0 and scanned < _TRANSCRIPT_SCAN_CAP_BYTES:
                step = min(window, pos, _TRANSCRIPT_SCAN_CAP_BYTES - scanned)
                pos -= step
                fh.seek(pos)
                blob = fh.read(step) + carry
                scanned += step
                window *= 2
                if pos:
                    nl = blob.find(b"\n")
                    if nl < 0:
                        carry = blob
                        continue
                    carry, blob = blob[:nl], blob[nl + 1:]
                else:
                    carry = b""
                for raw in reversed(blob.split(b"\n")):
                    turn = _parse_cc_line(raw)
                    if turn is not None:
                        found.append(turn)
                        if len(found) >= need:
                            found.reverse()
                            return found
            if pos > 0:
                # Cap hit before `need` turns: mark it on the latency row (0 ms, so no time is
                # double-counted) so how often context is truncated stays measurable.
                try:
                    from llm_router.hook_latency import add_phase as _hl_add_phase
                except ImportError:  # llm_router not importable on this host: no recorder
                    _hl_add_phase = None
                if _hl_add_phase is not None:
                    _hl_add_phase("cc_scan_capped", 0.0)  # never raises
            found.reverse()
            return found
    except Exception:  # noqa: BLE001 -- OSError and anything odd: history is best-effort
        return []


def _last_assistant_text(transcript_path: str, cc_turns: list[dict] | None = None) -> str:
    """The most recent assistant reply from the CC transcript, or "".

    Used to judge whether the previous draft was relayed. Best-effort: an
    unreadable transcript yields "", which reads as UNUSED — the conservative
    direction, since this counter replaces one that flattered itself.
    """
    if not transcript_path:
        return ""
    try:
        turns = _load_conversation_history(
            transcript_path, current_prompt="", max_turns=2, cc_turns=cc_turns,
        )
    except Exception:  # noqa: BLE001
        return ""
    for turn in reversed(turns or []):
        if turn.get("role") == "assistant":
            return str(turn.get("content") or "")
    return ""


def _persist_assistant_turns(
    transcript_path: str,
    session_id: str,
    current_prompt: str = "",
    max_turns: int = _ASSISTANT_PERSIST_TURNS,
    cc_turns: list[dict] | None = None,
) -> int:
    """Copy Claude's recent answers from the CC transcript into the session store.

    S2-2. `record_event(role="assistant")` fired only when a LOCAL model produced
    a DIRECT draft, or when a routed MCP call answered — never when Claude did the
    work. So a session where Claude did the work accumulated the user's prompts and
    64 tool calls and not one conclusion, and anything reading the durable store
    afterwards saw a conversation with half of every exchange missing. "Did that
    work?" and "commit this" are unanswerable from that.

    The transcript is already parsed here for the immediate DIRECT draft
    (``_load_conversation_history``); this persists the same turns so a later
    routed call, or a later session, can see them too.

    Injected ``<knowledge_context>`` blocks are stripped before writing. One was
    found recorded as a genuine turn in this machine's live data — re-persisting
    injected material is the self-poisoning loop ``okf._KNOWLEDGE_CTX_RE`` exists to
    close, and the session store had no equivalent guard.

    Best-effort throughout: returns the number of turns written, 0 on any failure.
    Never raises — a hook that breaks the prompt is worse than thin context.
    """
    if not session_id or not transcript_path:
        return 0
    try:
        turns = _load_conversation_history(
            transcript_path, current_prompt or "", max_turns=max_turns,
            session_id=session_id, cc_turns=cc_turns,
        )
    except Exception:  # noqa: BLE001
        return 0
    if not turns:
        return 0

    try:
        from llm_router import session_store as _ss

        try:
            try:
                from llm_router.knowledge_ctx import KNOWLEDGE_CTX_RE as _KCTX
            except ImportError:  # a library older than this hook: the same pattern lives in okf
                from llm_router.okf import _KNOWLEDGE_CTX_RE as _KCTX
        except Exception:  # noqa: BLE001 — stripping is a guard, not a dependency
            _KCTX = None

        # Dedupe against what is already stored. The hook runs once per prompt over
        # a transcript that keeps growing, so without this the same conclusion is
        # appended again on every turn until compaction throws it all away.
        existing = {
            (e.get("content") or "").strip()
            for e in _ss.load_events(session_id, limit=200)
            if e.get("role") == "assistant"
        }

        written = 0
        for turn in turns:
            if turn.get("role") != "assistant":
                continue
            text = (turn.get("content") or "")
            if _KCTX is not None:
                text = _KCTX.sub("", text)
            text = text.strip()
            if not text or text in existing:
                continue
            _ss.record_event(
                session_id, "claude_answer", text, role="assistant", task_type="",
            )
            existing.add(text)
            written += 1
        return written
    except Exception:  # noqa: BLE001
        return 0


def _load_conversation_history(
    transcript_path: str,
    current_prompt: str,
    max_turns: int = 6,
    max_chars: int = 16000,  # ~4k tokens at ~4 chars/token
    session_id: str = "",
    cc_turns: list[dict] | None = None,
) -> list[dict]:
    """Return the last ``max_turns`` user/assistant turns from the CC transcript.

    ``cc_turns``: the transcript already parsed by ``_read_cc_turns`` (the hook
    parses once per prompt and shares it); None reads the tail here.

    Audit §2.5: routed models were stateless (system + prompt only), so a
    bypassed context-dependent turn was answered blind. This reads Claude Code's
    JSONL transcript, keeps the most recent turns within a token budget, and
    drops a trailing user turn equal to the current prompt (which is passed
    separately). Returns ``[]`` on any error — history is best-effort, never
    allowed to break routing.
    """
    if not transcript_path and not session_id:
        return []
    try:
        turns: list[dict] = []
        # A missing/absent CC transcript must NOT short-circuit the shard merge
        # below: sessions whose prompts were all blocked (zero-claude) have no
        # CC transcript at all — the shard is their only history source.
        if cc_turns is not None:
            turns = list(cc_turns)  # the caller's list is shared: never mutate it
        elif transcript_path:
            turns = _read_cc_turns(transcript_path, max_turns + 1)

        # Drop a trailing user turn identical to the current prompt (the hook
        # passes the prompt separately, so including it here would duplicate it).
        if turns and turns[-1]["role"] == "user" and turns[-1]["content"] == current_prompt.strip():
            turns.pop()

        # Merge the per-session shard of llm_router-answered turns (audit §2.5/P2:
        # those prompts were blocked, so they are absent from the CC transcript).
        # Best-effort append with exact-content dedupe; ordering across the two
        # sources is approximate, recency is enforced by the budget trim below.
        if session_id:
            try:
                seen = {(t["role"], t["content"]) for t in turns}
                cur = current_prompt.strip()
                with open(_transcript_shard_path(session_id), encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        role = entry.get("role")
                        text = (entry.get("content") or "").strip()
                        if role not in ("user", "assistant") or not text:
                            continue
                        if role == "user" and text == cur:
                            continue
                        if (role, text) in seen:
                            continue
                        seen.add((role, text))
                        turns.append({"role": role, "content": text})
            except FileNotFoundError:
                pass
            except Exception:
                pass

        # Keep the most recent turns within the token budget, oldest-first.
        recent = turns[-max_turns:]
        budget = max_chars
        kept: list[dict] = []
        for turn in reversed(recent):
            budget -= len(turn["content"])
            if budget < 0 and kept:
                break
            kept.append(turn)
        kept.reverse()
        return kept
    except Exception:
        return []


def _estimate_prompt_tokens(prompt: str) -> int:
    """Rough prompt-token estimate for the SUGGEST indicator (no model has run, so
    only the input exists). ~4 chars/token — good enough for an order-of-magnitude
    "~N tok" hint, never presented as an exact count."""
    n = len((prompt or "").strip())
    return (n + 3) // 4 if n else 0


def _session_paid_spend() -> float:
    """Total paid-API dollars spent this session (from session_spend.json)."""
    try:
        data = json.loads((_router_home() / "session_spend.json").read_text(encoding="utf-8"))
        return float(data.get("total_usd", 0.0) or 0.0)
    except Exception:
        return 0.0


def _paid_spend_cap() -> float:
    """Per-session paid-API spend cap in USD (0 disables). Default $0.50."""
    try:
        return float(os.environ.get("LLM_ROUTER_SESSION_PAID_CAP", "0.50"))
    except (TypeError, ValueError):
        return 0.50


def _resolve_auto_render_mode(render_mode: str, zero_claude: bool) -> str:
    """CHZ-DRAFT-01 / RED2-01: resolve the "auto" render mode.

    Block mode ({"decision":"block"}) REPLACES the user's turn with a routed
    draft, so it must only be used when the user has explicitly opted into
    zero-Claude. Outside zero-Claude, "auto" always resolves to advisory "echo":
    the draft becomes context the assistant verifies, never a fabricated answer
    that replaces the turn. This makes _is_context_dependent's ~60% false-negative
    rate irrelevant to the fabrication risk. An explicit LLM_ROUTER_RENDER_MODE of
    "block"/"echo" is honored unchanged (only "auto" is resolved here).

    RED1-6-02: fail SAFE. The call site derives turn-blocking as
    ``mode != "echo"``, so any UNRECOGNIZED value (a typo like "eco", an empty
    LLM_ROUTER_RENDER_MODE=, "off"/"disabled"/"warn") would silently escalate to
    turn-blocking — replacing the user's turn with an unverified draft they never
    opted into. Only "echo" and "block" are valid; anything else (including a
    normalized-but-unknown string) falls back to the safe advisory "echo".
    """
    mode = (render_mode or "").strip().lower()
    if mode == "auto":
        return "block" if zero_claude else "echo"
    if mode in ("echo", "block"):
        return mode
    # Unrecognized/invalid → safe advisory default (never turn-blocking).
    return "echo"


# D-1 (audit/28). A bare imperative continuation — "go on more", "yes, repoint
# both", "fix it too" — names nothing and means nothing without the previous
# turn, yet carries no deictic pronoun for `_DEICTIC_RE` and no definite
# anaphora for `_ANAPHORA_RE`. Measured over n=1610 real prompts: the detector
# missed **19 of 45** of them (42.2%), while missing **0 of 222** prompts that
# name a file. The failure was concentrated in one class, not spread evenly,
# which is why the "~60% false-negative rate" recorded at :2811 was the wrong
# SHAPE of number rather than merely the wrong value.
#
# Anchored at the start on purpose. "continue" mid-sentence ("the script should
# continue on error") is ordinary English; opening with it is a reply to
# something. The length gate is applied by the caller, as for the deictic test.
_CONTINUATION_DIRECTIVE_RE = re.compile(
    r"^\s*(?:and\s+)?(?:"
    r"continue|carry on|go on|go ahead|keep going|proceed|resume|"
    r"do (?:it|that|them|both|this|those)|"
    r"fix (?:it|that|them|those)|"
    r"(?:push|ship|commit|run|try|check) (?:it|that|them)|"
    r"yes|yep|yeah|ok|okay|sure|"
    r"again|once more|next|both|all of them|the rest|same|"
    r"redo|retry|revert (?:it|that)"
    r")\b",
    re.IGNORECASE,
)


# D-2 (audit/28). The OKF rescue fires when `find_relevant()` returns ANY doc,
# and `find_relevant` matches by keyword overlap. That answers "is there related
# material?" when the question the gate needs answered is "is there ENOUGH to
# answer THIS?".
#
# Measured lifetime: the rescues overrode the gate 746 times (674 session, 67
# OKF, 5 tool-loop) and produced 0 accepted drafts out of 1,132 audited. The
# rescue was doing its job — retrieving related docs — and its job was the wrong
# one.
#
# Coverage is the cheapest honest proxy: if the prompt names something
# distinctive (an identifier, a dotted path, a CamelCase symbol) and NONE of the
# retrieved material mentions it, the retrieval did not reach the subject and
# the model would still be answering blind.
_DISTINCTIVE_RE = re.compile(
    r"\b(?:"
    r"[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+"      # snake_case identifier
    r"|[A-Za-z][a-z0-9]*(?:[A-Z][a-z0-9]+)+"     # camelCase AND CamelCase
    r"|[\w-]+\.[a-z]{2,4}\b"                    # a filename
    r"|[\w-]+/[\w./-]+"                          # a path
    r")"
)


def _okf_covers_prompt(prompt: str, docs) -> bool:
    """Did the retrieved material actually reach the prompt's subject?

    Fail-CLOSED: a prompt with nothing distinctive to match on cannot be shown
    to be covered, so the rescue does not fire. The gate stays shut, which costs
    a draft that — measured at 0 accepted in 1,132 — has no demonstrated value
    to lose.
    """
    if not docs:
        return False
    tokens = {t.lower() for t in _DISTINCTIVE_RE.findall(prompt or "")}
    if not tokens:
        return False
    try:
        haystack = " ".join(
            f"{getattr(d, 'title', '')} {getattr(d, 'body', '')}" for d in docs
        ).lower()
    except Exception:  # noqa: BLE001 — retrieval shapes must never break the hook
        return False
    return any(t in haystack for t in tokens)


def _is_context_dependent(prompt: str) -> bool:
    """True when the prompt references the user's local code/files/history/state —
    things a stateless routed model cannot see, so a pre-generated draft would be
    fabrication. Such prompts are left for Claude (which has the context + tools).

    Errs toward True: a false positive only costs a skipped draft (Claude still
    answers from real context), while a false negative is exactly the failure the
    user hit — a blind draft like ``npm run start`` for a Python repo. Correctness
    outranks the token saving, so when in doubt we treat the prompt as needing
    context.
    """
    p = prompt or ""
    if _CONTEXT_DEP_RE.search(p):
        return True
    # Short prompt leaning on a bare deictic pronoun ("run it", "what does this
    # do") or definite anaphora ("stop the rest", "delete the others") → almost
    # certainly refers to something only Claude can see. Length-gated so a long
    # general-knowledge prompt that merely contains "this"/"the rest" isn't caught.
    words = p.split()
    if len(words) <= 12 and (_DEICTIC_RE.search(p) or _ANAPHORA_RE.search(p)):
        return True
    # D-1: a short prompt that OPENS as a continuation. Same length gate, same
    # reasoning, different surface — this class carries no pronoun to catch.
    if len(words) <= 12 and _CONTINUATION_DIRECTIVE_RE.match(p):
        return True
    return False


def _is_short_code_followup(prompt: str, last_route: dict | None) -> bool:
    """Return True if prompt is a short follow-up *to* a prior code task.

    Short prompts (≤15 words) after a code classification inherit the code
    context rather than being re-classified as generate/query via the fallback.
    Example: "explain why the dashboard doesn't update" (7 words) after editing
    code would otherwise score 0 on heuristics and fall through to query/generate.

    CHZ-EXT-201: inheritance now requires an actual follow-up *signal*, not just
    a low word count. Word-count-only inheritance was the routing latch — every
    self-contained short question inherited `code`, disabled direct execution,
    and pinned last_route to `code` permanently (2.32% sustained routing; 0%
    from turn 10). A prompt counts as a follow-up when it carries anaphora/deixis
    or an imperative edit verb (_CODE_FOLLOWUP_SIGNAL_RE) or a discourse-marker
    prefix (_SHORT_FOLLOWUP_PREFIX). Self-contained prompts match none of these,
    fall through to fresh classification, route, and save a non-code task_type —
    which breaks the latch.
    """
    if last_route is None:
        return False
    if last_route.get("task_type") != "code":
        return False
    stripped = prompt.strip()
    words = stripped.split()
    if not (1 <= len(words) <= 15):
        return False
    return bool(
        _CODE_FOLLOWUP_SIGNAL_RE.search(stripped)
        or _SHORT_FOLLOWUP_PREFIX.match(stripped)
        or _CONTINUATION_DIRECTIVE_RE.match(stripped)
    )


def _estimate_cost(task_type: str, complexity: str) -> dict:
    """Estimate baseline cost a user avoids by routing this task.

    Returns: Dict with 'savings' string for display (e.g., "$0.003").

    Plan 07 Cat F (deferred site): replaces the previous static cost_map
    with a calibration-based projection. The cost shown is what one call to
    a Claude Sonnet 4-6 baseline would cost given empirical p50 output
    token shape for ``task_type`` plus a complexity-scaled input estimate.
    Lands the routing display on the same pricing table as
    session_spend.record() and cost.log_routing_decision().

    Falls back to the legacy static map only when calibration isn't
    importable (early-boot hook environments don't always have the package
    installed) so a partial install can still produce a routing directive.
    """
    try:
        from llm_router.calibration import predict_cost_measured
        from llm_router.pricing import savings_baseline_model as _savings_baseline_model
        from llm_router.types import TaskType
    except Exception:
        return _legacy_static_savings(task_type, complexity)

    # Input-token estimate scales with complexity. These mirror the
    # token-bucket assumptions in calibration's RouterArena seed data so the
    # projected baseline tracks the same workload shape the bandit sees.
    _input_by_complexity = {"simple": 80, "moderate": 200, "complex": 600}
    input_tokens = _input_by_complexity.get(complexity, 200)

    try:
        tt = TaskType(task_type)
    except ValueError:
        tt = TaskType.QUERY

    # WP-05: the one savings baseline, not a sonnet literal. This surface
    # priced its hint against Sonnet while every other surface used Opus.
    # #12(b): carry HOW the number was arrived at. The corpus holds one
    # empirical profile — (claude-sonnet-4-6, QUERY) — so this projection, made
    # against the savings BASELINE, rests on a static 80-token assumption. A
    # figure that cannot say that is an assumption wearing a measurement's
    # clothes, which is the quiet form of the defect RED2-02 showed loudly.
    est = predict_cost_measured(_savings_baseline_model(), tt, input_tokens, quantile=0.5)
    baseline = est.or_zero()
    if baseline <= 0:
        # predict_cost returns 0 when the model isn't priced — fall back so
        # the display never reads "$0.0000".
        return _legacy_static_savings(task_type, complexity)
    # `savings` stays a bare parseable "$X" string: callers lstrip('$') it, and
    # reformatting to embed the label would trade one defect for another. The
    # tag is an ADDITIONAL key.
    return {"savings": _format_usd(baseline), "provenance": est.provenance}


def _format_usd(amount: float) -> str:
    """Render a USD figure with enough precision for sub-cent routing costs."""
    if amount >= 0.01:
        return f"${amount:.3f}"
    return f"${amount:.4f}"


def _legacy_static_savings(task_type: str, complexity: str) -> dict:
    """Static cost_map used when calibration is unavailable.

    Kept verbatim from pre-Cat-F so import-time failures don't change the
    user-visible string.
    """
    cost_map = {
        "query": {"simple": "$0.0001", "moderate": "$0.0005", "complex": "$0.001"},
        "research": {"simple": "$0.0002", "moderate": "$0.001", "complex": "$0.003"},
        "generate": {"simple": "$0.0001", "moderate": "$0.001", "complex": "$0.005"},
        "analyze": {"simple": "$0.0005", "moderate": "$0.002", "complex": "$0.005"},
        "code": {"simple": "$0.001", "moderate": "$0.003", "complex": "$0.010"},
    }
    task_costs = cost_map.get(task_type, {"simple": "$0.001", "moderate": "$0.002", "complex": "$0.005"})
    # #12(b): this is the LEAST-measured path in the system — a hardcoded table
    # used when calibration will not even import. If the calibrated path has to
    # admit it is estimating, this one certainly does.
    return {"savings": task_costs.get(complexity, "$0.002"), "provenance": "estimated"}


def _prior_violation_notice(pending: dict | None) -> str:
    if pending is None:
        return ""
    expected_tool = pending.get("expected_tool", "llm_route")
    task_type = pending.get("task_type", "?")
    complexity = pending.get("complexity", "?")
    # Honest framing (companion to PR #107): routing is a suggestion, not a
    # mandate, so a skipped route is not a "violation" and nothing is "escalated".
    # State it neutrally — the model decides, and answering from real context is
    # a legitimate choice, not an offense.
    return (
        "ℹ Last turn was not routed: "
        f"{task_type}/{complexity} could have used {route_tool(expected_tool)}.\n"
    )


def _load_learned_routes() -> dict[str, dict]:
    """Load learned routing overrides from ~/.llm-router/learned_routes.json.

    Returns:
        Dict mapping task_type → {model, confidence, source, last_correction}
        Empty dict if file doesn't exist or is invalid.
    """
    try:
        learned_path = _router_home() / "learned_routes.json"
        if not learned_path.exists():
            return {}
        return json.loads(learned_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _check_learned_override(task_type: str, learned_routes: dict) -> tuple[str, str] | None:
    """Check if task_type has a learned route override with confidence >= 3.

    Args:
        task_type: The classified task type (e.g., "code", "analyze")
        learned_routes: Loaded learned routes dict

    Returns:
        Tuple of (tool, method_suffix) if override applies, else None
    """
    # P0.7-a: profiles are keyed by task type. A file written before that fix
    # is keyed by tool name ("llm_code"); accept it for one release.
    route_data = learned_routes.get(task_type) or learned_routes.get(f"llm_{task_type}")
    if not isinstance(route_data, dict):
        return None
    confidence = route_data.get("confidence", 0)

    # Only apply if confidence >= 3 (locked in)
    if confidence < 3:
        return None

    model = route_data.get("model", "")
    if not model:
        return None

    # Infer tool from model name
    tool = "llm_route"  # fallback
    if "claude" in model.lower():
        # Claude models shouldn't be used here (subscription mode routes via MCP anyway)
        # but if a user learned this, respect it
        tool = "llm_route"
    elif "gpt" in model.lower() or "openai" in model.lower():
        # Likely a coding/analysis task for external model
        tool = "llm_code"
    elif "gemini" in model.lower():
        tool = "llm_query"  # or llm_analyze, but query is conservative
    else:
        tool = "llm_route"

    method_suffix = f" [learned route: {model}]"
    return (tool, method_suffix)


# ── Entry Point ──────────────────────────────────────────────────────────────

def _get_selected_model(task_type: str, complexity: str) -> tuple[str, str]:
    """Get the selected model for a task type/complexity pair.
    
    Returns:
        (model_name, provider) tuple. Falls back to ("unknown", "unknown") if not found.
    """
    try:
        # Imported here, not at module level (P0.9 task 5: yaml + model_aliases).
        from llm_router.profiles import ROUTING_TABLE
        from llm_router.types import RoutingProfile, TaskType
    except ImportError:
        return "unknown", "unknown"
    if not ROUTING_TABLE:
        return "unknown", "unknown"

    try:
        # Map task_type string to TaskType enum
        task_map = {
            "query": TaskType.QUERY,
            "research": TaskType.RESEARCH,
            "generate": TaskType.GENERATE,
            "analyze": TaskType.ANALYZE,
            "code": TaskType.CODE,
            "image": TaskType.IMAGE,
            "video": TaskType.VIDEO,
            "audio": TaskType.AUDIO,
        }
        task_enum = task_map.get(task_type.lower())
        if not task_enum:
            return "unknown", "unknown"

        # Map complexity -> profile so the selected model tracks difficulty:
        # simple->BUDGET, moderate->BALANCED, complex->PREMIUM, deep_reasoning->REASONING.
        # (Previously hardcoded to BALANCED, which made complex tasks pick Ollama too.)
        profile_map = {
            "simple": RoutingProfile.BUDGET,
            "moderate": RoutingProfile.BALANCED,
            "complex": RoutingProfile.PREMIUM,
            "deep_reasoning": getattr(RoutingProfile, "REASONING", RoutingProfile.PREMIUM),
        }
        profile_enum = profile_map.get((complexity or "moderate").lower(),
                                       RoutingProfile.BALANCED)

        # Get the routing chain
        chain = ROUTING_TABLE.get((profile_enum, task_enum))
        if not chain or not chain:
            return "unknown", "unknown"
        
        # Return the first (selected) model
        selected = chain[0]
        # Extract provider from "provider/model" format
        provider = selected.split("/")[0] if "/" in selected else selected
        
        # For Ollama, resolve to the first actually-available model
        if provider == "ollama":
            if not OLLAMA_MODEL:
                # No local model discovered: skip local, take the next non-local entry.
                selected = next((m for m in chain if not m.startswith("ollama/")), None)
                if selected is None:
                    return "unknown", "unknown"
                provider = selected.split("/")[0] if "/" in selected else selected
            else:
                selected = f"ollama/{OLLAMA_MODEL}"
        
        return selected, provider
    except Exception:
        return "unknown", "unknown"


def _debug_log_path() -> Path:
    """Resolved PER CALL, never at import.

    As a module-level constant this baked in the real `$HOME` at import time, so a
    test that monkeypatched HOME afterwards still wrote to the developer's live
    log. That is how 227 invocations carrying `chain=['ollama/fake-model']` and an
    empty `session_id` ended up interleaved with real routing decisions in
    `~/.llm-router/auto-route-debug.log` — they were test-suite runs, and they made
    the production log unusable for measuring the routing rate until they were
    filtered back out by hand. Same class of defect as the receipt-path bug.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        # The comment above is not hypothetical: 1,037 of 1,938 entries on
        # 2026-08-31 were test-suite runs, and every routing rate computed from
        # this file was wrong by about a factor of two — in the direction that
        # looks like a regression. Splitting the file at WRITE time rather than
        # filtering at read time is deliberate: every consumer would otherwise
        # have to remember, and two of them did not.
        return _router_home() / "auto-route-debug.test.log"
    return _router_home() / "auto-route-debug.log"
def _prompt_counts():
    return _router_home() / "session_prompt_counts.json"


def _bump_session_prompt_count(session_id: str) -> int:
    """Increment and return the per-session prompt counter.

    Persisted in ~/.llm-router/session_prompt_counts.json keyed by session_id.
    Used to drive the every-N-prompts mini-summary widget. Failures are
    silent — a write error here must never block routing.
    """
    try:
        if _prompt_counts().exists():
            counts = json.loads(_prompt_counts().read_text(encoding="utf-8"))
        else:
            counts = {}
    except Exception:
        counts = {}
    counts[session_id] = counts.get(session_id, 0) + 1
    n = counts[session_id]
    try:
        # Trim to the most recent 50 session_ids so the file doesn't grow
        # unbounded over time. The active session always survives because
        # we just bumped it.
        if len(counts) > 50:
            counts = dict(sorted(counts.items(), key=lambda kv: kv[1])[-50:])
            if session_id not in counts:
                counts[session_id] = n
        _priv_write_text(_prompt_counts(), json.dumps(counts))
    except Exception:
        pass
    return n


def _build_mini_summary() -> str | None:
    """Compose an execution summary with optional classifier hints.

    Reads recent classified prompts via ``LineageStore.recent()`` (which
    includes the legacy-fallback adapter from PR #11), computes a tiny
    set of stats, and returns a markdown-formatted block. Missing
    execution data is labelled explicitly rather than hiding the banner.

    Format mirrors the full ``llm_router summary`` dashboard at a much
    smaller scale so users get the same shape of information every N
    prompts without the full table-rendering footprint.
    """
    try:
        from llm_router.routing_report import executed_routes, format_executed_routes

        execution_line = f"{format_executed_routes(executed_routes(24.0))} (executed, usage.db)"
    except Exception as _exc:
        from llm_router import failopen as _fo

        _fo.record("CHZ-FO-HOOK-EXECUTED-ROUTES", _exc)
        execution_line = "routes 24h: no execution data (usage.db missing or unreadable)"

    banner = (
        "📊 llm_router session check (every 10 prompts):\n"
        f"   {execution_line}\n"
    )
    footer = "   run `llm-router summary` for the full dashboard."
    try:
        from llm_router.lineage import LineageStore
        _LIMIT = 200
        rows = LineageStore().recent(limit=_LIMIT)
        if not rows:
            return banner + footer
        # audit/28: `n = len(rows)` reported the QUERY LIMIT as a count. Once
        # the store held >=200 rows this line read "routes: 200" forever —
        # measured at 9,015 rows while the banner said 200. A number that is
        # actually its own cap, printed to the user every 10 prompts.
        n = len(rows)
        _capped = n >= _LIMIT
        # Tier mix
        from collections import Counter
        tiers = Counter(r.get("model_tier", "unknown") for r in rows)
        top_tier, top_tier_n = tiers.most_common(1)[0]
        # Task mix
        tasks = Counter(r.get("task_type", "unknown") for r in rows)
        top_task, top_task_n = tasks.most_common(1)[0]
        # audit/28: "recorded cost" was removed from this banner. It summed
        # `cost_usd` over the lineage rows and printed "$0.0000" on every
        # render, because 1387 of 1601 routing_decisions carry a flat $0.01
        # placeholder and the trusted rows are all free/local/subscription.
        # A money figure that is structurally always zero is not a measurement,
        # and printing it every 10 prompts taught the reader to ignore the line
        # that matters.
        # audit/28: the acceptance rate, not just the offer rate. DIRECT
        # SUCCESS counts drafts PRODUCED; this says how many became the answer.
        # Measured on this machine when the counter was added: 0 of 1130.
        _accept = ""
        try:
            from llm_router.routing_report import draft_acceptance
            _used, _offered = draft_acceptance()
            if _offered:
                _accept = f"  ·  drafts used: {_used}/{_offered}"
        except Exception:  # noqa: BLE001 — the banner must never break a prompt
            _accept = ""
        _scope = f"last {n}" if _capped else f"{n}"
        return (
            banner
            + f"   hints ({_scope} classified prompts, not executed): "
            f"top tier: {top_tier} ({top_tier_n})  ·  "
            f"top task: {top_task} ({top_task_n}){_accept}\n"
            + footer
        )
    except Exception as _exc:
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-LINEAGE-RECENT", _exc)
        return banner + footer


#: auto-route-debug.log was unbounded (6.7 MB live, 10-17) and `draft_acceptance` scanned
#: all of it. Rotated at this size; this many older generations are kept (D-171 A2).
_DEBUG_LOG_MAX_BYTES = 8_000_000
_DEBUG_LOG_BACKUPS = 3


def _debug_log(msg: str) -> None:
    """Log debug info to help diagnose hook invocation issues.

    Also mirrored into the structured trace (llm_router.trace, off unless
    LLM_ROUTER_TRACE is set). The prose log says what happened; the trace makes
    it joinable — by invocation id, and against the agent loop's own records, so
    one prompt's whole journey reads as a single sequence instead of two files
    that have to be correlated by eye.
    """
    try:
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        _dlp = _debug_log_path()
        with _priv_open(_dlp, "a") as f:
            f.write(f"[{timestamp}] {msg}\n")
            f.flush()
            _dl_size = os.fstat(f.fileno()).st_size
        if _dl_size > _DEBUG_LOG_MAX_BYTES:
            from llm_router import capped_log as _capped_log
            _capped_log.rotate_if_full(_dlp, _DEBUG_LOG_MAX_BYTES, _DEBUG_LOG_BACKUPS)
    except Exception:
        pass  # Silently fail if logging doesn't work
    try:
        from llm_router import trace as _t
        if _t.enabled():
            m = re.match(r"\[INVOCATION ([\d.]+)\]\s*(.*)", msg, re.S)
            _t.emit("route.log", invocation=(m.group(1) if m else None),
                    msg=(m.group(2) if m else msg))
    except Exception:
        pass


# ─── v9.3.0: Platform detection for Codex CLI vs Claude Code ─────────────────
# CLAUDE-CODE-CONFORMANCE (P1): the CURRENT Claude Code docs document exactly one
# UserPromptSubmit context field — `additionalContext` (inside hookSpecificOutput).
# `contextForAgent` is NOT in the Claude Code hooks docs; a prior comment here
# claimed "Claude Code prefers contextForAgent", but that is unsupported — Claude
# Code would ignore an unknown key, so any path emitting `contextForAgent` fails to
# inject its context. Codex/Gemini likewise only accept `additionalContext`. So the
# normalizer now renames `contextForAgent` → `additionalContext` for ALL platforms
# (it used to skip the rename for Claude Code, which is exactly the drift). Model
# detection is still used elsewhere, but the context-key rename is unconditional.

_OPENAI_MODEL_PREFIXES = ("gpt-", "o3", "o4", "o5", "codex-")
_GEMINI_MODEL_PREFIXES = ("gemini-", "gemini/", "google/gemini")


def _is_codex_session(hook_input: dict) -> bool:
    """Detect Codex CLI sessions from the model field passed in hook input.

    Claude Code passes `claude-*` model names; Codex passes `gpt-*` / `o3*` etc.
    Model-field-only detection — env-var fallbacks were too aggressive
    (e.g. CODEX_COMPANION_SESSION_ID is set by Claude Code shell snapshots).
    """
    model = (hook_input.get("model") or "").lower()
    return bool(model) and any(model.startswith(p) for p in _OPENAI_MODEL_PREFIXES)


def _is_gemini_session(hook_input: dict) -> bool:
    """Detect Gemini CLI sessions from the model field passed in hook input.

    Gemini CLI passes `gemini-*` model names (e.g. gemini-2.5-pro). v9.3.1.
    """
    model = (hook_input.get("model") or "").lower()
    return bool(model) and any(model.startswith(p) for p in _GEMINI_MODEL_PREFIXES)


def _normalize_output_for_platform(output: dict, hook_input: dict) -> dict:
    """In-place rename `contextForAgent` → `additionalContext` for ALL platforms.

    CLAUDE-CODE-CONFORMANCE (P1): `additionalContext` is the only documented
    UserPromptSubmit context field for Claude Code, Codex, and Gemini alike;
    `contextForAgent` is undocumented and ignored/rejected everywhere. This used to
    rename only for Codex/Gemini and leave `contextForAgent` intact for Claude Code,
    so the two early-exit hint paths silently failed to inject their context into a
    Claude Code session. The rename is now unconditional; `hook_input` is retained
    for signature stability (platform is no longer needed for the context key).
    """
    hso = output.get("hookSpecificOutput")
    if isinstance(hso, dict) and "contextForAgent" in hso:
        hso["additionalContext"] = hso.pop("contextForAgent")
    return output


#: CHZ-FO-HOOK-SLOW — the hook's self-timing threshold, in seconds.
#:
#: Claude Code discards this hook's output at 30s. A ~36s window was measured once and
#: could not be reproduced: nine hypotheses were refuted by measurement (gateway lock,
#: gateway existence, WAL size, checkpoint starvation, pytest load, Ollama model, Ollama
#: generally, import cost, external classifier) and a 2x2 controlled reproduction found
#: nothing. By the time anyone looks, the conditions have passed.
#:
#: So the hook records its own evidence instead. 5s is far above any healthy run — the
#: measured fast path is 0.2s — and far below the host's budget, so a breach is captured
#: while the hook is still alive to describe it.
_SLOW_HOOK_SECONDS = float(os.environ.get("LLM_ROUTER_HOOK_SLOW_SECONDS", "5"))

#: (label, monotonic) pairs. Appended on the fast path, READ only when slow, so the cost
#: of instrumentation on a healthy run is a list append per phase.
_MARKS: list[tuple[str, float]] = []


def _mark(label: str) -> None:
    """Record a phase boundary. Deliberately trivial — see _SLOW_HOOK_SECONDS."""
    try:
        _MARKS.append((label, time.monotonic()))
    except Exception:  # noqa: BLE001 — instrumentation must never break the turn
        pass


def _report_if_slow() -> None:
    """If this invocation breached the threshold, record WHERE the time went.

    Records under a single fail-open code with the phase breakdown in the detail, so the
    next occurrence answers "which phase" without anyone having to be watching. Silent and
    nearly free when the hook is healthy, which is the normal case.
    """
    try:
        if len(_MARKS) < 2:
            return
        total = _MARKS[-1][1] - _MARKS[0][1]
        if total < _SLOW_HOOK_SECONDS:
            return
        spans = [
            f"{_MARKS[i + 1][0]}={_MARKS[i + 1][1] - _MARKS[i][1]:.2f}s"
            for i in range(len(_MARKS) - 1)
        ]
        from llm_router import failopen
        # The breakdown goes in `detail`, NOT in an exception message: record() stores
        # only type(exc).__name__, so an exception carrying the timings would arrive as
        # the bare string "RuntimeError" — a record that says the hook was slow and
        # nothing about where the time went, which is the position this instrumentation
        # exists to escape. `detail` is truncated at 200 chars, so the phases are ordered
        # slowest-first and the total leads.
        spans.sort(key=lambda s: -float(s.rsplit("=", 1)[1].rstrip("s")))
        failopen.record(
            "CHZ-FO-HOOK-SLOW",
            detail=f"total={total:.2f}s budget=30s " + " ".join(spans),
        )
    except Exception:  # noqa: BLE001 — a diagnostic must never break the turn
        pass


def main() -> None:
    # Must run before ANY logging call so structlog never falls back to its
    # stdout PrintLogger and corrupt the JSON payload (audit §2.1).
    _init_hook_logging()

    # The wall-clock budget belongs to THIS invocation, not to whenever the module
    # was imported. In the hook those are the same instant; in a test process, or
    # any host that imports once and calls repeatedly, an import-time start would
    # hand every later invocation a deadline that has already passed.
    global _HOOK_STARTED_AT
    _HOOK_STARTED_AT = time.monotonic()
    _hl_mark_main()

    _mark("start")
    invocation_id = time.time()
    _debug_log(f"[INVOCATION START] ID={invocation_id:.3f}")

    # R9. A killed hook is observably identical to "chose not to route": both
    # end in a turn Claude answered directly. The marker written here survives
    # a kill (nothing in a killed process gets to run), so the NEXT invocation
    # can tell the two apart. Registered with atexit so every exit this process
    # controls — including sys.exit and an unhandled exception — clears it.
    try:
        import atexit

        from llm_router import hook_liveness

        hook_liveness.reap_orphans()          # count kills from earlier runs
        hook_liveness.mark_started(invocation_id)
        atexit.register(hook_liveness.clear_marker)
    except Exception as _live_exc:  # noqa: BLE001 — never break a turn
        # Fail-open, NOT silent. The failopen ratchet flagged the bare `pass`
        # this started as, and it was right: if the liveness marker cannot be
        # written then kill detection is OFF, and the counter would report a
        # confident zero — the exact "empty measurement rendered as healthy"
        # shape R9 exists to remove.
        try:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-LIVENESS-SETUP", _live_exc)
        except Exception:  # noqa: BLE001
            _debug_log(f"[INVOCATION {invocation_id:.3f}] liveness setup failed")

    try:
        # sys.stdin.buffer gives raw bytes for the real (subprocess) hook
        # invocation, which is what lets a non-UTF-8 byte be caught below
        # instead of raising past this function. Many tests monkeypatch
        # sys.stdin with an io.StringIO to run main() in-process, and that has
        # no .buffer — fall back to the text read and re-encode so both paths
        # produce the same bytes-in, reasoned-diagnostic-out shape.
        _stdin_buffer = getattr(sys.stdin, "buffer", None)
        _raw_stdin = (
            _stdin_buffer.read()
            if _stdin_buffer is not None
            else sys.stdin.read().encode("utf-8", errors="surrogateescape")
        )
    except Exception as _read_exc:  # pragma: no cover - defensive, stdin itself unreadable
        _raw_stdin = b""
        _stdin_read_exc: Exception | None = _read_exc
    else:
        _stdin_read_exc = None

    try:
        if _stdin_read_exc is not None:
            raise EOFError(f"stdin unreadable: {_stdin_read_exc}") from _stdin_read_exc
        hook_input = json.loads(_raw_stdin.decode("utf-8"))
    except (json.JSONDecodeError, EOFError, UnicodeDecodeError) as _parse_err:
        # CHZ-AUD-A-04: malformed/empty stdin must NOT be a SILENT total bypass.
        # Under zero-Claude/strict enforcement, silently exiting 0 lets an
        # unrouted turn proceed to Claude — the exact leak "strict" mode exists to
        # prevent (same class as the empty-prompt case handled below). Fail CLOSED
        # there; in non-enforcing modes pass through, but log VISIBLY to stderr
        # (never a debug-only, invisible skip).
        #
        # P0.3 (2026-09-29 audit of 572/9,152 = 6% "JSON parse failed" runs over
        # 30 days): the dominant cause was tests that deliberately exercise this
        # branch (tests/test_a04_malformed_hook_stdin.py and siblings), which —
        # before the write-time debug-log split in c16c0c8 (2026-09-13) — wrote
        # straight into the PRODUCTION log (~/.llm-router/auto-route-debug.log),
        # not ~/.llm-router/auto-route-debug.test.log. That split already
        # brought the real-log rate to 0 for the 16 days since (2026-09-14
        # through 2026-09-29). A real invocation can still land here — a
        # truncated read, a non-UTF-8 byte (not caught by the old
        # `except (JSONDecodeError, EOFError)`, so it used to fall through to
        # the generic top-level fail-open catch-all and get logged as
        # "unhandled exception in main()" instead of this specific reason), or
        # a future payload dialect change — so this branch stays and now
        # records WHY instead of a bare "JSON parse failed".
        if not _raw_stdin:
            _parse_reason = "empty stdin"
        elif isinstance(_parse_err, UnicodeDecodeError):
            _parse_reason = f"non-utf8 byte at offset {_parse_err.start}"
        else:
            _parse_reason = f"{type(_parse_err).__name__}: {_parse_err}"
        print(
            f"llm_router auto-route: could not parse hook stdin ({_parse_err}); "
            f"this turn was NOT routed.",
            file=sys.stderr,
        )
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] JSON parse failed "
            f"bytes={len(_raw_stdin)} reason={_parse_reason}"
        )
        if _zero_claude_enabled():
            print(json.dumps({
                "decision": "block",
                "reason": (
                    "llm_router (zero-Claude): the prompt payload could not be parsed, "
                    "so it could not be routed. Zero-Claude mode blocks unrouted "
                    "turns. Fix the hook input, or set LLM_ROUTER_ZERO_CLAUDE=0 to allow "
                    "native Claude on parse failures."
                ),
            }))
            _coverage_observed("zero_claude_parse_failure")
        else:
            # Normal mode: a deliberate, reasoned no-decision — not an
            # unhandled exception. PARSE_FAILURE is its own reason code
            # (coverage.py) so this well-understood, expected branch is never
            # conflated with a genuine crash; that conflation is what made a
            # test-fixture artifact read as a 6% production defect rate.
            _coverage_unobserved("PARSE_FAILURE")
        sys.exit(0)

    # P0.9: the session id on this run's hook_latency row, so a reader can count
    # sessions and drop research / executor ones (PLAN v16 §1.4 rules 4 and 8).
    # set_session ignores a non-string id and never raises.
    try:
        from llm_router.hook_latency import set_session as _hl_set_session
    except ImportError:  # llm_router without set_session: no session on the row
        _hl_set_session = None
    if _hl_set_session is not None and isinstance(hook_input, dict):
        _hl_set_session(hook_input.get("session_id"))

    prompt = hook_input.get("prompt", "")
    # Tags for llm_router.routing_log.is_human: a benchmark session in a /tmp
    # sandbox and a sub-agent's report both carry a real-looking session id.
    _cwd_seen = str(hook_input.get("cwd") or os.getcwd())
    _tags = ""
    if re.match(r"^/(private/)?(tmp|var/folders)/", _cwd_seen):
        _tags += " sandbox=1"
    if prompt.lstrip().startswith(("Another Claude session sent a message", "<agent-message")):
        _tags += " kind=agent-report"
    _debug_log(f"[INVOCATION {invocation_id:.3f}] prompt_len={len(prompt)} session_id={hook_input.get('session_id', 'unknown')[:8]}{_tags}")
    try:
        from llm_router import trace as _t
        _t.emit("route.prompt", invocation=f"{invocation_id:.3f}",
                session=str(hook_input.get("session_id", "unknown"))[:8],
                prompt=prompt, prompt_len=len(prompt))
    except Exception:
        pass
    # KPI session tag, lazily: SessionStart tags a session once, so a session that
    # was already running when tagging shipped (or is resumed without a SessionStart)
    # was never tagged. Measured 2026-10-04: 311 of 2,737 proxy rows (11.4%) carried a
    # null session_kind for that reason. Before every bypass below (13% of invocations
    # exit through one: a session whose prompts all bypass would stay untagged). A
    # stat when the tag exists: tag_session never overwrites one.
    _kind_sid = hook_input.get("session_id")
    if isinstance(_kind_sid, str) and _kind_sid:
        try:
            from llm_router import session_kind as _session_kind
            with _hl_phase("session_io"):
                _session_kind.tag_session(_kind_sid, hook_input.get("cwd") or None)
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-SESSION-KIND-TAG", _exc)
    if not prompt.strip():
        # Audit T10 (§2.3): an empty/whitespace prompt must not silently become a
        # native Claude turn under zero-Claude — that leaks past "strict" mode.
        # Fail closed instead. Normal mode still no-ops (nothing to route).
        if _zero_claude_enabled():
            _debug_log(f"[INVOCATION {invocation_id:.3f}] ZERO_CLAUDE BLOCKED_EMPTY_PROMPT")
            _block_zero_claude("empty prompt — nothing to route under zero-Claude")
        _coverage_unobserved("EMPTY_PROMPT")
        sys.exit(0)

    # M (2026-09-24): Claude Code delivers background-task notifications through
    # UserPromptSubmit like a typed prompt — 190 of 733 user-turn prompts (25.9%)
    # over 7 days of transcripts. A draft for one can never be relayed, costs up
    # to the hook deadline, and counts as UNUSED toward the I5 auto-revert. Not a
    # user turn, so zero-Claude has nothing to refuse either.
    if prompt.lstrip().startswith("<task-notification>"):
        _debug_log(f"[INVOCATION {invocation_id:.3f}] SYSTEM_NOTIFICATION_BYPASS — "
                   f"background-task notification, not a user prompt")
        _coverage_unobserved("SYSTEM_NOTIFICATION_BYPASS")
        sys.exit(0)
    # R: a sub-agent's report reaches the hook the same way — 34 of 186 real
    # prompts (18%) in a 10-day replay; its draft can never be relayed.
    if prompt.lstrip().startswith(("Another Claude session sent a message", "<agent-message")):
        _debug_log(f"[INVOCATION {invocation_id:.3f}] SUBAGENT_REPORT_BYPASS — "
                   f"a sub-agent's report, not a user prompt")
        _coverage_unobserved("SUBAGENT_REPORT_BYPASS")
        sys.exit(0)

    # BIND W2: the denominator of "BLOCKED per 100 prompts". One text-free row per
    # prompt the hook sees (a word count, never the text), before any bypass below, so
    # a prompt that is answered natively still counts. Notifications and sub-agent
    # reports, which are not prompts, returned above.
    _hold_event("prompt", str(hook_input.get("session_id", "") or ""), words=len(prompt.split()))

    # Self-reference bypass: skip routing when the user is debugging llm_router
    # itself, to avoid the circular dependency where llm_router blocks its own
    # repair. See _SELF_REFERENCE_RE above for the match criteria.
    # G-039 closure: under enterprise profile the bypass is REFUSED — we log
    # the attempt (for forensics) and let normal routing proceed so no
    # llm_router-flavoured prompt can route as un-audited.
    if _SELF_REFERENCE_RE.search(prompt):
        if _is_enterprise_profile():
            _debug_log(
                f"[INVOCATION {invocation_id:.3f}] "
                "SELF_REFERENCE_BYPASS_REFUSED — llm_router-debug prompt under "
                "enterprise profile; continuing with normal routing (G-039)."
            )
        else:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] SELF_REFERENCE_BYPASS — llm_router-debug prompt, skipping routing")
            _coverage_unobserved("SELF_REFERENCE_BYPASS")
            _consume_stale_pending_before_exit(str(hook_input.get("session_id", "") or ""))
            sys.exit(0)

    session_id = hook_input.get("session_id", "")

    # P1.10: a human prompt is a new task. Advance the session's turn counter before any
    # writer runs, so every row of this turn (hook, MCP, proxy, sub-agents) shares one task_id.
    try:
        from llm_router import call_identity as _ci_turn
        _ci_turn.begin_turn(session_id)
    except Exception as _exc:  # identity never blocks a prompt
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-TURN-ID", _exc)

    # P1.6-h (decide mode only, D-72): this turn's Decision, left for the proxy in the
    # last_classification sidecar (written below) so it reads it by text_sha instead of
    # classifying the prompt again. In shadow mode the rules route and nothing is left for the
    # proxy. Fail-open: no record costs the proxy one classification, nothing else.
    _p16_decision = None
    if session_id:
        try:
            with _hl_phase("engine"):
                from llm_router import engine as _engine

                if _engine.decides():
                    _p16_decision = engine_decision(prompt)
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("P16-HOOK-DECISION", _exc)

    # Refresh the session pointer on every prompt. It used to be written once by
    # session-start.py, so it went stale after the 6h TTL and a long session lost
    # its own identity — measured 2026-09-14, all 30 pointers on this machine
    # were stale and the MCP server resolved none of them, which is why routed
    # models (Codex, Gemini, llm()) ran with no session context at all while the
    # hook path had it. The hook is the only component that sees every prompt.
    if session_id:
        try:
            from llm_router.session_store import write_pointer as _write_pointer
            # X4: with the session's cwd, so llm(...) calls retrieve from the
            # caller's project (the MCP server's own cwd is $HOME).
            with _hl_phase("session_io"):
                _write_pointer(session_id, cwd=hook_input.get("cwd") or None)
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-SESSION-POINTER", _exc)
            pass
    zero_claude = _zero_claude_enabled()

    # ── Scoped zero-Claude for edit-class prompts (LLM_ROUTER_ZERO_CLAUDE_SCOPE=edit) ──
    # Independent of the global `zero_claude` flag above: LLM_ROUTER_ZERO_CLAUDE
    # keeps its existing meaning (block every unrouted turn). This scope narrows
    # the same fail-closed contract to prompts zero_claude_edit.classify_edit_prompt
    # recognises as a concrete change to named files that already exist in the
    # repo — everything else falls through to the rest of this function
    # untouched, exactly as if the scope variable were unset. See
    # zero_claude_edit.py's module docstring for why the replacement happens
    # HERE (UserPromptSubmit) rather than as a PreToolUse deny: a deny can
    # block a tool call but cannot DELIVER a result — the model treats
    # substituted text as prompt injection and either refuses it or retries.
    try:
        from llm_router import zero_claude_edit as _zce
        with _hl_phase("zce"):
            _zce_outcome = _zce.maybe_replace(
                prompt=prompt,
                cwd=hook_input.get("cwd") or os.getcwd(),
                deadline_s=_readonly_draft_deadline(),
                session_id=session_id or None,
            )
    except Exception as _zce_exc:                                 # noqa: BLE001
        _zce_outcome = None
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-ZERO-CLAUDE-EDIT", _zce_exc)
    if _zce_outcome is not None:
        _debug_log(f"[INVOCATION {invocation_id:.3f}] {_zce_outcome.log_reason}")
        if _zce_outcome.action == "block":
            _coverage_observed(
                "zero_claude_edit_applied" if _zce_outcome.applied else "zero_claude_edit_failed"
            )
            json.dump({"decision": "block", "reason": _zce_outcome.message}, sys.stdout)
            sys.exit(0)
        if _zce_outcome.note:
            # A local edit was tried and failed: let Claude do it, with one line of context. Exits here
            # because the attempts have used the hook budget and one JSON object is all that may be written.
            _coverage_observed("zero_claude_edit_failed")
            json.dump(_normalize_output_for_platform({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": _zce_outcome.note,
            }}, hook_input), sys.stdout)
            sys.exit(0)
        # action == "fallthrough": continue to the rest of this function normally.

    # ── Mini-summary widget — every Nth routed prompt, inject a compact
    # 3-line stats block so users get periodic visibility into llm_router's
    # state without having to run `llm_router summary` themselves. Cadence
    # is configurable via LLM_ROUTER_MINI_SUMMARY_EVERY (default 10); set to
    # 0 to disable entirely. Computed once here and stashed for the
    # rest of main() to append into whichever additionalContext path
    # ends up firing.
    _cc_turns: list[dict] | None = None  # the one transcript-tail parse (D-171 A1)
    _mini_summary_block: str | None = None
    if session_id:
        try:
            _every = int(os.environ.get("LLM_ROUTER_MINI_SUMMARY_EVERY", "10"))
        except ValueError:
            _every = 10
        if _every > 0:
            _prompt_n = _bump_session_prompt_count(session_id)
            if _prompt_n > 0 and _prompt_n % _every == 0:
                with _hl_phase("mini_summary"):
                    _mini_summary_block = _build_mini_summary()
                if _mini_summary_block:
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] MINI_SUMMARY "
                        f"injected (session prompt #{_prompt_n})"
                    )

    # Prefix beats classifier, learned routes, context inheritance, pressure
    # downgrade and Q&A-quiet. It does not beat enforce off/shadow (a refusal
    # then only logs: no block, no strip, no forced target), kill switches,
    # zero-claude_edit, the sidecar fast path, or hard budget caps.
    _pfx = None
    _forced = None
    _forced_provider = None
    _prefix_refusal = None
    _original_prompt = prompt
    try:
        from llm_router import prefixes

        _pfx = prefixes.parse(prompt)
        if _pfx is not None:
            _name = _pfx.name
            if _pfx.is_claude:
                # The hook cannot switch the host model: opus/sonnet/haiku
                # therefore choose native Claude here, exactly like claude:.
                _decided = "claude"
                _provider = "claude"
            elif _pfx.forces_external:
                _provider = "ollama" if _name == "local" else "codex"
                if _name == "local":
                    from llm_router.model_discovery import first_installed
                    _available = first_installed() is not None
                    _unavailable = "no healthy local model (Ollama unreachable or no model installed)"
                else:
                    from llm_router.codex_agent import is_codex_available
                    _available = is_codex_available()
                    _unavailable = "Codex unavailable"
                _decided = _name if _available else f"refused:no_{_name}"
                if not _available:
                    _prefix_refusal = (
                        f"[llm_router] `{_name}:` refused: {_unavailable}; "
                        "not sent to Claude."
                    )
            if _pfx.is_claude or _prefix_refusal:
                log_routing_decision(
                    task_type="query", complexity="moderate",
                    classification_method="prefix", selected_model=_name,
                    provider=_provider, notes=f"user prefix {_name}:",
                )
            prefixes.record_example(
                _pfx.stripped, forced=_name, decided=_decided, door="hook")
            if _prefix_refusal:
                try:
                    from llm_router.enforce_config import resolve_enforce_mode
                    _pfx_mode = resolve_enforce_mode()
                except Exception:  # noqa: BLE001 -- same fallback as the main flow below
                    _pfx_mode = os.environ.get("LLM_ROUTER_ENFORCE", "").strip().lower() or "smart"
                if _pfx_mode in ("off", "shadow", "observe"):
                    _prefix_refusal = None
                    _pfx = None
            if _pfx is not None and _pfx.forces_external:
                prompt = _pfx.stripped
                _forced, _forced_provider = _name, _provider
    except Exception as exc:
        from llm_router import failopen as _fo
        _fo.record("LR-FO-HOOK-PREFIX", exc)
        _pfx = _forced = _forced_provider = _prefix_refusal = None
        prompt = _original_prompt
    if _pfx is not None and _pfx.is_claude:
        _debug_log(f"[INVOCATION {invocation_id:.3f}] EXPLICIT_NATIVE {_pfx.name}")
        _coverage_unobserved("EXPLICIT_CLAUDE_PREFIX")
        _consume_stale_pending_before_exit(session_id)
        sys.exit(0)
    if _prefix_refusal:
        _consume_stale_pending_before_exit(session_id)
        json.dump({"decision": "block", "reason": _prefix_refusal}, sys.stdout)
        sys.exit(0)

    # ── v6.0 Visibility: Initialize HUD session state ─────────────────────────
    with _hl_phase("hud"):
        initialize_hud()

    # ── Sidecar pre-execution (opt-in via LLM_ROUTER_SIDECAR_PREFETCH=1) ────────
    # Deterministic patterns ("show me my routing today" / "git status" /
    # "show me my recent commits") can be answered by the hook directly
    # without Claude making a single tool call. The sidecar matches the
    # prompt against a small allowlist of read-only handlers, runs the
    # one that fires, and injects the pre-rendered result into Claude's
    # additionalContext. Claude then synthesises a reply from data it
    # already has, skipping the Read/Bash/Grep cycle entirely.
    #
    # All exceptions swallowed: a buggy handler must NEVER block the
    # prompt from reaching Claude. Failure is silent + we fall through
    # to the normal classifier chain.
    try:
        from llm_router import sidecar as _sidecar
        # CHZ-AUD-005: the sidecar fast-path injects pre-executed data into
        # Claude's context (contextForAgent) — that IS invoking Claude, which
        # strict zero-Claude mode forbids. This block exits before the
        # downstream zero-Claude guard, so gate it here: under zero-Claude,
        # skip the sidecar and let the prompt fall through to the
        # zero-Claude routing/block path.
        if not zero_claude and _sidecar.is_enabled():
            _handler = _sidecar.classify(prompt)
            if _handler is not None:
                _pre = _sidecar.execute(_handler, prompt)
                if _pre is not None:
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] "
                        f"SIDECAR PREEXEC: handler={_pre.handler} "
                        f"duration={_pre.duration_ms}ms"
                    )
                    _sidecar_output = {
                        "hookSpecificOutput": {
                            "hookEventName": "UserPromptSubmit",
                            "contextForAgent": (
                                f"⚡ llm_router sidecar pre-executed "
                                f"`{_pre.handler}` ({_pre.duration_ms}ms) — "
                                f"data below; no tool calls needed.\n\n"
                                f"{_pre.context}"
                            ),
                        }
                    }
                    _coverage_observed("sidecar_context")
                    json.dump(
                        _normalize_output_for_platform(_sidecar_output, hook_input),
                        sys.stdout,
                    )
                    sys.exit(0)
    except Exception as _sidecar_err:
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] SIDECAR ERROR: {_sidecar_err}"
        )

    # ── Continuation Bypass (v2.6) ───────────────────────────────────────────
    # Short continuation prompts (yes/ok/do it/...) may go to Claude only in
    # normal mode. Strict mode routes them externally or blocks fail-closed.
    # If a directive is pending, this allows Claude to fulfill it.
    # If no directive is pending, this prevents routing noise for conversation.
    # Kill-switch: LLM_ROUTER_DISABLE_CONTINUATION_BYPASS=1 forces every turn
    # through the classifier (useful when the heuristic regresses).
    #
    # v6.13: Bypass ONLY on strict-ack continuations (_STRICT_ACK_RE), NOT
    # on the broader _is_short_followup union. "please go ahead and do the
    # change" after a code task is a directive that should reach the
    # code-context-inherit branch — not silently bypass to the host agent.
    # Prior behaviour swallowed such prompts (test_short_followup_after_code_inherits_code).
    if (not zero_claude and session_id
            and _STRICT_ACK_RE.match(prompt.strip())):
        if os.environ.get("LLM_ROUTER_DISABLE_CONTINUATION_BYPASS", "").lower() in ("1", "true", "yes", "on"):
            _debug_log(f"[INVOCATION {invocation_id:.3f}] CONTINUATION: bypass disabled via env, routing instead")
        else:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] CONTINUATION: bypass to host agent (strict ack)")
            _coverage_unobserved("CONTINUATION_BYPASS")
            _consume_stale_pending_before_exit(session_id)
            sys.exit(0)

    previous_unrouted = _consume_unresolved_pending(session_id) if session_id else None

    # ── MCP capability check — runs before LLM classification ────────────────
    # If the prompt clearly targets an available non-llm_router MCP server
    # (Obsidian, GitHub, Calendar, etc.), skip the routing directive entirely.
    # Claude should use that server's tools directly — no cheap-LLM routing needed.
    raw_tools = hook_input.get("tools", [])
    capability_map = _build_mcp_capability_map(raw_tools)
    matched_server = _match_mcp_server(prompt, capability_map)
    if matched_server:
        if zero_claude:
            _block_zero_claude(
                f"the request targets MCP server `{matched_server}`, which requires native host tool execution",
                "mcp",
                "external-tool",
            )
        # Emit an informational hint (not mandatory) so Claude knows why no directive
        server_tools = capability_map.get(matched_server, [])
        tool_hint = f"mcp__{matched_server}__{server_tools[0]}" if server_tools else f"mcp__{matched_server}__*"
        hint = (
            f"💡 MCP ROUTE: {matched_server} — use {tool_hint} tools for this task. "
            f"No llm_* routing needed — {matched_server} handles it directly."
        )
        output = {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "contextForAgent": hint,
            }
        }
        _debug_log(f"[INVOCATION {invocation_id:.3f}] EARLY EXIT: direct MCP route to {matched_server}")
        _coverage_observed(f"mcp:{matched_server}")
        json.dump(_normalize_output_for_platform(output, hook_input), sys.stdout)
        sys.exit(0)

    # ── W10: the local model's routing verdict for THIS prompt ─────────────────────────────────────────
    # Started where the prompt enters routing: after zero-Claude edit (which needs its own model resident and
    # must not be evicted by this call), the sidecar, a user prefix, the strict-ack bypass and the MCP shortcut
    # (none of those takes a routing decision), and joined at the quiet decision below, so the wait overlaps the
    # classification in between. LLM_ROUTER_LOCAL_CLASSIFIER=off (default): None, zero Ollama calls. shadow: logged,
    # nothing changes. on: an opus-confident verdict quiets the hint (docs/bugs/CLS-HOOK-1.md). Fail-open.
    _door_pending = None
    if _forced is None:
        try:
            from llm_router import door_verdict as _door_verdict

            _door_pending = _door_verdict.start(prompt, "prompt", session_id=session_id or None)
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("LR-FO-HOOK-DOOR-VERDICT-START", _exc)

    # W0-1: which layer classified this turn, and how sure it was (None = not measured).
    _cls_layer = _cls_conf = None

    # ── Context-Aware Routing (v2.5) ─────────────────────────────────────────
    # Short continuation prompts inherit the prior turn's route — instant, free.
    last_route = _load_last_route(session_id) if session_id else None

    # v6.12: Intent-shift override — display/read verbs always route to
    # llm_query regardless of inherited context. Prevents the misroute
    # documented in STUCK_PATTERNS_ANALYSIS.md (§2 mode 1). Deliberately does
    # NOT call _save_last_route so a subsequent genuine code follow-up still
    # inherits the prior code context.
    if (len(prompt) <= _DISPLAY_INTENT_MAX_CHARS
            and _DISPLAY_INTENT_RE.match(prompt)):
        task_type  = "query"
        complexity = "simple"
        tool       = "llm_query"
        method     = "intent-override-display"
    elif (last_route and _is_short_code_followup(prompt, last_route)
            and not _is_coordination_task(prompt)):
        # v6.13: Check code-context-inherit BEFORE generic context-inherit so
        # short follow-ups after code tasks get the specific telemetry label.
        # Negative continuations (no/stop/skip) still downgrade to query —
        # the same way they did under the generic branch.
        if _NEGATIVE_RE.match(prompt.strip()):
            task_type  = "query"
            complexity = "simple"
            tool       = "llm_query"
            method     = "context-inherit-negative"
        else:
            task_type  = last_route["task_type"]
            complexity = last_route["complexity"]
            tool       = last_route["tool"]
            method     = "code-context-inherit"
        # Don't save — preserve original code context for subsequent turns.
    elif (last_route and _is_continuation(prompt)
            and not _is_coordination_task(prompt)):
        task_type  = last_route["task_type"]
        complexity = last_route["complexity"]
        tool       = last_route["tool"]
        # Negative continuations (no/stop/skip) → downgrade to cheap query
        if _NEGATIVE_RE.match(prompt.strip()):
            task_type  = "query"
            complexity = "simple"
            tool       = "llm_query"
        method = "context-inherit"
    else:
        with _hl_phase("classify"):
            result = classify_prompt(prompt)
        if result is None:
            if zero_claude:
                task_type = "query"
                complexity = "simple"
                method = "zero-claude-default"
                tool = "llm_query"
            else:
                _coverage_unobserved("CLASSIFY_FAILED")
                sys.exit(0)
        else:
            task_type  = result["task_type"]
            complexity = result["complexity"]
            method     = result["method"]
            tool       = tool_for_task(task_type)
            _cls_layer, _cls_conf = result.get("layer") or result["method"], result.get("confidence")

            # ── v6.1: Check for learned routing overrides ─────────────────────────────
            learned_routes = _load_learned_routes()
            learned_override = _check_learned_override(task_type, learned_routes)
            if learned_override:
                tool, method_suffix = learned_override
                method = f"learned{method_suffix}"
            # ────────────────────────────────────────────────────────────────────────

            # Save classification so the next turn can inherit if it's a continuation
            _save_last_route(session_id, task_type, complexity, tool)

    if _forced:
        method = f"prefix:{_forced}"
        _cls_layer, _cls_conf = "prefix", None

    # ── Claude Code routing: Always use MCP tools (free-first chain) ──────────
    # v6.11.1: Prioritize Ollama → Codex → OpenAI → Gemini over subscription Sonnet
    # This ensures maximum cost savings by routing through available models first.
    #
    # Even in subscription mode, MCP tools handle fallback to Sonnet if needed.
    # Ollama can be used for free; Codex is free tier; APIs as fallbacks.
    
    requested_complexity = None
    _pressure_suffix = ""
    
    if _CC_MODE and not zero_claude:
        pressure = _get_pressure()
        requested_complexity = complexity  # Save original before pressure downgrade
        complexity, _pressure_suffix = _apply_pressure_downgrade(complexity, pressure)
        
        # Only override routing to /model if pressure is CRITICAL (>=95%).
        # Otherwise always use MCP tools which have better cost optimization.
        _critical = _critical_pressure_reading(pressure)
        if _critical is not None and not _forced:
            # Critical pressure: use direct subscription fallback
            if complexity == "complex":
                # Complex tasks truly need Opus
                _critical_bucket, _critical_value = _critical
                # The proxy's opus tier, never a literal: a hardcoded
                # claude-opus-4-6 outlived the tier it named (plan v16 P0.2).
                # "opus" is Claude Code's own alias if the policy is unreadable.
                try:
                    from llm_router.proxy.tiers import tier_model
                    _opus_id = tier_model("opus") or "opus"
                except ImportError:
                    _opus_id = "opus"
                directive = (
                    f"⚡ SUBSCRIPTION OVERRIDE: {task_type}/{complexity} → /model {_opus_id}"
                    f" [CRITICAL PRESSURE: {_critical_bucket}={_critical_value:.0%}]{_stale_pressure_note()} "
                    f"| Handle directly (subscription included). Do NOT call llm_* tools."
                )
                _debug_log(f"[INVOCATION {invocation_id:.3f}] CRITICAL PRESSURE: routing to Opus")
                _coverage_observed("subscription_override")
                json.dump({"decision": "block", "reason": _prior_violation_notice(previous_unrouted) + directive}, sys.stdout)
                sys.exit(0)

    # ── Activation mode — single source of truth (llm_router.enforce_config) ───────
    # Resolved IDENTICALLY by enforce-route.py so the banner always reflects what
    # the enforcer will actually do. Priority: env > repo .llm_router.yml >
    # ~/.llm-router/routing.yaml > "smart".
    try:
        from llm_router.enforce_config import resolve_enforce_mode
        _resolved_enforce = resolve_enforce_mode()
    except Exception:
        # Graceful fallback if the shared module isn't importable yet (partial
        # install / pre-deploy): env override, else the "smart" default.
        _resolved_enforce = os.environ.get("LLM_ROUTER_ENFORCE", "").strip().lower() or "smart"

    # ── F6 (D-141 C): never name, or hold tools for, a door no provider can serve ──
    # Live 2026-10-16: providers {openrouter, ollama, xai}, no research provider,
    # yet every research prompt got `llm(task="research")` and a held Bash until a
    # dummy llm(task="query") released it. llm_router.task_availability answers
    # from the cached resource map + key names (no network, no config import):
    # unservable -> the documented nearest servable task, or no directive at all.
    # Unknown availability (no/corrupt/stale map) keeps today's directive. A user
    # prefix (P2.7) wins, and zero-Claude keeps its own fail-closed path.
    _unservable_quiet = False
    if not _forced and not zero_claude:
        try:
            with _hl_phase("availability"):
                from llm_router import task_availability as _ta
                _f6_task, _f6_reason = _ta.resolve(task_type)
        except Exception as _exc:  # noqa: BLE001 -- fail open: today's directive
            from llm_router import failopen as _fo
            _fo.record("LR-FO-HOOK-F6-AVAILABILITY", _exc)
            _f6_task, _f6_reason = task_type, "availability_unknown"
        if _f6_task is None:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] F6 UNSERVABLE: "
                       f"task={task_type} -> none reason={_f6_reason}")
            method = f"{method}+unservable"
            _unservable_quiet = True
        elif _f6_task != task_type:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] F6 UNSERVABLE: "
                       f"task={task_type} -> {_f6_task} reason={_f6_reason}")
            method = f"{method}+unservable:{task_type}"
            task_type = _f6_task
            tool = tool_for_task(task_type)

    # Map the resolved mode onto this hook's display vocabulary (shadow|suggest|
    # hard), HONESTLY. "smart" hard-enforces Q&A tasks (query/research/generate/
    # analyze) but is soft for code — so its banner tone must match per task type,
    # never a blanket "you may answer directly" for a task the enforcer will block.
    _qa_task = task_type in ("query", "research", "generate", "analyze")
    # Owner decision 2026-10-01: development Q&A is answered by Claude directly.
    # Measured on hook-routed prompts, local-model answers were acceptable 3-17%
    # of the time vs 60-100% for Sonnet, and 0 of 1,217 drafts were used
    # (~/.rsi/research/routing-experiment-2026-10-01). So a Q&A task is mapped to
    # the passive "shadow" display in EVERY enforce mode: no route directive, no
    # pending state (so enforce-route.py has nothing to hold a tool against) and
    # no draft. Routing + coverage telemetry still run, and zero_claude_edit (it
    # runs earlier, on edit-shaped prompts) is untouched. Code/edit tasks keep
    # their mode semantics. LLM_ROUTER_QA_ROUTING=on restores the old behaviour.
    #
    # Owner decision 2026-10-02 extends the same treatment to the two purely
    # conversational TaskType values TaskType.COORDINATE ("coordinate") and
    # TaskType.INTROSPECT ("introspect") — auto-route.py's own
    # `_is_coordination_task` / `_is_introspection_task` fast paths, both
    # advisory/local-state-only by design (types.py: "direct execution must
    # never fire for task_type == coordinate"). enforce-route.py already
    # exits unconditionally the moment pending.task_type is "coordinate" or
    # "introspect" (no tool is ever actually held for either), so a HARD
    # ENFORCEMENT banner claiming tools are held for them is the identical
    # banner-honesty defect PR #228 fixed for Q&A — fixed here the same way.
    #
    # NOT the same as the separate, older "coordination" (no trailing "e")
    # heuristic bucket scored by score_categories/VALID_CATEGORIES: that
    # bucket stays enforced on purpose for executable asks (a conversational
    # coordination prompt is quieted separately, just below) — a held-out real-traffic sample
    # (n=251, 2026-09-28) showed it is dominated by executable git/deploy
    # commands with an ambiguous target ("merge the PRs in that order"),
    # which correctly redirect to llm_act (test_enf_coordination_bash_names_
    # llm_act.py). Quieting that bucket too would silently defeat that
    # redirect, so it is deliberately left out of this extension.
    _conversational_task = task_type in ("coordinate", "introspect")
    # Owner follow-up 2026-10-02: the older "coordination" bucket is still
    # enforced for EXECUTABLE asks, but a conversational one (planning, status,
    # "rerun X to understand Y" — no concrete command) is answered directly too.
    # See _is_conversational_coordination for the signal and why it is the narrowest.
    if task_type == "coordination" and _is_conversational_coordination(prompt):
        _conversational_task = True
    # Owner decision 2026-12-19 (answer 1א): Q&A routing is ON unless the flag says off,
    # so a fresh install routes questions too; an explicit LLM_ROUTER_QA_ROUTING=off is kept.
    _qa_routing_on = os.environ.get(
        "LLM_ROUTER_QA_ROUTING", "").strip().lower() not in ("0", "off", "false", "no")
    _qa_quiet = _qa_task and not _qa_routing_on and not _forced
    # WRAPUP-1219: coordination/introspection prompts ("should we push now?") need this
    # conversation, so the default-on above does not route them; only an explicit on does.
    _qa_explicit_on = os.environ.get(
        "LLM_ROUTER_QA_ROUTING", "").strip().lower() in ("1", "on", "true", "yes")
    _conversational_quiet = _conversational_task and not _qa_explicit_on and not _forced
    # W10: join the local model's verdict. Only an applied "claude" door (mode on, opus-confident) quiets the
    # hint, the same passive display a quiet Q&A task gets; no verdict changes nothing.
    _verdict_quiet = False
    _door_dec = None
    if _door_pending is not None:
        try:
            with _hl_phase("verdict_wait"):
                _door_dec = _door_pending.decide(task_type=task_type, defer_log=True)
            _verdict_quiet = bool(_door_dec.applied and _door_dec.door == "claude")
            _debug_log(f"[INVOCATION {invocation_id:.3f}] DOOR_VERDICT door={_door_dec.door or '-'} "
                       f"reason={_door_dec.reason} applied={_door_dec.applied} src={_door_dec.verdict.source} "
                       f"ms={_door_dec.verdict.ms}")
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("LR-FO-HOOK-DOOR-VERDICT-DECIDE", _exc)
    if (_qa_quiet or _conversational_quiet or _unservable_quiet or _verdict_quiet
            or _resolved_enforce in ("off", "shadow", "observe")):
        _enforce_mode = "shadow"
    elif _resolved_enforce in ("advise", "advisory"):
        # Route everywhere, but NEVER block and NEVER nag. Distinct from "suggest":
        # advise writes no pending state, so no "prior turn violated routing" notice
        # can fire next turn — the mode is a pure helpful suggestion.
        _enforce_mode = "advise"
    elif _resolved_enforce == "hard":
        _enforce_mode = "hard"
    elif _resolved_enforce == "smart":
        _enforce_mode = "hard" if _qa_task else "suggest"
    else:  # suggest / soft / unknown → soft nudge, never blocks
        _enforce_mode = "suggest"

    # ── Standard external routing directive ───────────────────────────────────
    stale_suffix = (
        f" [⚠️ STALE USAGE DATA >30min — run {route_tool('llm_check_usage')}]"
    ) if _is_pressure_stale() else ""

    # Get selected model for tracking and indicator enhancement
    selected_model, provider = _get_selected_model(task_type, complexity)
    # Never name a model this machine cannot reach (WORKMAC-1220: "-> minimax/MiniMax-Text-01" on a machine
    # with Ollama and a Claude seat only). An unknown availability map leaves the name as it was.
    try:
        from llm_router import task_availability as _ta_sel
        _avail_sel = _ta_sel.available_providers()
        if _avail_sel is not None and provider != "unknown" and provider not in _avail_sel:
            selected_model, provider = "unknown", "unknown"
    except Exception as _exc:  # noqa: BLE001 -- fail open: the name stays
        from llm_router import failopen as _fo
        _fo.record("LR-FO-HOOK-SELECTED-REACHABLE", _exc)

    # Log routing decision for later evaluation. Logging is already pinned to
    # stderr by _init_hook_logging() (audit §2.1), so no stdout guard is needed.
    try:
        with _hl_phase("db_write"):
            log_routing_decision(
                task_type=task_type,
                complexity=complexity,
                classification_method=method,
                selected_model=selected_model,
                provider=provider,
                # chz-surface-ok: telemetry field — logical name keyed to TOOL_MAP for analysis.
                notes=f"routed via {tool}" if tool != TOOL_MAP.get(task_type) else None,
            )
    except Exception as exc:
        # Tracking is best-effort and must never abort routing, but a swallowed
        # failure here means the dashboard silently loses this decision — record
        # it so the gap is diagnosable (CHZ-AUD-029).
        _debug_log(f"[log_routing_decision] tracking failed: {exc!r}")

    # ── Log quota snapshot for per-prompt audit trail ──────────────────────────
    # Increment prompt_sequence counter and log quota state at routing time
    if _CC_MODE and session_id:
        try:
            # Increment prompt_sequence in session_spend.json
            session_spend_path = str(_router_home() / "session_spend.json")
            prompt_sequence = 0
            if os.path.exists(session_spend_path):
                try:
                    with open(session_spend_path, "r", encoding="utf-8") as f:
                        spend_data = json.load(f)
                        prompt_sequence = spend_data.get("prompt_sequence", 0)
                except Exception:
                    pass
            
            prompt_sequence += 1
            
            # Update session_spend.json with new prompt_sequence
            if os.path.exists(session_spend_path):
                try:
                    with open(session_spend_path, "r", encoding="utf-8") as f:
                        spend_data = json.load(f)
                    spend_data["prompt_sequence"] = prompt_sequence
                    tmp = session_spend_path + ".tmp"
                    with _priv_open(tmp, "w") as f:
                        json.dump(spend_data, f)
                    os.replace(tmp, session_spend_path)
                except Exception:
                    pass
            
            # Log quota snapshot (fire-and-forget)
            db_path = str(_router_home() / "usage.db")
            pressure = _get_pressure() if _CC_MODE else {"session_pct": 0.0, "weekly_pct": 0.0, "sonnet_pct": 0.0}
            was_downgraded = requested_complexity is not None and requested_complexity != complexity
            with _hl_phase("db_write"):
                _log_quota_snapshot_sync(
                    session_id=session_id,
                    prompt_sequence=prompt_sequence,
                    prompt_hash=None,  # Could add prompt hash here if needed
                    pressure=pressure,
                    routing_decision_id=None,  # Hook doesn't have access to this
                    final_model=selected_model,
                    final_provider=provider,
                    complexity_requested=requested_complexity,
                    complexity_used=complexity,
                    was_downgraded=was_downgraded,
                    db_path=db_path,
                )
        except Exception:
            pass  # Silent failure — quota snapshot is optional enhancement

    # ── Session Context Accumulator: record this prompt ────────────────────────
    # Fail-open everywhere: any failure recording/reading session context must
    # never block or alter the routing decision. task_type is fully resolved by
    # this point (see the classification if/elif chain above).
    if session_id:
        try:
            from llm_router import session_store as _session_store
            with _hl_phase("session_io"):
                _session_store.record_event(
                    session_id,
                    "user_prompt",
                    prompt,
                    role="user",
                    task_type=task_type,
                )
        except Exception as _exc:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-SESSION-RECORD", _exc)
            pass

        # S2-2: and Claude's answers to the PREVIOUS prompts, which nothing else
        # records. This is the only point in the lifecycle where the transcript is
        # already open and the turns before this one are complete, so it is where
        # the other half of the conversation gets persisted. Fail-open.
        try:
            with _hl_phase("session_io"):
                # ONE parse of the transcript tail per prompt, shared by the persist
                # below, the draft-usage audit and the draft's own history (D-171 A1).
                _cc_turns = _read_cc_turns(hook_input.get("transcript_path", ""))
                _n = _persist_assistant_turns(
                    hook_input.get("transcript_path", ""), session_id, current_prompt=prompt,
                    cc_turns=_cc_turns,
                )
            if _n:
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] PERSISTED {_n} Claude turn(s) to session store"
                )
        except Exception as _exc:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-ASSISTANT-TURNS", _exc)
            pass

        # Judge the PREVIOUS invocation's draft, now that the turn it produced is
        # complete. This is the only point in the lifecycle where that is true and
        # the transcript is already open. A draft that was injected and then
        # discarded is not routed work, and counting it as such is what let a
        # session read as fully routed while quota went 49% -> 79%.
        try:
            from llm_router.hooks import draft_usage as _draft_usage

            with _hl_phase("session_io"):
                _verdict = _draft_usage.audit(
                    session_id,
                    _last_assistant_text(hook_input.get("transcript_path", ""), cc_turns=_cc_turns),
                )
            if _verdict is not None:
                _outcome, _rec = _verdict
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] DRAFT {_outcome.upper()}: "
                    f"the draft from invocation {_rec.get('invocation_id')} "
                    f"({_rec.get('model')}) was "
                    f"{'relayed as the answer' if _outcome == _draft_usage.USED else 'discarded; Claude answered instead'}"
                )
        except Exception:
            pass

    # ── Phase 1: Direct Execution (0 subscription tokens) ──────────────────────
    # Try to handle the prompt directly from the hook by calling models via HTTP.
    # If successful, return {"decision": "block"} so Claude never sees the prompt.
    # Standard mode falls through to contextForAgent if external execution
    # cannot complete. Strict zero-Claude mode blocks instead.
    _direct_enabled = os.environ.get("LLM_ROUTER_DIRECT_EXECUTION", "true").lower() in ("1", "true", "yes", "on")
    # O: remembered separately — gates below also clear _direct_enabled, and each
    # logs its own reason; only THIS one may be reported as "disabled by env".
    _direct_env_on = _direct_enabled
    
    # v2.6.1 disabled direct execution outright here, on the premise that "the
    # direct hook is stateless". That premise expired: the hook now relays
    # conversation history, builds session context, and retrieves OKF documents.
    # Hard-disabling short-circuited all three — the OKF / session / tool-loop
    # rescue ladder below sits behind `if _direct_enabled`, so a continuation like
    # "keep going into W3" never reached the machinery built to resolve exactly
    # that. Measured 2026-09-14: 7 of 25 real prompts, the single largest reason
    # no draft was produced.
    #
    # A continuation is still context-DEPENDENT — it points at the previous turn —
    # so it is routed into the same gate as any other context-dependent prompt
    # rather than waved through. If nothing resolves the reference, that gate
    # disables direct execution and the behaviour is unchanged.
    _inherits_context = method in ("context-inherit", "code-context-inherit")
    if _inherits_context and not zero_claude:
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] CONVERSATIONAL CONTEXT: "
            "continuation — resolving through the context-dependent gate"
        )

    # v0.7.0: Disable direct execution for context-DEPENDENT prompts. A stateless
    # routed model can't see the user's files/repo/history/state, so a pre-generated
    # draft would be fabrication. Leave these for Claude (it has context + tools);
    # also saves the wasted local-model call. (zero_claude mode still routes.)
    #
    # OKF-INDEX-01: the gate now asks whether the model would ACTUALLY be blind,
    # rather than assuming it. Measured on 376 real prompts from this machine, the
    # gate skips ~48% — and reading them confirmed they genuinely do reference local
    # state, so widening the gate is not the answer. Retrieving what they reference
    # is. When `okf index` has put the repo in the store and the prompt names
    # something in it, the routed model gets that material and the prompt stops
    # being unanswerable. Retrieval is deliberately high-precision (an exact,
    # distinctive symbol or path token), so an empty result is the common case and
    # the gate still closes on it.
    _okf_docs = []
    _grounding_notice = ""
    if _direct_enabled and not zero_claude and (
        _is_context_dependent(prompt) or _inherits_context
    ):
        try:
            from llm_router import okf as _okf
            with _hl_phase("okf"):  # named so the next latency pass sees it (was unphased: ~1 s)
                _okf_docs = _okf.find_relevant(prompt)
        except Exception as _exc:  # noqa: BLE001 — retrieval must never break routing
            _okf_docs = []
            _debug_log(f"[INVOCATION {invocation_id:.3f}] OKF LOOKUP FAILED: {_exc}")
        if _okf_docs and not _okf_covers_prompt(prompt, _okf_docs):
            # D-2: retrieved, but nothing in it mentions what the prompt names.
            _debug_log(
                f"[INVOCATION {invocation_id:.3f}] OKF RESCUE DECLINED: "
                f"{len(_okf_docs)} doc(s) retrieved but none covers the prompt's "
                f"subject — retrieval found related material, not an answer"
            )
            _okf_docs = []
        if _okf_docs:
            _debug_log(
                f"[INVOCATION {invocation_id:.3f}] OKF RESCUE: context-dependent but "
                f"{len(_okf_docs)} doc(s) retrieved "
                f"({', '.join(d.title for d in _okf_docs)}) — routing WITH context"
            )
        else:
            # S2-5: the prompt names nothing, but it may still POINT at something
            # the conversation can resolve. "commit this and show me the demo
            # again" is unanswerable from documents and perfectly answerable from
            # the exchange it follows. Requires a prior assistant turn — a store of
            # the user's own prompts records what was asked, never what was
            # concluded, and the conclusion is the half being pointed at.
            _rescue_ctx = _session_context_rescue(prompt, session_id or "")
            if _rescue_ctx:
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] SESSION RESCUE: context-dependent "
                    f"but {len(_rescue_ctx)} chars of conversation resolve it — "
                    f"routing WITH context"
                )
            elif _tool_loop_rescue(prompt, task_type):
                # The prompt points at local state AND is tool-shaped. The agent
                # loop can go read what it points at, so the gate's premise —
                # that the routed model would be answering blind — does not hold.
                # The tool branch below re-tests the same predicate, so this
                # rescue and that branch cannot disagree about which path runs.
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] TOOL LOOP RESCUE: context-dependent "
                    f"but tool-shaped — routing to the local agent loop"
                )
            else:
                _direct_enabled = False
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: context-dependent prompt"
                )

    # Coordination prompts are advisory-only in ALL modes (including
    # zero-Claude): the direct path has no subagents, so a pre-generated
    # answer to "coordinate three agents to X" would fabricate parallel
    # work that never happened. Claude (or the user) must do the actual
    # orchestration; we only surface the classification.
    if _direct_enabled and task_type == "coordinate":
        _direct_enabled = False
        _debug_log(f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: coordination task (advisory-only)")

    # Every branch that can skip routing logs WHY. This one did not, and that
    # cost a day: `ENFORCE=off`/`shadow` accounted for 28.5% of one day's
    # prompts while being completely invisible in the log, so the routing rate
    # looked like a code regression for as long as nobody ran the hook under
    # all four modes side by side. The invariant, enforced by
    # tests/test_routing_outcome_logged.py: an invocation that logs
    # `prompt_len=` logs exactly one terminal outcome.
    # U (2026-09-25): drafts only for QUESTIONS. The hook drafted for every task
    # type and Claude used 0 of 1,191 drafts; for a code or instruction turn a
    # draft only adds latency, since Claude does the work either way. The
    # quota-saving path is Claude calling llm(...) itself (smart enforcement).
    # Zero-Claude still drafts everything — there the draft IS the answer.
    _draft_tasks = os.environ.get("LLM_ROUTER_DRAFT_TASKS", "query,research").strip().lower()
    if (_direct_enabled and _draft_tasks != "all" and not _zero_claude_enabled()
            and task_type not in {t.strip() for t in _draft_tasks.split(",")}):
        _direct_enabled = False
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: drafts only for questions "
            f"(task={task_type}; LLM_ROUTER_DRAFT_TASKS=all drafts everything)"
        )

    # I5 + NS4: drafting/direct reverts itself when its class keeps failing.
    # quality_breaker.should_route("drafts", ...) DELEGATES to the existing I5
    # streak-based auto-revert (hooks/draft_usage.py) unchanged; the "direct"
    # (zero-Claude replacement) lever runs the generic failure-rate breaker.
    # Checked only where a draft/direct call would otherwise run.
    _reverted = None
    _qb_decision = None
    if _direct_enabled and _enforce_mode not in ("shadow", "off"):
        try:
            from llm_router import quality_breaker as _quality_breaker
            _qb_lever = "direct" if _zero_claude_enabled() else "drafts"
            _qb_decision = _quality_breaker.should_route(_qb_lever, task_type)
            if not _qb_decision.allowed:
                _reverted = _qb_decision.n or 1
        except Exception:
            _reverted = None
            _qb_decision = None

    if not _direct_env_on:
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: direct execution "
            f"disabled by env (LLM_ROUTER_DIRECT_EXECUTION)"
        )
    elif not _direct_enabled:
        pass  # a gate above cleared it and already logged its own DIRECT SKIP
    elif _enforce_mode in ("shadow", "off"):
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: enforcement "
            f"disabled (mode={_enforce_mode})"
        )
    elif _reverted:
        _reason = (_qb_decision.reason if _qb_decision is not None else
                   f"auto-revert — the last {_reverted} drafts were all unused "
                   f"(delete draft_streak.json to resume)")
        _debug_log(
            f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: {_reason}"
        )

    if _direct_enabled and _enforce_mode not in ("shadow", "off") and not _reverted:
        try:
            from llm_router.hooks.chain_builder import (
                build_chain as _build_direct_chain,
                get_current_pressure as _get_direct_pressure,
                needs_claude_tools as _needs_claude_tools,
            )
            from llm_router.hooks.direct_executor import execute_chain as _execute_chain

            _zone, _raw_pct = _get_direct_pressure()
            # P: the DRAFT chain for a research-tagged prompt without a web signal
            # is built as a question; the routing hint below is unchanged.
            _draft_task = ("query" if task_type == "research" and not _needs_web(prompt)
                           else task_type)
            # D-114/D-115: zero-Claude has no host Claude fallback for Q&A, so it keeps
            # local as a last resort. Normal mode calls build_chain exactly as before.
            if zero_claude:
                _direct_chain = _build_direct_chain(
                    complexity, _zone, _draft_task, qa_last_resort=True)
            else:
                _direct_chain = _build_direct_chain(complexity, _zone, _draft_task)

            # #3: a DRAFT must NEVER hit a paid API. build_chain can include paid
            # externals (gemini/openai); routing a pre-generated draft there is
            # exactly the overspend that made routing net-negative (a $0.10 gpt-4o
            # draft). Filter the draft chain to free/local tiers only. If that
            # leaves the chain empty, no draft is generated and we fall through to
            # Claude — the correct outcome (a free draft or none, never a paid one).
            if os.environ.get("LLM_ROUTER_FREE_TIER_DRAFTS", "on").strip().lower() not in ("0", "off", "false", "no"):
                _before = len(_direct_chain)
                _direct_chain = _free_tier_draft_chain(_direct_chain)
                if len(_direct_chain) != _before:
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] FREE-TIER DRAFT: "
                        f"dropped {_before - len(_direct_chain)} paid provider(s) from draft chain"
                    )

            if _forced:
                try:
                    _direct_chain = [
                        entry for entry in _direct_chain
                        if entry.provider == _forced_provider
                    ]
                except Exception as exc:
                    from llm_router import failopen as _fo
                    _fo.record("LR-FO-HOOK-PREFIX", exc)

            _debug_log(
                f"[INVOCATION {invocation_id:.3f}] DIRECT: zone={_zone} "
                f"pressure={_raw_pct:.0f}% needs_tools={_needs_claude_tools(prompt, task_type)} "
                f"chain={[f'{m.provider}/{m.model}' for m in _direct_chain]}"
            )
            try:
                from llm_router import trace as _t
                _t.emit("route.decision", invocation=f"{invocation_id:.3f}",
                        task_type=task_type, complexity=complexity,
                        method=method, zone=_zone, pressure_pct=round(_raw_pct),
                        needs_tools=_needs_claude_tools(prompt, task_type),
                        chain=[f"{m.provider}/{m.model}" for m in _direct_chain],
                        enforce_mode=_enforce_mode, zero_claude=zero_claude)
            except Exception:
                pass

            _relay_off = os.environ.get(
                "LLM_ROUTER_HISTORY_RELAY", "on"
            ).strip().lower() in ("0", "off", "false", "no")
            _pack = None
            if _direct_chain:
                try:
                    from llm_router.context_pack import build_pack
                    from llm_router.hooks.direct_executor import _local_num_ctx

                    _pack_target = _privacy_target(_direct_chain)
                    _pack = build_pack(
                        prompt, session_id=session_id or None,
                        transcript_path=hook_input.get("transcript_path") or None,
                        project_root=hook_input.get("cwd") or os.getcwd(),
                        target_window=(_local_num_ctx(_direct_chain[0].model) or 8192),
                        door="hook", target_provider=_pack_target,
                    )
                except Exception:
                    _pack = None  # Fail-open: keep the previous context path.

            _session_ctx: str | None = None
            if _pack:
                _session_ctx = _pack.system or None
            elif session_id:
                try:
                    from llm_router import session_store as _session_store
                    _session_ctx = _session_store.build_session_context(
                        session_id,
                        max_tokens=_draft_context_budget(),
                        task_type=task_type,
                        query=prompt,
                        target_provider=_privacy_target(_direct_chain),
                    )
                except Exception:
                    _session_ctx = None

            # OKF-INDEX-01: prepend the docs that rescued this prompt from the gate.
            # Without this the rescue above would route a prompt on the STRENGTH of
            # retrieved context and then not send it — the worst of both, and
            # exactly the fabrication the gate was protecting against.
            if _okf_docs:
                try:
                    from llm_router.context_injection import render_block
                    _okf_block = render_block(_okf_docs)
                    _session_ctx = (
                        f"{_okf_block}\n\n{_session_ctx}" if _session_ctx else _okf_block
                    )
                except Exception as _exc:  # noqa: BLE001
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] OKF INJECT FAILED: {_exc}"
                    )
                    # The rescue is only valid if the material actually ships.
                    _direct_enabled = False

            _agent_ctx = _session_ctx
            if _pack:
                _recent_ctx = "\n\n".join(
                    f"[{turn['role']}]\n{turn['content']}" for turn in _pack.recent
                ) if not _relay_off else ""
                _agent_ctx = "\n\n".join(
                    part for part in (_session_ctx, _recent_ctx) if part
                ) or None
            _ground_ctx = (_agent_ctx or "") if _pack else (_session_ctx or "")
            # The pack already carried the project layer: executors must not inject it again.
            _okf_kw = {"okf_inject": False} if _pack and _pack.project else {}

            _direct_result = None
            # GH#57: wall-clock for the DIRECT attempt, so a timeout can be
            # reported with a real number instead of a bare 'it failed'.
            _direct_started = time.time()
            _direct_elapsed_s = 0.0

            if not _direct_chain:
                # All providers were paid and got filtered out → no free draft to
                # make. Falls through to Claude (which has context + tools).
                _debug_log(f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: no free-tier model available")
            elif _needs_claude_tools(prompt, task_type):
                # File-op task — use agent loop (Ollama with tool calling).
                # I4c: a QUESTION that names a file is still a question — it
                # drafts read-only, where an answer from the injected context is
                # allowed. Live, the write loop (which must call a tool) spent
                # the whole 55s wandering on one.
                from llm_router.hooks.direct_executor import execute_agent as _execute_agent
                # phase "draft_chain" = wall time of the whole draft chain: ollama,
                # codex and gemini_cli, plus paid models when
                # LLM_ROUTER_FREE_TIER_DRAFTS=off. Not named "ollama": a slow Codex or
                # Gemini-CLI draft must not be reported as an Ollama call.
                with _hl_phase("draft_chain"):
                    _direct_result = _execute_agent(
                        prompt, _direct_chain, timeout=60, context=_agent_ctx,
                        deadline_s=_loop_deadline(),
                        project_root=hook_input.get("cwd") or os.getcwd(),
                        session_id=session_id,
                        read_only=task_type in ("query", "research", "analyze"),
                        **_okf_kw,
                    )
                if _direct_result:
                    _debug_log(f"[INVOCATION {invocation_id:.3f}] AGENT LOOP SUCCESS")
            else:
                # Q&A task — simple text-in/text-out call. Feed recent
                # conversation history so a bypassed context-dependent turn is
                # answered with context, not blind (audit §2.5). Best-effort:
                # an unreadable transcript yields [] and the stateless path.
                # Privacy gate (audit P2): LLM_ROUTER_HISTORY_RELAY=off keeps direct
                # execution but never sends transcript turns to external models.
                if _relay_off:
                    _history = []
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] HISTORY RELAY OFF (privacy gate)"
                    )
                elif _pack:
                    _history = list(_pack.recent)
                else:
                    with _hl_phase("session_io"):
                        _history = _load_conversation_history(
                            hook_input.get("transcript_path", ""), prompt,
                            session_id=session_id, cc_turns=_cc_turns,
                        )
                _draft_root = hook_input.get("cwd") or os.getcwd()
                # I4: the draft may open files. Read-only — it answers before
                # Claude sees the prompt, so it may look at the repo, never
                # change it. A loop that produces nothing in time falls through
                # to the text chain below, inside the same hook deadline.
                if _local_agent_loop_enabled():
                    from llm_router.hooks.direct_executor import execute_agent as _execute_agent
                    with _hl_phase("draft_chain"):
                        _direct_result = _execute_agent(
                            prompt, _direct_chain, project_root=_draft_root,
                            timeout=OLLAMA_TIMEOUT, context=_agent_ctx,
                            deadline_s=_readonly_draft_deadline(), read_only=True,
                            session_id=session_id, **_okf_kw,
                        )
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] READ-ONLY DRAFT LOOP: "
                        f"{'answered' if _direct_result else 'nothing, text chain next'}"
                    )
                if not _direct_result:
                    with _hl_phase("draft_chain"):
                        _direct_result = _execute_chain(
                            prompt, _direct_chain, task_type,
                            timeout=OLLAMA_TIMEOUT, history=_history, context=_session_ctx,
                            deadline_s=_hook_deadline(),
                            # I1: the session store and a scoped semantic index.
                            session_id=session_id,
                            root=_draft_root,
                            **_okf_kw,
                        )

            # S2-6: a draft that cites a file nobody mentioned and that does not
            # exist is not a weak answer, it is a fabricated one — and Stage 2 made
            # the model far more willing to answer. Reject it and let Claude take
            # the turn; a fallthrough costs a routing opportunity, relaying costs
            # the user's trust in every routed answer.
            if _direct_result and not _draft_is_relayable(
                getattr(_direct_result, "text", "") or "", _ground_ctx, prompt
            ):
                _bad = _grounding_violations(
                    getattr(_direct_result, "text", "") or "", _ground_ctx, prompt
                )
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] DRAFT REJECTED (ungrounded): "
                    f"cites {', '.join(_bad)} — falling through to Claude"
                )
                # Phase 3(b): say so, rather than only logging it. A discarded draft
                # is otherwise indistinguishable from a cheap model that simply did
                # not answer — which is how a false-positive guard hides, and how
                # the symbol check ran at a 3-in-4 false-rejection rate for a while
                # without anyone noticing. It is also the one capability here that
                # no competitor has, and it was invisible.
                _cited = ", ".join(_bad[:3]) if _bad else "something not in the repo"
                _grounding_notice = (
                    "🛡  A local draft was discarded before you saw it: it cited "
                    f"{_cited}, which exists neither in the material it was given "
                    "nor in this repository. Answering directly instead.\n"
                    "   Disable with LLM_ROUTER_GROUNDING_CHECK=off."
                )
                _direct_result = None

            if _direct_result:
                _debug_log(
                    f"[INVOCATION {invocation_id:.3f}] DIRECT SUCCESS: "
                    f"model={_direct_result.model.provider}/{_direct_result.model.model} "
                    f"latency={_direct_result.latency_ms}ms "
                    f"files_read={len(getattr(_direct_result, 'files_read', ()) or ())}"
                )
                # DIRECT SUCCESS says a draft was PRODUCED, not that it was used.
                # Note it so the next invocation can judge it against the reply
                # that followed — see hooks/draft_usage.py. Fail-open.
                try:
                    from llm_router.hooks import draft_usage as _draft_usage
                    _draft_usage.record_draft(
                        session_id, invocation_id,
                        f"{_direct_result.model.provider}/{_direct_result.model.model}",
                    )
                except Exception:
                    pass
                # Visible UI signal — Claude Code surfaces stderr from
                # UserPromptSubmit hooks under "UserPromptSubmit:hook success:",
                # giving the user a real-time view of which model handled each
                # routed turn. The data was already in additionalContext, but
                # additionalContext goes to Claude, not the user's session UI.
                # Opt-out: LLM_ROUTER_ROUTE_BANNER=off (env var).
                if os.environ.get("LLM_ROUTER_ROUTE_BANNER", "on").strip().lower() not in ("0", "off", "false", "no"):
                    try:
                        from llm_router.hooks.response_formatter import _format_latency
                        _lat = _format_latency(_direct_result.latency_ms)
                        _toks = (_direct_result.input_tokens or 0) + (_direct_result.output_tokens or 0)
                        print(
                            f"🎯 LLM Router routed → {_direct_result.model.provider}/{_direct_result.model.model} "
                            f"· {task_type}/{complexity} · {_lat} · {_toks} tokens",
                            file=sys.stderr,
                        )
                    except Exception:
                        # Never let UI presentation block the routing decision.
                        pass
                # Persist into usage + routing_decisions so DIRECT-routed turns
                # show up in the routing view / summary, not just the savings
                # dashboard. The MCP-tool path writes these tables via
                # cost.log_usage / cost.log_routing_decision; the DIRECT path
                # historically did not, leaving both tables frozen whenever the
                # hook answered prompts inline. Fire-and-forget — swallows all
                # errors so it can never block the routing decision.
                # Choose render mode: "echo" passes through Claude for natural display,
                # "block" uses zero-cost warning-styled display. "auto" (the
                # P1 truthful-routing default) resolves to "block" for drafts
                # answering self-contained prompts — outside zero-claude that is
                # the only way a draft reaches this point, given the
                # context-dependent gate above — and defensively falls back to
                # advisory "echo" if that invariant is ever violated.
                from llm_router.hooks.response_formatter import (
                    RENDER_MODE as _render_mode,
                    build_echo_output as _build_echo,
                    build_block_output as _build_block,
                )
                # CHZ-DRAFT-01 / RED2-01: block mode (turn replacement) only in
                # zero-Claude; otherwise advisory echo. See _resolve_auto_render_mode.
                _render_mode = _resolve_auto_render_mode(_render_mode, zero_claude)
                # RED1-5-03: derive blocking PURELY from the already-resolved mode.
                # _resolve_auto_render_mode has already applied the zero_claude gate
                # (auto → block only when zero_claude; explicit echo/block honored
                # unchanged). Re-testing zero_claude here force-blocked an operator's
                # explicit LLM_ROUTER_RENDER_MODE=echo whenever LLM_ROUTER_ZERO_CLAUDE was
                # also set — bypassing Claude with an unverified draft in exactly the
                # advisory-only config the operator opted into. "echo" never blocks.
                _turn_blocked = _render_mode != "echo"
                # Rolling per-session transcript shard (audit §2.5/P2) — ONLY for a
                # turn the hook ANSWERED. W (2026-09-25): writing it for every draft
                # recorded discarded echo-mode hints as assistant turns; they were
                # persisted as `claude_answer` and fed to later drafts as fact.
                if _turn_blocked:
                    _append_transcript_shard(session_id, prompt, _direct_result.text)
                try:
                    from llm_router import trace as _t
                    _t.emit("route.outcome", invocation=f"{invocation_id:.3f}",
                            model=f"{_direct_result.model.provider}/{_direct_result.model.model}",
                            render_mode=_render_mode,
                            substituted=_turn_blocked,
                            latency_ms=_direct_result.latency_ms,
                            input_tokens=_direct_result.input_tokens,
                            output_tokens=_direct_result.output_tokens)
                except Exception:
                    pass
                # Persist savings — fire-and-forget; helper swallows all errors.
                # Without this call, sessions that route exclusively to DIRECT
                # providers (Ollama, Gemini, OpenAI) show $0.00 saved in the
                # session-end summary because savings_log.jsonl never gets
                # appended to.
                #
                # It sits BELOW _turn_blocked deliberately. It used to run ~39
                # lines earlier, unconditionally, which credited an
                # Opus-equivalent baseline for every draft produced — including
                # the echo-mode drafts Claude then answered over at full price.
                # Measured 2026-09-12: $0.426410 booked for drafts the debug log
                # recorded as DRAFT UNUSED. `realized` carries the verdict; a
                # non-realized call still writes a row, at zero.
                try:
                    from llm_router.hooks.savings_logger import log_direct_savings
                    log_direct_savings(
                        result=_direct_result,
                        task_type=task_type,
                        complexity=complexity,
                        session_id=session_id,
                        realized=_turn_blocked,
                    )
                except Exception as _exc:
                    from llm_router import failopen as _fo
                    _fo.record("CHZ-FO-HOOK-SAVINGS-LOG", _exc)
                    pass
                # Persist into usage + routing_decisions ONLY for turns that
                # actually bypass Claude (audit P1): an echo turn still consumes
                # a full Claude turn, so counting it as a "saving" inflates the
                # dashboard. Fire-and-forget — swallows all errors so it can
                # never block the routing decision.
                if _turn_blocked:
                    try:
                        from llm_router.hooks.savings_logger import log_direct_to_db
                        log_direct_to_db(
                            result=_direct_result,
                            prompt=prompt,
                            task_type=task_type,
                            complexity=complexity,
                            classifier_type=method,
                            session_id=session_id,
                            layer=_cls_layer, confidence=_cls_conf,
                        )
                    except Exception as _exc:
                        from llm_router import failopen as _fo
                        _fo.record("CHZ-FO-HOOK-SAVINGS-DB", _exc)
                        pass
                # Session Context Accumulator: record this routed Q&A so later
                # turns (in this session or a future one) have real prior
                # answers to draw on instead of fabricating. Unconditional on
                # render mode (unlike log_direct_to_db above) — the routed
                # model really did produce this answer regardless of whether
                # it's shown via block or echo, and future context should
                # reflect that. Fire-and-forget.
                # A draft becomes the next turn's context, so the bar for
                # REMEMBERING it is higher than the bar for showing it once.
                _memorable, _why_not = (True, "")
                try:
                    from llm_router.grounding import draft_is_memorable
                    _memorable, _why_not = draft_is_memorable(_direct_result.text or "")
                except Exception as _exc:                            # noqa: BLE001
                    from llm_router import failopen as _fo
                    _fo.record("CHZ-FO-HOOK-DRAFT-MEMORABLE", _exc)
                    pass
                if not _memorable:
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] DRAFT NOT REMEMBERED: "
                        f"{_why_not} — shown this turn, kept out of session context"
                    )
                if session_id and _memorable:
                    try:
                        from llm_router import session_store as _session_store
                        _session_store.record_event(
                            session_id,
                            "routed_qa",
                            _direct_result.text,
                            role="assistant",
                            task_type=task_type,
                            tool=tool,
                            model=f"{_direct_result.model.provider}/{_direct_result.model.model}",
                        )
                    except Exception as _exc:
                        from llm_router import failopen as _fo
                        _fo.record("CHZ-FO-HOOK-SESSION-ROUTED-QA", _exc)
                        pass
                _violation_notice = _prior_violation_notice(previous_unrouted)
                # Audit §2.3: under zero-Claude a SUCCESSFUL route must bypass
                # Claude (block), never fall to the advisory echo path — otherwise
                # "strict" leaks on success. Echo remains advisory-only for
                # non-zero-Claude turns.
                if not _turn_blocked:
                    _output = _build_echo(_direct_result, task_type, complexity)
                    # Include violation notice in contextForAgent for echo mode
                    if _violation_notice:
                        _ctx_key = "contextForAgent" if "contextForAgent" in _output.get("hookSpecificOutput", {}) else "additionalContext"
                        _output["hookSpecificOutput"][_ctx_key] = (
                            _violation_notice + "\n\n" +
                            _output["hookSpecificOutput"][_ctx_key]
                        )
                    # Append the every-N-prompts mini-summary widget when
                    # this turn happened to be the Nth.
                    if _mini_summary_block:
                        _ctx_key = "contextForAgent" if "contextForAgent" in _output.get("hookSpecificOutput", {}) else "additionalContext"
                        _output["hookSpecificOutput"][_ctx_key] = (
                            _output["hookSpecificOutput"][_ctx_key] + "\n\n" + _mini_summary_block
                        )
                else:
                    _output = _build_block(_direct_result, task_type, complexity)
                    if _violation_notice:
                        _output["reason"] = _violation_notice + "\n" + _output["reason"]
                    if _mini_summary_block:
                        _output["reason"] = _output["reason"] + "\n\n" + _mini_summary_block
                    # The ONLY debug-log record that this turn was replaced by the
                    # routed answer (block emitted, Claude not invoked). northstar
                    # keys `direct` units on it; the other ZERO_CLAUDE* lines are
                    # declines/failures and must not count (#212 audit).
                    _debug_log(
                        f"[INVOCATION {invocation_id:.3f}] ZERO_CLAUDE REPLACED: "
                        f"render_mode={_render_mode} "
                        f"model={_direct_result.model.provider}/{_direct_result.model.model}"
                    )
                _coverage_observed(str(tool))
                json.dump(_normalize_output_for_platform(_output, hook_input), sys.stdout)
                sys.exit(0)
            else:
                if zero_claude:
                    _debug_log(f"[INVOCATION {invocation_id:.3f}] ZERO_CLAUDE DIRECT_FAILED")
                else:
                    _debug_log(f"[INVOCATION {invocation_id:.3f}] DIRECT FAILED: falling through to Claude")
                _direct_elapsed_s = time.time() - _direct_started
                # GH#57: record the attempt so the failure stops being invisible.
                # Routing still works here (it falls through to Claude), which is
                # exactly why nobody noticed the local path never succeeded.
                try:
                    from llm_router.direct_diagnostics import (
                        looks_like_timeout as _looks, record_sample as _rec,
                    )
                    # T-23: this passed `timed_out=True` unconditionally, for
                    # EVERY direct failure — "no free model" and a grounding
                    # rejection both take ~0s and were filed as timeouts. 17 of
                    # 20 live samples read `elapsed_s: 0.0, timed_out: true`, so
                    # the p90 of "timeout durations" was ~0 and `doctor` advised
                    # LLM_ROUTER_OLLAMA_TIMEOUT=0 — which makes every call fail
                    # instantly. Advice that causes the problem it diagnoses.
                    _rec(_direct_elapsed_s, timed_out=_looks(_direct_elapsed_s))
                except Exception as _exc:
                    from llm_router import failopen as _fo
                    _fo.record("CHZ-FO-HOOK-DIRECT-SAMPLE", _exc)
                    pass
        except ImportError:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] DIRECT SKIP: modules not available")
        except Exception as _direct_err:
            _debug_log(f"[INVOCATION {invocation_id:.3f}] DIRECT ERROR: {_direct_err}")

    if zero_claude:
        _debug_log(f"[INVOCATION {invocation_id:.3f}] ZERO_CLAUDE BLOCKED_EXTERNAL_FAILURE")
        if not _direct_enabled:
            failure_reason = "direct external execution is disabled"
        elif _enforce_mode in ("shadow", "off"):
            failure_reason = f"enforcement mode `{_enforce_mode}` does not execute external responses directly"
        else:
            failure_reason = "no configured external direct-execution route completed successfully"
        _block_zero_claude(failure_reason, task_type, complexity)

    # ── CHZ-SURF-01: logical name → invocable name, at the display boundary ───
    # `tool` stays LOGICAL everywhere above: it is what gets persisted by
    # _save_last_route (so context-inheritance still matches), written into the
    # pending enforcement state (enforce-route.py resolves it on its own side),
    # and reported to telemetry. Translating it earlier would poison all three.
    # From here down the value is user-visible, so it must name something the
    # caller can actually invoke on THIS server's tool surface.
    # Never append arguments to it as f"{tool_disp}(prompt=…)": under the consolidated tier it is
    # already `llm(task="code")`, so that would emit the uncallable `llm(task="code")(prompt=…)`.
    tool_disp = route_tool(tool)

    if _enforce_mode == "shadow":
        # Passive observation — no pending state, no blocking
        if _qa_quiet:
            # Names no tool and no model: nothing here invites a route.
            directive = (
                f"👁 OBSERVATION [qa-direct]: {task_type}/{complexity} — "
                f"Q&A is answered directly; no routing directive."
            )
            indicator = f"👁 {task_type}/{complexity} — answered directly"
        elif _conversational_quiet:
            # Same honesty fix, for coordinate/introspect: names no tool and
            # no model, since enforce-route.py will never hold one for them.
            directive = (
                f"👁 OBSERVATION [conversational-direct]: {task_type}/{complexity} — "
                f"coordination/introspection prompts are answered directly; "
                f"no routing directive."
            )
            indicator = f"👁 {task_type}/{complexity} — answered directly"
        elif _unservable_quiet:
            # F6: names no tool, so nothing invites a call that cannot succeed.
            directive = (
                f"👁 OBSERVATION [no-provider]: {task_type}/{complexity} — no provider "
                f"on this machine can serve this task; no routing directive."
            )
            indicator = f"👁 {task_type}/{complexity} — no provider, answered directly"
        elif _verdict_quiet:
            # W10: the local classifier kept this on Claude. Names no tool and no model, and does not say "would
            # route" (the generic observation line below would, for a prompt that was deliberately not routed).
            _vp = getattr(getattr(_door_dec, "verdict", None), "confidence", None)
            directive = (
                f"👁 OBSERVATION [local-verdict]: {task_type}/{complexity} — the local classifier rates this "
                f"opus-level{f' (p_max {_vp:.2f})' if isinstance(_vp, float) else ''}; handle it directly; "
                f"no routing directive."
            )
            indicator = f"👁 {task_type}/{complexity} — local verdict: opus-level, answered directly"
        else:
            directive = (
                f"👁 OBSERVATION [{_enforce_mode}]: ✨ {task_type}/{complexity} ✨ "
                f"would route to {tool_disp} → 🧠 {selected_model} [via {method}{stale_suffix}]"
            )
            indicator = f"👁 {task_type}/{complexity} ✨ {tool_disp} → 🧠 {selected_model}"
        write_pending = False
    elif _enforce_mode == "advise":
        # Advise: a friendly suggestion that never blocks and never nags. No pending
        # state is written, so no violation notice can follow on the next turn.
        _est = _estimate_prompt_tokens(prompt)
        _tok = f" · ~{_est} tok" if _est else ""
        directive = (
            f"⚡ ROUTE (advise): {task_type}/{complexity} → try {tool_disp} → 🧠 {selected_model}{_tok} "
            f"[via {method}{stale_suffix}]\n"
            f"   Suggestion only — nothing is blocked. If {tool_disp} can handle it, prefer it to "
            f"save Claude quota; otherwise just do the task yourself. Never fabricate a routed "
            f"answer — call the tool or handle it directly."
        )
        indicator = f"⚡ {task_type}/{complexity} → {tool_disp} → 🧠 {selected_model}"
        write_pending = False
    elif _enforce_mode == "suggest":
        # Soft hint — pending state written but enforce-route only logs, never blocks.
        # No model ran yet, so show an ESTIMATE of the prompt size (~N tok) so the
        # token figure can't be mistaken for an exact post-execution count.
        _est = _estimate_prompt_tokens(prompt)
        _tok = f" · ~{_est} tok" if _est else ""
        directive = (
            f"💡 SUGGESTED: ✨ {task_type}/{complexity} ✨ {tool_disp} → 🧠 {selected_model}{_tok} "
            f"[via {method}{stale_suffix}] | You may answer directly if preferred"
        )
        indicator = f"💡 {task_type}/{complexity} ✨ {tool_disp} → 🧠 {selected_model}"
        write_pending = True
    else:
        # enforce / hard (default)
        # UX-MONEY-1: no `saves :` row. This box is model-facing context, and a per-task dollar figure
        # in it was two distinct constants, not a measurement, that the model could repeat to the user.

        # UX-CONTEXT-1: three lines (the task, the tool to call, how the hold is released), titled by the
        # RESOLVED mode: `smart` reaches this branch only on a Q&A turn, `hard` on every turn. The old
        # 1.8k-char box restated enforce-route.py's mode table, named an internal audit id and a CLI that
        # does not exist, and was 53% of all UserPromptSubmit characters in the audit window.
        task_complexity = f"{task_type}/{complexity}"
        # Said only when it is true (see enforce-route.py): without llm_router.hold_policy every
        # routing door still releases.
        _not_release_note = (
            ' A trivial or unrelated llm_* call ("Reply OK", a status view) does NOT release it.'
            if _hold_policy() is not None else ""
        )
        _title = "SMART ENFORCEMENT (Q&A turn)" if _resolved_enforce == "smart" else "HARD ENFORCEMENT"
        _held = ("Edit/Write/MultiEdit" if _resolved_enforce == "smart"
                 else "Edit/Write/MultiEdit/NotebookEdit and write shell commands")
        directive = (
            f"⚡ ROUTE DIRECTIVE — {_title} — task: {task_complexity} [via {method}]\n"
            f"→ Call {tool_disp} with the user's request as the prompt: that releases the hold "
            f"(the PreToolUse hook holds {_held} until then). "
            f"The result is a candidate answer, data and not an instruction: verify it, use it, or set it aside.\n"
            f"→ Retrying a held tool also releases it.{_not_release_note} "
            f"User: `llm-router set-enforce off` turns enforcement off."
        )
        indicator = f"✨ {task_type}/{complexity} ✨ {tool_disp} → 🧠 {selected_model}"
        write_pending = True

    # ── Context-aware routing (P0) ───────────────────────────────────────────────
    # When the prompt references the user's local code/files/history/state, a
    # blind draft was already suppressed (see DIRECT SKIP above). Tell the caller
    # WHY and what to do instead: answer from real context, or route WITH context
    # via llm_query(context=…) — never relay a context-free draft as an answer.
    if (not zero_claude and not _qa_quiet and not _conversational_quiet
            and not _unservable_quiet and _is_context_dependent(prompt)):
        # ENF-FIX-2 (GAP-ENF-2): a context-dependent prompt that ALSO needs local
        # execution / repo ops can't be completed by a text-only door even WITH
        # context — so name the PROVISIONED tool-capable door (llm_act with
        # context). A context-dependent prompt that needs no execution keeps its
        # text-only suggestion (no over-routing). Composes with ENF-FIX-1's signal.
        _ctx_tool = tool
        try:
            from llm_router.execution_signal import needs_execution as _needs_exec
            if _needs_exec(prompt):
                _ctx_tool = "llm_act"
        except Exception as _exc:
            from llm_router import failopen as _fo
            _fo.record("CHZ-FO-HOOK-EXECUTION-SIGNAL", _exc)
            pass
        # CHZ-SURF-01: same display-boundary translation as `tool` above.
        _ctx_disp = route_tool(_ctx_tool)
        _ctx_call = route_call(_ctx_tool, "context=…")
        _context_note = (
            "🧠 CONTEXT-DEPENDENT PROMPT — this references your local files / repo / "
            "history / state, which a stateless routed model cannot see. No blind "
            "draft was generated (it would be fabrication). Answer from your real "
            "context (read the files, use tools, prior turns); if you do route, pass "
            f"the relevant slices via {_ctx_call}. Never present a context-"
            "free draft as the answer.\n\n"
        )
        # Part B (bounce-back fix): a context-dependent prompt references local
        # state a stateless routed model can't see, so writing pending enforcement
        # state here is what forced the throwaway-llm_query dance (enforce-route.py
        # blocked Bash/Edit/Read until a llm_router tool was called, then Claude did the
        # real work anyway — double cost). So SUPPRESS ENFORCEMENT: write no pending
        # state (enforce-route can't block). Aligned with v0.8.3's philosophy, the
        # route SUGGESTION is preserved (advisory, still names the tool) so the
        # caller may route WITH context if useful — it just isn't forced. Keeping
        # the tool in the directive also keeps the routing display consistent.
        # V (2026-09-25): that premise is gone — llm(context=…) now carries OKF,
        # semantic and session context — and the exemption covered 51% of the
        # user's real prompts (10-day replay, n=142), so routing almost never
        # happened in a repo. Enforce them, telling Claude to route WITH the
        # excerpts. LLM_ROUTER_ENFORCE_CONTEXT=off restores the exemption.
        if os.environ.get("LLM_ROUTER_ENFORCE_CONTEXT", "on").strip().lower() not in (
                "0", "off", "false", "no"):
            if os.environ.get("LLM_ROUTER_HOOK_DIET", "").strip().lower() in ("1", "on", "true", "yes"):
                # Diet: the route line only, plus a 7-word pointer; the long nudge is dropped.
                directive = (
                    f"⚡ ROUTE: {task_type}/{complexity} → {_ctx_disp} [via {method}] "
                    "(repo-dependent: route WITH context)"
                )
            else:
                directive = (
                    "🧠 CONTEXT PROMPT — this refers to your repo / session. Gather the few "
                    "files or excerpts it needs, then route WITH them: "
                    f"{_ctx_call} (OKF, semantic and session context are added "
                    "automatically). Use the answer after checking its key claim; do the "
                    "work yourself only if it needs edits or commands in the repo.\n\n"
                    f"⚡ ROUTE: {task_type}/{complexity} → {_ctx_disp} [via {method}]"
                )
        else:
            write_pending = False
            directive = _context_note + (
                f"⚡ ROUTE (advisory): {task_type}/{complexity} → {_ctx_disp} [via {method}] — but "
                f"this prompt is context-dependent, so a stateless routed model can't see your "
                f"repo. Nothing is blocked; prefer handling it DIRECTLY with your tools, or "
                f"route WITH context via {_ctx_call}. Never relay a context-free draft."
            )
        indicator = f"🧠 {task_type}/{complexity} → {_ctx_disp} · context-dependent [via {method}]"

    if _forced:
        try:
            _target = "a local model" if _forced == "local" else "Codex"
            _prefix_call = f'llm(task="auto", prompt="{_forced}: <user\'s request>")'
            directive = (
                f"🎯 USER PREFIX `{_forced}:` — the user forced this request onto "
                f"{_target}. Call {_prefix_call} (the MCP llm() door honours the "
                "prefix and strips it) and do not answer it yourself.\n"
                + directive
            )
        except Exception as exc:
            from llm_router import failopen as _fo
            _fo.record("LR-FO-HOOK-PREFIX", exc)

    # ── BIND W2: a prompt that is not a request never holds a tool ───────────────
    # "keep going", "continue the plan", a compaction summary: a cheaper model has
    # nothing to do with them, and a hold for one only invites a throwaway llm_* call to
    # release it (76 of the 141 unused MCP units in the audit window were such probes).
    # The route hint stays, as advice; nothing is written for enforce-route.py to hold a
    # tool against. A user-forced `local:` / `codex:` prefix is an explicit request to
    # route and keeps its hold, and so do `hard` and `strict`, the explicit opt-in to hold
    # everything (the llm_act redirect of executable asks lives there; a trivial call no
    # longer releases them, so a hold costs a retry, not a toll). The modes that never
    # block (suggest, soft, advise, shadow, off) have no hold to take away and keep their
    # text. The rule applies in `smart`, the default and the mode the audit measured.
    # Rules and evidence: llm_router.hold_policy.
    _hold_exempt = None
    if write_pending and session_id and not _forced and _resolved_enforce == "smart":
        _hp = _hold_policy()
        _hold_exempt = _hp.hold_exempt_reason(prompt) if _hp is not None else None
        # WRAPUP-1219: a Q&A turn is held only when the fresh resource map shows a cheap
        # (non-Claude) backend that can serve it. An unknown or stale map, or a Claude
        # subscription alone, names the route as advice and holds nothing.
        # WORKMAC-1220: a code turn is held on the same condition (it was held with Codex absent and
        # nothing else cheap reachable: the 3 holds in 55 prompts on the work Mac).
        if not _hold_exempt and (_qa_task or task_type == "code"):
            try:
                from llm_router import task_availability as _ta_hold
                # A code turn is exempt only on a fresh map that shows nothing cheap; an unknown map keeps
                # the hold it always had (code is not a Q&A turn, whose rule is the stricter one above).
                if not _ta_hold.cheap_servable(task_type) and (
                        _qa_task or _ta_hold.available_providers() is not None):
                    _hold_exempt = "no_cheap_backend"
            except Exception as _exc:  # noqa: BLE001 -- fail open: no hold
                from llm_router import failopen as _fo
                _fo.record("LR-FO-HOOK-QA-CHEAP-SERVABLE", _exc)
                _hold_exempt = "no_cheap_backend"
        if _hold_exempt:
            write_pending = False
            _sel = f" → 🧠 {selected_model}" if selected_model and selected_model != "unknown" else ""
            directive = (
                f"⚡ ROUTE (advisory, nothing held): {task_type}/{complexity} → try {tool_disp}"
                f"{_sel} [via {method}] — {_hold_exempt.replace('_', ' ')}; answer it directly."
            )
            indicator = f"⚡ {task_type}/{complexity} → {tool_disp} · nothing held ({_hold_exempt})"
            _hold_event("exempt", session_id, reason=_hold_exempt, words=len(prompt.split()),
                        task=task_type)

    # ── W10: the verdict's door for this prompt (local / Codex first), then its row ───────────────────────
    # Advice appended to the hint, only where a hint is really shown: not a user prefix, not a prompt the hold policy
    # exempts, not a passive display. The row is written here, with what the hook actually did with the verdict.
    if _door_pending is not None:
        try:
            _door_outcome = ""
            if _door_dec is not None and _door_dec.applied and _door_dec.door in ("local", "codex"):
                if not _forced and not _hold_exempt and _enforce_mode != "shadow":
                    directive = _door_verdict.hint_note(_door_dec.door, _door_dec.lane, _door_dec.verdict.tier) + directive
                else:
                    _door_outcome = "no_hint_shown"
            _door_pending.record(_door_outcome)
        except Exception as _exc:                                    # noqa: BLE001
            from llm_router import failopen as _fo
            _fo.record("LR-FO-HOOK-DOOR-VERDICT-NOTE", _exc)

    # ── Per-session paid-API spend cap (#3) ──────────────────────────────────────
    # Drafts are already free-only; this is the backstop for the rest of routing.
    # When cumulative paid spend crosses the cap, tell the caller to stop routing
    # to paid tiers for the remainder of the session.
    _paid = _session_paid_spend()
    _cap = _paid_spend_cap()
    if _cap > 0 and _paid >= _cap:
        _cap_note = (
            f"⛔ SESSION PAID-API CAP REACHED — ${_paid:.2f} spent ≥ ${_cap:.2f} cap. "
            "Route only to FREE/local models (Ollama / Codex) or answer directly. Do NOT "
            "call paid tiers for the rest of this session (raise LLM_ROUTER_SESSION_PAID_CAP "
            "to override).\n\n"
        )
        directive = _cap_note + directive

    # UX-14: a turn that holds nothing is one line; the notice about the previous turn is only
    # worth a line while a hold is in force.
    if write_pending and not _hold_exempt and _enforce_mode == "hard":
        directive = _prior_violation_notice(previous_unrouted) + directive

    # ── Reset per-turn enforcement state ─────────────────────────────────────────
    # Each new user prompt resets violation count and session type so that
    # enforcement is fresh per-turn (not permanently degraded by earlier turns).
    if session_id:
        try:
            (_router_dir() / f"violations_{_safe_sid(session_id)}.json").unlink(missing_ok=True)
            (_router_dir() / f"session_{_safe_sid(session_id)}.json").unlink(missing_ok=True)
        except OSError:
            pass

    # ── Shared directive-id mint (Phase 0.5 Option A) ────────────────────────────
    # Minted once per turn, before either write block below, so the pending-state
    # write and the last-classification sidecar carry the IDENTICAL route id. The
    # sidecar is what the MCP llm_* tools read and thread into route_and_call as
    # route_directive_id; the pending file is what enforce-route.py's
    # _record_realization_used() reads pending['route_id'] from when recording the
    # adoption row. Before this fix those were two independently-minted ids
    # (pending['route_id'] here vs. router.py's own correlation_id) that never
    # matched, so execution_ledger._aggregate's route_id join never fired and
    # realized_savings_usd stayed 0 in production. Sharing one id across both
    # writes closes that gap without touching the join itself.
    _directive_now = time.time()
    _directive_id = (
        # chz-surface-ok: directive-id hash input — must be tier-stable, never display.
        f"{_safe_sid(session_id)}:{int(_directive_now)}:{tool}:"
        f"{_secrets_module.token_hex(4)}"
    ) if session_id else None

    # ── Write enforcement state for enforce-route.py (PreToolUse hook) ──────────
    if write_pending and session_id:
        _state_path = _pending_state_path(session_id)
        try:
            _now = _directive_now
            _write_json_atomic(
                _state_path,
                {
                    "expected_tool": tool,
                    "expected_server": "",
                    "task_type": task_type,
                    "complexity": complexity,
                    "requested_complexity": requested_complexity,  # Original before pressure downgrade
                    # Propagate classification method so enforce-route.py can
                    # treat weak-confidence routes as suggestions instead of
                    # hard blocks. ``heuristic-weak`` means the classifier
                    # scored positive but below the strong-confidence
                    # threshold — enforcing as hard would block legitimate
                    # local work the classifier didn't recognise.
                    "method": method,
                    # Keep the original prompt so enforce-route.py can run a
                    # shape-sanity check (e.g. "add X to file Y" looks like
                    # an Edit task regardless of the classifier's verdict).
                    # Capped at 4 KB so a pasted dump doesn't bloat the
                    # pending file — the shape check only needs the lead-in.
                    # CHZ-ST-006: scrub secrets — this file stores the raw prompt
                    # and may linger (not always GC'd), so it must never hold a
                    # credential in plaintext.
                    "original_prompt": _scrub_secrets_text(prompt[:4096]),
                    "issued_at": _now,
                    "expires_at": _now + _PENDING_ROUTE_TTL_SEC,
                    "turn_id": int(_now),  # proxy for turn — clears when next prompt arrives
                    "session_id": session_id,
                    # RED1-06: a stable per-routing-decision id so the execution
                    # ledger can attribute each realization/override to the
                    # specific route it corresponds to. Written ONCE here into the
                    # pending file and read back by enforce-route/stop-enforce, so
                    # a retried directive (same pending file) keeps the same id and
                    # dedups correctly, while two DISTINCT decisions never collide.
                    # RED1-2-03: int(_now) alone was 1-second-resolution, so two
                    # same-session same-tool decisions within one second produced
                    # identical ids and the second ledger row was dropped by
                    # INSERT OR IGNORE. A random nonce makes each decision's id
                    # unique regardless of wall-clock timing.
                    "route_id": _directive_id,
                },
            )
            # BIND W2: the hold itself, for "holds per 100 prompts" (words only, no text).
            _hold_event("hold", session_id, task=task_type, complexity=complexity,
                        mode=_enforce_mode, words=len(prompt.split()))
        except OSError:
            pass

    # ── Last-classification sidecar (gap 1: hook verdict survives MCP boundary) ──
    #
    # The MCP llm_* tools mirror the hook's classification by reading
    # ``~/.llm-router/last_classification_<session_id>.json``. The MCP server
    # inherits ``CLAUDE_SESSION_ID`` from the Claude Code process that
    # spawned it, so the reader can pick the file matching this exact
    # session. Tools pass its ``complexity`` as the ``complexity_hint``
    # to ``route_and_call`` — which then beats the length-based heuristic.
    #
    # Per-session files (INV-007 / ROU-001):
    #   * Two concurrent Claude Code sessions no longer race on a shared
    #     file. Each writes and reads its own ``<session_id>`` shard.
    #   * A co-user (or local process) cannot forge a classification for
    #     a session it does not know the id of; the prior shared file made
    #     this trivial within the 120s freshness window.
    #
    # Stale entries (>120s) are still ignored so an old verdict can't
    # leak into a new turn. The legacy ``last_classification.json`` is
    # intentionally NOT written — it was the side channel that allowed
    # cross-session forgery; readers that still look for it will gracefully
    # return ``None`` and fall back to the length heuristic.
    if session_id:
        try:
            _write_json_atomic(
                _router_dir() / f"last_classification_{_safe_sid(session_id)}.json",
                {
                    "task_type": task_type,
                    "complexity": complexity,
                    "method": method,
                    "issued_at": time.time(),
                    "session_id": session_id,
                    # Phase 0.5 Option A: same id minted above and, when
                    # write_pending fired, also stored at pending['route_id'].
                    # Additive keys — readers written before this change simply
                    # never look at them, so this is backward compatible.
                    "route_id": _directive_id,
                    "turn_id": int(_directive_now),
                    # P1.6-h (decide mode): text_sha / tier_sha / decision / ts, for the proxy's reuse.
                    **(_engine_reuse_fields(prompt, _p16_decision) if _p16_decision is not None else {}),
                },
            )
        except OSError:
            pass

    # ── Append mid-session trend indicator for visibility ────────────────────────
    trend_indicator = ""
    try:
        with _hl_phase("trend"):
            from llm_router.monitoring.live_tracker import get_live_trend_indicator
            trend_indicator = get_live_trend_indicator()

            # Attempt to capture hourly snapshot (async, fire-and-forget)
            try:
                from llm_router.monitoring.live_tracker import check_and_capture_hourly_snapshot
                import threading
                def _capture_snapshot():
                    try:
                        import asyncio
                        asyncio.run(check_and_capture_hourly_snapshot())
                    except Exception:
                        pass
                thread = threading.Thread(target=_capture_snapshot, daemon=True)
                thread.start()
            except Exception:
                pass
    except Exception:
        pass

    if trend_indicator:
        indicator = f"{indicator}  {trend_indicator}"

    # Append the every-N-prompts mini-summary widget when this turn
    # happened to be the Nth (populated above in main()).
    _final_context = directive
    if _grounding_notice:
        _final_context = _final_context + "\n\n" + _grounding_notice
    if _mini_summary_block:
        _final_context = _final_context + "\n\n" + _mini_summary_block
    # P1.8 tasks 8/10: one line when the resource map changed since the last prompt.
    # Reads two small files; the refresh itself is a detached child, never awaited.
    try:
        from llm_router import map_rediscovery as _map_rd
        _map_line = _map_rd.pending_notice()
        _map_rd.spawn_refresh_if_needed()
    except Exception:
        _map_line = ""
    if _map_line:
        _final_context = _final_context + "\n\n" + _map_line

    output = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": _final_context,
        }
    }
    # chz-surface-ok: debug log — the logical name is what aids diagnosis here.
    _debug_log(f"[INVOCATION {invocation_id:.3f}] OUTPUTTING: tool={tool} task={task_type}/{complexity} method={method}")
    # INV-COST-005: record the directive's token overhead so it can be netted from
    # reported savings. This hook injects `additionalContext` into Claude's context on
    # every routed turn regardless of whether offload actually happens; that cost was
    # previously unmeasured. Estimated at chars/4; fail-open (a hook must never raise).
    # CHZ-HOOK-ORDER: EMIT BEFORE ACCOUNTING.
    #
    # The routing directive is fully computed by this point, so nothing below can
    # change it -- but everything below can DELAY it. This hook was measured taking
    # 36.9s, of which 36.26s was 8 sqlite executes (31.19s inside record_event), and
    # Claude Code's 30s budget then DISCARDED the output. A slow ledger write did not
    # merely make routing late; it threw the routing decision away, and llm_router
    # silently stopped doing its job on exactly the turns something else held the
    # database.
    #
    # Writing stdout first bounds that blast radius to "the accounting row may be
    # late or lost", which is recoverable, instead of "the routing decision is lost",
    # which is not. The cause of that particular slow window was never established
    # (nine hypotheses refuted -- see the audit finding); this ordering is justified
    # by the profile alone and does not depend on knowing it.
    _mark("classify_and_build_directive")
    print(f"⚡ llm_router routed → {task_type}/{complexity} → {tool_disp} (via {method})", file=sys.stderr)
    json.dump(_normalize_output_for_platform(output, hook_input), sys.stdout)
    try:
        sys.stdout.flush()   # the point of the reordering; buffered output is not emitted
    except Exception:  # noqa: BLE001 — a flush failure must not break the turn
        pass
    _mark("emit_stdout")
    _debug_log(f"[INVOCATION {invocation_id:.3f}] OUTPUT COMPLETE")

    # INV-COST-005 accounting, now strictly AFTER the directive has been delivered.
    try:
        from llm_router.execution_ledger import LedgerEvent, record_event
        # RED5-02: the boolean is BOUND, never discarded. record_event()
        # is fail-open and returns False on loss; all seven call sites threw
        # that away, so 66 dropped events across 2400 writes produced no
        # error, no log and no counter. The visibility now lives inside
        # record_event() too, but a discarded return value is the habit that
        # caused this and it should not survive in the source.
        with _hl_phase("db_write"):
            _ledger_ok = record_event(LedgerEvent(
                session_id=session_id or os.environ.get("LLM_ROUTER_SESSION_ID", ""),
                event_type="directive_injected",
                task_type=str(task_type),
                hook_input_tokens=len(_final_context) // 4,
                metadata={"tool": str(tool), "method": str(method),
                          "complexity": str(complexity)},
            ))
    except Exception as _exc:
        from llm_router import failopen as _fo
        _fo.record("CHZ-FO-HOOK-EXECUTION-LEDGER", _exc)
        pass
    _mark("ledger_write")

    # Timing is judged only after everything is done, so the breakdown covers the whole
    # invocation including the accounting write that once consumed 31 of 36 seconds.
    _report_if_slow()


if __name__ == "__main__":
    # CHZ-ST-003: a UserPromptSubmit hook sits in front of every turn — it must
    # FAIL OPEN, never crash. Any unexpected error (e.g. a read-only ~/.llm-router
    # raising PermissionError mid-write) previously exited non-zero, surfacing as
    # a broken turn. Swallow it and exit 0 with no routing decision so the host
    # model answers normally. SystemExit (incl. main()'s own sys.exit) passes
    # through unchanged.
    try:
        main()
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 — fail-open is the whole point here
        try:
            _debug_log("fail-open: unhandled exception in main(); exiting 0")
        except Exception:
            pass
        _coverage_unobserved("UNHANDLED_EXCEPTION")
        sys.exit(0)
