"""Claude Code local agent — route offload tasks to the Claude Code CLI.

The `claude` CLI runs one-shot prompts non-interactively using the user's Claude
Code subscription (subscription auth, no API key). This lets LLM Router's offload tools
spend Claude on the hardest tasks without a separate Anthropic API key/billing.

Uses asyncio.create_subprocess_exec (not shell) for safe argument passing. The
router gates this provider on real subscription pressure so it never starves the
user's primary Claude Code work.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

CLAUDE_PATHS = [
    os.path.expanduser("~/.local/bin/claude"),
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    os.path.expanduser("~/.npm-global/bin/claude"),
]
"""Ordered filesystem locations to search for the Claude Code CLI binary."""

CLAUDE_MODELS = ["opus", "sonnet", "haiku"]
"""Claude CLI model aliases, best-to-fast. The router maps its per-tier
``anthropic/*`` selection to one of these via :func:`_model_alias`."""

# ── Blocking-I/O mitigation (mirrors codex_agent) ────────────────────────────
# is_claude_available() is called from async routing; sync filesystem I/O would
# block the event loop. Cache at import time; positive cache is trusted, a
# negative cache re-probes at most once per _PROBE_INTERVAL_SEC so it self-heals
# if the CLI is installed after the daemon started.
_CLAUDE_BINARY_PATH: str | None = None
_PROBE_INTERVAL_SEC: float = 60.0
_LAST_PROBE_TS: float = 0.0


def _initialize_claude_cache() -> None:
    """Populate the binary-path cache synchronously at module import."""
    global _CLAUDE_BINARY_PATH
    env_path = os.environ.get("CLAUDE_CODE_PATH")
    if env_path:
        full = os.path.expanduser(env_path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            _CLAUDE_BINARY_PATH = full
            return
    for path in [shutil.which("claude"), *CLAUDE_PATHS]:
        if not path:
            continue
        full = os.path.expanduser(path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            _CLAUDE_BINARY_PATH = full
            break


def find_claude_binary() -> str | None:
    """Return the path to an executable `claude` CLI, honouring ``CLAUDE_CODE_PATH``."""
    env_path = os.environ.get("CLAUDE_CODE_PATH")
    if env_path:
        full = os.path.expanduser(env_path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    for path in [shutil.which("claude"), *CLAUDE_PATHS]:
        if not path:
            continue
        full = os.path.expanduser(path)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None


def is_claude_available() -> bool:
    """True if a `claude` CLI binary is findable (positive-cache + 60s re-probe)."""
    global _CLAUDE_BINARY_PATH, _LAST_PROBE_TS
    if _CLAUDE_BINARY_PATH is not None:
        return True
    now = time.monotonic()
    if now - _LAST_PROBE_TS < _PROBE_INTERVAL_SEC:
        return False
    _LAST_PROBE_TS = now
    _CLAUDE_BINARY_PATH = find_claude_binary()
    return _CLAUDE_BINARY_PATH is not None


def _reset_claude_cache_for_tests() -> None:
    """Drop caches so the next is_claude_available() re-probes (tests only)."""
    global _CLAUDE_BINARY_PATH, _LAST_PROBE_TS
    _CLAUDE_BINARY_PATH = None
    _LAST_PROBE_TS = 0.0


def offload_available(config: object) -> bool:
    """Whether Claude may be used for OFFLOAD right now.

    True only when subscription mode is on, the `claude` CLI is installed (so
    anthropic/* can actually EXECUTE rather than dead-end to local), and the combined
    5h+weekly Claude pressure is below ``llm_router_claude_offload_max_pressure`` — so
    offload never starves the user's primary Claude Code work.
    """
    if not getattr(config, "llm_router_claude_subscription", False):
        return False
    if not is_claude_available():
        return False
    from llm_router.claude_usage import get_claude_pressure
    cap = getattr(config, "llm_router_claude_offload_max_pressure", 0.80)
    return get_claude_pressure() < cap


def model_alias(model: str) -> str:
    """Map a router model spec (e.g. ``anthropic/claude-opus-4-8``) to a CLI alias."""
    normalized = model.removeprefix("anthropic/").lower()
    if "opus" in normalized:
        return "opus"
    if "haiku" in normalized:
        return "haiku"
    return "sonnet"


_model_alias = model_alias  # kept: existing importers and tests use the private name


@dataclass
class ClaudeResult:
    """Result of one Claude Code CLI execution.

    exit_code: 0 = success, 124 = timeout, 1 = error / binary-not-found.
    """
    content: str
    model: str
    exit_code: int
    duration_sec: float
    # Filled only for a ``structured=True`` call whose stdout parsed as the CLI's
    # ``--output-format json`` document. ``None`` means the CLI did not say; it is never 0.
    session_id: str | None = None
    # PER-CALL tokens: ``input`` (uncached), ``cache_read``, ``cache_write``, ``output``.
    # ``None`` unless the CLI reported all four.
    usage: dict[str, int] | None = None
    # ``total_cost_usd`` exactly as reported. Under ``--resume`` it is CUMULATIVE for the
    # session, so a per-call figure is a difference of two of these (``claude_resume``).
    total_cost_usd: float | None = None

    @property
    def success(self) -> bool:
        return self.exit_code == 0


def _parse_structured(raw: str) -> dict | None:
    """The CLI's ``--output-format json`` document, or None when stdout is not one."""
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return doc if isinstance(doc, dict) else None


def _usage_of(doc: dict) -> dict[str, int] | None:
    """Per-call token counts from a CLI result document; None unless all four are real ints."""
    u = doc.get("usage")
    if not isinstance(u, dict):
        return None
    keys = (("input", "input_tokens"), ("cache_read", "cache_read_input_tokens"),
            ("cache_write", "cache_creation_input_tokens"), ("output", "output_tokens"))
    out: dict[str, int] = {}
    for name, key in keys:
        v = u.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None          # a missing count is unknown, not zero
        out[name] = v
    return out


_ISOLATED_CWD_WARNED: set[tuple[str, str]] = set()


def isolated_cwd() -> tuple[str | None, str]:
    """``(dir, reason)``: the neutral, empty, private cwd for an isolated offload.

    ``<tmp>/llm-router-claude-offload-<uid>``, mode 0o700, never under $HOME (``project``
    settings and CLAUDE.md resolve from the cwd, and from $HOME that pulls the user's
    ~/.claude back in; enforced on the resolved path, so TMPDIR=$HOME/tmp is refused).
    ``(None, reason)`` when it cannot be used safely (under $HOME, exists but is not a real
    dir (a symlink counts as not a dir) owned by this uid, or is group/world-writable): the
    caller then keeps today's cwd. The warning is logged once per process per reason.
    """
    import logging
    import stat
    import tempfile

    uid = os.getuid() if hasattr(os, "getuid") else 0
    path = os.path.join(tempfile.gettempdir(), f"llm-router-claude-offload-{uid}")
    reason = ""
    try:
        home = os.path.realpath(os.path.expanduser("~"))
        real = os.path.realpath(path)
        if real == home or real.startswith(home.rstrip(os.sep) + os.sep):
            reason = "under $HOME (project settings would resolve from ~/.claude)"
        else:
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass
        st = os.lstat(path) if not reason else None
        if st is None:
            pass
        elif not stat.S_ISDIR(st.st_mode):
            reason = "exists but is not a directory"
        elif hasattr(os, "getuid") and st.st_uid != uid:
            reason = "owned by another uid"
        elif st.st_mode & 0o022:
            reason = "group/world-writable"
    except OSError as exc:
        reason = f"cannot create: {exc}"
    if reason:
        if (path, reason) not in _ISOLATED_CWD_WARNED:       # once per process, not per offload
            _ISOLATED_CWD_WARNED.add((path, reason))
            logging.getLogger(__name__).warning(
                "claude offload isolation: neutral cwd %s unusable (%s); using the caller's cwd", path, reason)
        return None, reason
    return path, ""


async def run_claude(
    prompt: str,
    model: str = "sonnet",
    working_dir: str | None = None,
    timeout: int | None = None,
    on_event: "Callable[[str, str], Awaitable[None]] | None" = None,
    context_root: str | None = None,
    resume_session_id: str | None = None,
    structured: bool = False,
    inject_context: bool = True,
    isolate: bool = False,
    subprocess_cwd: str | None = None,
) -> ClaudeResult:
    """Run a one-shot prompt through the `claude` CLI as a subprocess.

    Invokes ``claude -p <prompt> --output-format text --model <alias>`` via
    ``asyncio.create_subprocess_exec`` (no shell — prompt is injection-safe). The
    environment is scrubbed of API keys/tokens; the CLI uses the subscription's
    own credentials. Never raises — all errors are captured in the result.

    ``working_dir`` doubles as the subprocess cwd. ``context_root`` scopes OKF
    context injection independently of it (defaulting to ``working_dir`` when
    not given) — for a caller that knows the session's project scope but must
    not move where the ``claude`` subprocess actually runs.

    ``structured`` runs ``--output-format json`` and fills ``session_id`` / ``usage`` /
    ``total_cost_usd``. ``resume_session_id`` adds ``--resume <id>`` (the caller must use
    the same cwd as the session's first call). ``inject_context=False`` skips OKF/repo
    injection: a resumed session already holds it.

    ``isolate`` adds ``--setting-sources project,local --strict-mcp-config``: the CLI then
    skips the user's settings/hooks and every MCP server, whose per-call-varying output
    otherwise defeats the prompt cache. A resumed call must pass the same value as the
    call that created the session (``claude_resume`` keys on it).

    ``subprocess_cwd`` overrides ONLY the directory the subprocess runs in (context scoping
    still follows ``context_root`` / ``working_dir``); see ``isolated_cwd``.
    """
    from llm_router.safe_subprocess import get_safe_env

    if inject_context:
        try:
            from llm_router.context_injection import inject
            prompt = inject(prompt, root=context_root if context_root is not None else working_dir)
        except Exception:                                        # noqa: BLE001
            pass

    binary = find_claude_binary()
    if not binary:
        return ClaudeResult(
            content="Claude Code CLI not found. Install from https://claude.com/download",
            model=model, exit_code=1, duration_sec=0.0,
        )

    cwd = subprocess_cwd or working_dir or os.getcwd()
    if timeout is None:
        timeout = int(os.environ.get("LLM_ROUTER_CLAUDE_TIMEOUT", "300"))

    args = [binary, "-p", prompt, "--output-format", "json" if structured else "text",
            "--model", _model_alias(model)]
    if isolate:
        args += ["--setting-sources", "project,local", "--strict-mcp-config"]
    if resume_session_id:
        args += ["--resume", resume_session_id]

    start = time.monotonic()
    proc = None
    try:
        env = get_safe_env()
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            # own session so a cancel can stop the whole tree (codex_agent._kill_tree)
            start_new_session=(os.name == "posix"),
        )

        text_chunks: list[str] = []
        stderr_buf: list[bytes] = []

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            async for line in proc.stderr:
                stderr_buf.append(line)

        stderr_task = asyncio.create_task(_drain_stderr())

        assert proc.stdout is not None
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout

        async for raw in proc.stdout:
            if loop.time() > deadline:
                proc.kill()
                return ClaudeResult(
                    content=f"Claude Code timed out after {timeout}s",
                    model=model, exit_code=124,
                    duration_sec=time.monotonic() - start,
                )
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                text_chunks.append(line)
                # A structured document is one JSON blob, not text to show; the result
                # text is replayed to ``on_event`` below once it has been parsed.
                if on_event is not None and not structured:
                    try:
                        await on_event("line", line[:120])
                    except Exception:
                        pass

        await proc.wait()
        await stderr_task
        duration = time.monotonic() - start

        output = "\n".join(text_chunks).strip()
        exit_code = proc.returncode or 0
        session_id = usage = total_cost = None
        if structured:
            doc = _parse_structured(output)
            if doc is not None:
                sid = doc.get("session_id")
                session_id = sid if isinstance(sid, str) and sid else None
                usage = _usage_of(doc)
                tc = doc.get("total_cost_usd")
                total_cost = float(tc) if isinstance(tc, (int, float)) and not isinstance(tc, bool) else None
                result_text = doc.get("result")
                output = result_text.strip() if isinstance(result_text, str) else ""
                if doc.get("is_error") is True:
                    # A refusal / API error reaches us as exit 0 + is_error. Failing the
                    # call (and dropping the ids) lets the caller abandon the session.
                    exit_code = exit_code or 1
                    session_id = usage = total_cost = None
                if on_event is not None:
                    for line in output.splitlines():
                        if line.strip():
                            try:
                                await on_event("line", line.rstrip()[:120])
                            except Exception:
                                pass
        if not output and stderr_buf:
            output = b"".join(stderr_buf).decode("utf-8", errors="replace").strip()

        return ClaudeResult(
            content=output, model=model,
            exit_code=exit_code, duration_sec=duration,
            session_id=session_id, usage=usage, total_cost_usd=total_cost,
        )
    except asyncio.CancelledError:
        # D-154: a cancelled call (the MCP door's deadline, a client disconnect) must not
        # leave the Claude Code process running; same contract as codex_agent.
        if proc is not None:
            from llm_router.codex_agent import _kill_tree
            await _kill_tree(proc)
        raise
    except asyncio.TimeoutError:
        return ClaudeResult(
            content=f"Claude Code timed out after {timeout}s",
            model=model, exit_code=124, duration_sec=float(timeout),
        )
    except Exception as e:
        return ClaudeResult(
            content=f"Claude Code error: {e}",
            model=model, exit_code=1, duration_sec=time.monotonic() - start,
        )


# Populate the availability cache at import (before any async routing runs).
_initialize_claude_cache()
