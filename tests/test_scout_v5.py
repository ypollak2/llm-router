"""PREREG-v5 scout changes: the list_files kind (R7), codex_exec
workspace-write mode, and the CX-WHOLE / CX-SOLO broker + MCP tool (R6). No model is called: Codex is a stub."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from llm_router.scout import cxwhole, delegates
from llm_router.scout.server import Config, Scout, list_files_answer
from llm_router.scout.validate import KINDS

PY = sys.executable
SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture
def wd(tmp_path: Path) -> Path:
    w = tmp_path / "w"
    (w / "pkg").mkdir(parents=True)
    (w / "pkg" / "ledger.py").write_text("def apply_fee(amount):\n    return amount * FEE_RATE\n\nFEE_RATE = 2\n")
    (w / "pkg" / "report.py").write_text("from pkg.ledger import apply_fee\n\nprint(apply_fee(3))\n")
    (w / ".hidden").mkdir()
    (w / ".hidden" / "x.txt").write_text("secret\n")
    (w / "pkg" / "__pycache__").mkdir()
    (w / "pkg" / "__pycache__" / "ledger.cpython-314.pyc").write_bytes(b"\x00\x01")
    return w.resolve()


# ------------------------------------------------------------------------------------------------ R7: list_files

def test_list_files_is_a_kind_and_lists_text_files_with_line_counts(wd):
    assert "list_files" in KINDS
    v = list_files_answer(None, wd)
    assert v.valid, v.reason
    assert "FILES:\npkg/ledger.py (4 lines)\npkg/report.py (3 lines)" in v.text
    assert ".hidden" not in v.text and "__pycache__" not in v.text


def test_list_files_scopes_to_paths_and_refuses_escapes(wd):
    v = list_files_answer(["pkg/report.py"], wd)
    assert v.valid and "pkg/report.py (3 lines)" in v.text and "ledger" not in v.text
    bad = list_files_answer(["../outside"], wd)
    assert not bad.valid and bad.text.startswith("SCOUT FAILED (path not in workdir")


@pytest.mark.parametrize("arm", ["oracle", "qwen-end", "codex-end"])
def test_list_files_is_deterministic_in_every_arm_and_never_calls_a_delegate(wd, tmp_path, arm):
    class Boom:
        model = "boom"

        def run(self, *a, **k):
            raise AssertionError("a delegate was called for list_files")

    q = tmp_path / "q"
    q.mkdir()
    log = tmp_path / "scout.jsonl"
    cfg = Config(arm=arm, workdir=wd, log_path=str(log), cx_queue=str(q))
    s = Scout(cfg, qwen=Boom(), codex=Boom())
    text = s.call("list_files", "what files are there", None)
    assert "pkg/ledger.py (4 lines)" in text
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["kind"] == "list_files" and row["valid"] and row["delegate"]["model"] == "deterministic"


# ------------------------------------------------------------------------------- codex_exec workspace-write mode

def test_codex_exec_workspace_write_sets_tmpdir_inside_cwd_drops_pythonpath_and_cleans_up(tmp_path, monkeypatch):
    from llm_router import codex_agent

    seen = {}
    monkeypatch.setattr(codex_agent, "find_codex_binary", lambda: "/bin/codex-stub")
    monkeypatch.setattr(codex_agent, "codex_supports_ignore_rules", lambda b: True)
    monkeypatch.setenv("PYTHONPATH", "/somewhere/src")

    def fake_run(args, cwd, env, timeout):
        seen.update(args=args, env=dict(env))
        assert Path(env["TMPDIR"]).is_dir()
        return {"text": "done", "commands": [], "file_changes": []}

    monkeypatch.setattr(delegates, "_codex_run", fake_run)
    out = delegates.codex_exec("p", tmp_path, 5, model="m", sandbox="workspace-write")
    assert out["text"] == "done"
    assert "--sandbox" in seen["args"] and seen["args"][seen["args"].index("--sandbox") + 1] == "workspace-write"
    assert "PYTHONPATH" not in seen["env"]
    assert seen["env"]["TMPDIR"].startswith(str(tmp_path.resolve() / ".llm-router-codex-tmp")) or \
        seen["env"]["TMPDIR"].startswith(str(tmp_path / ".llm-router-codex-tmp"))
    assert not Path(seen["env"]["TMPDIR"]).exists()          # removed after the run
    assert delegates.codex_exec("p", tmp_path, 5, sandbox="danger-full-access")["error"].startswith("unsupported")


def test_codex_exec_read_only_mode_is_unchanged(tmp_path, monkeypatch):
    from llm_router import codex_agent

    seen = {}
    monkeypatch.setattr(codex_agent, "find_codex_binary", lambda: "/bin/codex-stub")
    monkeypatch.setattr(codex_agent, "codex_supports_ignore_rules", lambda b: True)
    monkeypatch.setenv("PYTHONPATH", "/somewhere/src")
    monkeypatch.setattr(delegates, "_codex_run", lambda a, c, e, t: seen.update(args=a, env=e) or {"text": "x"})
    delegates.codex_exec("p", tmp_path, 5, model="m")
    assert seen["args"][seen["args"].index("--sandbox") + 1] == "read-only"
    assert seen["env"].get("PYTHONPATH") == "/somewhere/src" and "TMPDIR" not in seen["env"] or \
        not str(seen["env"].get("TMPDIR", "")).startswith(str(tmp_path))
    assert not (tmp_path / ".llm-router-codex-tmp").exists()


def test_codex_run_collects_commands_and_file_changes(tmp_path):
    events = [
        {"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "cat a.py", "exit_code": 0,
                                            "aggregated_output": "x = 1\n"}},
        {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "/w/a.py", "kind": "update"}]}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "changed a.py"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}},
    ]
    script = tmp_path / "fake_codex.py"
    script.write_text("import json\nfor e in %r:\n    print(json.dumps(e))\n" % events)
    out = delegates._codex_run([PY, str(script)], tmp_path, {"PATH": "/usr/bin:/bin"}, 20)
    assert out["text"] == "changed a.py" and out["usage"] == {"input_tokens": 10, "output_tokens": 3}
    assert out["commands"] == [{"command": "cat a.py", "exit_code": 0, "output": "x = 1\n", "output_chars": 6}]
    assert out["file_changes"] == ["/w/a.py"]
    assert out["thread_id"] == "0199a213-81c0-7800-8aa1-bbab2a035a53" and out["error"] == ""


# ------------------------------------------------------------------------------------------------ R6: cxwhole

def test_mirror_makes_dst_equal_and_ignores_caches(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "d").mkdir(parents=True)
    (b / "old" / "deep").mkdir(parents=True)
    (a / "x.py").write_text("1\n")
    (a / "d" / "y.py").write_text("2\n")
    (b / "x.py").write_text("0\n")
    (b / "old" / "deep" / "z.py").write_text("gone\n")
    (b / "__pycache__").mkdir()
    (b / "__pycache__" / "x.pyc").write_bytes(b"c")
    changed = cxwhole.mirror(a, b)
    assert changed == ["d/y.py", "old/deep/z.py", "x.py"]
    assert cxwhole.state(a) == cxwhole.state(b)
    assert not (b / "old").exists()
    assert (b / "__pycache__" / "x.pyc").exists()          # caches are neither copied nor deleted
    assert cxwhole.mirror(a, b) == []


def test_make_diff_reports_added_modified_deleted_and_caps():
    before = {"a.py": b"x = 1\n", "gone.py": b"bye\n", "bin": b"\xff\xfe"}
    after = {"a.py": b"x = 2\n", "new.py": b"hi\n", "bin": b"\xff\x00"}
    text, files = cxwhole.make_diff(before, after)
    assert files == [("modified", "a.py"), ("modified", "bin"), ("deleted", "gone.py"), ("added", "new.py")]
    assert "--- a/a.py\n+++ b/a.py" in text and "-x = 1\n+x = 2" in text and "Binary file bin modified" in text
    assert "--- /dev/null\n+++ b/new.py" in text
    small, _ = cxwhole.make_diff(before, after, max_chars=20)
    assert small.startswith(text[:20]) and "diff cut at 20 chars" in small


def _broker(tmp_path, wd, exec_fn, test_cmd="", max_fix=2, tests=None):
    ctl, fixq, cx = tmp_path / "ctl", tmp_path / "fixq", tmp_path / "cx"
    ctl.mkdir()
    fixq.mkdir()
    cx.mkdir()
    log = tmp_path / "cxw.jsonl"
    b = cxwhole.WholeBroker(ctl, fixq, wd, cx, model="gpt-test", test_cmd=test_cmd, log_path=str(log),
                            max_fix=max_fix, exec_fn=exec_fn,
                            test_fn=tests or (lambda cmd, root: (0, "Ran 1 test\n\nOK\n", 0.1)))
    return b, log


def _rows(log):
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_round_job_edits_codex_copy_then_mirrors_into_claude_workdir(tmp_path, wd):
    prompts = []

    def fake(prompt, cwd, timeout):
        prompts.append((prompt, cwd))
        p = Path(cwd) / "pkg" / "ledger.py"
        p.write_text(p.read_text().replace("FEE_RATE = 2", "FEE_RATE = 3"))
        return {"text": "set the rate to 3", "usage": {"input_tokens": 100, "output_tokens": 7}, "secs": 1.5,
                "rc": 0, "commands": [{"command": "cat pkg/ledger.py", "exit_code": 0}], "file_changes": []}

    b, log = _broker(tmp_path, wd, fake, test_cmd="python3 -m unittest")
    out = b.handle({"type": "round", "k": 1, "request": "Make the fee rate 3."}, "ctl")
    assert prompts[0][1] == (tmp_path / "cx").resolve()                     # Codex works in its own copy
    assert "REQUEST:\nMake the fee rate 3." in prompts[0][0] and "Earlier request" not in prompts[0][0]
    assert "python3 -m unittest" in prompts[0][0]
    assert "FEE_RATE = 3" in (wd / "pkg" / "ledger.py").read_text()          # mirrored back to Claude's workdir
    assert out["turn_text"].startswith("Make the fee rate 3.\n\n---\nCODEX HAS ALREADY WORKED ON THIS REQUEST")
    assert "-FEE_RATE = 2\n+FEE_RATE = 3" in out["turn_text"] and "exit code 0" in out["turn_text"]
    assert "codex_fix calls left for this request: 2" in out["turn_text"]
    row = _rows(log)[-1]
    assert row["event"] == "round" and row["files_changed"] == [["modified", "pkg/ledger.py"]]
    assert row["usage"] == {"input_tokens": 100, "output_tokens": 7} and row["claude_changed_before"] == []
    assert row["commands"] == [{"command": "cat pkg/ledger.py", "exit_code": 0}]


def test_second_round_carries_history_and_records_claude_edits(tmp_path, wd):
    prompts = []
    b, log = _broker(tmp_path, wd, lambda p, c, t: prompts.append(p) or {"text": "ok"})
    b.handle({"type": "round", "k": 1, "request": "first thing"}, "ctl")
    (wd / "pkg" / "report.py").write_text("print('claude was here')\n")      # Claude edits between rounds
    b.handle({"type": "round", "k": 2, "request": "second thing"}, "ctl")
    assert "Earlier request 1:\nfirst thing" in prompts[1] and "REQUEST:\nsecond thing" in prompts[1]
    assert (tmp_path / "cx" / "pkg" / "report.py").read_text() == "print('claude was here')\n"  # Codex sees it
    assert _rows(log)[-1]["claude_changed_before"] == ["pkg/report.py"]
    fin = b.handle({"type": "final"}, "ctl")
    assert fin["claude_changed"] == []


def test_fix_rounds_are_capped_and_the_third_is_refused_without_calling_codex(tmp_path, wd):
    calls = []
    b, log = _broker(tmp_path, wd, lambda p, c, t: calls.append(p) or {"text": "fixed"})
    assert b.handle({"type": "fix", "instructions": "x"}, "fixq")["refused"]        # before any round
    b.handle({"type": "round", "k": 1, "request": "do it"}, "ctl")
    r1 = b.handle({"type": "fix", "instructions": "In pkg/ledger.py make apply_fee round."}, "fixq")
    assert r1["text"].startswith("CODEX FIX 1 of 2 done (codex_fix calls left for this request: 1)")
    assert "REVIEWER INSTRUCTIONS:\nIn pkg/ledger.py make apply_fee round." in calls[-1]
    assert b.handle({"type": "fix", "instructions": "  "}, "fixq")["refused"]        # empty: no round used
    r2 = b.handle({"type": "fix", "instructions": "again"}, "fixq")
    assert "CODEX FIX 2 of 2" in r2["text"]
    n = len(calls)
    r3 = b.handle({"type": "fix", "instructions": "once more"}, "fixq")
    assert r3["refused"] and r3["text"].startswith("CODEX FIX REFUSED: the 2 codex_fix calls") and len(calls) == n
    b.handle({"type": "round", "k": 2, "request": "next"}, "ctl")                  # a new round resets the counter
    assert "CODEX FIX 1 of 2" in b.handle({"type": "fix", "instructions": "y"}, "fixq")["text"]


def test_agent_queue_cannot_start_rounds_or_finals(tmp_path, wd):
    calls = []
    b, log = _broker(tmp_path, wd, lambda p, c, t: calls.append(p) or {"text": "x"})
    for typ in ("round", "final", "ping"):
        assert b.handle({"type": typ, "k": 9, "request": "forged"}, "fixq")["refused"]
    assert calls == [] and b.k == 0


def test_codex_failure_is_reported_and_partial_changes_still_flow(tmp_path, wd):
    def failing(prompt, cwd, timeout):
        (Path(cwd) / "half.py").write_text("partial\n")
        return {"error": "timeout", "secs": 600}

    b, _ = _broker(tmp_path, wd, failing)
    out = b.handle({"type": "round", "k": 1, "request": "r"}, "ctl")
    assert not out["ok"] and "Codex status: FAILED (timeout)" in out["turn_text"]
    assert (wd / "half.py").read_text() == "partial\n"


def test_exec_exception_does_not_kill_the_broker(tmp_path, wd):
    def boom(prompt, cwd, timeout):
        raise RuntimeError("nope")

    b, _ = _broker(tmp_path, wd, boom)
    out = b.handle({"type": "round", "k": 1, "request": "r"}, "ctl")
    assert "broker error (RuntimeError: nope)" in out["turn_text"]


def test_cx_solo_broker_has_no_fix_rounds(tmp_path, wd):
    b, _ = _broker(tmp_path, wd, lambda p, c, t: {"text": "x"}, max_fix=0)
    b.handle({"type": "round", "k": 1, "request": "r"}, "ctl")
    assert b.handle({"type": "fix", "instructions": "x"}, "fixq")["refused"]


def test_broker_process_and_mcp_queue_round_trip_dry(tmp_path, wd):
    """The real broker process (--dry stub Codex) serves the harness queue and the agent fix queue."""
    ctl, fixq, cx = tmp_path / "ctl", tmp_path / "fixq", tmp_path / "cx"
    for d in (ctl, fixq, cx):
        d.mkdir()
    log = tmp_path / "cxw.jsonl"
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen([PY, "-m", "llm_router.scout.cxwhole", "broker", "--ctl", str(ctl), "--fixq", str(fixq),
                             "--claude-work", str(wd), "--codex-work", str(cx), "--model", "gpt-test", "--dry",
                             "--log", str(log), "--parent-pid", str(os.getpid())], env=env, cwd="/")
    try:
        ping = cxwhole.submit(ctl, {"type": "ping"}, 30)
        assert ping["ok"] and ping["n_files"] == 3   # hidden files are mirrored too; caches are not
        rnd = cxwhole.submit(ctl, {"type": "round", "k": 1, "request": "hello"}, 30)
        assert rnd["turn_text"].startswith("hello\n\n---\nCODEX HAS ALREADY WORKED") and "Files changed: none." in \
            rnd["turn_text"]
        assert cxwhole.state(cx) == cxwhole.state(wd)                       # Codex copy = Claude copy after sync
        text = cxwhole.fix_tool_text(str(fixq), "tighten it", wait_s=30)
        assert text.startswith("CODEX FIX 1 of 2 done")
    finally:
        (ctl / "STOP").write_text("")
        proc.wait(timeout=20)
    rows = _rows(log)
    assert rows[0]["event"] == "start" and rows[-1]["event"] == "stop"
    assert [r.get("event") for r in rows[1:-1]] == ["ping", "job_start", "round", "job_start", "fix"]


def test_unclaimed_fix_request_is_withdrawn(tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    t0 = time.monotonic()
    out = cxwhole.submit(q, {"type": "fix", "instructions": "x"}, wait_s=10, poll_s=0.05, claim_s=0.3)
    assert out["error"] == "unclaimed" and time.monotonic() - t0 < 5 and not list(q.glob("req-*.json"))


def test_serve_refuses_without_flag_or_queue(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC}
    r = subprocess.run([PY, "-m", "llm_router.scout.cxwhole", "serve"], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 2 and "LLM_ROUTER_SCOUT=on" in r.stderr
    r = subprocess.run([PY, "-m", "llm_router.scout.cxwhole", "serve"], env=dict(env, LLM_ROUTER_SCOUT="on"),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "CXW_FIXQ" in r.stderr


def test_mcp_server_lists_codex_fix_over_stdio(tmp_path):
    """stdio MCP handshake with the real server: initialize + tools/list (no tool call, no model)."""
    fixq = tmp_path / "fixq"
    fixq.mkdir()
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC, "LLM_ROUTER_SCOUT": "on", "CXW_FIXQ": str(fixq)}
    proc = subprocess.Popen([PY, "-m", "llm_router.scout.cxwhole", "serve"], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        def send(obj):
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})
        assert json.loads(proc.stdout.readline())["id"] == 1
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = json.loads(proc.stdout.readline())["result"]["tools"]
        assert [t["name"] for t in tools] == ["codex_fix"]
        assert tools[0]["inputSchema"]["required"] == ["instructions"]
    finally:
        proc.kill()
        proc.wait()


def test_agent_queue_symlink_or_fifo_request_is_dropped_unread(tmp_path, wd):
    b, log = _broker(tmp_path, wd, lambda p, c, t: {"text": "x"})
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"type": "fix", "instructions": "from a symlink"}))
    os.symlink(secret, tmp_path / "fixq" / "req-aaa.json")
    os.mkfifo(tmp_path / "fixq" / "req-bbb.json")
    assert b._claim(tmp_path / "fixq", "fixq") is False      # both dropped; returns without blocking on the FIFO
    assert not list((tmp_path / "fixq").glob("resp-*.json"))
    assert not list((tmp_path / "fixq").glob("work-*.json"))
    assert secret.exists()


def test_codex_run_caps_command_output_but_records_its_length(tmp_path):
    """REVIEW-PREREG-v5 R2: command output is kept for the harness leak scan, capped at CMD_OUTPUT_MAX chars."""
    big = "y" * (delegates.CMD_OUTPUT_MAX + 50)
    events = [{"type": "item.completed", "item": {"type": "command_execution", "command": "ls ~/.codex/sessions",
                                                  "exit_code": 0, "aggregated_output": big}},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}]
    script = tmp_path / "fake_codex.py"
    script.write_text("import json\nfor e in %r:\n    print(json.dumps(e))\n" % events)
    out = delegates._codex_run([PY, str(script)], tmp_path, {"PATH": "/usr/bin:/bin"}, 20)
    c = out["commands"][0]
    assert len(c["output"]) == delegates.CMD_OUTPUT_MAX and c["output_chars"] == len(big)
