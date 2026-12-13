"""UX-POLISH-1: MCP / doc polish (UX audit 2026-12-09: UX-19, 25, 34-38, 42, 44, 45 + carried items).

Every test runs a real code path with its data stubbed (no network, no Ollama, no real HOME).
"""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "llm_router"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _run(coro):
    return asyncio.run(coro)


def _cols(text: str) -> int:
    """Terminal columns of ``text`` (escapes stripped, wide characters count 2)."""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in ANSI.sub("", text))


# ── UX-19: the status line is ONE row of at most 120 columns ───────────────────────────────────

SID = "ux19-session"


def _shell(tmp_path: Path, **kv) -> str:
    home = tmp_path / "home"
    (home / ".llm-router").mkdir(parents=True, exist_ok=True)
    (home / ".llm-router" / ".statusline_python").write_text(sys.executable + "\n")
    fields = {"v": "1", "written": str(int(time.time())), "health": "ok", **kv}
    (home / ".llm-router" / f"statusline_seg_{SID}.kv").write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
    stdin = json.dumps({"session_id": SID, "cwd": str(tmp_path / "a-fairly-long-project-directory-name"),
                        "model": {"id": "claude-opus-5"}})
    r = subprocess.run(
        ["/bin/bash", str(SRC / "hooks" / "statusline-command.sh")], input=stdin, capture_output=True, text=True,
        timeout=60, env={"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "NO_COLOR": "1",
                         "LLM_ROUTER_ENFORCE": "smart"})
    assert r.returncode == 0, r.stderr
    return r.stdout


BUSY = dict(usage="ok", session_pct="37", weekly_pct="12", reset="2h14m", ctx_human="84k", ctx_pct="42",
            money="up to $43.47 (upper bound)", money_n="120", money_win="today", money_unit="steps",
            helper_n="9", mix_local="40", mix_sub="3", mix_paid="1", mix_claude="2", mix_other="1",
            mix_n="44", mix_win="session", mix_cover="6900", last="ollama/qwen3-coder:30b-a3b-instruct",
            last_tok="4.1k tok")


def test_the_status_line_is_one_row_that_fits_120_columns(tmp_path):
    out = _shell(tmp_path, snap_line="router: m (r) | " + "x" * 300, snap_at=str(int(time.time())),
                 route_line="routed 5% (n/N calls, session)", **BUSY)
    rows = out.strip().splitlines()
    assert len(rows) == 1, out                                   # the snapshot and routing rows are gone
    assert _cols(rows[0]) <= 120, (_cols(rows[0]), rows[0])
    assert "router:" not in out and "routed 5%" not in out
    assert "37%" in rows[0] and "up to $43.47 (upper bound)" in rows[0]   # the quota and the bound survive, with its noun
    assert rows[0].rstrip().endswith("more: llm-router status") or "more: llm-router status" in rows[0]
    assert "more: llm-router status" in rows[0], rows[0]         # what was cut names where it went


def test_a_row_that_already_fits_is_not_cut(tmp_path):
    out = _shell(tmp_path, usage="ok", session_pct="5", weekly_pct="2", last="m")
    assert "more: llm-router status" not in out and len(out.strip().splitlines()) == 1


def test_a_stale_marker_is_a_word_not_a_bare_degree_sign(tmp_path):
    out = _shell(tmp_path, usage="ok", session_pct="37", weekly_pct="12", last="m", usage_stale="1", last_stale="1")
    assert "°" not in out and out.count("(stale)") == 2, out
    sh = (SRC / "hooks" / "statusline-command.sh").read_text(encoding="utf-8")
    assert "°" not in "".join(ln for ln in sh.splitlines(True) if not ln.lstrip().startswith("#"))


def _panel_home(tmp_path, monkeypatch, *, age_s=10.0, routing=True):
    from llm_router import statusline_snapshot as snap

    home = tmp_path / "router"
    home.mkdir()
    monkeypatch.setenv("LLM_ROUTER_HOME", str(home))
    (home / "session_id.txt").write_text("sess-1\n")
    path = snap.snapshot_path("claude_code", "sess-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"v": snap.SCHEMA, "written_at": time.time() - age_s, "host": "claude_code", "session_id": "sess-1",
            "line": "router: m (policy) | offload 50% (n=4 actions, session) | Claude 5h 37% (n=1 poll, age 1m, 5h) "
                    "/ Codex 3/15 delegations (5h) | quality 80% (n=10 verdicts, 7d) | saved n/a (x)"}
    if routing:
        data["routing_line"] = "routed 12% (n/N calls, session) · local accepted 90% (a/b attempts, session)"
    path.write_text(json.dumps(data))
    return home


