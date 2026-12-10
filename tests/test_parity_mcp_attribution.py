"""PARITY-MCP-ATTRIBUTION: every MCP client is attributed (host, session, kind) and copied
hooks that drifted from the release are refreshed by install and reported by doctor.

Evidence: PARITY.md gaps 4 / 4b. Non-Claude MCP rows were ``unknown:mcp`` with no host or
kind, and the live Codex hook copy was a stale file ``install`` never refreshed.
No model call anywhere: the subprocess test registers a probe tool that only writes ledger rows.
"""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_router import call_identity as ci
from llm_router import cost, hook_drift
from llm_router.types import LLMResponse, RoutingProfile, TaskType
from tests.test_p212_install_run_full import sandbox  # noqa: F401 -- fixture


@pytest.mark.parametrize("name,host", [
    ("claude-code", "claude_code"), ("Claude-Code", "claude_code"),
    ("codex-mcp-client", "codex"), ("codex", "codex"), ("codex_cli_rs", "codex"),
    ("omp-coding-agent", "pi"), ("pi", "pi"),
    ("opencode", "opencode"), ("openclaw", "openclaw"), ("openclaw-node-host", "openclaw"),
    ("github-copilot", "copilot"), ("copilot-cli", "copilot"),
    ("qwen-code", "qwen_code"), ("gemini-cli-mcp-client", "gemini"),
    ("cline", "cline"), ("droid", "droid"), ("Factory", "droid"),
    ("hermes-agent", "hermes"), ("cursor-vscode", "cursor"), ("windsurf", "windsurf"),
    ("claude-ai", "claude_ai"), ("Claude Desktop", "claude_desktop"),
])
def test_known_client_names_map_to_a_canonical_host(name, host):
    assert ci.canonical_host(name) == host


def test_bare_claude_name_is_unverified_not_claude_desktop():
    """Claude Code sends "claude-code" (real handshake); a bare "claude" could be any
    Anthropic client or a script, so it is kept as the unverified host mcp:claude."""
    assert ci.canonical_host("claude") == "mcp:claude"
    assert ci.canonical_host("Claude ") == "mcp:claude"


@pytest.mark.parametrize("name,host", [
    ("Brand New Agent", "mcp:brand-new-agent"), ("x/y;z", "mcp:x-y-z"),
])
def test_unknown_names_are_kept_sanitised_never_lost(name, host):
    assert ci.canonical_host(name) == host
    assert ci.clean_id(host) == host


@pytest.mark.parametrize("name", [None, "", "   ", 7, "///", "mcp"])
def test_no_usable_name_is_none(name):
    assert ci.canonical_host(name) is None


