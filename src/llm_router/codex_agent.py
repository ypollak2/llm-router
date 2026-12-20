"""Codex local agent integration — route tasks to OpenAI Codex desktop app.

Codex CLI (`codex exec`) runs tasks non-interactively using the user's
OpenAI subscription. This is free from Claude's quota — a perfect fallback
when Claude limits are tight.

Uses asyncio.create_subprocess_exec (not shell) for safe argument passing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# (old, new) Codex entries already reported by accepted_codex_entry, so a rewrite
# is logged once per pair, not once per call.
_REWRITES_LOGGED: set[tuple[str, str]] = set()

# Default context window budget for Codex packs.
CODEX_TARGET_WINDOW = 200_000

CODEX_PATHS = [
    "/Applications/Codex.app/Contents/Resources/codex",
    os.path.expanduser("~/.local/bin/codex"),
    # npm global install locations (openai/codex-plugin-cc installs via npm)
    os.path.expanduser("~/.npm-global/bin/codex"),
    "/usr/local/bin/codex",
    "/opt/homebrew/bin/codex",
]
"""Ordered list of filesystem paths to search for the Codex CLI binary.

The first entry is the macOS desktop app bundle location; the second is
the conventional user-local binary path used by manual/Homebrew installs.
``find_codex_binary()`` checks each in order and returns the first that
exists and is executable.
"""

def _load_codex_models() -> list[str]:
    """Load the Codex model fallback chain, honouring an env-var override.

    Default returns the ChatGPT-subscription-supported set. As of Codex CLI
    v0.133, ChatGPT-account auth refuses ``o3``, ``o4-mini``, ``gpt-4o``,
    and ``gpt-4o-mini`` with HTTP 400 *"not supported when using Codex with
    a ChatGPT account"*. Only ``gpt-5.5`` (the current Codex default) and
    ``gpt-5.4`` are accepted on that tier, so they are the safe defaults.

    API-tier users (paid OpenAI billing via ``codex login --api-key``) can
    extend the list with ``LLM_ROUTER_CODEX_MODELS`` (comma-separated, e.g.
    ``"gpt-5.5,gpt-5.4,o3,gpt-4o"``). Empty / whitespace-only entries are
    dropped silently.

    The list is the Codex **allow-list** (F27): any other ``codex/<m>`` named in
    a policy, a profile or a fallback ranking is replaced by the first allowed
    model (see :func:`accepted_codex_entry`). To use a Codex model, list it here.
    """
    env = os.environ.get("LLM_ROUTER_CODEX_MODELS", "").strip()
    if env:
        return [m.strip() for m in env.split(",") if m.strip()]
    return ["gpt-5.5", "gpt-5.4"]


CODEX_MODELS = _load_codex_models()
"""Codex model fallback chain in best-to-fast order.