def test_status_carries_the_second_and_third_row_as_a_session_panel(tmp_path, monkeypatch):
    _panel_home(tmp_path, monkeypatch)
    from llm_router.ui.status_premium import PremiumStatusCommand

    text = str(PremiumStatusCommand().render_session())
    lines = [ln.strip() for ln in text.splitlines()]
    assert lines[0] == "This session"
    assert any(ln.startswith("router: m (policy)") for ln in lines)
    assert any(ln.startswith("offload 50%") for ln in lines) and any(ln.startswith("quality 80%") for ln in lines)
    assert any(ln.startswith("routed 12%") for ln in lines)
    assert max(len(ln) for ln in lines) < 120          # one field per line, not a 343-column row


def test_status_session_panel_is_absent_without_a_fresh_snapshot(tmp_path, monkeypatch):
    from llm_router import statusline_snapshot as snap
    from llm_router.ui.status_premium import PremiumStatusCommand

    _panel_home(tmp_path, monkeypatch, age_s=snap.STALE_S + 60)
    assert str(PremiumStatusCommand().render_session()) == ""      # stale: no panel, never a stale figure
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "empty"))
    assert str(PremiumStatusCommand().render_session()) == ""      # no session at all


# ── UX-25: one line, then the cause, then the remedy that names the health view ──────────────────

LEAK = ("All models failed for code/moderate. Last error: BadRequestError (failure 2 below).\n"
        "Chain failures:\n"
        "  1. ollama/a: RuntimeError: memory_budget_exceeded: loading a needs ~9.0 GB (limit 8.0 GB). Not sending the request.\n"
        "  2. openai/gpt-4o: BadRequestError: litellm.BadRequestError: OpenAIException - bad temperature\n"
        "Give Feedback / Get Help: https://github.com/BerriAI/litellm/issues/new\n"
        "LiteLLM.Info: If you need to debug this error, use `litellm._turn_on_debug()'.\n"
        "Provider List: https://docs.litellm.ai/docs/providers\n"
        " Run `llm_router_status()` to see circuit breaker status, or `llm-router doctor` to diagnose all issues.")


def test_an_mcp_error_is_a_headline_a_cause_and_a_remedy():
    from llm_router import mcp_door

    text = mcp_door.error_text(RuntimeError(LEAK), ["ollama/a", "openai/gpt-4o"])
    lines = text.splitlines()
    assert lines[0] == "llm-router error: RuntimeError: All models failed for code/moderate. Last error: BadRequestError (failure 2 below)."
    assert lines[1].startswith("cause: ") and "Chain failures:" in lines[1]
    assert lines[-2] == "tried: ollama/a, openai/gpt-4o"
    assert lines[-1] == mcp_door.REMEDY and 'llm_router_status(view="health")' in lines[-1]
    assert text.count('llm_router_status') == 1, text            # the router's own remedy sentence is not repeated
    assert text.count("memory_budget_exceeded") == 1, text       # the guard text once


def test_a_provider_libraries_exception_text_never_reaches_the_client():
    from llm_router import mcp_door

    text = mcp_door.error_text(RuntimeError(LEAK), [])
    low = text.lower()
    assert "litellm" not in low and "docs." not in low and "give feedback" not in low, text
    assert "the provider rejected the request" in text, text


@pytest.mark.parametrize("raw,cause", [
    ("litellm.AuthenticationError: bad key\nProvider List: https://docs.litellm.ai/docs/providers", "the provider rejected the API key"),
    ("litellm.RateLimitError: slow down", "the provider rate-limited the call"),
    ("litellm.ContextWindowExceededError: too long", "the prompt is larger than the model's context window"),
    ("litellm.APIConnectionError: refused", "the provider could not be reached"),
    ("litellm.SomethingNewError: ???", "the provider returned an error"),
])
def test_each_provider_failure_maps_to_a_short_cause(raw, cause):
    from llm_router import mcp_door

    out = mcp_door.error_text(ValueError(raw), [])
    assert cause in out and "litellm" not in out.lower(), out


