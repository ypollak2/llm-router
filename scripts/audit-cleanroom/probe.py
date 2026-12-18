#!/usr/bin/env python3
"""TEMPORARY (audit 2026-12-18, brief A1-CI). Never merged.

Measures what the documented install of llm-router gives a NEW user on a fresh machine:
install, registration, every registered hook run as registered, the smart hold, the MCP
server over stdio, and what `status` / `verify` claim. Python stdlib only.

Usage: python probe.py <pip-pypi|pipx-pypi|uv-pypi|pip-main>
Writes: $AUDIT_OUT/result.json, $AUDIT_OUT/log.txt, $AUDIT_OUT/verdict.txt (+ copies of config).
Exit code is 0 unless the probe itself crashed; product failures go to verdict.txt.
"""
from __future__ import annotations

import json
import locale
import os
import platform
import queue
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

IS_WIN = os.name == "nt"
VERSION = "16.7.0"
DIST = "llm-routing"
MODE = sys.argv[1] if len(sys.argv) > 1 else "pip-pypi"
REPO = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("AUDIT_OUT") or (REPO / "audit-out")).resolve()
OUT.mkdir(parents=True, exist_ok=True)
WORK = Path(tempfile.mkdtemp(prefix="a1c-"))
PROJECT = WORK / "project"
HOME = Path.home()
N_TIMING = int(os.environ.get("AUDIT_N", "5"))
# The commit-message placeholder, built by concatenation on purpose (see the audit RULES).
PLACEHOLDER = "$" + "{" + "LLM_TEXT" + ":?}"

RESULT: dict = {"mode": MODE, "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
HARD: list[str] = []
_LOG = open(OUT / "log.txt", "w", encoding="utf-8", errors="replace")


def log(msg: str = "") -> None:
    _LOG.write(msg + "\n")
    _LOG.flush()
    try:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()
    except Exception:  # a console that cannot encode a character must not stop the probe
        sys.stdout.write(msg.encode("ascii", "replace").decode("ascii") + "\n")


def save() -> None:
    RESULT["hard_failures"] = HARD
    (OUT / "result.json").write_text(json.dumps(RESULT, indent=1, default=str), encoding="utf-8")
    (OUT / "verdict.txt").write_text("\n".join(HARD) + ("\n" if HARD else ""), encoding="utf-8")


def base_env() -> dict:
    """The job environment minus the CI markers, so the product sees a user machine."""
    env = dict(os.environ)
    for key in list(env):
        if key in ("CI", "GITHUB_ACTIONS", "AUDIT_OUT", "AUDIT_N") or key.startswith(("GITHUB_", "ACTIONS_")):
            env.pop(key, None)
    return env


ENV = base_env()
ORIG_PATH = ENV.get("PATH", "")


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20)
        else:
            os.killpg(proc.pid, 9)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run(argv, *, env=None, cwd=None, stdin_bytes: bytes | None = None, timeout: float = 120) -> dict:
    """Run one command. stdout/stderr go to files, so a background child that keeps the
    handles open cannot hang the probe; the time is the time to the exit of the command."""
    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    in_f = tempfile.TemporaryFile()
    in_f.write(stdin_bytes or b"")
    in_f.seek(0)
    rec: dict = {"argv": argv if isinstance(argv, str) else list(argv)}
    kwargs: dict = {}
    if IS_WIN:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(argv, env=env or ENV, cwd=str(cwd) if cwd else None,
                                stdin=in_f, stdout=out_f, stderr=err_f, **kwargs)
    except OSError as exc:
        rec.update(rc=None, ms=round((time.perf_counter() - t0) * 1000, 1), stdout="", stderr="",
                   spawn_error=repr(exc), timed_out=False)
        return rec
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            rc = proc.wait(timeout=20)
        except Exception:
            rc = None
    ms = round((time.perf_counter() - t0) * 1000, 1)
    out_f.seek(0)
    err_f.seek(0)
    rec.update(rc=rc, ms=ms, timed_out=timed_out,
               stdout=out_f.read().decode("utf-8", "replace"),
               stderr=err_f.read().decode("utf-8", "replace"))
    for handle in (out_f, err_f, in_f):
        handle.close()
    return rec


def user_shell(cmd: str, *, env=None, cwd=None, timeout: float = 300) -> dict:
    """Run a command the way a user types it: PowerShell on Windows, bash elsewhere."""
    if IS_WIN:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        argv = [shell, "-NoProfile", "-NonInteractive", "-Command", cmd + "; exit $LASTEXITCODE"]
    else:
        argv = ["bash", "-c", cmd]
    rec = run(argv, env=env, cwd=cwd, timeout=timeout)
    rec["typed"] = cmd
    return rec


def show(title: str, rec: dict, tail: int | None = None) -> None:
    log(f"--- {title}: rc={rec.get('rc')} ms={rec.get('ms')} timed_out={rec.get('timed_out')}"
        + (f" spawn_error={rec.get('spawn_error')}" if rec.get("spawn_error") else ""))
    for name in ("stdout", "stderr"):
        text = rec.get(name) or ""
        if not text.strip():
            continue
        lines = text.splitlines()
        if tail and len(lines) > tail:
            lines = [f"... ({len(lines) - tail} lines cut)"] + lines[-tail:]
        log(f"[{name}]")
        for line in lines:
            log("  " + line)


