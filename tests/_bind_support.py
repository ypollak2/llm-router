"""Support for the BIND W1 hook tests: a stand-in ``codex`` executable and a subprocess runner.

Why this exists. The Codex agent-route handoff was void for 317 of 317 delegations
(docs/BUGS.md BIND-1) because ``hooks/agent-route.py`` printed a log line to stdout in front of its
decision, and Claude Code ignores a decision that is not the only thing on stdout. Every earlier test
replaced the call that logs (``_try_codex_subagent_delegation`` or ``_log_cli_savings``), so none could
see it. Tests built on this module run the REAL hook script as a subprocess, with a real executable
standing in for ``codex`` (found through ``CODEX_PATH``, the override ``find_codex_binary`` honours;
it never searches ``PATH``), so ``run_codex``, ``_log_cli_savings`` and the structlog default sink all run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from tests._child_ollama_guard import guard_pythonpath

REPO = Path(__file__).resolve().parents[1]
HOOKS_SRC = REPO / "src" / "llm_router" / "hooks"
AGENT_ROUTE = HOOKS_SRC / "agent-route.py"

#: A PreToolUse[Agent] prompt the hook classifies as task type ``code``, which Codex delegation accepts.
SUITABLE_PROMPT = "implement a fix for the off-by-one bug in the pager and explain the root cause"
#: Reaches NS3's ``unsuitable`` branch (the multi-file-write phrase), so Codex is never started.
UNSUITABLE_PROMPT = "refactor the entire codebase across multiple files to rename Foo to Bar"


def quota_text(hours_ahead: float = 2.0) -> str:
    """The captured Codex usage-limit wording, with a reset time safely in the future."""
    import datetime as _dt

    when = (_dt.datetime.now() + _dt.timedelta(hours=hours_ahead)).strftime("%I:%M %p")
    return (
        "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
        f"https://chatgpt.com/codex/settings/usage to purchase more credits or try again at {when}."
    )


def write_codex_stub(
    directory: Path,
    *,
    mode: str = "answer",
    answer: str = "STUB-CODEX-ANSWER",
    argv_log: Path | None = None,
    sleep_s: float = 0.0,
    help_lists_ignore_rules: bool = True,
) -> Path:
    """Write an executable named ``codex`` that behaves like ``codex exec --json`` and return its path.

    ``mode``: ``answer`` (one agent message, exit 0), ``quota`` (the usage-limit error events, exit 1) or
    ``fail`` (no events, exit 2). Each call appends ``{"argv": [...], "cwd": ..., "tmpdir": ..., "tmpdir_exists": ...}``
    to ``argv_log`` so a test can assert what the hook really launched. The script embeds its configuration, so it does not depend on
    which environment variables the hook passes to the child.

    ``codex exec --help`` is the capability probe ``run_codex`` makes once per process (BIND-8): the stub answers it with a
    help text that does, or with ``help_lists_ignore_rules=False`` does not, list ``--ignore-rules``, and appends one line
    to ``<argv_log>.probes`` instead of ``argv_log``, so a launch count never includes a probe.
    """
    directory.mkdir(parents=True, exist_ok=True)
    body = textwrap.dedent(
        f"""\
        import json, os, sys, time
        if sys.argv[1:3] == ["exec", "--help"]:
            HELP = "Usage: codex exec [OPTIONS]\\n      --ignore-user-config\\n          Do not load config.toml\\n" + (
                "\\n      --ignore-rules\\n          Do not load user or project execpolicy .rules files\\n"
                if {help_lists_ignore_rules!r} else "")
            if {str(argv_log) + ".probes" if argv_log else None!r}:
                with open({str(argv_log) + ".probes" if argv_log else None!r}, "a") as fh:
                    fh.write("probe\\n")
            sys.stdout.write(HELP)
            sys.exit(0)
        MODE = {mode!r}
        ANSWER = {answer!r}
        QUOTA = {quota_text()!r}
        ARGV_LOG = {str(argv_log) if argv_log else None!r}
        if ARGV_LOG:
            with open(ARGV_LOG, "a") as fh:
                tmp = os.environ.get("TMPDIR") or ""
                fh.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(),
                                      "tmpdir": tmp or None, "tmpdir_exists": bool(tmp) and os.path.isdir(tmp),
                                      "env": {{"LITELLM_LOG": os.environ.get("LITELLM_LOG")}}}}) + "\\n")
        time.sleep({sleep_s!r})
        def ev(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()
        ev({{"type": "thread.started", "thread_id": "stub"}})
        ev({{"type": "turn.started"}})
        if MODE == "answer":
            ev({{"type": "item.completed", "item": {{"type": "agent_message", "text": ANSWER}}}})
            ev({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 5}}}})
            sys.exit(0)
        if MODE == "quota":
            ev({{"type": "error", "message": QUOTA}})
            ev({{"type": "turn.failed", "error": {{"message": QUOTA}}}})
            sys.exit(1)
        sys.stderr.write("stub codex: simulated failure\\n")
        sys.exit(2)
        """
    )
    script = directory / "codex_stub.py"
    script.write_text(body)
    launcher = directory / "codex"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(0o755)
    return launcher


def init_repo(path: Path) -> Path:
    """Create ``path`` as a real git work tree and return it. ``git -C <dir> rev-parse --show-toplevel`` is how the
    hook decides a session may write, and an empty ``.git`` directory does not satisfy it. Inherited ``GIT_*``
    variables are dropped so a test run inside a git hook cannot re-initialise some other repository."""
    path.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, env=env)
    return path


def hook_env(home: Path, **extra: str) -> dict[str, str]:
    """A clean environment for running a hook: no inherited router or session settings, state under ``home``."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LLM_ROUTER_", "CLAUDE_CODE_", "CODEX_")) and k != "CLAUDECODE"
    }
    state = home / ".llm-router"
    state.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "LLM_ROUTER_HOME": str(state),
            # DEBUG so the log lines that polluted stdout are really emitted; with the default INFO level the
            # debug line is dropped and a leak could not show.
            "LLM_ROUTER_LOG_LEVEL": "DEBUG",
            "LLM_ROUTER_NO_DETACHED_SPAWN": "1",
            "LLM_ROUTER_MAP_REDISCOVERY": "off",
            "LLM_ROUTER_ROUTE_BANNER": "off",
            "LLM_ROUTER_MEM_GUARD": "off",   # the memory guard probes /api/ps, /api/tags, /api/show; fake Ollama servers count requests
            "LLM_ROUTER_PROVIDER_RESET_PATH": str(state / "provider_reset.json"),
            "CLAUDE_CODE_SESSION_ID": "bind-test-session",
        }
    )
    # Ensure the Ollama guard is on PYTHONPATH so child hooks refuse live ports 11434/11435.
    env["PYTHONPATH"] = guard_pythonpath(str(REPO / "src"))
    env.update(extra)
    return env