See :func:`_load_codex_models` for the env-var override and the tier-specific
default rationale.
"""


def accepted_codex_entry(model: str, codex_models: list[str] | None = None) -> str | None:
    """Map a policy chain entry onto a Codex model the CLI accepts (F22).

    A ``codex/<m>`` entry whose ``<m>`` is not in :data:`CODEX_MODELS` becomes
    ``codex/<CODEX_MODELS[0]>`` — the ``LLM_ROUTER_CODEX_MODELS`` choice when set,
    else the repo default. Policy files named ``codex/gpt-4o-mini`` and
    ``codex/gpt-4o``, which the CLI rejects (HTTP 400, "Model metadata ... not
    found"), so every routed call that reached the slot burned one failed attempt
    before the next model answered. Returns ``None`` (drop the entry) when no Codex
    model is configured. Non-Codex entries are returned unchanged.

    ``CODEX_MODELS`` (``LLM_ROUTER_CODEX_MODELS``) is the Codex allow-list: any
    other codex model named anywhere is replaced by the first allowed model. Each
    distinct rewrite is logged once at INFO (F27), not once per call.
    """
    if not model.startswith("codex/"):
        return model
    accepted = CODEX_MODELS if codex_models is None else codex_models
    if model[len("codex/"):] in accepted:
        return model
    if not accepted:
        return None
    new = f"codex/{accepted[0]}"
    if (model, new) not in _REWRITES_LOGGED:
        _REWRITES_LOGGED.add((model, new))
        log.info(
            "Codex allow-list: %s is not in LLM_ROUTER_CODEX_MODELS %s; using %s",
            model, list(accepted), new,
        )
    return new

# ── BLOCKING I/O MITIGATION ──────────────────────────────────────────────
# CRITICAL: is_codex_available() is called from _build_and_filter_chain(),
# which is async. Any synchronous filesystem I/O (os.path.isfile, os.access,
# Path.is_dir) blocks the entire asyncio event loop, causing routing hangs
# when the filesystem is slow (network mounts, USB drives) or unavailable.
#
# Solution: Cache results at module import time, before any async code runs.
# Pre-compute both Codex binary and plugin availability on module load.
#
# SELF-HEAL (added later): a startup-only probe permanently misses Codex
# binaries installed *after* the MCP daemon launched — a real failure mode
# we hit in production. The cache is now positive-only-trusted: a False
# result triggers a re-probe at most once per _PROBE_INTERVAL_SEC. Worst
# case is one delayed call per minute on a slow filesystem; the upside is
# the cache self-heals without requiring an MCP restart whenever Codex,
# Codex.app, or the npm plugin land on disk.
# ─────────────────────────────────────────────────────────────────────────

_CODEX_BINARY_PATH: str | None = None
_CODEX_PLUGIN_AVAILABLE: bool = False
_PROBE_INTERVAL_SEC: float = 60.0
_LAST_PROBE_TS: float = 0.0

# ── --ignore-rules: no unprotected codex exec (docs/bugs/BIND-8.md) ───────────────────────────────────────────────
#: Every ``codex exec`` this repo starts carries this flag, but the frozen CLS-DEV study script's (BIND-8). ``--ignore-user-config`` does NOT stop Codex loading execpolicy
#: ``.rules`` files, and a rule such as ``prefix_rule(pattern=["curl"], decision="allow")`` makes Codex run a matching
#: command OUTSIDE its sandbox, with network, whatever the sandbox mode (docs/bugs/BIND-6.md). The owner's own rules allow
#: ``curl``, ``git push`` and ``gh pr merge``. A CLI that does not list the flag is not started at all.
IGNORE_RULES_FLAG = "--ignore-rules"
_IGNORE_RULES_RX = re.compile(r"(?<![\w-])--ignore-rules(?![\w-])")
#: ANSI escape sequences (CSI and OSC). Coloured help splits ``--ignore-rules`` with escapes and the match misses it.
_ANSI_RX = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_RULES_PROBE_TIMEOUT_S = 15.0
_RULES_REPROBE_S = 60.0
#: binary path -> whether ``<binary> exec --help`` lists the flag. A definitive answer is kept for the life of the process.
_RULES_SUPPORT: dict[str, bool] = {}
#: binary path -> monotonic time before which a probe that could not run (a hung or broken binary) is not repeated.
_RULES_UNKNOWN_UNTIL: dict[str, float] = {}
#: A definite False is kept this long, then asked again (an upgraded CLI is picked up without a restart; review N-D of #818).
#: A True answer is not time-limited: it is dropped only when the binary changes (a downgrade or swap, review of 2b53b07f).
_RULES_NEGATIVE_TTL_S = 600.0
#: binary path -> (monotonic time of the answer, (st_mtime_ns, st_size) of the binary when it was asked). Every definite answer.
_RULES_STAMP: dict[str, tuple[float, tuple[int, int]]] = {}


def _binary_signature(binary: str) -> tuple[int, int] | None:
    """(mtime_ns, size) of ``binary`` (symlinks followed), None when it cannot be stat'ed."""
    try:
        st = os.stat(binary)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _expire_stale(binary: str) -> None:
    """Forget a definite answer for ``binary`` when the binary changed on disk (any answer), when it cannot be stat'ed (any
    answer: a missing binary is not known to support the flag), or when a False is older than the TTL. A stat and a dict read:
    no subprocess, safe on the event loop. The next :func:`codex_supports_ignore_rules` call then asks again."""
    if binary not in _RULES_SUPPORT:
        return
    stamp = _RULES_STAMP.get(binary)
    sig = _binary_signature(binary)
    fresh = (stamp is not None and sig is not None and sig == stamp[1]
             and (_RULES_SUPPORT[binary] is True or time.monotonic() - stamp[0] < _RULES_NEGATIVE_TTL_S))
    if not fresh:
        _RULES_SUPPORT.pop(binary, None)
        _RULES_STAMP.pop(binary, None)


def _known_not_unsupported(binary: str) -> bool:
    """True unless ``binary`` is known to lack the flag. Availability only: the capability check and the run path refuse a
    binary that cannot be stat'ed (see :func:`codex_supports_ignore_rules`), so a vanished binary is not started."""
    _expire_stale(binary)
    return _RULES_SUPPORT.get(binary) is not False


def _probe_ignore_rules(binary: str) -> bool | None:
    """True or False from ``<binary> exec --help``; None when the probe could not run or answer."""
    import subprocess

    from llm_router.safe_subprocess import get_safe_env

    # CLICOLOR_FORCE=1 in the caller's env makes the CLI colour its help even when piped; probe plain text.
    env = get_safe_env()
    env.pop("CLICOLOR_FORCE", None)
    env["NO_COLOR"] = "1"
    try:
        proc = subprocess.run([binary, "exec", "--help"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=_RULES_PROBE_TIMEOUT_S, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    text = _ANSI_RX.sub("", (proc.stdout or "") + (proc.stderr or ""))
    if proc.returncode != 0 or not text.strip():
        return None
    return bool(_IGNORE_RULES_RX.search(text))


def codex_supports_ignore_rules(binary: str) -> bool:
    """Whether ``binary`` lists ``--ignore-rules`` in ``exec --help``. Asked once per binary and remembered, with the binary's
    (mtime, size) at the time of the ask: a change drops the answer (True or False) and the next call asks again; a False
    also expires after ``_RULES_NEGATIVE_TTL_S``. A binary that cannot be stat'ed answers False and is not cached. A binary
    that cannot answer counts as NOT supporting it (fail closed) and is not asked again for a minute, so a hung CLI costs one
    probe and not one per call. Concurrent callers after an expiry may each probe; the probe is idempotent, so that is
    accepted. Never raises."""
    _expire_stale(binary)  # a failed stat drops any earlier answer too
    sig = _binary_signature(binary)
    if sig is None:
        return False
    known = _RULES_SUPPORT.get(binary)
    if known is not None:
        return known
    retry_after = _RULES_UNKNOWN_UNTIL.get(binary)
    if retry_after is not None and time.monotonic() < retry_after:
        return False
    answer = _probe_ignore_rules(binary)
    if answer is None:
        _RULES_UNKNOWN_UNTIL[binary] = time.monotonic() + _RULES_REPROBE_S
        return False
    _RULES_SUPPORT[binary] = answer
    _RULES_STAMP[binary] = (time.monotonic(), sig)  # the stat taken before the probe: a change during it re-asks
    return answer


def unprotected_refusal(binary: str) -> str | None:
    """None when ``binary`` supports ``--ignore-rules``. Otherwise the reason this call must not run it, after a WARNING log
    line and a fail-open row (``CHZ-FO-CODEX-NO-IGNORE-RULES``): the caller reports Codex unavailable for this call and
    routing falls back. Starting the CLI without the flag would let a user execpolicy rule run commands unsandboxed."""
    if codex_supports_ignore_rules(binary):
        return None
    msg = (f"codex: {binary} does not list {IGNORE_RULES_FLAG} in `exec --help` (or its help could not be read), so a user "
           "execpolicy rule could run a command outside the sandbox; it is not started unprotected. Update the Codex CLI "
           "(docs/bugs/BIND-8.md).")
    log.warning("codex_unprotected_refused: %s", msg)
    try:
        from llm_router import failopen

        failopen.record("CHZ-FO-CODEX-NO-IGNORE-RULES", None, detail=binary)
    except Exception:  # noqa: BLE001 -- accounting must never turn a refusal into a crash
        pass
    return msg


def codex_unsupported_binary() -> str | None:
    """The Codex binary this process uses when it is KNOWN not to list ``--ignore-rules`` (so :func:`is_codex_available` is
    False for that reason and not because Codex is missing), else None. A dict read: no I/O, safe on the event loop."""
    path = _CODEX_BINARY_PATH
    if path is None:
        return None
    _expire_stale(path)
    return path if _RULES_SUPPORT.get(path) is False else None


def _initialize_codex_cache() -> None:
    """Initialize Codex availability cache at module import time.

    Called once during module initialization to populate module-level caches
    with synchronous filesystem checks. This ensures is_codex_available() and
    is_codex_plugin_available() never block the event loop during async routing.
    """
    global _CODEX_BINARY_PATH, _CODEX_PLUGIN_AVAILABLE

    # Compute Codex binary path synchronously (once, at import time)
    env_path = os.environ.get("CODEX_PATH")
    if env_path:
        full = os.path.expanduser(env_path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            _CODEX_BINARY_PATH = full
            _CODEX_PLUGIN_AVAILABLE = _check_codex_plugin()
            return

    for path in [shutil.which("codex"), *CODEX_PATHS]:
        if not path:
            continue
        full = os.path.expanduser(path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            _CODEX_BINARY_PATH = full
            break

    _CODEX_PLUGIN_AVAILABLE = _check_codex_plugin()


def _check_codex_plugin() -> bool:
    """Synchronously check for Codex plugin (called only at module init time)."""
    candidates = [
        Path.home() / ".claude" / "plugins" / "codex",
        Path.cwd() / ".claude" / "plugins" / "codex",
    ]
    try:
        return any(d.is_dir() for d in candidates)
    except Exception:
        return False


def find_codex_binary() -> str | None:
    """Search for an executable Codex CLI binary.

    Search order:
      1. ``CODEX_PATH`` env var — user-specified override for custom installs
      2. ``CODEX_PATHS`` list — known macOS app bundle and standard binary paths

    Returns:
        The absolute path to the first matching binary, or ``None`` if
        no executable Codex binary is found at any known location.
    """
    # Honour explicit override first — covers non-standard install paths,
    # Linux installs, or symlinks managed by a version manager.
    env_path = os.environ.get("CODEX_PATH")
    if env_path:
        full = os.path.expanduser(env_path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full

    for path in [shutil.which("codex"), *CODEX_PATHS]:
        if not path:
            continue
        full = os.path.expanduser(path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None


def is_codex_available() -> bool:
    """Check whether a usable Codex CLI binary exists on this system.

    Cache strategy:

    * **Positive cache is trusted.** If a binary was found previously the
      function returns ``True`` immediately — binaries virtually never
      vanish at runtime and trusting the cache keeps the hot path
      allocation-free.
    * **Negative cache re-probes.** A ``None`` cache triggers a fresh
      filesystem probe at most once per ``_PROBE_INTERVAL_SEC``. This
      self-heals the failure mode where the MCP daemon launched before
      Codex was installed (cache locked to ``False`` for the daemon's
      lifetime, no MCP restart possible from a user perspective).

    The 60-second floor keeps the worst case bounded: at most one
    filesystem hit per minute on a slow / network-mounted home, while
    a normal local install heals on the next routing decision.
    Calling this from async code remains safe under those assumptions.

    Returns:
        ``True`` if a Codex binary is currently findable on disk.
    """
    global _CODEX_BINARY_PATH, _CODEX_PLUGIN_AVAILABLE, _LAST_PROBE_TS

    # Fast path: positive cache. A CLI already found to lack --ignore-rules is not usable (BIND-8): a dict read, no I/O.
    if _CODEX_BINARY_PATH is not None:
        # A stale False is dropped here (stat only); the run path's unprotected_refusal() re-asks, failing closed.
        return _known_not_unsupported(_CODEX_BINARY_PATH)

    # Negative cache → rate-limited re-probe.
    now = time.monotonic()
    if now - _LAST_PROBE_TS < _PROBE_INTERVAL_SEC:
        return False
    _LAST_PROBE_TS = now

    _CODEX_BINARY_PATH = find_codex_binary()
    if _CODEX_BINARY_PATH is not None:
        # Binary just appeared — plugin often lands alongside it; re-check
        # too so the next is_codex_plugin_available() call reflects reality.
        try:
            _CODEX_PLUGIN_AVAILABLE = _check_codex_plugin()
        except Exception:
            # Plugin probe failure is non-fatal; the binary alone is enough
            # to route through Codex.
            pass
    return _CODEX_BINARY_PATH is not None and _known_not_unsupported(_CODEX_BINARY_PATH)


def _reset_codex_cache_for_tests() -> None:
    """Drop the cached binary path and last-probe timestamp so the next
    ``is_codex_available()`` call performs a fresh probe.

    Production code never calls this — tests use it to exercise the
    self-heal path deterministically without ``time.sleep(60)``.
    """
    global _CODEX_BINARY_PATH, _CODEX_PLUGIN_AVAILABLE, _LAST_PROBE_TS
    _CODEX_BINARY_PATH = None
    _CODEX_PLUGIN_AVAILABLE = False
    _LAST_PROBE_TS = 0.0
    _RULES_SUPPORT.clear()
    _RULES_UNKNOWN_UNTIL.clear()
    _RULES_STAMP.clear()


def is_codex_plugin_available() -> bool:
    """Check whether the openai/codex-plugin-cc Claude Code plugin is installed.

    The plugin provides slash commands (/codex:review, /codex:rescue, etc.)
    and background job management on top of the Codex CLI binary.

    Returns the cached result from module import time (pre-computed to avoid
    blocking I/O in async contexts). Calling this during async routing is safe.

    Returns:
        ``True`` if the plugin directory was found at module import time.
    """
    return _CODEX_PLUGIN_AVAILABLE


#: ``codex exec --json`` emits one JSON event per line and a single event can
#: carry a whole file or tool output. asyncio's default StreamReader limit is
#: 64 KiB, which overflowed with "Separator is not found, and chunk exceed the
#: limit" -- 73 of 143 discarded Codex delegations in the 7 days to 2026-10-06
#: (~/.llm-router/north_star_units.jsonl). A line over ``_STDOUT_LINE_LIMIT`` is
#: dropped (and flagged ``truncated``); once ``_STDOUT_TOTAL_CAP`` bytes have
#: been read the process is stopped, so memory stays bounded either way.
_STDOUT_LINE_LIMIT = 8 * 1024 * 1024
_STDOUT_TOTAL_CAP = 64 * 1024 * 1024
_STDERR_CAP = 256 * 1024
#: A Codex thread id is a UUID; anything else the stream carries is not recorded (it ends up in a glob).
_THREAD_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

#: Appended to the returned text when the stdout total cap killed the run: the answer is partial.
TRUNCATION_MARKER = "[truncated: output cap]"
#: Non-JSON stdout lines kept as a diagnostic fallback (count, chars per line).
_NOISE_MAX_LINES = 20
_NOISE_MAX_CHARS = 500


async def _kill_tree(proc) -> None:
    """Stop ``proc`` AND everything it spawned. Codex runs tools (shells, sleeps,
    MCP servers) as grandchildren; ``proc.kill()`` alone orphaned them on a
    timeout or cap breach. On POSIX the child leads its own session (see
    ``start_new_session`` at spawn) so its pid is the process-group id: SIGTERM
    the group, a short grace, then SIGKILL. Elsewhere, kill the child only."""
    pid = getattr(proc, "pid", None)
    if os.name == "posix" and isinstance(pid, int) and pid > 1:
        for sig, grace in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 0.0)):
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                break  # group already gone
            if grace:
                await asyncio.sleep(grace)
        return
    try:
        proc.kill()
    except (ProcessLookupError, AttributeError):
        pass


@dataclass
class CodexResult:
    """Result from a single Codex CLI agent execution.

    Attributes:
        content: The stdout output from the Codex process, or an error
            message if the process failed or timed out.
        model: The OpenAI model that was requested (e.g. ``"gpt-5.4"``).
        exit_code: Process exit code.  ``0`` = success, ``124`` = timeout,
            ``1`` = general error or binary-not-found.
        duration_sec: Wall-clock execution time in seconds.
        reason_code: Short machine-readable cause, set on EVERY failure (empty
            on success): ``binary_missing``, ``timeout``, ``spawn_error``,
            ``cli_error``, ``empty_completion``, ``nonzero_exit``, ``meter_reserved`` (D-373: the Plus
            meter is reserved for agent-route, nothing was started). Callers
            record it in the ledger so a failed delegation is never reasonless.
        truncated: ``True`` when stdout was clipped (an over-long line was
            dropped or the total-bytes cap was hit); the answer may be partial.
        thread_id: The Codex thread the run opened (``thread.started``'s ``thread_id``), or ``""``
            when the run never reported one. It names the rollout file the run wrote under
            ``$CODEX_HOME/sessions`` (``rollout-<time>-<thread_id>.jsonl``), which is where the
            model responses of the run can be counted (``llm_router.session_routing``).
    """
    content: str
    model: str
    exit_code: int
    duration_sec: float
    reason_code: str = ""
    truncated: bool = False
    thread_id: str = ""

    @property
    def success(self) -> bool:
        """Return ``True`` if the Codex process exited successfully (code 0)."""
        return self.exit_code == 0


def _render_pack_prompt(pack) -> str:
    """Flatten pack messages while preserving the final request verbatim."""
    from llm_router.context_pack import to_messages

    messages = to_messages(pack)
    parts = []
    for index, message in enumerate(messages[:-1]):
        if index == 0 and pack.system:
            parts.append(message["content"])
        else:
            parts.append(f'[{message["role"]}]\n{message["content"]}')
    parts.append(messages[-1]["content"])
    return "\n\n".join(parts)


#: Sandbox modes ``run_codex(sandbox=...)`` accepts. ``danger-full-access`` is deliberately absent: no caller may
#: ask for an unsandboxed run through this function.
SANDBOX_MODES = ("read-only", "workspace-write")

#: The config override that removes Codex's hosted ``web_search`` tool from a delegated run (docs/bugs/BIND-9.md). That tool
#: is executed by the model provider, not inside the local sandbox, so ``network_access=false`` does not touch it; it is
#: offered by default in every sandbox mode (codex-cli 0.161.0: the tools a stub model is sent; ``disabled`` removes it, the
#: older ``tools.web_search=false`` and ``--disable web_search`` do not).
WEB_SEARCH_OFF = 'web_search="disabled"'


def codex_exec_args(binary: str, *, model: str, cwd: str, prompt: str, sandbox: str | None = None) -> list[str]:
    """The argv of one ``codex exec`` run. All arguments are separate list items -- no shell expansion.

    EVERY caller gets ``--ignore-rules``: no execpolicy ``.rules`` file, user or project, is loaded. ``--ignore-user-config``
    does NOT cover rules, and a rule such as ``prefix_rule(pattern=["curl"], decision="allow")`` makes Codex run a matching
    command OUTSIDE the sandbox, with network, whatever the sandbox mode (docs/BUGS.md BIND-6; the router chain and the MCP
    tools were exposed the same way, BIND-8). The owner's own rules allow ``curl``, ``git push`` and ``gh pr merge``.
    ``run_codex`` does not start a CLI that does not list the flag (:func:`unprotected_refusal`).

    ``sandbox=None`` adds no sandbox flag, so ``codex exec`` keeps its own default (read-only); that is what every
    pure-LLM caller gets. A delegated agent run (owner decision D-357, 2026-11-03) passes ``"workspace-write"`` or
    ``"read-only"`` and gets two more guarantees, each checked live against codex-cli 0.161.0 with a stub model on loopback
    (tests/test_bind_codex_sandbox_live.py):

    * ``workspace-write`` turns the network OFF explicitly (``sandbox_workspace_write.network_access=false``, so the
      run does not depend on the default staying off) and drops ``/tmp`` and ``$TMPDIR`` from the writable roots
      (``exclude_slash_tmp``, ``exclude_tmpdir_env_var``), which leaves the work tree itself as the only writable
      root; ``run_codex`` gives the run a temp dir of its own inside it (:func:`make_run_tmpdir`).
    * both modes remove Codex's hosted ``web_search`` tool (``-c web_search="disabled"``), which the model provider runs
      outside the sandbox and which is offered by default (BIND-9).
    * the flags sit before ``-m`` and are not user-configurable, because ``--ignore-user-config`` means no
      ``config.toml`` can widen them (and ``--ignore-rules`` no rules file).

    ``codex debug prompt-input`` reports what the MODEL is told ("Network access is restricted"); it does not show
    enforcement. Enforcement is the live test.
    """
    # All arguments passed as separate list items — no shell expansion.
    # --skip-git-repo-check: llm_router is a pure-LLM consumer, not a code-edit
    # client; without this flag Codex CLI v0.133+ refuses to run when ``cwd``
    # is outside a trusted git repo ("Not inside a trusted directory and
    # --skip-git-repo-check was not specified") and exits non-zero — which
    # the router then logs as "Codex exited 1" and skips Codex for the
    # entire chain. Always-on is safe for a pure-LLM call because we never ask
    # Codex to mutate the working tree; the one exception is a delegated agent
    # run (``sandbox="workspace-write"`` above), which is writable on purpose
    # and has the network off.
    # --json: emit JSONL events line-by-line for streaming progress visibility
    #
    # -c model_provider=openai: LLM Router's own installer (commands/install.py,
    # _install_codex_gateway_config) sets `model_provider = "llm_router"` as the
    # GLOBAL default in ~/.codex/config.toml, looping Codex's own calls back
    # through LLM Router's local gateway (127.0.0.1:17900) for its own routing
    # benefits. That gateway doesn't yet speak the exact OpenAI "responses"
    # wire shape Codex's client expects, so every call through it fails with
    # an undecodable-stream error. This dispatch must always reach the real
    # ChatGPT-authenticated backend regardless of that global default, so the
    # provider is pinned back to the built-in "openai" provider here — scoped
    # to this one subprocess call, no edit to the user's global config.
    # --ignore-user-config: skips loading ~/.codex/config.toml entirely (auth
    # still comes from CODEX_HOME). This repo's own installer can register
    # llm_router as an MCP tool server inside that file — separate from the
    # model_provider loop-back handled above — and an agentic Codex run that
    # calls its own MCP tools could reach back into llm_router from inside a
    # subprocess llm_router itself spawned. `-c model_provider=openai` below
    # is a direct config override, not a config.toml read, so it still applies
    # with the file ignored.
    args = [binary, "exec", "--json", "--ignore-user-config", IGNORE_RULES_FLAG]
    if sandbox == "workspace-write":
        args += ["--sandbox", "workspace-write",
                 "-c", "sandbox_workspace_write.network_access=false",
                 "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                 "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
    elif sandbox == "read-only":
        args += ["--sandbox", "read-only"]
    if sandbox in SANDBOX_MODES:  # a delegated run has no network: the provider-side search tool goes with it (BIND-9)
        args += ["-c", WEB_SEARCH_OFF]
    args += [
        "-m", model,
        "-c", "model_provider=openai",
        "--color", "never",
        "--skip-git-repo-check",
        "-C", cwd,
        prompt,
    ]
    return args


#: The directory, inside a delegated run's writable root, that holds one temp dir per run. ``/tmp`` and ``$TMPDIR`` are not
#: writable in a delegated run (:func:`codex_exec_args`), so tests and tools that need a temp dir get this one through
#: ``TMPDIR``. Its own ``.gitignore`` (``*``, which also ignores the file itself) keeps it out of ``git status`` and out
#: of any commit; it is created before the run, the run's dir is removed after it, and a dir a killed run left behind
#: is removed by the next run once it is a day old.
RUN_TMP_PARENT = ".llm-router-codex-tmp"
_RUN_TMP_STALE_S = 24 * 3600
_RUN_ID_CHARS = frozenset("0123456789abcdef")


def make_run_tmpdir(root: str) -> str | None:
    """Create ``<root>/.llm-router-codex-tmp/<run-id>`` (0700) and return it, or None when it cannot be made (the run
    then has no temp dir at all: it still stays inside its sandbox).

    The parent must be a real directory inside ``root``. A repository can ship ``.llm-router-codex-tmp`` as a symlink to
    somewhere else, and a delegated run can swap it for one while it runs (``root`` is writable): following it would put
    the run dir, and the stale-dir pruning below, outside the work tree."""
    parent = os.path.join(root, RUN_TMP_PARENT)
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.islink(parent) or os.path.realpath(parent) != os.path.join(os.path.realpath(root), RUN_TMP_PARENT):
            return None
        try:
            fd = os.open(os.path.join(parent, ".gitignore"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.write(fd, b"*\n")
            finally:
                os.close(fd)
        _prune_stale_run_tmpdirs(parent)
        path = os.path.join(parent, uuid.uuid4().hex[:12])
        os.mkdir(path, 0o700)
        return path
    except OSError:
        return None


def _prune_stale_run_tmpdirs(parent: str) -> None:
    """Remove run dirs (named like the ones :func:`make_run_tmpdir` makes) that are over a day old."""
    cutoff = time.time() - _RUN_TMP_STALE_S
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        path = os.path.join(parent, name)
        try:
            if (len(name) == 12 and set(name) <= _RUN_ID_CHARS and os.path.isdir(path)
                    and not os.path.islink(path) and os.stat(path).st_mtime < cutoff):
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def remove_run_tmpdir(path: str | None) -> None:
    """Remove one run's temp dir (never raises). A symlink is unlinked, not followed."""
    if not path:
        return
    try:
        if os.path.islink(path):
            os.unlink(path)
        else:
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


async def run_codex(
    prompt: str,
    model: str = "gpt-5.5",
    working_dir: str | None = None,
    timeout: int | None = None,
    on_event: "Callable[[str, str], Awaitable[None]] | None" = None,
    context_root: str | None = None,
    messages: list | None = None,
    transcript_path: str | None = None,
    target_window: int = CODEX_TARGET_WINDOW,
    sandbox: str | None = None,
    caller: str = "",
) -> CodexResult:
    """Run a task through the Codex CLI agent as a subprocess.

    Invokes ``codex exec`` with an explicit argument list via
    ``asyncio.create_subprocess_exec`` — no shell expansion is involved,
    so the prompt string is safe from injection regardless of content.

    SECURITY: Subprocess runs with a filtered environment that excludes
    all API keys and tokens to prevent exposure via /proc/[pid]/environ.

    Error recovery strategy:
        - If the binary is not found, returns a ``CodexResult`` with
          ``exit_code=1`` and an installation hint (no exception raised).
        - If the process exceeds ``timeout``, it is killed and a result
          with ``exit_code=124`` (matching the Unix ``timeout`` convention)
          is returned.
        - Any other exception (e.g. permission denied) is caught and
          returned as a result with ``exit_code=1``.

    Args:
        prompt: The task or question to send to Codex.
        model: Which OpenAI model to use (default: ``"gpt-5.5"`` — the current
            Codex CLI default; both ``gpt-5.5`` and ``gpt-5.4`` work on
            ChatGPT-account auth, see :func:`_load_codex_models`).
        working_dir: Working directory for the Codex process.  Defaults
            to the current working directory. This is also the subprocess
            cwd, so callers that only want OKF context scoped to a project
            (without moving where the Codex subprocess actually runs) should
            use ``context_root`` instead.
        timeout: Maximum seconds to wait before killing the process.
            Defaults to ``LLM_ROUTER_CODEX_TIMEOUT`` env var (300s).
        context_root: Project root for the context pack's project layer
            (OKF, repo state, instructions digest), independent of
            ``working_dir``/subprocess cwd. Defaults to ``working_dir``. With
            neither, no project layer is added (the old ``inject`` path used
            the current repo). A router dispatch that knows the caller's
            session scope but must not change where Codex runs passes this.
        messages: The caller's conversation (chat or Responses items), used as
            pack ``recent`` when no rollout file is readable.
        transcript_path: A Codex rollout JSONL file to read the conversation
            from. A missing or unreadable file falls back to ``messages``.
        target_window: Token window the pack is sized against (default
            ``CODEX_TARGET_WINDOW``, an unsourced assumption).
        sandbox: ``None`` (default) passes no sandbox flag, so ``codex exec`` keeps its own
            default (read-only): every pure-LLM caller (router chain, MCP tools, evaluators).
            ``"workspace-write"`` is for a delegated AGENT run (agent-route, D-357): the working
            directory is writable, the network is off, ``/tmp`` and ``$TMPDIR`` are not writable, and the
            child's ``TMPDIR`` is a per-run directory inside the working directory (created before the run,
            removed after it). ``"read-only"`` is the same without writes. Both ignore execpolicy rules
            (:func:`codex_exec_args`). Anything else is refused: no caller may ask for ``danger-full-access``
            through here.
        caller: Who is spending the Plus meter. D-373 reserves the meter for sub-agent delegation: every caller
            except ``"agent_route"`` is refused (``reason_code="meter_reserved"``, no process started) once the
            weekly meter passes the reserve line, and a caller that names nothing is guarded too
            (:mod:`llm_router.codex_meter`). One exception, for a hook installed before ``caller`` existed: a call that
            passes a ``sandbox`` and no ``caller`` is a delegated agent run, which only agent-route makes, and is read as
            agent-route's (every pure-LLM caller passes ``sandbox=None``).

    Returns:
        A ``CodexResult`` with the process output, model name, exit code,
        and wall-clock duration.  Never raises; all errors are captured
        in the result.
    """
    from llm_router.safe_subprocess import get_safe_env

    if not caller and sandbox is not None:
        caller = "agent_route"  # hook 27 (before D-373) passes the D-357 sandbox and no caller: see the docstring

    # D-373: before any work is done for the call (context pack, binary probe), not after it.
    try:
        from llm_router import codex_meter

        reserved = codex_meter.refusal(caller)
    except Exception as exc:  # noqa: BLE001 -- a broken guard refuses; it never opens the meter
        from llm_router import failopen

        failopen.record("CHZ-FO-CODEX-RESERVE-GUARD", exc, detail=str(caller)[:40])
        reserved = "Codex is reserved for sub-agent delegation (D-373); the reserve guard failed, so this caller was not run."
    if reserved is not None:
        return CodexResult(content=reserved, model=model, exit_code=1, duration_sec=0.0, reason_code="meter_reserved")

    try:
        from llm_router.context_pack import build_pack

        pack = build_pack(
            prompt,
            messages,
            transcript_path=transcript_path,
            project_root=(context_root if context_root is not None else working_dir),
            target_window=target_window,
            door="codex",
            target_provider="codex",
        )
        prompt = _render_pack_prompt(pack)
    except Exception:                                        # noqa: BLE001
        pass

    binary = find_codex_binary()
    if not binary:
        return CodexResult(
            content="Codex CLI not found. Install from https://openai.com/codex",
            model=model, exit_code=1, duration_sec=0.0,
            reason_code="binary_missing",
        )

    # BIND-8: never start a CLI that cannot ignore execpolicy rules. The probe runs once per binary, off the event loop.
    if binary not in _RULES_SUPPORT:
        await asyncio.to_thread(codex_supports_ignore_rules, binary)
    refusal = unprotected_refusal(binary)
    if refusal is not None:
        return CodexResult(content=refusal, model=model, exit_code=1, duration_sec=0.0, reason_code="no_ignore_rules")

    cwd = working_dir or os.getcwd()

    # Use configurable timeout if not explicitly provided
    if timeout is None:
        from llm_router.timeout_config import codex_timeout
        timeout = codex_timeout()

    # argv: see codex_exec_args (one place for the flags and the reason for each).
    if sandbox is not None and sandbox not in SANDBOX_MODES:
        return CodexResult(
            content=f"codex: unsupported sandbox mode {sandbox!r}; allowed: {', '.join(SANDBOX_MODES)}",
            model=model, exit_code=1, duration_sec=0.0, reason_code="spawn_error",
        )
    args = codex_exec_args(binary, model=model, cwd=cwd, prompt=prompt, sandbox=sandbox)

    start = time.monotonic()
    run_tmp: str | None = None
    try:
        # Use safe environment that excludes API keys and tokens
        safe_env = get_safe_env()
        if sandbox == "workspace-write":
            # /tmp and $TMPDIR are not writable in this mode, so the child's temp dir lives inside its root
            run_tmp = make_run_tmpdir(cwd)
            if run_tmp:
                safe_env["TMPDIR"] = run_tmp

        # Codex CLI validates every configured model_provider at startup —
        # including ones this call never uses — and hard-fails the whole turn
        # if any declared `env_key` is unset. A stray [model_providers.llm_router]
        # block (base_url http://127.0.0.1:17900/v1, env_key LLM_ROUTER_API_KEY)
        # in ~/.codex/config.toml trips this even though we always target the
        # ChatGPT-authenticated OpenAI provider (-m gpt-5.x), never "llm_router".
        # Only the variable's presence is checked, not its value, so a
        # placeholder here — scoped to this subprocess only — satisfies Codex
        # without touching the user's global CLI config.
        safe_env.setdefault("LLM_ROUTER_API_KEY", "unused-placeholder")

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=safe_env,
            limit=_STDOUT_LINE_LIMIT,
            start_new_session=(os.name == "posix"),
        )

        text_chunks: list[str] = []
        stderr_buf: list[bytes] = []
        cli_noise: list[str] = []      # non-JSON stdout: CLI chatter, not output
        codex_errors: list[str] = []   # item.type == "error" messages

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            kept = 0
            it = proc.stderr.__aiter__()
            while True:  # keep draining so the child never blocks on a full pipe
                try:
                    line = await it.__anext__()
                except StopAsyncIteration:
                    break
                except (ValueError, asyncio.LimitOverrunError):
                    continue  # over-long stderr line: diagnostics only
                if kept < _STDERR_CAP:
                    stderr_buf.append(line)
                    kept += len(line)

        stderr_task = asyncio.create_task(_drain_stderr())

        assert proc.stdout is not None
        truncated = capped = False
        total = 0
        thread_id = ""

        async def _consume() -> None:
            nonlocal truncated, capped, total, thread_id
            lines = proc.stdout.__aiter__()
            while True:
                try:
                    raw = await lines.__anext__()
                except StopAsyncIteration:
                    break
                except (ValueError, asyncio.LimitOverrunError):
                    # One line over _STDOUT_LINE_LIMIT: the reader discarded it
                    # (its tail arrives as the next, non-JSON, "line"). Keep
                    # going rather than lose the whole delegation.
                    truncated = True
                    continue
                total += len(raw)
                if total > _STDOUT_TOTAL_CAP:
                    truncated = capped = True
                    await _kill_tree(proc)
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    # `codex exec --json` emits JSONL. A non-JSON line on stdout is
                    # the CLI talking, not the model answering — and treating it as
                    # content is how "Reading additional input from stdin..." was
                    # returned to the caller AS THE ANSWER. Observed twice on
                    # 2026-09-23, ~20s each, reported as a successful 70-token
                    # completion when the turn used 0 input and 0 output tokens.
                    #
                    # Kept, not dropped: it is the only diagnostic when nothing else
                    # arrives, which is exactly the failing case. Used solely as a
                    # last-resort fallback below, never mixed into real output.
                    if len(cli_noise) < _NOISE_MAX_LINES:
                        cli_noise.append(line[:_NOISE_MAX_CHARS])
                    continue

                ev_type = ev.get("type", "")
                if ev_type == "item.completed":
                    item = ev.get("item", {}) or {}
                    # An error item carries `message`, not `text`, so the old code
                    # read "" and dropped it in silence. That is how
                    # `codex/gpt-4o-mini` — a model this CLI does not know — looked
                    # like an empty success instead of a routing error.
                    if item.get("type") == "error":
                        codex_errors.append(str(item.get("message", "")).strip())
                        continue
                    text = item.get("text", "")
                    if text:
                        text_chunks.append(text)
                        if on_event:
                            try:
                                await on_event("item.completed", text[:120])
                            except Exception:
                                pass
                elif ev_type == "turn.completed":
                    if on_event:
                        usage = ev.get("usage", {})
                        try:
                            await on_event(
                                "turn.completed",
                                f"done — {usage.get('output_tokens','?')} tokens",
                            )
                        except Exception:
                            pass
                elif ev_type in ("error", "turn.failed"):
                    # Top-level failure events, NOT item.completed items. A ChatGPT
                    # usage-limit hit arrives only as these two (captured
                    # 2026-10-03: {"type":"error","message":"You've hit your usage
                    # limit ... try again at 11:33 PM."} then a turn.failed carrying
                    # the same text). Before this branch they were dropped and the
                    # caller saw "codex: empty completion (no output)", so the
                    # reset time never reached provider_reset and the quota wall
                    # was indistinguishable from a model that said nothing.
                    err = ev.get("error")
                    msg = err.get("message") if isinstance(err, dict) else ev.get("message")
                    msg = str(msg or "").strip()
                    if msg and msg not in codex_errors:  # the two events repeat it
                        codex_errors.append(msg)
                elif ev_type in ("turn.started", "thread.started"):
                    if ev_type == "thread.started" and not thread_id:
                        tid = ev.get("thread_id")
                        if isinstance(tid, str) and _THREAD_ID.fullmatch(tid):
                            thread_id = tid     # the rollout file's name carries it (session_routing counts the run's responses there)
                    if on_event:
                        try:
                            await on_event(ev_type, "")
                        except Exception:
                            pass

        try:
            await asyncio.wait_for(_consume(), timeout=timeout)
        except asyncio.TimeoutError:
            # A silent codex (no output) never reached the old per-line deadline
            # check, so it could only be ended by the hook's outer kill.
            await _kill_tree(proc)
            stderr_task.cancel()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:  # noqa: BLE001 -- already timed out; best effort
                pass
            partial = "\n".join(text_chunks).strip()
            return CodexResult(
                content=(f"Codex timed out after {timeout}s"
                         + (f"\n[partial output]\n{partial}" if partial else "")),
                model=model, exit_code=124,
                duration_sec=time.monotonic() - start,
                reason_code="timeout", truncated=truncated, thread_id=thread_id,
            )
        except asyncio.CancelledError:
            await _kill_tree(proc)  # never leave the tree running if cancelled
            raise

        await proc.wait()
        await stderr_task
        duration = time.monotonic() - start

        output = "\n".join(text_chunks).strip()
        # An error the CLI reported is a FAILURE, not an empty success. Without
        # this the caller cannot tell "the model said nothing" from "the model
        # does not exist", and the router records the second as a completion.
        if not output and codex_errors:
            return CodexResult(
                content="codex: " + "; ".join(e for e in codex_errors if e),
                model=model, exit_code=proc.returncode or 1,
                duration_sec=duration, reason_code="cli_error",
                truncated=truncated, thread_id=thread_id,
            )
        had_real_answer = bool(output)
        if not output and stderr_buf:
            output = b"".join(stderr_buf).decode("utf-8", errors="replace").strip()
        if not output and cli_noise:
            output = "\n".join(cli_noise).strip()

        if not had_real_answer:
            # No item.completed text ever arrived, so whatever is in `output`
            # now (stderr, or non-JSON stdout chatter such as "Reading
            # additional input from stdin...") is CLI status noise, not a
            # model answer. Keep it in `content` for diagnostics -- dropping
            # it would replace one wrong answer with no answer at all -- but
            # never report exit_code 0 for it. Live regression 2026-09-26:
            # this exact banner came back as a "successful" 205-token
            # completion because exit_code fell through to
            # `proc.returncode or 0` (0) even though no answer was ever
            # produced, so the router accepted it instead of raising and
            # falling back to the next model in the chain (router.py,
            # `if not codex_result.success: raise ...`).
            return CodexResult(
                content=output or "codex: empty completion (no output)",
                model=model,
                exit_code=proc.returncode or 1,
                duration_sec=duration,
                reason_code=("output_cap_exceeded" if capped
                             else "nonzero_exit" if proc.returncode
                             else "empty_completion"),
                truncated=truncated, thread_id=thread_id,
            )

        # We killed it ourselves at the byte cap: the answer so far stands.
        rc = 0 if capped else (proc.returncode or 0)
        if capped:
            output = f"{output}\n\n{TRUNCATION_MARKER}"
        return CodexResult(
            content=output, model=model,
            exit_code=rc, duration_sec=duration,
            reason_code=("output_cap_exceeded" if capped
                         else "nonzero_exit" if rc else ""),
            truncated=truncated, thread_id=thread_id,
        )
    except Exception as e:
        return CodexResult(
            content=f"Codex error: {e}",
            model=model, exit_code=1, duration_sec=time.monotonic() - start,
            reason_code="spawn_error",
        )
    finally:
        remove_run_tmpdir(run_tmp)


# Initialize Codex cache at module import time (before any async routing code runs).
# This is critical to prevent blocking I/O from hanging the event loop.
_initialize_codex_cache()