def test_a_plain_message_keeps_its_first_line_and_a_secret_is_still_scrubbed():
    from llm_router import mcp_door

    out = mcp_door.error_text(ValueError("provider rejected key AKIAIOSFODNN7EXAMPLE for this call"), [])
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert out.splitlines()[0] == "llm-router error: ValueError: provider rejected key [REDACTED-AWS_KEY_ID] for this call"


def test_the_router_prints_the_last_error_once(monkeypatch, temp_db):
    """The chain's last row IS the last error; "Last error:" used to repeat it whole."""
    from unittest.mock import AsyncMock, patch

    from llm_router.router import route_and_call
    from llm_router.types import RoutingProfile, TaskType

    guard = "memory_budget_exceeded: loading ollama/big needs ~9.0 GB (limit 8.0 GB). Not sending the request."

    async def boom(model, messages, **kw):
        raise RuntimeError(guard)

    with patch("llm_router.router._build_and_filter_chain", new_callable=AsyncMock, return_value=["ollama/big"]), \
            patch("llm_router.router.providers.call_llm", new_callable=AsyncMock, side_effect=boom):
        with pytest.raises(RuntimeError) as ei:
            _run(route_and_call(TaskType.QUERY, "hello", profile=RoutingProfile.BUDGET))
    msg = str(ei.value)
    assert msg.startswith("All models failed for query/budget. Last error: "), msg
    assert msg.count("memory_budget_exceeded") == 1, msg
    assert 'llm_router_status(view="health")' in msg, msg            # the remedy names the health view


def test_the_health_remedy_resolves_to_the_health_view_in_every_form():
    from llm_router.tool_surface import route_call

    assert route_call("llm_health") == 'llm_router_status(view="health")'
    assert route_call("llm_usage") == 'llm_router_status(view="usage")'
    assert route_call("llm_savings") == "llm_router_status()"          # the default view stays the default


# ── UX-34: a search that could not run does not read as "0 results" ────────────────────────────

def _ws():
    from llm_router.tools import web_search as ws

    return ws


@pytest.mark.parametrize("kind,needle", [
    ("connect", "search backend unreachable"),
    ("timeout", "search backend unreachable: no answer within"),
    ("transport", "search backend unreachable: network error"),
    ("http_503", "search backend unreachable: it answered HTTP 503"),
    ("engines_unresponsive", "none of its search engines answered"),
    ("bad_json", "search backend unusable"),
])
def test_web_search_says_the_backend_is_unreachable(kind, needle, monkeypatch):
    from llm_router.search import backend

    monkeypatch.delenv("LLM_ROUTER_SEARXNG_URL", raising=False)

    async def down(q, n, **kw):
        raise backend.SearchError(kind)

    monkeypatch.setattr(backend, "search", down)
    out = _run(_ws().web_search("a secret query", 3))
    assert out.startswith("web_search failed: ") and needle in out, out
    assert "0 results" not in out and "a secret query" not in out
    assert f"kind={kind}" in out


def test_an_unconfigured_backend_names_the_variable_that_configures_it(monkeypatch):
    from llm_router.search import backend

    monkeypatch.delenv("LLM_ROUTER_SEARXNG_URL", raising=False)

    async def down(q, n, **kw):
        raise backend.SearchError("connect")

    monkeypatch.setattr(backend, "search", down)
    out = _run(_ws().web_search("q"))
    assert "no search backend is configured or running" in out and "LLM_ROUTER_SEARXNG_URL" in out, out
    monkeypatch.setenv("LLM_ROUTER_SEARXNG_URL", "http://search.example:8080")
    out = _run(_ws().web_search("q"))
    assert "nothing is listening there at http://search.example:8080" in out, out


