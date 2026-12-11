"""Scout delegates without real models: the local-model tool loop against a fake Ollama HTTP stub on a free high port
(never 11434/11435), and the Codex delegate against a stand-in ``codex`` binary / exec function."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from llm_router.scout import delegates as d
from llm_router.scout.server import Config, Scout


@pytest.fixture
def wd(tmp_path: Path) -> Path:
    w = tmp_path / "wd"
    (w / "pkg").mkdir(parents=True)
    (w / "pkg" / "mod.py").write_text("def total(x):\n    return x * 2\n")
    (w / "pkg" / "use.py").write_text("from pkg.mod import total\nprint(total(2))\n")
    return w


class FakeOllama:
    """Scripted /api/chat responses; records every request body and the harness header."""

    def __init__(self, script, delay: float = 0.0):
        self.script = list(script)
        self.delay = delay
        self.requests: list[dict] = []
        self.headers: list[str | None] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                outer.headers.append(self.headers.get("X-Harness"))
                if outer.delay:
                    time.sleep(outer.delay)
                msg = outer.script.pop(0) if outer.script else {"role": "assistant", "content": "",
                                                                "tool_calls": [{"function": {"name": "list_dir",
                                                                                             "arguments": {}}}]}
                data = json.dumps({"message": msg, "prompt_eval_count": 100, "eval_count": 10}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        assert self.port not in (11434, 11435)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()


def _qwen(port: int, tmp_path: Path, resident=lambda: d.NUM_CTX, call_timeout: float = d.CALL_TIMEOUT_S):
    return d.QwenDelegate(base_url=f"http://127.0.0.1:{port}", lock_path=str(tmp_path / "ollama.lock"),
                          resident=resident, call_timeout=call_timeout)


def _call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


FINAL = {"role": "assistant",
         "content": "ANSWER: total is defined in pkg/mod.py.\nGROUNDING:\npkg/mod.py:1: def total(x):\n"}


def test_loop_reads_with_tools_and_returns_a_validated_answer(wd, tmp_path):
    script = [_call("grep", pattern="total"), _call("read_file", path="pkg/mod.py", start=1, end=2), FINAL]
    log = tmp_path / "log.jsonl"
    with FakeOllama(script) as fake:
        s = Scout(Config(arm="qwen-end", workdir=wd, log_path=str(log)), qwen=_qwen(fake.port, tmp_path))
        out = s.call("locate", "where is total defined?")
    assert out == "total is defined in pkg/mod.py.\n\nGROUNDING:\npkg/mod.py:1: def total(x):"
    assert len(fake.requests) == 3
    for body, hdr in zip(fake.requests, fake.headers):
        assert hdr == d.HARNESS
        assert body["model"] == "qwen4:q2kxl" and body["stream"] is False and body["think"] is False
        assert body["keep_alive"] == -1
        assert body["options"] == {"num_ctx": 131072, "temperature": 0, "seed": 1}
        assert body["messages"][0]["content"].splitlines()[0] == "harness: condense-R5 scout"
        assert {t["function"]["name"] for t in body["tools"]} == {"list_dir", "grep", "read_file"}
    tool_msgs = [m for m in fake.requests[2]["messages"] if m["role"] == "tool"]
    assert "pkg/mod.py:1: def total(x):" in tool_msgs[0]["content"]          # grep: path:line output
    assert tool_msgs[1]["content"] == "1: def total(x):\n2:     return x * 2"  # read_file: with line numbers
    row = json.loads(log.read_text())
    assert row["valid"] and row["delegate"] == {"model": "qwen4:q2kxl", "steps": 3, "tokens_in": 300, "tokens_out": 30}


def test_loop_stops_at_8_steps_and_the_last_step_has_no_tools(wd, tmp_path):
    with FakeOllama([]) as fake:  # always asks for another tool
        res = _qwen(fake.port, tmp_path).run("locate", "q", None, wd, time.monotonic() + 30)
    assert len(fake.requests) == d.MAX_STEPS == 8 and res.steps == 8
    assert all("tools" in b for b in fake.requests[:-1]) and "tools" not in fake.requests[-1]


def test_not_resident_refuses_before_any_request(wd, tmp_path):
    with FakeOllama([FINAL]) as fake:
        s = Scout(Config(arm="qwen-end", workdir=wd), qwen=_qwen(fake.port, tmp_path, resident=lambda: 32768))
        out = s.call("locate", "q")
    assert out == ("SCOUT FAILED (local model not resident at num_ctx 131072 (ollama ps: 32768)). "
                   "Do this sub-task yourself.")
    assert fake.requests == []


def test_call_timeout_is_a_scout_failure(wd, tmp_path):
    with FakeOllama([FINAL], delay=1.5) as fake:
        s = Scout(Config(arm="qwen-end", workdir=wd), qwen=_qwen(fake.port, tmp_path, call_timeout=0.5))
        out = s.call("locate", "q")
    assert out == "SCOUT FAILED (local model call timeout). Do this sub-task yourself."


def test_calls_are_serialised_by_the_file_lock(wd, tmp_path):
    lock = tmp_path / "ollama.lock"
    with FakeOllama([FINAL]) as fake, d.file_lock(str(lock), time.monotonic() + 1):
        q = _qwen(fake.port, tmp_path)
        with pytest.raises(d.DelegateError, match="lock wait timeout"):
            q.chat([{"role": "user", "content": "x"}], time.monotonic() + 0.6, False)
        assert fake.requests == []


def test_invalid_answer_is_discarded(wd, tmp_path):
    bad = {"role": "assistant", "content": "ANSWER: x\nGROUNDING:\npkg/mod.py:1: def totl(x):\n"}
    with FakeOllama([bad]) as fake:
        out = Scout(Config(arm="qwen-end", workdir=wd), qwen=_qwen(fake.port, tmp_path)).call("locate", "q")
    assert out == "SCOUT FAILED (quote mismatch at pkg/mod.py:1). Do this sub-task yourself."


def test_parse_ps_context_reads_the_context_column():
    table = ("NAME           ID              SIZE     PROCESSOR    CONTEXT    RUNNER      UNTIL   \n"
             "qwen4:q2kxl    5ca65b8d399f    16 GB    100% GPU     131072     llamacpp    Forever    \n")
    assert d.parse_ps_context(table, "qwen4:q2kxl") == 131072
    assert d.parse_ps_context(table, "other:tag") is None
    assert d.parse_ps_context("NAME    ID    SIZE    PROCESSOR    CONTEXT    RUNNER    UNTIL \n", "qwen4:q2kxl") is None


# --------------------------------------------------------------------------- codex

FAKE_CODEX = r"""#!/bin/bash
if [ "$2" = "--help" ] || [ "$1" = "--help" ]; then echo "  --ignore-rules  ignore execpolicy rules"; exit 0; fi
printf '%s\n' "$@" > "$ARGV_OUT"
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
cat <<'EOF'
{"type":"thread.started","thread_id":"0199a0b1-2c3d-4e5f-8a9b-0c1d2e3f4a5b"}
not json: CLI chatter
{"type":"item.completed","item":{"type":"reasoning","text":"thinking"}}
{"type":"item.completed","item":{"type":"agent_message","text":"ANSWER: in mod\nGROUNDING:\npkg/mod.py:1: def total(x):"}}
{"type":"turn.completed","usage":{"input_tokens":1200,"cached_input_tokens":400,"output_tokens":55}}
EOF
"""


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    b = tmp_path / "bin" / "codex"
    b.parent.mkdir()
    b.write_text(FAKE_CODEX)
    b.chmod(b.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("CODEX_PATH", str(b))
    monkeypatch.setenv("ARGV_OUT", str(tmp_path / "argv.txt"))
    return tmp_path / "argv.txt"


def test_codex_exec_reads_jsonl_usage_and_runs_read_only(wd, fake_codex):
    r = d.codex_exec("the prompt", wd, 30)
    assert r["error"] == "" and r["text"].startswith("ANSWER: in mod")
    assert r["usage"] == {"input_tokens": 1200, "cached_input_tokens": 400, "output_tokens": 55}
    assert r["thread_id"] == "0199a0b1-2c3d-4e5f-8a9b-0c1d2e3f4a5b"
    argv = fake_codex.read_text().splitlines()
    assert argv[:2] == ["exec", "--json"] and "--ignore-rules" in argv and "--ignore-user-config" in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only" and argv[argv.index("-C") + 1] == str(wd)
    assert argv[-1] == "the prompt"


def test_codex_exec_timeout_kills_and_fails(wd, fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "10")
    t0 = time.monotonic()
    r = d.codex_exec("p", wd, 1)
    assert r["error"] == "timeout" and time.monotonic() - t0 < 8


def test_codex_arm_end_to_end_through_the_host_broker(wd, fake_codex, tmp_path):
    """v4.1 item 14: the scout server only writes a request file; the broker (here a thread) runs codex in the workdir
    with the account model and writes the response; usage and thread id come back to the scout log."""
    from llm_router.scout.broker import Broker

    q = tmp_path / "cxq"
    q.mkdir()
    blog = tmp_path / "broker.jsonl"
    broker = Broker(q, wd, log_path=str(blog))
    th = threading.Thread(target=broker.serve, daemon=True)
    th.start()
    try:
        log = tmp_path / "log.jsonl"
        out = Scout(Config(arm="codex-end", workdir=wd, log_path=str(log), cx_queue=str(q))).call("locate",
                                                                                                 "where is total?")
    finally:
        (q / "STOP").write_text("")
        th.join(10)
    assert out == "in mod\n\nGROUNDING:\npkg/mod.py:1: def total(x):"
    row = json.loads(log.read_text())
    assert row["codex"]["caller"] == "scout" and row["codex"]["via"] == "broker"
    assert row["codex"]["tokens"]["output_tokens"] == 55 and row["codex"]["model"] == "gpt-6.1-sol"
    assert row["codex"]["thread_id"] == "0199a0b1-2c3d-4e5f-8a9b-0c1d2e3f4a5b" and row["codex"]["broker_id"]
    argv = fake_codex.read_text().splitlines()
    assert argv[argv.index("-m") + 1] == "gpt-6.1-sol" and argv[argv.index("-C") + 1] == str(wd)
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    brows = [json.loads(x) for x in blog.read_text().splitlines()]
    req = [r for r in brows if r.get("id")]
    assert len(req) == 1 and req[0]["usage"]["input_tokens"] == 1200 and req[0]["error"] == ""
    assert brows[0]["event"] == "start" and brows[-1]["event"] == "stop"
    assert sorted(x.name for x in q.iterdir()) == ["STOP", f"resp-{req[0]['id']}.json", f"work-{req[0]['id']}.json"]


def test_broker_ignores_the_request_cwd_and_caps_the_timeout(wd, tmp_path):
    from llm_router.scout.broker import Broker

    q = tmp_path / "q"
    q.mkdir()
    seen = {}

    def exec_fn(prompt, cwd, timeout):
        seen.update(prompt=prompt, cwd=cwd, timeout=timeout)
        return {"text": "ok", "usage": {"input_tokens": 3}, "rc": 0, "secs": 0.1, "error": ""}

    b = Broker(q, wd, timeout=270, exec_fn=exec_fn)
    client = d.broker_client(str(q), poll_s=0.05)
    res = {}
    th = threading.Thread(target=lambda: res.update(client("hi", Path("/etc"), 9999)), daemon=True)
    th.start()
    for _ in range(100):
        if b.poll_once():
            break
        time.sleep(0.05)
    th.join(10)
    for t in b.threads:
        t.join(5)
    assert res["text"] == "ok" and res["model"] == d.CODEX_MODEL and res["broker_id"]
    assert seen == {"prompt": "hi", "cwd": wd.resolve(), "timeout": 270.0}


def test_broker_client_fails_cleanly_without_a_broker(tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    t0 = time.monotonic()
    r = d.broker_client(str(q), claim_s=0.3, poll_s=0.05)("p", tmp_path, 5)
    assert r["error"] == "codex broker did not pick up the request" and time.monotonic() - t0 < 3
    assert list(q.iterdir()) == []
    assert d.broker_client(str(tmp_path / "missing"))("p", tmp_path, 5) == {"error": "codex broker queue missing"}


def test_run_tests_delegate_only_reports_on_the_real_output(wd, tmp_path):
    (wd / "t.py").write_text("import sys\nprint('FAIL: test_b (t.T)')\nprint('AssertionError: 1 != 2')\nsys.exit(3)\n")
    seen = {}

    def exec_fn(prompt, cwd, timeout):
        seen["prompt"] = prompt
        return {"text": "ANSWER: one fails\nGROUNDING:\nexit_code: 3\nfailing: test_b (t.T)\n"
                        "error: AssertionError: 1 != 2", "usage": {"input_tokens": 1, "output_tokens": 1}}

    s = Scout(Config(arm="codex-end", workdir=wd, test_cmd="/usr/bin/python3 t.py"),
              codex=d.CodexDelegate(exec_fn=exec_fn))
    out = s.call("run_tests", "run them")
    assert "Exit code: 3" in seen["prompt"] and "FAIL: test_b (t.T)" in seen["prompt"]
    assert "Do not run any command" in seen["prompt"]
    assert out.splitlines()[2:] == ["GROUNDING:", "exit_code: 3", "failing: test_b (t.T)",
                                    "error: AssertionError: 1 != 2"]
    # the same report against a different real exit code is rejected
    (wd / "t.py").write_text("import sys\nprint('FAIL: test_b (t.T)')\nprint('AssertionError: 1 != 2')\nsys.exit(1)\n")
    assert s.call("run_tests", "run them") == ("SCOUT FAILED (wrong exit code: reported 3, real 1). "
                                               "Do this sub-task yourself.")
    assert os.path.exists(wd / "t.py")