def which_all(name: str, path: str | None = None) -> list[str]:
    found = []
    exts = [""] + (os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if IS_WIN else [])
    for d in (path if path is not None else ENV.get("PATH", "")).split(os.pathsep):
        if not d:
            continue
        for ext in exts:
            cand = Path(d) / (name + ext)
            if cand.is_file() and str(cand) not in found:
                found.append(str(cand))
    return found


# ─────────────────────────────────────────────────────────── 0. machine facts
def stage_machine() -> None:
    facts = {
        "platform": platform.platform(), "machine": platform.machine(),
        "probe_python": sys.version.split()[0], "probe_python_exe": sys.executable,
        "preferred_encoding": locale.getpreferredencoding(False),
        "stdout_encoding": getattr(sys.stdout, "encoding", None),
        "home": str(HOME), "home_has_space": " " in str(HOME),
        "PYTHONUTF8": os.environ.get("PYTHONUTF8"), "PYTHONIOENCODING": os.environ.get("PYTHONIOENCODING"),
        "which_python3": which_all("python3"), "which_python": which_all("python"),
        "which_bash": which_all("bash"), "which_jq": which_all("jq"),
        "which_claude": which_all("claude"), "which_ollama": which_all("ollama"),
        "which_codex": which_all("codex"), "which_pipx": which_all("pipx"), "which_uv": which_all("uv"),
        "which_llm_router_before": which_all("llm-router"),
        "api_key_env_names": sorted(k for k in os.environ if k.endswith("_API_KEY")),
        "claude_dir_before": (HOME / ".claude").exists(),
        "claude_json_before": (HOME / ".claude.json").exists(),
        "llm_router_dir_before": (HOME / ".llm-router").exists(),
    }
    if IS_WIN:
        facts["git_bash"] = git_bash()
        facts["chcp"] = (run("cmd /d /c chcp", timeout=20).get("stdout") or "").strip()
    RESULT["machine"] = facts
    log("=== 0. machine")
    for key, value in facts.items():
        log(f"  {key}: {value}")
    save()


def git_bash() -> str | None:
    for cand in (os.environ.get("CLAUDE_CODE_GIT_BASH_PATH"), r"C:\Program Files\Git\bin\bash.exe",
                 r"C:\Program Files (x86)\Git\bin\bash.exe"):
        if cand and Path(cand).is_file():
            return cand
    return None


# ─────────────────────────────────────────────────────────── 1. install
def stage_install() -> None:
    log("\n=== 1. install (" + MODE + ")")
    rec: dict = {"steps": []}
    RESULT["install"] = rec
    bindir_name = "Scripts" if IS_WIN else "bin"

    def step(cmd: str, **kw) -> dict:
        result = user_shell(cmd, timeout=900, **kw)
        rec["steps"].append(result)
        show("typed: " + cmd, result, tail=30)
        return result

    main_step: dict | None = None
    if MODE in ("pip-pypi", "pip-main"):
        venv = WORK / "venv"
        step(f'python -m venv "{venv}"')
        ENV["PATH"] = str(venv / bindir_name) + os.pathsep + ENV["PATH"]
        ENV["VIRTUAL_ENV"] = str(venv)
        rec["activation"] = "emulated: venv bin dir prepended to PATH, VIRTUAL_ENV set"
        if MODE == "pip-pypi":
            main_step = step(f"pip install {DIST}=={VERSION}")
        else:
            main_step = step("pip install .", cwd=REPO)
    elif MODE == "pipx-pypi":
        if not which_all("pipx"):
            step("python -m pip install pipx")
            rec["pipx_was_missing"] = True
        ENV["PIPX_DEFAULT_PYTHON"] = sys.executable
        rec["pipx_environment"] = user_shell("pipx environment", timeout=120).get("stdout", "")[-3000:]
        main_step = step(f"pipx install {DIST}=={VERSION}")
    elif MODE == "uv-pypi":
        if not which_all("uv"):
            step("python -m pip install uv")
            rec["uv_was_missing"] = True
        main_step = step(f"uv tool install {DIST}=={VERSION}")
    else:
        raise SystemExit("unknown mode " + MODE)

    rec["rc"] = main_step.get("rc")
    rec["seconds"] = round(main_step.get("ms", 0) / 1000, 1)
    text = (main_step.get("stdout") or "") + "\n" + (main_step.get("stderr") or "")
    rec["last_30_lines"] = text.strip().splitlines()[-30:]
    rec["installer_mentions_path"] = bool(re.search(r"\bPATH\b|ensurepath|update-shell", text))
    if rec["rc"] != 0:
        HARD.append(f"install: rc={rec['rc']}")

    # Is the command on PATH afterwards?
    found = which_all("llm-router")
    rec["on_path_same_shell"] = found
    rec["on_path_original_job_path"] = which_all("llm-router", ORIG_PATH)
    if not IS_WIN:
        login = run(["bash", "-lc", "command -v llm-router"], env={**ENV, "PATH": ORIG_PATH}, timeout=60)
        rec["on_path_new_login_shell"] = (login.get("stdout") or "").strip() or None
    else:
        reg = user_shell("[Environment]::GetEnvironmentVariable('Path','User') + ';' + "
                         "[Environment]::GetEnvironmentVariable('Path','Machine')", timeout=60)
        rec["registry_path"] = (reg.get("stdout") or "").strip()
    if not found:
        bin_dir = None
        if MODE == "pipx-pypi":
            bin_dir = (user_shell("pipx environment --value PIPX_BIN_DIR", timeout=60).get("stdout") or "").strip()
        elif MODE == "uv-pypi":
            bin_dir = (user_shell("uv tool dir --bin", timeout=60).get("stdout") or "").strip()
        rec["path_fixup_bin_dir"] = bin_dir
        if bin_dir:
            ENV["PATH"] = bin_dir + os.pathsep + ENV["PATH"]
        found = which_all("llm-router")
        rec["on_path_after_fixup"] = found
    if IS_WIN and found:
        rec["bin_dir_in_registry_path"] = str(Path(found[0]).parent).lower() in rec.get("registry_path", "").lower()
    log(f"  llm-router on PATH (same shell): {rec['on_path_same_shell']}")
    log(f"  llm-router on PATH (original job PATH): {rec['on_path_original_job_path']}")
    log(f"  new login shell / registry: {rec.get('on_path_new_login_shell') or rec.get('bin_dir_in_registry_path')}")
    log(f"  path fixup: {rec.get('path_fixup_bin_dir')}; installer mentions PATH: {rec['installer_mentions_path']}")
    if not found:
        HARD.append("install: llm-router not found on PATH, even after adding the tool bin dir")
    save()