def test_a_searxng_whose_engines_all_failed_is_not_zero_results(monkeypatch):
    import httpx

    from llm_router.search import backend

    def handler(request):
        return httpx.Response(200, json={"results": [], "unresponsive_engines": [["duckduckgo", "timeout"]]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await backend.search("q", 3, client=c)

    with pytest.raises(backend.SearchError) as ei:
        _run(go())
    assert ei.value.kind == "engines_unresponsive"


def test_a_backend_that_answered_with_nothing_still_says_zero_results(monkeypatch):
    import httpx

    from llm_router.search import backend

    def handler(request):
        return httpx.Response(200, json={"results": [], "unresponsive_engines": []})

    real = backend.search

    async def stub(q, n, **kw):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await real(q, n, client=c)

    monkeypatch.setattr(backend, "search", stub)
    assert _run(_ws().web_search("q")) == "0 results"


# ── UX-35: one true tool count, checked against the registry ───────────────────────────────────

_OPT_IN_ENV = ("LLM_ROUTER_FS_TOOLS", "LLM_ROUTER_AGORAGENTIC", "LLM_ROUTER_WEB_SEARCH",
               "LLM_ROUTER_TEAM_ENDPOINT", "LLM_ROUTER_WEBHOOK_URL")


def _server_tools(monkeypatch, slim: str, **env) -> set[str]:
    """Registered tool names of a freshly built server, with every opt-in group off unless ``env`` says so."""
    for name in _OPT_IN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_TEXT_JOBS", "0")
    # default auto would list llm_whole_task on a machine with a connected Codex: the counts must not depend on that
    monkeypatch.setenv("LLM_ROUTER_WHOLE_TASK", "off")
    monkeypatch.delenv("LLM_ROUTER_CODEX_WHOLE_TASK", raising=False)
    monkeypatch.setenv("LLM_ROUTER_SLIM", slim)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("llm_router.config._config", None)
    import llm_router.server as server

    server = importlib.reload(server)
    return {t.name for t in _run(server.mcp.list_tools())}


def test_the_stated_tool_counts_are_the_registered_counts(monkeypatch):
    from llm_router.tool_surface import CONSOLIDATED_TOOLS, CORE_TOOLS, ROUTING_TOOLS

    full = _server_tools(monkeypatch, "off")
    default = _server_tools(monkeypatch, "consolidated")
    assert default == set(CONSOLIDATED_TOOLS)
    total = len(full)
    allowed = {total, len(CONSOLIDATED_TOOLS), len(ROUTING_TOOLS), len(CORE_TOOLS)}
    count = re.compile(r"(?<![\d.])\b(\d{1,3})(?: MCP)?[ -]tools?\b|(?<![\d.])\b(\d{1,3}) front-door\b", re.I)
    files = ["README.md", "guide/TOOLS.md", "guide/README.md", "guide/GETTING_STARTED.md", "guide/QUICKSTART_2MIN.md",
            "guide/HOST_SUPPORT_MATRIX.md", "src/llm_router/server.py", "src/llm_router/tool_tiers.py",
            "src/llm_router/tool_surface.py", "src/llm_router/config.py"]
    seen: dict[str, set[int]] = {}
    for rel in files:
        text = (REPO / rel).read_text(encoding="utf-8")
        seen[rel] = {int(a or b) for a, b in count.findall(text)}
        assert seen[rel] <= allowed, f"{rel} states {sorted(seen[rel])}; the registry says {sorted(allowed)}"
    assert total in seen["README.md"] and total in seen["guide/TOOLS.md"] and total in seen["src/llm_router/server.py"]
    assert len(CONSOLIDATED_TOOLS) in seen["README.md"] and (total, len(CONSOLIDATED_TOOLS)) == (68, 12)


def test_the_opt_in_groups_are_what_the_docs_say(monkeypatch):
    base = _server_tools(monkeypatch, "off")
    assert {"web_search", "llm_text_job", "llm_team_push", "llm_digest", "llm_fs_find", "agoragentic_task",
            "llm_whole_task"}.isdisjoint(base)
    assert "llm_whole_task" in _server_tools(monkeypatch, "consolidated", LLM_ROUTER_WHOLE_TASK="on")
    assert "web_search" in _server_tools(monkeypatch, "off", LLM_ROUTER_WEB_SEARCH="on")
    assert "llm_text_job" in _server_tools(monkeypatch, "consolidated", LLM_ROUTER_LOCAL_TEXT_JOBS="1")
    assert "llm_fs_find" in _server_tools(monkeypatch, "off", LLM_ROUTER_FS_TOOLS="1")
    # the README names the groups (it may not name internal env vars: test_env_registry); the tools guide
    # says how to switch each one on
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    for tool in ("web_search", "llm_text_job", "llm_fs_", "agoragentic_", "llm_team_push", "llm_digest",
                 "llm_whole_task"):
        assert tool in readme, tool
    guide = (REPO / "guide" / "TOOLS.md").read_text(encoding="utf-8")
    for name in ("LLM_ROUTER_WEB_SEARCH", "LLM_ROUTER_LOCAL_TEXT_JOBS", "LLM_ROUTER_FS_TOOLS", "LLM_ROUTER_AGORAGENTIC",
                 "LLM_ROUTER_TEAM_ENDPOINT", "LLM_ROUTER_WEBHOOK_URL", "LLM_ROUTER_WHOLE_TASK"):
        assert name in guide, name


# ── UX-36: each edit once; map and why are readable text ──────────────────────────────────────

def test_llm_edit_returns_each_edit_once_without_a_raw_json_copy():
    from llm_router.edit import EditInstruction, format_edit_result

    ins = [EditInstruction(file="src/a.py", old_string="OLD_ONE = 1", new_string="NEW_ONE = 2", description="rename")]
    out = format_edit_result(ins, [], "> header", applied=True, attempts=1)
    assert "Raw JSON" not in out and "```json" not in out and '"old_string"' not in out
    assert out.count("OLD_ONE = 1") == 1 and out.count("NEW_ONE = 2") == 1 and out.count("src/a.py") == 1


def test_the_fence_cannot_be_closed_by_the_code_inside_it():
    from llm_router.edit import EditInstruction, format_edit_result

    body = "x = '''\n```python\nprint(1)\n```\n'''"
    out = format_edit_result([EditInstruction(file="a.py", old_string=body, new_string="y", description="")], [], "h")
    assert "````\n" + body + "\n````" in out


@pytest.fixture
def status_door(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "router"))
    from llm_router.tools.consolidated import llm_router_status

    return lambda view, period="today": _run(llm_router_status(view=view, period=period))


def test_the_why_view_is_text_and_why_json_is_json(status_door, monkeypatch):
    from llm_router import why

    rec = {"door": "mcp", "model": "ollama/x", "tier_reason": "policy", "class": "query", "confidence": 0.9,
           "layer": "heuristic", "quota_state": "ok", "alternatives": None, "trace_id": "T1", "ts": 1.0}
    monkeypatch.setattr(why, "last_decisions", lambda n=5, base=None: ([rec], ["a note"]))
    text = status_door("why", "3")
    assert not text.lstrip().startswith("{") and "mcp | ollama/x" in text and "note: a note" in text
    data = json.loads(status_door("why_json", "3"))
    assert data["decisions"][0]["model"] == "ollama/x" and data["notes"] == ["a note"]
    monkeypatch.setattr(why, "last_decisions", lambda n=5, base=None: ([], []))
    assert status_door("why") == "No routing decisions recorded yet."


def test_the_map_view_is_a_table_and_map_json_is_json(status_door, monkeypatch):
    from llm_router import auto_profile, resource_map as rm

    data = {"policy": "balanced", "generated_at": "2026-12-10T00:00:00Z",
            "resources": [{"resource": "ollama/x", "kind": "local_model", "status": "ok", "plan": None,
                           "quota": {"pressure": None}, "effective_priority": 1, "reason": "free"}]}
    monkeypatch.setattr(rm, "refresh_if_stale", lambda *a, **k: data)
    monkeypatch.setattr(auto_profile, "profile_status_lines", lambda: [])
    text = status_door("map")
    assert not text.lstrip().startswith("{") and "ollama/x" in text and "1 resource(s): 1 local_model" in text
    assert json.loads(status_door("map_json"))["policy"] == "balanced"


# ── UX-37: no ASCII box tables in MCP report text ──────────────────────────────────────────────

def test_the_savings_view_is_a_markdown_table_not_an_ascii_box(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "router"))
    import llm_router.cost as cost
    from llm_router.tools import admin

    async def nothing(*a, **k):
        return None

    async def periods(*a, **k):
        return {"today": {"calls": 3, "actual_usd": 0.0123}, "week": {"calls": 5, "actual_usd": 0.5},
                "month": {"calls": 7, "actual_usd": 1.0}, "all_time": {"calls": 9, "actual_usd": 2.0}}

    monkeypatch.setattr(admin, "import_savings_log", nothing)
    monkeypatch.setattr(admin, "import_routing_quality_ledger", nothing)
    monkeypatch.setattr(cost, "get_savings_by_period", periods)
    monkeypatch.setattr(admin, "_bound_text", lambda w, long=False: "up to $1.23 (upper bound) · today")
    out = _run(admin.llm_savings())
    assert "+---" not in out and not any(ln.startswith("+") for ln in out.splitlines())
    assert not [ln for ln in out.splitlines() if ln.startswith("| ") and "Period" not in ln and "$" not in ln]
    assert "| Period | Calls | Actual spend |" in out and "| Today | 3 | $0.0123 |" in out
    assert "up to $1.23 (upper bound)" in out and "never a measured saving" in out