def test_host_session_id_is_stable_and_never_unknown(monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    a, b = ci.host_session_id("pi"), ci.host_session_id("pi")
    assert a == b and a.startswith("mcp:pi:") and not ci.is_unknown_session(a)
    assert ci.host_session_id("mcp:foo-bar").startswith("mcp:foo-bar:")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-9")
    assert ci.host_session_id("codex") == "mcp:codex:thread-9"
    assert ci.host_session_id("pi") == a  # the codex env never leaks into another host


def _ctx(client: str | None):
    params = SimpleNamespace(client_info=SimpleNamespace(name=client)) if client else None
    session = SimpleNamespace(client_params=params)
    return SimpleNamespace(request_context=SimpleNamespace(meta={}, session=session))


def _rows(db, table):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(f"SELECT session_id, host, session_kind FROM {table} ORDER BY id").fetchall()
    finally:
        con.close()


def _rd():
    return cost.log_routing_decision(
        prompt="p", task_type="code", profile="balanced", classifier_type="heuristic",
        classifier_model=None, classifier_confidence=0.9, classifier_latency_ms=1.0,
        complexity="simple", recommended_model="m", base_model="m", was_downshifted=False,
        budget_pct_used=0.0, quality_mode="balanced", final_model="m", final_provider="ollama",
        success=True, input_tokens=1, output_tokens=1, cost_usd=0.0, latency_ms=1.0,
        reason_code=cost.REASON_ROUTER_CHAIN, session_id=None)


def _log_both():
    resp = LLMResponse(content="x", model="m", input_tokens=7, output_tokens=3, cost_usd=0.0,
                       latency_ms=1.0, provider="ollama")
    return cost.log_usage(resp, TaskType.CODE, RoutingProfile.BALANCED)


def _call(client, tool_name="t"):
    async def tool() -> str:
        await _log_both()
        await _rd()
        return "ok"

    server = ci.IdentityMCPServer("probe")
    server.tool(name=tool_name)(tool)
    asyncio.run(server.call_tool(tool_name, {}, _ctx(client)))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for v in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "LLM_ROUTER_SESSION_KIND",
              "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(v, raising=False)


def test_codex_client_rows_carry_host_and_harness_session_and_kind(temp_db, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_SESSION_KIND", "harness")
    _call("codex-mcp-client")
    for table in ("usage", "routing_decisions"):
        [(sid, host, kind)] = _rows(temp_db, table)
        assert host == "codex" and kind == "harness"
        assert sid.startswith("mcp:codex:") and not ci.is_unknown_session(sid)


def test_unknown_client_is_kept_and_gets_a_kind(temp_db):
    _call("Brand New Agent")
    [(sid, host, kind)] = _rows(temp_db, "usage")
    assert host == "mcp:brand-new-agent" and kind == "organic" and sid.startswith("mcp:brand-new-agent:")


@pytest.mark.parametrize("client,host", [
    ("codex-mcp-client", "codex"), ("opencode", "opencode"), ("Brand New Agent", "mcp:brand-new-agent"),
])
def test_every_non_claude_client_gets_a_session_kind_in_both_ledgers(temp_db, client, host):
    """The host id is normalised (clientInfo.name -> canonical host) before the kind lookup,
    so no non-Claude row has a NULL session_kind, with or without a host-written tag."""
    _call(client)
    for table in ("usage", "routing_decisions"):
        [(sid, h, kind)] = _rows(temp_db, table)
        assert h == host and kind in {"organic", "research", "harness", "headless"}, (table, kind)


def test_process_session_kind_env_applies_to_claude_code_rows_too(temp_db, monkeypatch):
    """LLM_ROUTER_SESSION_KIND is process-wide: a Claude Code session the hook tagged
    organic is still stamped with the forced kind on every row this process writes."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-aaaa-bbbb-cccc-222222222222")
    monkeypatch.setenv("LLM_ROUTER_SESSION_KIND", "research")
    _call("claude-code")
    assert _rows(temp_db, "usage") == [("11111111-aaaa-bbbb-cccc-222222222222", "claude_code", "research")]


def test_no_clientinfo_stays_unknown_mcp_with_no_host(temp_db):
    _call(None)
    assert _rows(temp_db, "usage") == [("unknown:mcp", None, None)]


def test_claude_code_client_keeps_its_env_session(temp_db, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-aaaa-bbbb-cccc-222222222222")
    _call("claude-code")
    assert _rows(temp_db, "usage") == [("11111111-aaaa-bbbb-cccc-222222222222", "claude_code", None)]


def test_call_session_id_stays_claude_only(monkeypatch):
    """claude_resume / the semantic cache read call_session_id: it must never be a host id."""
    seen = []

    async def tool() -> str:
        seen.append((ci.call_session_id(), ci.ledger_call_session_id()))
        return "ok"

    server = ci.IdentityMCPServer("probe")
    server.tool(name="t")(tool)
    asyncio.run(server.call_tool("t", {}, _ctx("opencode")))
    assert seen[0][0] is None and seen[0][1].startswith("mcp:opencode:")


# ── migration on an old-schema DB ───────────────────────────────────────────

def test_old_schema_db_is_migrated_additively_and_idempotently(temp_db, monkeypatch):
    path = Path(os.environ["LLM_ROUTER_DB_PATH"])
    con = sqlite3.connect(str(path))
    con.execute(cost.CREATE_TABLE)  # the base tables: every later column arrives by ALTER
    con.execute(cost.CREATE_ROUTING_DECISIONS_TABLE)
    assert "host" not in {r[1] for r in con.execute("PRAGMA table_info(usage)")}
    con.execute("INSERT INTO usage (model, provider, task_type, profile, input_tokens, output_tokens, cost_usd, "
                "latency_ms) VALUES ('old', 'ollama', 'code', 'balanced', 1, 1, 0.0, 1.0)")
    con.execute("INSERT INTO routing_decisions (prompt_hash, task_type, profile, classifier_type, complexity, "
                "recommended_model, base_model, final_model, final_provider) "
                "VALUES ('old', 'code', 'balanced', 'h', 'simple', 'm', 'm', 'm', 'ollama')")
    con.commit()
    con.close()

    async def migrate_twice():
        for _ in range(2):
            await (await cost._get_db()).close()

    asyncio.run(migrate_twice())
    con = sqlite3.connect(str(path))
    try:
        for table in ("usage", "routing_decisions"):
            cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            assert {"host", "session_kind"} <= cols
        assert con.execute("SELECT model, host, session_kind FROM usage").fetchall() == [("old", None, None)]
        assert con.execute("SELECT prompt_hash, host FROM routing_decisions").fetchall() == [("old", None)]
    finally:
        con.close()
    _call("opencode")  # and the migrated DB takes new rows
    assert _rows(path, "usage")[-1][1] == "opencode"


# ── a real MCP stdio subprocess ─────────────────────────────────────────────

_LAUNCHER = '''
from llm_router import server, cost
from llm_router.types import LLMResponse, RoutingProfile, TaskType

@server.mcp.tool()
async def attribution_probe() -> str:
    resp = LLMResponse(content="x", model="m", input_tokens=7, output_tokens=3, cost_usd=0.0,
                       latency_ms=1.0, provider="ollama")
    await cost.log_usage(resp, TaskType.CODE, RoutingProfile.BALANCED)
    return "ok"

server.mcp.run()
'''


def _tag_file(session_id: str, kind: str) -> Path:
    """Write a tag file in this test's state dir, the way ``session_kind.tag_session``
    writes one (host hook or SessionStart): valid JSON ``session_kind_<id>.json``.
    ``tag_session`` needs no cwd here: the override file (absent) never wins, so it
    takes the organic branch and returns the kind it wrote."""
    from llm_router import session_kind as sk

    written = sk.tag_session(session_id, "/w")
    assert written == kind
    return sk._tag_path(session_id)


def test_host_hook_tag_on_the_raw_session_id_is_found(temp_db, monkeypatch):  # noqa: F811
    """Codex's hook tags its raw session id; the row is stamped mcp:codex:<id>."""
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-77")
    tag = _tag_file("thread-77", "organic")
    assert tag.is_file()
    from llm_router import session_kind as _sk
    assert _sk.tag_kind_of("thread-77") == "organic"  # the tag a hook wrote
    _call("codex-mcp-client")
    assert _rows(temp_db, "usage") == [("mcp:codex:thread-77", "codex", "organic")]


def _stdio_row(tmp_path, client_name, extra_env):
    from mcp import ClientSession, types
    from mcp.client.stdio import StdioServerParameters, stdio_client

    script = tmp_path / "launcher" / "probe_server.py"
    script.parent.mkdir()
    script.write_text(_LAUNCHER)
    state = tmp_path / "state"
    state.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")
           and not k.startswith(("CLAUDE", "CODEX", "LLM_ROUTER"))}
    env.update(HOME=str(tmp_path), LLM_ROUTER_HOME=str(state), LLM_ROUTER_DB_PATH=str(state / "usage.db"),
               LLM_ROUTER_ALLOW_STUBS="1", **extra_env)

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-I", "-c", "import runpy,sys; "
                                       "sys.path.insert(0, %r); runpy.run_path(%r, run_name='__main__')"
                                       % (str(Path(__file__).resolve().parents[1] / "src"), str(script))],
                                       env=env, cwd=str(tmp_path))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write,
                                     client_info=types.Implementation(name=client_name, version="1")) as s:
                await s.initialize()
                res = await s.call_tool("attribution_probe", {})
                assert not res.is_error, res

    asyncio.run(asyncio.wait_for(run(), timeout=60))
    return _rows(state / "usage.db", "usage")