# ─────────────────────────────────────────────────────────── 2. version + `install`
def cli(name: str, cmd: str, timeout: float = 300, cwd=None) -> dict:
    rec = user_shell(cmd, timeout=timeout, cwd=cwd or PROJECT)
    show("typed: " + cmd, rec)
    both = (rec.get("stdout") or "") + (rec.get("stderr") or "")
    if "UnicodeEncodeError" in both or "UnicodeDecodeError" in both:
        again = user_shell(cmd, timeout=timeout, cwd=cwd or PROJECT,
                           env={**ENV, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        show("typed again with PYTHONUTF8=1: " + cmd, again)
        rec["rerun_with_pythonutf8"] = again
    RESULT.setdefault("cli", {})[name] = rec
    save()
    return rec


def stage_cli_install() -> None:
    log("\n=== 2. llm-router --version / llm-router install")
    PROJECT.mkdir(parents=True, exist_ok=True)
    (PROJECT / "utils.py").write_text("def last(xs):\n    return xs[len(xs)]\n", encoding="utf-8")
    (PROJECT / "README.md").write_text("# demo project\n", encoding="utf-8")
    for git_cmd in (["git", "init", "-q"], ["git", "add", "-A"]):
        run(git_cmd, cwd=PROJECT, timeout=60)
    cli("version", "llm-router --version", timeout=120)
    rec = cli("install", "llm-router install", timeout=600)
    if rec.get("rc") != 0:
        HARD.append(f"llm-router install: rc={rec.get('rc')} timed_out={rec.get('timed_out')}")


# ─────────────────────────────────────────────────────────── 3. registration
def analyse_command(cmd: str) -> dict:
    tokens = cmd.split(" ")
    interp, rest = None, ""
    for i in range(1, len(tokens) + 1):
        cand = " ".join(tokens[:i]).strip('"').strip("'")
        if Path(cand).is_file() or (i == 1 and shutil.which(cand, path=ENV["PATH"])):
            interp, rest = cand, " ".join(tokens[i:])
            break
    script = rest.strip().strip('"').strip("'")
    resolved = shutil.which(interp, path=ENV["PATH"]) if interp else None
    return {
        "first_token": tokens[0],
        "interpreter": interp,
        "interpreter_resolved": resolved,
        "interpreter_is_absolute": bool(interp and Path(interp).is_absolute()),
        "interpreter_exists": bool(interp and (Path(interp).is_file() or resolved)),
        "script": script or None,
        "script_exists": bool(script and Path(script).is_file()),
        "has_space_in_path": bool((interp and " " in interp) or " " in script),
        "quoted": '"' in cmd or "'" in cmd,
        "has_backslash": "\\" in cmd,
    }


def stage_registration() -> list[dict]:
    log("\n=== 3. registration")
    reg: dict = {"hooks": [], "statusLine": None, "mcp": {}}
    RESULT["registration"] = reg
    settings_path = HOME / ".claude" / "settings.json"
    settings: dict = {}
    if settings_path.is_file():
        shutil.copy2(settings_path, OUT / "claude-settings.json")
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception as exc:
            reg["settings_error"] = repr(exc)
    else:
        reg["settings_error"] = "no ~/.claude/settings.json"
    for event, entries in (settings.get("hooks") or {}).items():
        for entry in entries or []:
            for hook in entry.get("hooks") or []:
                cmd = hook.get("command", "")
                item = {"event": event, "matcher": entry.get("matcher", ""), "command": cmd,
                        "type": hook.get("type"), "timeout": hook.get("timeout"), "if": hook.get("if"),
                        "shell": hook.get("shell"), **analyse_command(cmd)}
                reg["hooks"].append(item)
                log(f"  hook {event}[{item['matcher']}] timeout={item['timeout']} if={item['if']}\n"
                    f"       command: {cmd}\n"
                    f"       interpreter={item['interpreter']} exists={item['interpreter_exists']} "
                    f"script_exists={item['script_exists']} space_in_path={item['has_space_in_path']} "
                    f"quoted={item['quoted']}")
    status_line = settings.get("statusLine")
    if isinstance(status_line, dict):
        reg["statusLine"] = {**status_line, **analyse_command(status_line.get("command", ""))}
        log(f"  statusLine: {json.dumps(reg['statusLine'])}")
    else:
        log(f"  statusLine: {status_line!r}")
    reg["settings_other_keys"] = sorted(k for k in settings if k not in ("hooks", "statusLine"))
    reg["settings_mcpServers"] = settings.get("mcpServers")
    claude_json = HOME / ".claude.json"
    if claude_json.is_file():
        shutil.copy2(claude_json, OUT / "claude.json")
        try:
            reg["claude_json_mcpServers"] = json.loads(claude_json.read_text(encoding="utf-8")).get("mcpServers")
        except Exception as exc:
            reg["claude_json_error"] = repr(exc)
    entry = (reg.get("claude_json_mcpServers") or {}).get("llm_router") or \
            (reg.get("settings_mcpServers") or {}).get("llm_router")
    if entry is None:
        for servers in (reg.get("claude_json_mcpServers") or {}, reg.get("settings_mcpServers") or {}):
            for name, value in servers.items():
                if "llm" in name.lower():
                    entry = value
    reg["mcp"] = {"entry": entry}
    if entry:
        command = entry.get("command", "")
        reg["mcp"]["command_exists"] = bool(Path(command).is_file() or shutil.which(command, path=ENV["PATH"]))
        reg["mcp"]["command_on_original_path"] = bool(Path(command).is_absolute() and Path(command).is_file()
                                                      or shutil.which(command, path=ORIG_PATH))
    log(f"  mcp settings.json: {json.dumps(reg['settings_mcpServers'])}")
    log(f"  mcp ~/.claude.json: {json.dumps(reg.get('claude_json_mcpServers'))}")
    log(f"  mcp entry used: {json.dumps(reg['mcp'])}")
    rules = HOME / ".claude" / "rules"
    reg["rules_files"] = sorted(p.name for p in rules.iterdir()) if rules.is_dir() else []
    hooks_dir = HOME / ".claude" / "hooks"
    reg["hooks_dir_files"] = sorted(p.name for p in hooks_dir.iterdir()) if hooks_dir.is_dir() else []
    log(f"  rules files: {reg['rules_files']}")
    log(f"  hooks dir: {len(reg['hooks_dir_files'])} files")
    if not reg["hooks"]:
        HARD.append("registration: 0 hooks registered in ~/.claude/settings.json")
    if not entry:
        HARD.append("registration: no llm_router MCP server entry")
    save()
    return reg["hooks"]


# ─────────────────────────────────────────────────────────── 4. hooks, run as registered
def hook_shells() -> list[tuple[str, object]]:
    """(label, builder). The first one is the primary: Claude Code's documented default."""
    if not IS_WIN:
        return [("bash -c", lambda cmd: ["bash", "-c", cmd])]
    shells: list[tuple[str, object]] = []
    gb = git_bash()
    if gb:
        shells.append(("gitbash -c", lambda cmd: [gb, "-c", cmd]))
    shells.append(("cmd /c", lambda cmd: 'cmd.exe /d /s /c "' + cmd + '"'))
    ps = shutil.which("powershell") or "powershell"
    shells.append(("powershell -Command", lambda cmd: [ps, "-NoProfile", "-NonInteractive", "-Command", cmd]))
    return shells


def common(event: str, session: str) -> dict:
    return {"session_id": session, "transcript_path": str(WORK / "transcript.jsonl"), "cwd": str(PROJECT),
            "permission_mode": "default", "hook_event_name": event}


QA_PROMPT = "what does asyncio.gather do?"
CODE_PROMPT = "fix the off-by-one in utils.py"
BASH_OUTPUT = "\n".join(f"-rw-r--r--  1 user  staff  {100 + i}  Dec 18 10:{i:02d} file_{i}.py" for i in range(60))


def tool_payload(event: str, session: str, tool: str, variant: str = "") -> dict:
    p = common(event, session)
    p["tool_name"] = tool
    p["tool_use_id"] = "toolu_01A1C" + re.sub(r"\W", "", tool)[:8]
    if tool == "Bash":
        command = "ls -la"
        if variant == "placeholder":
            command = 'git commit -m "' + PLACEHOLDER + '"'
        p["tool_input"] = {"command": command, "description": "List files"}
        response = {"stdout": BASH_OUTPUT, "stderr": "", "interrupted": False, "isImage": False}
    elif tool == "Edit":
        p["tool_input"] = {"file_path": str(PROJECT / "utils.py"), "old_string": "xs[len(xs)]",
                           "new_string": "xs[len(xs) - 1]"}
        response = {"filePath": str(PROJECT / "utils.py"), "success": True}
    elif tool == "Read":
        p["tool_input"] = {"file_path": str(PROJECT / "utils.py")}
        response = {"type": "text", "file": {"filePath": str(PROJECT / "utils.py"),
                                             "content": "def last(xs):\n    return xs[len(xs)]\n"}}
    elif tool == "Agent":
        p["tool_input"] = {"description": "Find usages", "prompt": "Find every caller of last() in this repo.",
                           "subagent_type": "Explore"}
        response = {"content": [{"type": "text", "text": "last() has no callers."}], "totalDurationMs": 1200,
                    "totalTokens": 900, "totalToolUseCount": 2}
    else:  # the router's own MCP door
        p["tool_input"] = {"prompt": QA_PROMPT, "task": "query", "tier": "fast"}
        response = [{"type": "text", "text": "Error: no provider available"}]
    if event == "PostToolUse":
        p["tool_response"] = response
    return p


def payloads_for(event: str, matcher: str, session: str) -> list[tuple[str, dict]]:
    if event == "SessionStart":
        return [("startup", {**common(event, session), "source": "startup", "model": "claude-sonnet-4-5"})]
    if event == "UserPromptSubmit":
        return [("qa", {**common(event, session), "prompt": QA_PROMPT}),
                ("code", {**common(event, session), "prompt": CODE_PROMPT})]
    if event in ("PreToolUse", "PostToolUse"):
        if matcher in ("", "*"):
            tools = ["Bash", "Edit", "Read"] if event == "PreToolUse" else ["Bash"]
            return [(t, tool_payload(event, session, t)) for t in tools]
        if matcher == "Bash":
            return [("Bash", tool_payload(event, session, "Bash")),
                    ("Bash-placeholder", tool_payload(event, session, "Bash", "placeholder"))]
        if matcher == "Agent":
            return [("Agent", tool_payload(event, session, "Agent"))]
        return [("mcp__llm_router__llm", tool_payload(event, session, "mcp__llm_router__llm"))]
    if event == "Stop":
        return [("stop", {**common(event, session), "stop_hook_active": False,
                          "last_assistant_message": "asyncio.gather runs awaitables concurrently."})]
    if event == "SubagentStart":
        return [("subagent", {**common(event, session), "agent_id": "agent_a1c", "agent_type": "Explore"})]
    if event == "SessionEnd":
        return [("end", {**common(event, session), "reason": "other"})]
    return [(event.lower(), common(event, session))]


def status_payload(session: str) -> dict:
    return {"hook_event_name": "Status", "session_id": session, "transcript_path": str(WORK / "transcript.jsonl"),
            "cwd": str(PROJECT), "model": {"id": "claude-sonnet-4-5", "display_name": "Sonnet 4.5"},
            "workspace": {"current_dir": str(PROJECT), "project_dir": str(PROJECT)}, "version": "2.1.339",
            "output_style": {"name": "default"},
            "cost": {"total_cost_usd": 0.0123, "total_duration_ms": 45000, "total_api_duration_ms": 2300,
                     "total_lines_added": 0, "total_lines_removed": 0},
            "context_window": {"total_input_tokens": 15234, "total_output_tokens": 420,
                               "context_window_size": 200000, "used_percentage": 8, "remaining_percentage": 92}}


def hook_env() -> dict:
    return {**ENV, "CLAUDE_PROJECT_DIR": str(PROJECT)}


def failed_to_run(rec: dict) -> str | None:
    if rec.get("spawn_error"):
        return "spawn error"
    if rec.get("timed_out"):
        return "probe timeout"
    if rec.get("rc") not in (0, 2):
        return f"rc={rec.get('rc')}"
    if "Traceback (most recent call last)" in (rec.get("stderr") or ""):
        return "traceback on stderr"
    return None


def trim(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n... ({len(text) - limit} chars cut)"


def stage_hooks(hooks: list[dict]) -> None:
    log("\n=== 4. every registered hook, run exactly as registered")
    (WORK / "transcript.jsonl").write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": QA_PROMPT}, "sessionId": "a1c",
                    "cwd": str(PROJECT), "timestamp": "2026-12-18T16:00:00.000Z"}) + "\n", encoding="utf-8")
    shells = hook_shells()
    RESULT["hook_shells"] = [label for label, _ in shells]
    runs: list[dict] = []
    RESULT["hook_runs"] = runs
    order = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "SubagentStart", "Stop", "SessionEnd"]
    ordered = sorted(hooks, key=lambda h: order.index(h["event"]) if h["event"] in order else 99)
    cases = []
    for hook in ordered:
        for label, payload in payloads_for(hook["event"], hook["matcher"], "a1c-timing"):
            cases.append((hook, label, payload))
    status_line = (RESULT["registration"].get("statusLine") or {})
    if status_line.get("command"):
        cases.append(({"event": "statusLine", "matcher": "", "command": status_line["command"], "timeout": None},
                      "status", status_payload("a1c-timing")))
    for hook, label, payload in cases:
        name = Path(hook.get("script") or hook["command"].split(" ")[-1]).name
        registered = hook.get("timeout")
        # host default when no timeout is registered: 600 s, 30 s on UserPromptSubmit (per the installer source)
        budget_s = registered or (30 if hook["event"] == "UserPromptSubmit" else 600)
        slow_case = label == "Bash-placeholder"
        cap = min(max(float(registered or 60), 60.0) + 10, 200.0) if slow_case else 60.0
        data = json.dumps(payload).encode("utf-8")
        for idx, (shell_label, build) in enumerate(shells):
            n = (1 if slow_case else N_TIMING) if idx == 0 else 1
            times, last, fails = [], None, []
            for _ in range(n):
                rec = run(build(hook["command"]), env=hook_env(), cwd=PROJECT, stdin_bytes=data, timeout=cap)
                times.append(rec["ms"])
                last = rec
                why = failed_to_run(rec)
                if why:
                    fails.append(why)
            item = {"event": hook["event"], "matcher": hook["matcher"], "hook": name, "case": label,
                    "shell": shell_label, "primary_shell": idx == 0, "n": n, "ms": times,
                    "ms_first": times[0], "ms_median": round(statistics.median(times), 1), "ms_max": max(times),
                    "registered_timeout_s": registered, "budget_s": budget_s,
                    "over_budget": max(times) > budget_s * 1000,
                    "rc": last.get("rc"), "timed_out": last.get("timed_out"), "spawn_error": last.get("spawn_error"),
                    "stdout": trim(last.get("stdout") or ""), "stderr": trim(last.get("stderr") or ""),
                    "stdout_bytes": len((last.get("stdout") or "").encode("utf-8")),
                    "failed_to_run": sorted(set(fails)), "command": hook["command"]}
            runs.append(item)
            log(f"--- {hook['event']}[{hook['matcher']}] {name} case={label} shell={shell_label} n={n} "
                f"rc={item['rc']} median={item['ms_median']}ms max={item['ms_max']}ms first={item['ms_first']}ms "
                f"timeout={registered} failed={item['failed_to_run']}")
            if item["stdout"].strip():
                log("[stdout]\n  " + item["stdout"].strip().replace("\n", "\n  "))
            if item["stderr"].strip():
                log("[stderr]\n  " + item["stderr"].strip().replace("\n", "\n  "))
            if idx == 0 and item["failed_to_run"]:
                HARD.append(f"hook failed to run ({shell_label}): {hook['event']}[{hook['matcher']}] {name} "
                            f"case={label}: {item['failed_to_run']}")
            if idx == 0 and item["over_budget"]:
                HARD.append(f"hook over its timeout: {name} case={label} max={item['ms_max']}ms budget={budget_s}s")
        save()