def test_no_report_tool_builds_a_plus_dash_box():
    src = (SRC / "tools" / "admin.py").read_text(encoding="utf-8")
    assert '"+" + "-" *' not in src and ".center(W" not in src


# ── UX-38: the Desktop rules name only registered tools ────────────────────────────────────────

def test_desktop_rules_name_only_tools_the_default_surface_registers():
    from llm_router.tool_surface import registered_tools

    text = (SRC / "rules" / "desktop-rules.md").read_text(encoding="utf-8")
    names = set(re.findall(r"`(llm[a-z_]*)(?:\(|`)", text))
    assert {"llm", "llm_route", "llm_edit", "llm_router_status"} <= names
    assert names <= set(registered_tools("consolidated")), sorted(names - set(registered_tools("consolidated")))
    assert not {"llm_query", "llm_research", "llm_generate", "llm_analyze", "llm_code", "llm_reason", "llm_auto"} & names


# ── UX-42: push tools only when a channel is configured, and no channel is advertised otherwise ────

def test_push_tools_are_hidden_until_a_channel_is_configured(monkeypatch):
    import llm_router.server as server

    base = _server_tools(monkeypatch, "off")
    assert "llm_team_push" not in base and "llm_digest" not in base
    descriptions = " ".join((t.description or "") for t in _run(server.mcp.list_tools()))
    assert not re.search(r"slack|discord|telegram", descriptions, re.I), "a channel is advertised while none is configured"
    team = _server_tools(monkeypatch, "off", LLM_ROUTER_TEAM_ENDPOINT="https://example.invalid/hook")
    assert {"llm_team_push", "llm_digest"} <= team
    hook = _server_tools(monkeypatch, "off", LLM_ROUTER_WEBHOOK_URL="https://example.invalid/hook")
    assert "llm_digest" in hook and "llm_team_push" not in hook