def test_stdio_initialize_clientinfo_codex_is_stamped_on_the_row(tmp_path):
    rows = _stdio_row(tmp_path, "codex-mcp-client",
                      {"LLM_ROUTER_SESSION_KIND": "harness", "CODEX_THREAD_ID": "thread-42"})
    assert rows == [("mcp:codex:thread-42", "codex", "harness")]


def test_stdio_unknown_client_gets_a_per_process_id_not_unknown_mcp(tmp_path):
    [(sid, host, kind)] = _stdio_row(tmp_path, "Some New Host", {})
    assert host == "mcp:some-new-host" and kind in {"organic", "research", "harness", "headless"}
    assert sid.startswith("mcp:some-new-host:") and sid != "unknown:mcp"


# ── hook copies: install refreshes, doctor only reports ─────────────────────

def _stale_codex_hook(home: Path) -> Path:
    d = home / "hooks"
    d.mkdir(exist_ok=True)
    f = d / "codex-auto-route.py"
    f.write_text("# stale Oct-17 copy\n")
    return f


def test_find_drifted_is_read_only(sandbox):  # noqa: F811
    home, _calls = sandbox
    stale = _stale_codex_hook(home)
    before = sorted(p.name for p in home.rglob("*"))
    assert [d for d, _s in hook_drift.find_drifted()] == [stale]
    assert stale.read_text() == "# stale Oct-17 copy\n"
    assert sorted(p.name for p in home.rglob("*")) == before  # nothing written, no backup


