"""Scout MCP server: off unless LLM_ROUTER_SCOUT=on, config refusals, no llm_router.server import, the tool surface per
arm, and one real stdio round trip (oracle arm; no model is called)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_router.scout import server as srv

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _env(tmp_path: Path, **extra) -> dict:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LLM_ROUTER_HOME": str(tmp_path / "state"),
           "PYTHONPATH": SRC}
    env.update(extra)
    return env


def _run(tmp_path, **extra):
    return subprocess.run([sys.executable, "-m", "llm_router.scout.server"], env=_env(tmp_path, **extra),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("flag", [None, "", "1", "true", "off"])
def test_server_refuses_without_the_flag(tmp_path, flag):
    extra = {"SCOUT_ARM": "oracle", "SCOUT_WORKDIR": str(tmp_path)}
    if flag is not None:
        extra["LLM_ROUTER_SCOUT"] = flag
    r = _run(tmp_path, **extra)
    assert r.returncode == 2
    assert "refusing to serve: scout is off: set LLM_ROUTER_SCOUT=on" in r.stderr


@pytest.mark.parametrize("extra, why", [
    ({"SCOUT_ARM": "claude", "SCOUT_WORKDIR": "/tmp"}, "SCOUT_ARM must be one of"),
    ({"SCOUT_ARM": "oracle", "SCOUT_WORKDIR": "relative/dir"}, "SCOUT_WORKDIR must be an absolute existing"),
    ({"SCOUT_ARM": "oracle"}, "SCOUT_WORKDIR must be an absolute existing"),
])
def test_server_refuses_a_bad_config(tmp_path, extra, why):
    r = _run(tmp_path, LLM_ROUTER_SCOUT="on", **extra)
    assert r.returncode == 2 and why in r.stderr


def test_scout_does_not_import_llm_router_server(tmp_path):
    code = ("import sys, llm_router.scout.server; "
            "print(sorted(m for m in sys.modules if m in ('llm_router.server', 'llm_router.hooks')))")
    r = subprocess.run([sys.executable, "-c", code], env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "[]"


def _tools(cfg, **kw):
    app = srv.build_app(srv.Scout(cfg, **kw))
    return [t.name for t in asyncio.run(app.list_tools())], app


class _Fake:
    model = "fake"


def test_scout_wait_is_registered_only_for_the_stream_arm(tmp_path):
    names, _ = _tools(srv.Config(arm="qwen-stream", workdir=tmp_path), qwen=_Fake())
    assert names == ["scout", "scout_wait"]
    for arm in ("qwen-end", "codex-end", "oracle"):
        names, app = _tools(srv.Config(arm=arm, workdir=tmp_path), qwen=_Fake(), codex=_Fake())
        assert names == ["scout"], arm
    tool = asyncio.run(app.list_tools())[0]
    assert tool.input_schema["required"] == ["kind", "question"]
    assert set(tool.input_schema["properties"]) == {"kind", "question", "paths"}
    assert len(tool.description) < 300


def test_stdio_round_trip_oracle_run_tests(tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    wd = tmp_path / "wd"
    (wd / "tests").mkdir(parents=True)
    (wd / "tests" / "test_x.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
        "    def test_bad(self):\n        self.assertEqual(1, 2)\n")
    log = tmp_path / "scout.jsonl"
    env = _env(tmp_path, LLM_ROUTER_SCOUT="on", SCOUT_ARM="oracle", SCOUT_WORKDIR=str(wd), SCOUT_TASK_ID="t",
               SCOUT_TEST_CMD="/usr/bin/python3 -B -m unittest discover -s tests -v", SCOUT_LOG=str(log))

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "llm_router.scout.server"], env=env,
                                       cwd=str(tmp_path))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                tools = await s.list_tools()
                res = await s.call_tool("scout", {"kind": "run_tests", "question": "run the tests"})
                return [t.name for t in tools.tools], res

    names, res = asyncio.run(asyncio.wait_for(run(), timeout=60))
    assert names == ["scout"]
    assert not res.is_error
    text = res.content[0].text
    assert text.splitlines()[2:4] == ["GROUNDING:", "exit_code: 1"]
    assert "failing: test_bad (test_x.T)" in text
    assert os.path.getsize(log) > 0