def test_the_push_tool_descriptions_do_not_name_a_service():
    from llm_router.tools import admin

    for fn in (admin.llm_team_push, admin.llm_digest, admin.llm_team_report):
        assert not re.search(r"slack|discord|telegram", fn.__doc__ or "", re.I), fn.__name__
    # the tool code may still DETECT a channel from a URL elsewhere; no tool text in admin.py names one
    text = (SRC / "tools" / "admin.py").read_text(encoding="utf-8")
    assert not re.search(r"Slack|Discord|Telegram", text), re.findall(r".*(?:Slack|Discord|Telegram).*", text)


# ── UX-44: discover prints a human time; each count says what it counts ────────────────────────

def test_discover_prints_a_local_time_and_an_age_not_a_raw_epoch(monkeypatch, capsys):
    from llm_router import discovery_rescan, model_discovery, seats
    from llm_router.commands import discover

    epoch = time.time() - 12 * 60
    monkeypatch.setattr(model_discovery, "_read_cache", lambda: (["ollama/a", "ollama/b"], 5.0))
    monkeypatch.setattr(discovery_rescan, "key_names_present", lambda: ["OPENROUTER_API_KEY"])
    monkeypatch.setattr(discovery_rescan, "_read_state", lambda: {"checked_at": epoch})
    monkeypatch.setattr(seats, "load_seats", lambda: None)
    assert discover.cmd_discover([]) == 0
    out = capsys.readouterr().out
    assert "Last checked: " in out and "(12 min ago)" in out and str(int(epoch)) not in out
    assert re.search(r"Last checked: \d{4}-\d{2}-\d{2} \d{2}:\d{2} \(12 min ago\)", out), out
    assert "Local models cached (2): ollama/a, ollama/b" in out