# ─────────────────────────────────────────────────────────── 5. the smart hold, replayed
def decision_of(rec: dict) -> dict:
    out = {"rc": rec.get("rc"), "blocked": rec.get("rc") == 2, "permissionDecision": None, "decision": None,
           "reason": None}
    text = (rec.get("stdout") or "").strip()
    try:
        obj = json.loads(text) if text.startswith("{") else None
    except Exception:
        obj = None
    if isinstance(obj, dict):
        hso = obj.get("hookSpecificOutput") or {}
        out["permissionDecision"] = hso.get("permissionDecision")
        out["decision"] = obj.get("decision")
        out["reason"] = hso.get("permissionDecisionReason") or obj.get("reason") or obj.get("stopReason")
        out["additionalContext"] = hso.get("additionalContext")
        if out["permissionDecision"] in ("deny", "ask") or out["decision"] == "block":
            out["blocked"] = True
    if rec.get("rc") == 2 and not out["reason"]:
        out["reason"] = (rec.get("stderr") or "").strip()
    return out


def matches(matcher: str, tool: str) -> bool:
    if matcher in ("", "*"):
        return True
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        return matcher == tool


def stage_hold(hooks: list[dict]) -> None:
    log("\n=== 5. the smart hold, replayed with the hooks directly")
    shells = hook_shells()
    working = None
    probe_hook = next((h for h in hooks if h["event"] == "UserPromptSubmit"), None)
    for label, build in shells:  # the first shell in which a hook actually runs
        if probe_hook is None:
            break
        rec = run(build(probe_hook["command"]), env=hook_env(), cwd=PROJECT, timeout=60,
                  stdin_bytes=json.dumps({**common("UserPromptSubmit", "a1c-shellpick"), "prompt": "hello"}).encode())
        if not failed_to_run(rec):
            working = (label, build)
            break
    hold: dict = {"shell": working[0] if working else None, "scenarios": []}
    RESULT["hold"] = hold
    if not working:
        log("  no shell runs the hooks: the hold cannot be replayed (so nothing is ever held, and nothing routed)")
        save()
        return
    label, build = working
    log(f"  shell used: {label}")

    def fire(event: str, session: str, payload: dict, tool: str | None = None) -> list[dict]:
        results = []
        for hook in hooks:
            if hook["event"] != event or (tool is not None and not matches(hook["matcher"], tool)):
                continue
            if hook.get("if") and tool == "Bash" and "LLM_TEXT" not in json.dumps(payload):
                continue  # Claude Code does not spawn a handler whose `if` rule does not match
            rec = run(build(hook["command"]), env=hook_env(), cwd=PROJECT, timeout=120,
                      stdin_bytes=json.dumps(payload).encode("utf-8"))
            name = Path(hook.get("script") or "").name
            results.append({"hook": name, "ms": rec["ms"], "stdout": trim(rec.get("stdout") or "", 6000),
                            "stderr": trim(rec.get("stderr") or "", 3000), **decision_of(rec)})
        return results

    for kind, prompt in (("qa", QA_PROMPT), ("code", CODE_PROMPT)):
        session = f"a1c-hold-{kind}-{int(time.time())}"
        steps: list[dict] = []
        scenario = {"kind": kind, "prompt": prompt, "session_id": session, "steps": steps}
        hold["scenarios"].append(scenario)

        def step(title: str, event: str, payload: dict, tool: str | None = None) -> None:
            results = fire(event, session, payload, tool)
            blocked = any(r["blocked"] for r in results)
            steps.append({"step": title, "event": event, "tool": tool, "held": blocked, "results": results})
            log(f"--- [{kind}] {title}: held={blocked} total_ms={round(sum(r['ms'] for r in results), 1)}")
            for r in results:
                log(f"    {r['hook']}: rc={r['rc']} permissionDecision={r['permissionDecision']} "
                    f"decision={r['decision']} ms={r['ms']}")
                if r["stdout"].strip():
                    log("    [stdout] " + r["stdout"].strip().replace("\n", "\n             "))
                if r["stderr"].strip():
                    log("    [stderr] " + r["stderr"].strip().replace("\n", "\n             "))

        step("SessionStart", "SessionStart", {**common("SessionStart", session), "source": "startup"})
        step("UserPromptSubmit", "UserPromptSubmit", {**common("UserPromptSubmit", session), "prompt": prompt})
        step("PreToolUse Bash #1", "PreToolUse", tool_payload("PreToolUse", session, "Bash"), "Bash")
        step("PreToolUse Read", "PreToolUse", tool_payload("PreToolUse", session, "Read"), "Read")
        step("PreToolUse Edit", "PreToolUse", tool_payload("PreToolUse", session, "Edit"), "Edit")
        step("PreToolUse Bash #2", "PreToolUse", tool_payload("PreToolUse", session, "Bash"), "Bash")
        door = "mcp__llm_router__llm"
        step("PreToolUse router door (mcp__llm_router__llm)", "PreToolUse",
             tool_payload("PreToolUse", session, door), door)
        step("PostToolUse router door (error result: no provider)", "PostToolUse",
             tool_payload("PostToolUse", session, door), door)
        step("PreToolUse Bash #3 (after the door call)", "PreToolUse",
             tool_payload("PreToolUse", session, "Bash"), "Bash")
        step("Stop", "Stop", {**common("Stop", session), "stop_hook_active": False})
        scenario["held_any"] = any(s["held"] for s in steps)
        scenario["held_steps"] = [s["step"] for s in steps if s["held"]]
        log(f"  [{kind}] held steps: {scenario['held_steps']}")
        save()