def agent_payload(prompt: str, *, subagent_type: str = "general-purpose", tool_use_id: str = "toolu_bind_1",
                  cwd: str | None = None, session_id: str = "bind-test-session", **tool_input) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_use_id": tool_use_id,
        "session_id": session_id,
        # not the repo checkout: a delegated stub run there would put its per-run temp dir (and the dir's .gitignore) in it
        "cwd": cwd or tempfile.gettempdir(),
        "tool_input": {"prompt": prompt, "subagent_type": subagent_type, **tool_input},
    }


def run_hook(script: Path, payload: dict, env: dict[str, str], cwd: Path | None = None,
             timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
        cwd=str(cwd) if cwd else None, timeout=timeout,
    )


def decision_of(proc: subprocess.CompletedProcess) -> dict | None:
    """The one JSON object a hook printed, or None when it printed nothing.

    A host treats stdout that is not exactly one JSON object as plain text and applies no decision, so
    anything else (a log line first, two objects, trailing text) is a failure, not a value to skip.
    """
    out = proc.stdout
    if not out.strip():
        return None
    try:
        obj = json.loads(out)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"hook stdout is not one JSON object ({exc}); first 300 chars: {out[:300]!r}\n"
            f"stderr head: {proc.stderr[:300]!r}"
        ) from None
    assert isinstance(obj, dict), f"hook stdout is JSON but not an object: {out[:200]!r}"
    assert out.lstrip().startswith("{"), f"stdout does not start with '{{': {out[:80]!r}"
    return obj


def stub_calls(argv_log: Path) -> list[dict]:
    """The launches the stub recorded (empty when Codex was never started)."""
    if not argv_log.exists():
        return []
    return [json.loads(line) for line in argv_log.read_text().splitlines() if line.strip()]


def ledger_rows(home: Path) -> list[dict]:
    path = home / ".llm-router" / "north_star_units.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def break_results_dir(home: Path) -> None:
    """Make ``<router home>/agent-results`` unwritable-as-a-directory (a regular file stands there), so a Codex
    handoff takes the deny fallback instead of the file echo."""
    state = home / ".llm-router"
    state.mkdir(parents=True, exist_ok=True)
    (state / "agent-results").write_text("not a directory")


def echo_path_of(decision: dict) -> str:
    """The saved-result path named by a file-echo decision (allow + rewritten prompt)."""
    import re

    prompt = decision["hookSpecificOutput"]["updatedInput"]["prompt"]
    return re.search(r"Codex result saved at (\S+) \(task:", prompt).group(1)


def delivered_text(decision: dict) -> str:
    """The Codex answer a decision delivered: the deny reason, or the content of the file the echo names."""
    if "reason" in decision:
        return decision["reason"]
    return Path(echo_path_of(decision)).read_text(encoding="utf-8")
