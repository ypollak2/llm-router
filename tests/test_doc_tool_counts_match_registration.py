"""The tool counts the docs state are the counts the server registers.

Audit 2026-09-24 (06_mcp_hosts.md MCP-01, 12_docs_claims.md DOC-01/02): docs said
60 tools and 11 front-door tools in seven places, a docstring said 41; the
server registered 70, and the default consolidated surface had 12 (the
twelfth was llm_local_task, the one that can write). Measured, not recalled.
"""
from __future__ import annotations

import asyncio
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = ["README.md", "guide/TOOLS.md", "guide/GETTING_STARTED.md", "guide/README.md",
        "guide/QUICKSTART_2MIN.md", "guide/HOST_SUPPORT_MATRIX.md"]


#: Opt-in groups (UX-35): registered only when switched on. Off for every doc-count check, so the
#: stated totals are the totals of a default server plus these.
OPT_IN_ENV = ("LLM_ROUTER_WEB_SEARCH", "LLM_ROUTER_LOCAL_TEXT_JOBS", "LLM_ROUTER_FS_TOOLS",
              "LLM_ROUTER_AGORAGENTIC", "LLM_ROUTER_TEAM_ENDPOINT", "LLM_ROUTER_WEBHOOK_URL")


def _registered(monkeypatch, slim, **env):
    for name in OPT_IN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_TEXT_JOBS", "0")
    monkeypatch.setenv("LLM_ROUTER_SLIM", slim)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("llm_router.config._config", None)
    import importlib
    import llm_router.server as server
    server = importlib.reload(server)
    return len(asyncio.run(server.mcp.list_tools()))


@pytest.mark.parametrize("slim,env,extra", [
    ("off", {"LLM_ROUTER_WEB_SEARCH": "on"}, 1),
    ("off", {"LLM_ROUTER_FS_TOOLS": "1"}, None),            # a group: more than one tool
    ("off", {"LLM_ROUTER_TEAM_ENDPOINT": "https://hooks.example/a"}, 2),   # llm_team_push + llm_digest
    ("off", {"LLM_ROUTER_WEBHOOK_URL": "https://hooks.example/a"}, 1),     # llm_digest only
    ("consolidated", {"LLM_ROUTER_WEB_SEARCH": "on"}, 1),
])
def test_each_opt_in_switch_adds_its_tools_to_the_counted_surface(monkeypatch, slim, env, extra):
    """UX-35: the stated totals count a server with every opt-in off; a switch must add tools, so the
    docs' 'a few more when switched on' sentence is true."""
    base = _registered(monkeypatch, slim)
    got = _registered(monkeypatch, slim, **env)
    assert got > base, (slim, env)
    if extra is not None:
        assert got == base + extra, (slim, env, base, got)


def test_premise_the_counts_are_what_we_think(monkeypatch):
    from llm_router.tool_tiers import CONSOLIDATED_TOOLS
    assert _registered(monkeypatch, "off") > len(CONSOLIDATED_TOOLS) > 0


@pytest.mark.parametrize("doc", DOCS)
def test_stated_totals_match_registration(monkeypatch, doc):
    total = _registered(monkeypatch, "off")
    text = (REPO / doc).read_text(encoding="utf-8")
    stated = {int(n) for n in re.findall(r"\b(\d{2,3}) (?:MCP )?tools\b", text)}
    assert stated <= {total}, f"{doc} states {sorted(stated)} tools; the server registers {total}"
    if doc == "README.md":
        assert total in stated, "the README states no total for the counted surface"


@pytest.mark.parametrize("doc", DOCS)
def test_stated_front_door_count_matches(doc):
    from llm_router.tool_tiers import CONSOLIDATED_TOOLS
    text = (REPO / doc).read_text(encoding="utf-8")
    stated = {int(n) for n in re.findall(r"\b(\d{1,2})\s+front-door\b", text)}
    assert stated <= {len(CONSOLIDATED_TOOLS)}, (doc, sorted(stated), len(CONSOLIDATED_TOOLS))