# ─────────────────────────────────────────────────────────── 6. MCP over stdio
class Mcp:
    def __init__(self, entry: dict) -> None:
        self.env = {**ENV, **(entry.get("env") or {})}
        command = entry["command"]
        if not Path(command).is_absolute():  # a bare name: resolve it on the PATH the host would have
            command = shutil.which(command, path=self.env.get("PATH")) or command
        self.cmd = [command, *(entry.get("args") or [])]
        self.err = tempfile.TemporaryFile()
        self.q: queue.Queue = queue.Queue()
        self.t0 = time.perf_counter()
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err,
                                     env=self.env, cwd=str(PROJECT))
        threading.Thread(target=self._read, daemon=True).start()
        self.other: list[str] = []

    def _read(self) -> None:
        try:
            for raw in self.proc.stdout:
                self.q.put(raw)
        except Exception:
            pass
        self.q.put(None)

    def send(self, obj: dict) -> None:
        self.proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def call(self, ident: int, method: str, params: dict, timeout: float) -> dict:
        start = time.perf_counter()
        try:
            self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        except Exception as exc:
            return {"error": "send failed: " + repr(exc), "seconds": 0.0}
        while True:
            left = timeout - (time.perf_counter() - start)
            if left <= 0:
                return {"error": f"no reply in {timeout}s", "seconds": round(time.perf_counter() - start, 2)}
            try:
                raw = self.q.get(timeout=left)
            except queue.Empty:
                continue
            if raw is None:
                return {"error": "server closed stdout", "seconds": round(time.perf_counter() - start, 2),
                        "exit_code": self.proc.poll()}
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                self.other.append(raw.decode("utf-8", "replace")[:300])
                continue
            if isinstance(msg, dict) and msg.get("id") == ident:
                return {"msg": msg, "bytes": len(raw), "seconds": round(time.perf_counter() - start, 2),
                        "since_spawn_s": round(time.perf_counter() - self.t0, 2)}
            if isinstance(msg, dict) and "method" in msg and "id" in msg:  # a server request: answer "unsupported"
                try:
                    self.send({"jsonrpc": "2.0", "id": msg["id"],
                               "error": {"code": -32601, "message": "not supported by the probe"}})
                except Exception:
                    pass
            self.other.append(raw.decode("utf-8", "replace")[:300])

    def close(self) -> dict:
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            rc = self.proc.wait(timeout=15)
            how = "exited after stdin close"
        except subprocess.TimeoutExpired:
            _kill_tree(self.proc)
            rc = None
            how = "did not exit within 15 s of stdin close; killed"
        self.err.seek(0)
        stderr = self.err.read().decode("utf-8", "replace")
        self.err.close()
        return {"exit": how, "rc": rc, "stderr": trim(stderr, 8000), "non_reply_stdout_lines": self.other[:20]}


