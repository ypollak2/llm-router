#!/usr/bin/env python3
"""Run every hook command that `llm-router install` registered, exactly as registered.

Origin: scripts/audit-cleanroom/probe.py and verdict.py of the audit branch
`audit/cleanroom-2026-12-18` (commit dd23d774, A1 clean-room matrix). The run logic
(`run`, the three shell builders, `failed_to_run`, the per-event payloads) is copied from
there and cut down to the one question this job asks: does each registered command run in
Git Bash, cmd and PowerShell on Windows?

Reads settings.json from $CLAUDE_CONFIG_DIR, else $LLM_ROUTER_CLAUDE_DIR, else ~/.claude.
Prints one line per case and a count per shell. Exit 0 only when every case ran.
A case passes when: the command was spawned, the shell found the script (no "command not
found", no "is not recognized"), the exit code is 0 (2 is accepted only for the
Bash-placeholder case, a legitimate deny), there is no Python traceback on stderr, and a
stdout that starts with "{" is one JSON object.

Usage: python windows_hooks_probe.py [--shells git-bash,cmd,powershell] [--out DIR]
Python stdlib only; ASCII output only (a Windows console is not UTF-8).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

IS_WIN = os.name == "nt"
QA_PROMPT = "what does asyncio.gather do?"
CODE_PROMPT = "fix the off-by-one in utils.py"
PLACEHOLDER = "$" + "{" + "LLM_TEXT" + ":?}"
BASH_OUTPUT = "\n".join(f"-rw-r--r--  1 user  staff  {100 + i}  Dec 18 10:{i:02d} file_{i}.py" for i in range(60))
SHELL_ERROR = re.compile(
    r"syntax error near unexpected token|command not found|No such file or directory"
    r"|is not recognized as|CommandNotFoundException|cannot find the path"
)


def say(text: str = "") -> None:
    sys.stdout.write(text.encode("ascii", "replace").decode("ascii") + "\n")
    sys.stdout.flush()


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def claude_dir() -> Path:
    for key in ("CLAUDE_CONFIG_DIR", "LLM_ROUTER_CLAUDE_DIR"):
        if os.environ.get(key):
            return Path(os.environ[key])
    return Path.home() / ".claude"


def git_bash() -> str | None:
    for cand in (os.environ.get("CLAUDE_CODE_GIT_BASH_PATH"), r"C:\Program Files\Git\bin\bash.exe",
                 r"C:\Program Files (x86)\Git\bin\bash.exe", shutil.which("bash")):
        if cand and Path(cand).is_file():
            return cand
    return None


def shell_argv(shell: str, command: str):
    if shell == "git-bash":
        bash = git_bash()
        if not bash:
            raise SystemExit("Git Bash not found on this machine")
        return [bash, "-c", command]
    if shell == "cmd":
        return 'cmd.exe /d /s /c "' + command + '"'
    if shell == "powershell":
        return [shutil.which("powershell") or "powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    if shell == "sh":  # POSIX self-check of this script
        return ["/bin/sh", "-c", command]
    raise SystemExit("unknown shell " + shell)


def run(argv, *, env, cwd, stdin_bytes: bytes, timeout: float) -> dict:
    """stdout/stderr go to files, so a background child that keeps a handle open cannot hang us."""
    out_f, err_f, in_f = tempfile.TemporaryFile(), tempfile.TemporaryFile(), tempfile.TemporaryFile()
    in_f.write(stdin_bytes)
    in_f.seek(0)
    kwargs: dict = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    rec: dict = {"timed_out": False}
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(argv, env=env, cwd=str(cwd), stdin=in_f, stdout=out_f, stderr=err_f, **kwargs)
    except OSError as exc:
        return {"rc": None, "stdout": "", "stderr": "", "spawn_error": repr(exc), "ms": 0.0, "timed_out": False}
    waiter = threading.Thread(target=proc.wait, daemon=True)
    waiter.start()
    waiter.join(timeout)
    if waiter.is_alive():
        rec["timed_out"] = True
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, 9)
        waiter.join(20)
    out_f.seek(0)
    err_f.seek(0)
    rec.update(rc=proc.returncode, ms=round((time.perf_counter() - t0) * 1000, 1),
               stdout=out_f.read().decode("utf-8", "replace"), stderr=err_f.read().decode("utf-8", "replace"))
    for handle in (out_f, err_f, in_f):
        handle.close()
    return rec


def common(event: str, project: Path, transcript: Path) -> dict:
    return {"session_id": "d4win", "transcript_path": str(transcript), "cwd": str(project),
            "permission_mode": "default", "hook_event_name": event}


def tool_payload(event: str, tool: str, project: Path, transcript: Path, variant: str = "") -> dict:
    p = common(event, project, transcript)
    p["tool_name"] = tool
    p["tool_use_id"] = "toolu_01D4" + re.sub(r"\W", "", tool)[:8]
    utils = str(project / "utils.py")
    if tool == "Bash":
        command = 'git commit -m "' + PLACEHOLDER + '"' if variant == "placeholder" else "ls -la"
        p["tool_input"] = {"command": command, "description": "List files"}
        response = {"stdout": BASH_OUTPUT, "stderr": "", "interrupted": False, "isImage": False}
    elif tool == "Edit":
        p["tool_input"] = {"file_path": utils, "old_string": "xs[len(xs)]", "new_string": "xs[len(xs) - 1]"}
        response = {"filePath": utils, "success": True}
    elif tool == "Read":
        p["tool_input"] = {"file_path": utils}
        response = {"type": "text", "file": {"filePath": utils, "content": "def last(xs):\n    return xs[len(xs)]\n"}}
    elif tool == "Agent":
        p["tool_input"] = {"description": "Find usages", "prompt": "Find every caller of last().",
                           "subagent_type": "Explore"}
        response = {"content": [{"type": "text", "text": "none"}], "totalDurationMs": 1200,
                    "totalTokens": 900, "totalToolUseCount": 2}
    else:
        p["tool_input"] = {"prompt": QA_PROMPT, "task": "query", "tier": "fast"}
        response = [{"type": "text", "text": "Error: no provider available"}]
    if event == "PostToolUse":
        p["tool_response"] = response
    return p


def payloads_for(event: str, matcher: str, project: Path, transcript: Path) -> list[tuple[str, dict]]:
    c = common(event, project, transcript)
    if event == "SessionStart":
        return [("startup", {**c, "source": "startup", "model": "claude-sonnet-4-5"})]
    if event == "UserPromptSubmit":
        return [("qa", {**c, "prompt": QA_PROMPT}), ("code", {**c, "prompt": CODE_PROMPT})]
    if event in ("PreToolUse", "PostToolUse"):
        if matcher in ("", "*"):
            tools = ["Bash", "Edit", "Read"] if event == "PreToolUse" else ["Bash"]
            return [(t, tool_payload(event, t, project, transcript)) for t in tools]
        if matcher == "Bash":
            return [("Bash", tool_payload(event, "Bash", project, transcript)),
                    ("Bash-placeholder", tool_payload(event, "Bash", project, transcript, "placeholder"))]
        if matcher == "Agent":
            return [("Agent", tool_payload(event, "Agent", project, transcript))]
        return [("mcp__llm_router__llm", tool_payload(event, "mcp__llm_router__llm", project, transcript))]
    if event == "Stop":
        return [("stop", {**c, "stop_hook_active": False, "last_assistant_message": "gather runs awaitables."})]
    if event == "SubagentStart":
        return [("subagent", {**c, "agent_id": "agent_d4", "agent_type": "Explore"})]
    if event == "SessionEnd":
        return [("end", {**c, "reason": "other"})]
    return [(event.lower(), c)]


def status_payload(project: Path, transcript: Path) -> dict:
    return {"hook_event_name": "Status", "session_id": "d4win", "transcript_path": str(transcript),
            "cwd": str(project), "model": {"id": "claude-sonnet-4-5", "display_name": "Sonnet 4.5"},
            "workspace": {"current_dir": str(project), "project_dir": str(project)}, "version": "2.1.339",
            "output_style": {"name": "default"},
            "cost": {"total_cost_usd": 0.0123, "total_duration_ms": 45000},
            "context_window": {"total_input_tokens": 15234, "total_output_tokens": 420,
                               "context_window_size": 200000, "used_percentage": 8, "remaining_percentage": 92}}


def failed_to_run(rec: dict, case: str) -> str | None:
    """Why the case did not pass, or None."""
    if rec.get("spawn_error"):
        return "spawn error " + rec["spawn_error"]
    if rec.get("timed_out"):
        return "timeout"
    stderr = rec.get("stderr") or ""
    if SHELL_ERROR.search(stderr):
        return f"shell could not run the command rc={rec.get('rc')}"
    allowed = (0, 2) if case == "Bash-placeholder" else (0,)
    if rec.get("rc") not in allowed:
        return f"rc={rec.get('rc')}"
    if "Traceback (most recent call last)" in stderr:
        return "traceback on stderr"
    out = (rec.get("stdout") or "").strip()
    if out.startswith("{"):
        try:
            if not isinstance(json.loads(out), dict):
                return "stdout is JSON but not an object"
        except ValueError:
            return "stdout starts with { but is not JSON"
    return None


def collect(settings: dict) -> list[dict]:
    found = []
    for event, entries in (settings.get("hooks") or {}).items():
        for entry in entries:
            for hook in entry.get("hooks") or []:
                if hook.get("command"):
                    found.append({"event": event, "matcher": entry.get("matcher", ""), "command": hook["command"]})
    return found


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shells", default="git-bash,cmd,powershell")
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", type=float, default=180.0)
    args = ap.parse_args()
    settings_file = claude_dir() / "settings.json"
    settings = json.loads(settings_file.read_text(encoding="utf-8-sig"))
    hooks = collect(settings)
    say(f"settings: {settings_file}")
    say(f"registered hook commands: {len(hooks)}")
    if not hooks:
        say("FAIL: nothing registered, nothing to check")
        return 1
    work = Path(tempfile.mkdtemp(prefix="d4win-"))
    project = work / "project"
    project.mkdir()
    write_private(project / "utils.py", "def last(xs):\n    return xs[len(xs)]\n")
    transcript = work / "transcript.jsonl"
    write_private(transcript, json.dumps({"type": "user", "message": {"role": "user", "content": QA_PROMPT},
                                          "sessionId": "d4win", "cwd": str(project)}) + "\n")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project)}
    for key in list(env):
        if key in ("CI", "GITHUB_ACTIONS") or key.startswith(("GITHUB_", "ACTIONS_")):
            env.pop(key)
    cases = []
    for hook in hooks:
        for label, payload in payloads_for(hook["event"], hook["matcher"], project, transcript):
            cases.append((f"{hook['event']}[{hook['matcher']}]", label, hook["command"], payload))
    status = settings.get("statusLine") or {}
    if status.get("command"):
        cases.append(("statusLine", "status", status["command"], status_payload(project, transcript)))
    say(f"cases per shell: {len(cases)} ({len(cases) - (1 if status.get('command') else 0)} hook cases"
        f" + {1 if status.get('command') else 0} statusLine)")
    results, failed_total = [], 0
    for shell in [s for s in args.shells.split(",") if s]:
        passed, bad = 0, []
        for event, label, command, payload in cases:
            if event == "statusLine" and shell != "git-bash":
                continue  # Claude Code runs the statusLine through bash only
            rec = run(shell_argv(shell, command), env=env, cwd=project,
                      stdin_bytes=json.dumps(payload).encode("utf-8"), timeout=args.timeout)
            why = failed_to_run(rec, label)
            say(f"  [{shell}] {event} {label}: {'PASS' if why is None else 'FAIL ' + why} rc={rec.get('rc')} ms={rec.get('ms')}")
            results.append({"shell": shell, "event": event, "case": label, "ok": why is None, "why": why,
                            "rc": rec.get("rc"), "ms": rec.get("ms"), "command": command,
                            "stdout": (rec.get("stdout") or "")[:1500], "stderr": (rec.get("stderr") or "")[:1500]})
            if why is None:
                passed += 1
            else:
                bad.append((event, label, why, (rec.get("stderr") or "")[:300]))
        total = passed + len(bad)
        say(f"RESULT {shell}: {passed}/{total} passed")
        for event, label, why, err in bad:
            say(f"  FAILED {event} {label}: {why} | stderr: {err.strip()}")
        failed_total += len(bad)
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        write_private(out / "windows-hooks.json", json.dumps(results, indent=1))
    say(f"TOTAL failures: {failed_total}")
    return 1 if failed_total else 0


if __name__ == "__main__":
    sys.exit(main())