@pytest.mark.parametrize("secs,text", [(10, "just now"), (600, "10 min ago"), (7200, "2 h ago"), (5 * 86400, "5 days ago")])
def test_the_age_reads_in_the_unit_a_person_uses(secs, text):
    from llm_router.commands.discover import _checked_text

    assert _checked_text(1_000_000.0, now=1_000_000.0 + secs).endswith(f"({text})")
    assert _checked_text(None) == "unknown" and _checked_text(float("nan")) == "unknown"


def test_inventory_and_map_say_what_they_count():
    from llm_router import resource_map as rm
    from llm_router.resolver import inventory as inv_mod
    from llm_router.resolver.types import Inventory

    assert "0 model(s) present across every source" in inv_mod.render_table(Inventory(generated_at=0.0))
    table = rm.render_table({"policy": "p", "generated_at": "t", "resources": [
        {"resource": "a", "kind": "seat", "status": "ok", "plan": None, "quota": {}, "effective_priority": 1, "reason": "r"},
        {"resource": "b", "kind": "local_model", "status": "ok", "plan": None, "quota": {}, "effective_priority": 2, "reason": "r"},
        {"resource": "c", "kind": "local_model", "status": "ok", "plan": None, "quota": {}, "effective_priority": 3, "reason": "r"}]})
    assert "3 resource(s): 2 local_model, 1 seat" in table


# ── UX-45: update, run-hook and "did you mean" ─────────────────────────────────────────────────

@pytest.mark.parametrize("prefix,method,cmd", [
    ("/home/u/.local/share/uv/tools/llm-routing", "uv", "uv tool upgrade llm-routing"),
    ("/Users/u/Library/Application Support/uv/tools/llm-routing", "uv", "uv tool upgrade llm-routing"),
    ("/home/u/.local/pipx/venvs/llm-routing", "pipx", "pipx upgrade llm-routing"),
    ("/home/u/proj/.venv", "pip", "pip install --upgrade llm-routing"),
])
def test_update_suggests_the_command_that_matches_the_install(prefix, method, cmd):
    from llm_router.commands import update

    assert update.install_method(prefix) == method and update.upgrade_command(method) == cmd


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b'{"info": {"version": "9.9.9"}}'


@pytest.mark.parametrize("method,cmd", [("uv", "uv tool upgrade llm-routing"), ("pipx", "pipx upgrade llm-routing"),
                                        ("pip", "pip install --upgrade llm-routing")])
def test_update_prints_the_matching_upgrade_command(monkeypatch, capsys, method, cmd):
    import urllib.request

    from llm_router import install_hooks
    from llm_router.commands import update

    monkeypatch.setattr(install_hooks, "install", lambda force=True: [])      # no hook files are written
    monkeypatch.setattr(update, "install_method", lambda prefix=None: method)
    monkeypatch.setattr(update.importlib.metadata, "version", lambda name: "1.0.0")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp())    # no network
    update._run_update()
    out = capsys.readouterr().out
    assert f"Run: {cmd}" in out, out
    if method != "pip":
        assert "pip install" not in out


def _dispatched_names() -> set[str]:
    src = (SRC / "cli.py").read_text(encoding="utf-8")
    return set(re.findall(r'args\[0\] == "([a-z][a-z0-9-]*)"', src))


def test_every_dispatched_command_is_in_did_you_mean():
    from llm_router import cli

    names = _dispatched_names()
    assert len(names) > 60, "the scan found nothing to check"
    assert names <= set(cli._KNOWN_SUBCOMMANDS), sorted(names - set(cli._KNOWN_SUBCOMMANDS))
    import difflib

    for typo, want in (("inventroy", "inventory"), ("discoevr", "discover"), ("calibrte", "calibrate"),
                       ("eligibilty", "eligibility"), ("resolv", "resolve"), ("fwdprox", "fwdproxy")):
        assert difflib.get_close_matches(typo, cli._KNOWN_SUBCOMMANDS, n=1) == [want], typo