def test_install_refreshes_a_drifted_hook_copy_and_backs_it_up(sandbox, capsys):  # noqa: F811
    from llm_router.commands import install

    home, _calls = sandbox
    (home / ".codex").mkdir()
    stale = _stale_codex_hook(home)
    untouched = home / "hooks" / "my-own-script.py"
    untouched.write_text("# user file with no packaged counterpart\n")

    install.run_full(interactive=False)

    src = Path(hook_drift.__file__).parent / "hooks" / "auto-route.py"
    assert stale.read_bytes() == src.read_bytes()
    assert Path(str(stale) + ".bak").read_text() == "# stale Oct-17 copy\n"
    assert untouched.read_text().startswith("# user file")
    assert "Refreshed drifted hook" in capsys.readouterr().out
    assert hook_drift.find_drifted() == []


def test_a_newer_installed_hook_is_never_downgraded(sandbox, monkeypatch):  # noqa: F811
    """install_hooks never downgrades (src_v < dst_v); find_drifted must agree, or
    doctor reports drift and install overwrites the newer copy with the packaged one."""
    from llm_router import install_hooks

    home, _calls = sandbox
    home.mkdir(parents=True, exist_ok=True)
    body = (install_hooks._HOOKS_SRC / "session-start.py").read_text(encoding="utf-8")
    bumped = re.sub(r"^# llm_router-hook-version: (\d+)", lambda m: "# llm_router-hook-version: %d" % (int(m.group(1)) + 1),
                    body, count=1, flags=re.M)
    assert bumped != body
    hooks = home / ".claude" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    dst = hooks / "session-start.py"
    dst.write_text(bumped, encoding="utf-8")
    monkeypatch.setattr(install_hooks, "_state_dir", lambda: home)

    assert hook_drift.find_drifted() == []
    before = dst.read_bytes()
    assert hook_drift.refresh_drifted() == []
    assert dst.read_bytes() == before


def test_a_hook_copy_that_cannot_be_backed_up_is_left_alone(sandbox, monkeypatch):  # noqa: F811
    from llm_router import install_hooks

    home, _calls = sandbox
    stale = _stale_codex_hook(home)
    monkeypatch.setattr(install_hooks, "_backup_before_overwrite", lambda dst: None)
    [msg] = hook_drift.refresh_drifted()
    assert "alone" in msg and stale.read_text() == "# stale Oct-17 copy\n"


def test_install_prints_the_backup_path_of_a_replaced_hand_edit(sandbox, capsys):  # noqa: F811
    from llm_router.commands import install

    home, _calls = sandbox
    (home / ".codex").mkdir()
    stale = _stale_codex_hook(home)
    install.run_full(interactive=False)
    out = capsys.readouterr().out
    assert "Refreshed drifted hook" in out
    assert Path(str(stale) + ".bak").is_file()
    assert re.search(r"old copy: \S+codex-auto-route\.py\.bak", out)