INIT = {"protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "claude-code", "version": "2.1.339"}}


def tool_text(reply: dict) -> dict:
    msg = reply.get("msg") or {}
    if "error" in msg:
        return {"jsonrpc_error": msg["error"]}
    result = msg.get("result") or {}
    text = "\n".join(c.get("text", "") for c in (result.get("content") or []) if isinstance(c, dict))
    return {"isError": result.get("isError"), "text": trim(text, 6000)}


def stage_mcp() -> None:
    log("\n=== 6. MCP server over stdio")
    entry = (RESULT.get("registration") or {}).get("mcp", {}).get("entry")
    mcp: dict = {"entry": entry}
    RESULT["mcp"] = mcp
    if not entry or not entry.get("command"):
        log("  no MCP entry registered")
        save()
        return
    try:
        server = Mcp(entry)
    except OSError as exc:
        mcp["spawn_error"] = repr(exc)
        HARD.append("mcp: the registered command cannot be started: " + repr(exc))
        log("  spawn error: " + repr(exc))
        save()
        return
    init = server.call(1, "initialize", INIT, 120)
    mcp["initialize"] = {k: v for k, v in init.items() if k != "msg"}
    mcp["server_info"] = ((init.get("msg") or {}).get("result") or {}).get("serverInfo")
    instructions = ((init.get("msg") or {}).get("result") or {}).get("instructions") or ""
    mcp["instructions_chars"] = len(instructions)
    log(f"  initialize: {mcp['initialize']} serverInfo={mcp['server_info']} instructions={len(instructions)} chars")
    if "msg" not in init:
        HARD.append("mcp: no initialize reply: " + str(init.get("error")))
        mcp["close"] = server.close()
        log("  close: " + json.dumps(mcp["close"])[:3000])
        save()
        return
    server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    listed = server.call(2, "tools/list", {}, 120)
    tools = ((listed.get("msg") or {}).get("result") or {}).get("tools") or []
    names = [t.get("name") for t in tools]
    mcp["tools_list"] = {"seconds": listed.get("seconds"), "bytes": listed.get("bytes"), "count": len(tools),
                         "names": names, "error": listed.get("error"),
                         "description_chars": sum(len(t.get("description") or "") for t in tools)}
    log(f"  tools/list: {len(tools)} tools, {listed.get('bytes')} bytes, {listed.get('seconds')} s")
    log(f"  tool names: {names}")
    if not tools:
        HARD.append("mcp: tools/list gave no tools: " + str(listed.get("error")))
    save()
    if "llm" in names:
        reply = server.call(3, "tools/call", {"name": "llm", "arguments": {
            "prompt": "What is 2+2? Reply with the number only.", "task": "query", "tier": "fast"}}, 240)
        mcp["llm_call"] = {"seconds": reply.get("seconds"), "error": reply.get("error"), **tool_text(reply)}
        log(f"--- tools/call llm: seconds={reply.get('seconds')} error={reply.get('error')} "
            f"isError={mcp['llm_call'].get('isError')}")
        log("[result]\n  " + (mcp["llm_call"].get("text") or json.dumps(mcp["llm_call"])).replace("\n", "\n  "))
        save()
    for extra in ("llm_router_status",):
        if extra in names and server.proc.poll() is None:
            reply = server.call(4, "tools/call", {"name": extra, "arguments": {}}, 120)
            mcp[extra] = {"seconds": reply.get("seconds"), "error": reply.get("error"), **tool_text(reply)}
            log(f"--- tools/call {extra}: seconds={reply.get('seconds')} error={reply.get('error')}")
            log("[result]\n  " + (mcp[extra].get("text") or json.dumps(mcp[extra])).replace("\n", "\n  "))
    mcp["close"] = server.close()
    log(f"  close: {mcp['close']['exit']} rc={mcp['close']['rc']}")
    if mcp["close"]["stderr"].strip():
        log("[server stderr]\n  " + mcp["close"]["stderr"].strip().replace("\n", "\n  "))
    # warm starts: time to the initialize reply, twice more
    warm = []
    for _ in range(2):
        try:
            again = Mcp(entry)
            reply = again.call(1, "initialize", INIT, 120)
            warm.append(reply.get("since_spawn_s") or reply.get("error"))
            again.close()
        except Exception as exc:
            warm.append(repr(exc))
    mcp["warm_initialize_s"] = warm
    log(f"  warm starts, spawn to initialize reply (s): {warm}")
    save()


# ─────────────────────────────────────────────────────────── 7. what the router claims
def stage_claims() -> None:
    log("\n=== 7. llm-router status / verify / doctor")
    cli("status", "llm-router status", timeout=300)
    cli("verify", "llm-router verify", timeout=300)
    cli("doctor", "llm-router doctor", timeout=300)
    state = HOME / ".llm-router"
    listing = []
    if state.is_dir():
        for path in sorted(state.rglob("*")):
            if path.is_file():
                rel = path.relative_to(state).as_posix()
                size = path.stat().st_size
                listing.append({"file": rel, "bytes": size})
                if size <= 300_000 and path.suffix in (".log", ".jsonl", ".json", ".txt", ".md", ".yaml", ".toml", ""):
                    dest = OUT / "llm-router-state" / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.copy2(path, dest)
                    except Exception:
                        pass
    RESULT["state_dir_files"] = listing
    log(f"  ~/.llm-router: {len(listing)} files")
    for item in listing[:200]:
        log(f"    {item['bytes']:>9}  {item['file']}")
    save()


def main() -> None:
    stages = [("machine", stage_machine), ("install", stage_install), ("cli_install", stage_cli_install)]
    hooks: list[dict] = []
    for name, fn in stages:
        try:
            fn()
        except Exception:
            HARD.append(f"probe error in stage {name}")
            log(f"PROBE ERROR in stage {name}:\n{traceback.format_exc()}")
            save()
    try:
        hooks = stage_registration()
    except Exception:
        HARD.append("probe error in stage registration")
        log("PROBE ERROR in stage registration:\n" + traceback.format_exc())
    for name, fn in (("hooks", lambda: stage_hooks(hooks)), ("hold", lambda: stage_hold(hooks)),
                     ("mcp", stage_mcp), ("claims", stage_claims)):
        try:
            fn()
        except Exception:
            HARD.append(f"probe error in stage {name}")
            log(f"PROBE ERROR in stage {name}:\n{traceback.format_exc()}")
        save()
    RESULT["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    log("\n=== verdict: hard failures = " + str(len(HARD)))
    for item in HARD:
        log("  FAIL " + item)
    save()


if __name__ == "__main__":
    main()