def test_run_hook_help_says_path_because_it_takes_a_path():
    cli_text = (SRC / "cli.py").read_text(encoding="utf-8")
    help_text = (SRC / "cli_help.py").read_text(encoding="utf-8")
    assert "run-hook <name>" not in cli_text and "by name" not in help_text.split('"run-hook"', 1)[1][:120]
    assert "run-hook <path>" in cli_text and "by path" in help_text.split('"run-hook"', 1)[1][:120]
    r = subprocess.run([sys.executable, "-c", "import sys; from llm_router.cli import main; sys.argv=['llm-router','run-hook']; main()"],
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LITELLM_MODE": "PROD"})
    assert r.returncode == 2 and "expected a hook path" in r.stderr, (r.returncode, r.stderr[-300:])


# ── carried: no savings dollars in test-delta or the Gemini hook ───────────────────────────────

def test_test_delta_markdown_prints_no_savings_figure(tmp_path):
    from llm_router import test_delta as td

    zero = td.TableDelta(added_rows=2, added_cost_usd=0.5, added_input_tokens=1_000_000, added_output_tokens=1_000_000,
                         by_tier_added={"simple": 2}, by_model_added={})
    report = td.DeltaReport("a", "b", 60.0, routing=zero, claude=zero, usage=zero)
    assert report.savings_usd_vs_opus > 0                      # the raw field stays for --json
    md = td.render_markdown(report)
    assert "Realised" not in md and "would have cost" not in md and "%)" not in md.split("## Savings")[1].split("##")[0]
    assert "llm-router savings" in md and "$19" not in md and "$24" not in md


def _load_gemini_hook():
    spec = importlib.util.spec_from_file_location("gemini_cli_session_end", SRC / "hooks" / "gemini-cli-session-end.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_gemini_session_end_panel_prints_the_upper_bound_not_a_percentage():
    mod = _load_gemini_hook()
    panel = mod.format_savings_panel({"session_usd": 0.1, "daily_usd": 0.2,
                                      "bound": "up to $1.50 (upper bound) · today"})
    plain = ANSI.sub("", panel)
    assert "Savings: up to $1.50 (upper bound) · today" in plain
    assert "Daily Savings" not in plain and "% free" not in plain
    assert "no upper bound yet" in ANSI.sub("", mod.format_savings_panel({"session_usd": 0, "daily_usd": 0, "bound": ""}))


# ── carried: the stale llm_dashboard mapping is gone (the module is NOT dead: server.py registers its tool) ──

def test_the_stale_llm_dashboard_mapping_is_gone_and_the_live_dashboard_tool_is_named_right():
    from llm_router.tool_surface import DEPRECATED_TOOLS

    assert "llm_dashboard" not in DEPRECATED_TOOLS
    assert (SRC / "tool_surface.py").read_bytes() == (REPO / "hooks" / "llm_router_tool_surface.py").read_bytes()
    # tools/dashboard.py is imported and registered by server.py (llm_savings_dashboard): its docstring said llm_dashboard
    doc = (SRC / "tools" / "dashboard.py").read_text(encoding="utf-8").split('"""')[1]
    assert "`llm_savings_dashboard`" in doc and "`llm_dashboard`" not in doc
    assert "dashboard.register(mcp, _gate)" in (SRC / "server.py").read_text(encoding="utf-8")


# ── carried: the docs say the dashboard is in the terminal ─────────────────────────────────────

@pytest.mark.parametrize("rel", ["guide/QUICKSTART_2MIN.md", "guide/GETTING_STARTED.md", "guide/HOST_SUPPORT_MATRIX.md",
                                 "guide/ARCHITECTURE.md", "README.md"])
def test_no_guide_describes_a_browser_dashboard(rel):
    text = (REPO / rel).read_text(encoding="utf-8")
    assert not re.search(r"localhost:73(37|38)|web dashboard|browser dashboard|test_dashboard_auth|\| Browser \|", text, re.I), rel
    if rel != "README.md":
        assert "Terminal dashboard" in text or "terminal dashboard" in text or rel.endswith("ARCHITECTURE.md")


def test_the_removal_notes_are_accurate():
    # The fragment is folded into CHANGELOG.md (and deleted) at release time, so read
    # whichever holds the note.
    frag = REPO / "changelog.d" / "UX-TUI-1.removed.md"
    removed = (frag if frag.exists() else REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "route_server" in removed and "7338" in removed and "unchanged" in removed
    nopopup = (REPO / "docs" / "bugs" / "UX-NOPOPUP-1.md").read_text(encoding="utf-8")
    assert "UX-TUI-1" in nopopup and "removed the web dashboard" in nopopup
