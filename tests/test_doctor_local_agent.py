"""`llm-router doctor` local-agent rows: tools capability and reachability AT the configured endpoint, num_ctx vs
the typical sub-agent first call, the kill switch, and the effective exempt / skip settings.

Fake Ollama servers on port 0 and a temp LLM_ROUTER_HOME; no live port is touched.
"""
from __future__ import annotations

import pytest

from llm_router.commands import doctor
from llm_router.proxy import local_mode
from tests.test_local_endpoint_probe import MODEL, NO_TOOLS, TOOLS, FakeOllama  # noqa: F401  (fixture ``servers``)
from tests.test_local_endpoint_probe import servers  # noqa: F401


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("LLM_ROUTER_LOCAL_MODEL", "LLM_ROUTER_LOCAL_MODEL_URL", "LLM_ROUTER_OLLAMA_URL", "OLLAMA_BASE_URL",
              "LLM_ROUTER_LOCAL_EXEMPT", "LLM_ROUTER_LOCAL_SKIP_MODELS", "LLM_ROUTER_WINDOW_STEP",
              "LLM_ROUTER_PROXY_LOCAL_AGENT_MODE"):
        monkeypatch.delenv(k, raising=False)
    from llm_router import local_profile
    monkeypatch.setattr(local_profile, "effective", lambda *a, **k: None)   # env-only: no machine profile


def rows(**kw):
    return {name: (level, detail) for level, name, detail in doctor._local_agent_checks(ledger_rows=[], **kw)}


def find(r, needle):
    return next(v for k, v in r.items() if needle in k)


def test_configured_endpoint_with_tools_and_reachable(servers, monkeypatch):  # noqa: F811
    default, configured = servers(NO_TOOLS), servers(TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    r = rows()
    assert find(r, "local endpoint answers")[0] == "ok" and configured.url in " ".join(r)
    assert find(r, "tools capability")[0] == "ok"
    assert ("GET", "/api/tags") not in default.hits and ("POST", "/api/show") not in default.hits


def test_model_without_tools_at_its_endpoint_is_a_failure(servers, monkeypatch):  # noqa: F811
    configured = servers(NO_TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    level, detail = find(rows(), "tools capability")
    assert level == "fail" and "no tool calls" in detail


def test_unreachable_endpoint_is_a_failure(servers, monkeypatch):  # noqa: F811
    dead = servers(TOOLS)
    url = dead.url
    dead.close()
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", url)
    r = rows()
    assert find(r, "local endpoint answers")[0] == "fail"
    assert not any("tools capability" in k for k in r)       # nothing to ask of a server that does not answer


def test_model_not_installed_at_the_endpoint(servers, monkeypatch):  # noqa: F811
    configured = servers(TOOLS, models=("another:tag",))
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    assert find(rows(), "installed at")[0] == "fail"


def test_num_ctx_below_the_typical_first_call_warns(servers, monkeypatch):  # noqa: F811
    configured = servers(TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "32768")    # raised window of the shared model: below ~42k + reply
    level, detail = find(rows(), "num_ctx fits")
    assert level == "warn" and "silently drops" in detail and "32768" in detail


def test_num_ctx_above_the_typical_first_call_is_ok(servers, monkeypatch):  # noqa: F811
    configured = servers(TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "131072")
    assert find(rows(), "num_ctx fits")[0] == "ok"


def test_typical_size_is_the_ledger_median_when_there_are_enough_rows():
    rws = [{"step_class": "subagent_first", "est_prompt_tokens": 1000 + i} for i in range(25)]
    rws += [{"step_class": "continuation", "est_prompt_tokens": 999999}, {"step_class": "subagent_first"}]
    tokens, source = doctor._typical_subagent_first_tokens(rws)
    assert tokens == 1012 and "25 subagent_first" in source
    assert doctor._typical_subagent_first_tokens(rws[:5])[0] == doctor.TYPICAL_SUBAGENT_FIRST_TOKENS


def test_kill_switch_absent_then_present(monkeypatch):
    assert find(rows(), "kill switch")[0] == "ok"
    path = local_mode.kill_switch_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    try:
        level, detail = find(rows(), "kill switch")
        assert level == "warn" and "ENGAGED" in detail and str(path) in detail
    finally:
        path.unlink()


def test_effective_exempt_and_skip_settings_are_shown(monkeypatch):
    r = rows()
    assert find(r, "LLM_ROUTER_LOCAL_EXEMPT")[1] == "coordinator,subagent"
    assert find(r, "LLM_ROUTER_LOCAL_SKIP_MODELS")[1].startswith("none")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_EXEMPT", "main,coordinator")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_SKIP_MODELS", "Opus, haiku")
    r = rows()
    assert find(r, "LLM_ROUTER_LOCAL_EXEMPT")[1] == "coordinator,main"
    assert find(r, "LLM_ROUTER_LOCAL_SKIP_MODELS")[1] == "opus, haiku"
    monkeypatch.setenv("LLM_ROUTER_LOCAL_EXEMPT", "everything")
    assert "invalid value 'everything'" in find(rows(), "LLM_ROUTER_LOCAL_EXEMPT")[1]


def test_no_local_model_configured_still_shows_the_settings():
    r = rows()
    assert find(r, "local model")[0] == "info"
    assert not any("endpoint answers" in k for k in r)


def test_section_prints_and_collects_failures_as_issues(servers, monkeypatch, capsys):  # noqa: F811
    configured = servers(NO_TOOLS)
    monkeypatch.setenv("LLM_ROUTER_PROXY_LOCAL_AGENT_MODE", "local-agent")   # the serve mode is in use
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    issues: list[str] = []
    doctor._local_agent_section(issues, ledger_rows=[], proxy_argv=[])
    out = capsys.readouterr().out
    assert "tools capability" in out and "kill switch" in out and "LLM_ROUTER_LOCAL_EXEMPT" in out
    assert len(issues) == 1 and "tools capability" in issues[0]


def test_failures_are_only_warnings_when_serve_mode_is_not_in_use(servers, monkeypatch, capsys):  # noqa: F811
    """A configured local model that nobody serves through the proxy is not a broken install."""
    configured = servers(NO_TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    for mode in (None, "off", "garbage"):
        if mode is None:
            monkeypatch.delenv("LLM_ROUTER_PROXY_LOCAL_AGENT_MODE", raising=False)
        else:
            monkeypatch.setenv("LLM_ROUTER_PROXY_LOCAL_AGENT_MODE", mode)
        issues: list[str] = []
        doctor._local_agent_section(issues, ledger_rows=[], proxy_argv=["llm_router.cli", "proxy", "--serve", "off"])
        out = capsys.readouterr().out
        assert "tools capability" in out and "serve mode is not in use" in out
        assert issues == [], mode


def test_serve_flag_in_the_loaded_proxy_job_counts_as_serve_mode(servers, monkeypatch, capsys):  # noqa: F811
    """setup-local turns serve mode on with ``--serve local-agent`` in the proxy job, not with the env variable."""
    configured = servers(NO_TOOLS)
    monkeypatch.delenv("LLM_ROUTER_PROXY_LOCAL_AGENT_MODE", raising=False)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", MODEL)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    issues: list[str] = []
    doctor._local_agent_section(issues, ledger_rows=[],
                                proxy_argv=["llm_router.cli", "proxy", "--serve", "local-agent", "--ollama-url", configured.url])
    out = capsys.readouterr().out
    assert "serve mode is not in use" not in out
    assert len(issues) == 1 and "tools capability" in issues[0]
