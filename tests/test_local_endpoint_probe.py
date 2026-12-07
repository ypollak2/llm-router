"""MAPENDPOINT-1: the resource map's capability facts for a model come from the server that SERVES it.

Two fake Ollama servers on port 0 (no live port is touched): a "default" daemon whose /api/show reports
``completion`` only for a tag, and the "configured" runner (``LLM_ROUTER_LOCAL_MODEL_URL``) that reports
``completion, tools``. Then the reader side: a map written from the wrong server must not keep excluding a
model for "lacks tools".
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from llm_router import capability_filter, map_reader, resource_map as rm
from llm_router.discovery.keys import discover
from llm_router.seats import Seat, Seats

MODEL = "fake-model:q1"
TOOLS = ["completion", "tools", "thinking"]
NO_TOOLS = ["completion"]


class FakeOllama:
    """/api/tags and /api/show over HTTP on 127.0.0.1:0. ``caps`` is what /api/show reports."""

    def __init__(self, caps, models=(MODEL,)):
        self.caps, self.models, self.hits = caps, list(models), []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - silence
                pass

            def _send(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.hits.append(("GET", self.path))
                if self.path == "/api/tags":
                    self._send({"models": [{"name": n, "size": 1, "details": {}} for n in outer.models]})
                elif self.path == "/api/ps":
                    self._send({"models": []})
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.hits.append(("POST", self.path))
                if self.path == "/api/show" and body.get("model") in outer.models:
                    self._send({"capabilities": outer.caps, "model_info": {}})
                else:
                    self.send_response(404)
                    self.end_headers()

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def servers():
    made = []

    def make(caps, models=(MODEL,)):
        s = FakeOllama(caps, models)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def _inputs(default_url, *, main_url=None, extra_env=None):
    env = {"LLM_ROUTER_LOCAL_MODEL": MODEL}
    if main_url:
        env["LLM_ROUTER_LOCAL_MODEL_URL"] = main_url
    env.update(extra_env or {})
    return rm.MapInputs(
        seats=Seats(claude=Seat(kind="claude.ai", plan="max"), codex=Seat(kind="chatgpt", plan="plus"),
                    gemini=Seat(kind="google"), ollama=Seat(kind="local")),
        env=env, ollama_url=default_url,  # real _http_get / _http_post: they reach the fake servers
        claude_reading=lambda: (0.1, "ok", time.time()), codex_counter=lambda: None,
        codex_sessions=None, gemini_quota=lambda: None, policy="balanced", now=None,
        keys=lambda: discover(env={}, dotenv_paths=[], keychain=lambda v: False),
    )


def _row(data, name=MODEL):
    return next(r for r in data["resources"] if r["resource"] == f"ollama/{name}")


def _view(tmp_path, data):
    path = tmp_path / "map.json"
    rm.write_map(data, path)
    return map_reader.load_view(path)


def test_row_capabilities_come_from_the_configured_server_not_the_default(servers):
    default, configured = servers(NO_TOOLS), servers(TOOLS)
    data = rm.build(_inputs(default.url, main_url=configured.url))
    r = _row(data)
    assert "tools" in r["capabilities"] and r["capabilities_reported"] is True
    assert r["endpoint"] == configured.url
    assert ("POST", "/api/show") in configured.hits
    assert ("POST", "/api/show") not in default.hits   # the tag is served elsewhere: the default is never asked


def test_the_map_reports_tools_true_for_the_model_configured_on_the_second_server(servers, tmp_path, monkeypatch):
    default, configured = servers(NO_TOOLS), servers(TOOLS)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    view = _view(tmp_path, rm.build(_inputs(default.url, main_url=configured.url)))
    assert view.caps_by_id[f"ollama/{MODEL}"][0] is True
    assert capability_filter.caps_of(f"ollama/{MODEL}", view).tools is True
    kept, excluded = capability_filter.filter_chain_report(
        [f"ollama/{MODEL}"], capability_filter.Needs(tools=True), view=view)
    assert kept == [f"ollama/{MODEL}"] and excluded == []


def test_a_map_written_from_the_wrong_server_does_not_say_lacks_tools(servers, tmp_path, monkeypatch):
    """Today's case: the map came from the default :11434 (completion only) while the proxy serves the model
    from the runner. The old row must read as unknown, which never excludes."""
    default, configured = servers(NO_TOOLS), servers(TOOLS)
    stale = rm.build(_inputs(default.url))                 # written with no configured server: probes the default
    assert "tools" not in _row(stale)["capabilities"]
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)   # the reader knows where the model is served
    view = _view(tmp_path, stale)
    assert f"ollama/{MODEL}" not in view.caps_by_id        # unknown, not False
    kept, excluded = capability_filter.filter_chain_report(
        [f"ollama/{MODEL}"], capability_filter.Needs(tools=True), view=view)
    assert kept == [f"ollama/{MODEL}"] and excluded == []
    assert _row(stale)["endpoint"] == default.url          # last: the behaviour above reproduces without the field


def test_a_row_without_an_endpoint_is_unknown_when_a_runner_is_configured(servers, tmp_path, monkeypatch):
    default, configured = servers(NO_TOOLS), servers(TOOLS)
    data = rm.build(_inputs(default.url))
    del _row(data)["endpoint"]                             # a map written before the field existed
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", configured.url)
    assert f"ollama/{MODEL}" not in _view(tmp_path, data).caps_by_id


def test_a_model_that_really_lacks_tools_is_still_excluded(servers, tmp_path, monkeypatch):
    """The staleness rule must not turn real facts into unknowns: same server written and read."""
    only = servers(NO_TOOLS)
    monkeypatch.delenv("LLM_ROUTER_LOCAL_MODEL_URL", raising=False)
    monkeypatch.setenv("LLM_ROUTER_OLLAMA_URL", only.url)
    view = _view(tmp_path, rm.build(_inputs(only.url)))
    assert view.caps_by_id[f"ollama/{MODEL}"][0] is False
    kept, excluded = capability_filter.filter_chain_report(
        [f"ollama/{MODEL}"], capability_filter.Needs(tools=True), view=view)
    assert kept == [] and excluded[0][1] == "lacks tools"


def test_configured_server_down_gives_unknown_not_the_default_servers_answer(servers):
    default = servers(NO_TOOLS)
    dead = servers(TOOLS)
    dead_url = dead.url
    dead.close()                                           # port 0 server stopped: nothing answers there
    data = rm.build(_inputs(default.url, main_url=dead_url))
    r = _row(data)
    assert r["capabilities_reported"] is False and "tools" not in r["capabilities"]
    assert r["endpoint"] == dead_url and "not reachable" in r["reason"]
    assert ("POST", "/api/show") not in default.hits


def test_no_configured_server_behaves_as_before(servers):
    only = servers(TOOLS)
    r = _row(rm.build(_inputs(only.url)))
    assert "tools" in r["capabilities"] and r["endpoint"] == only.url


def test_same_url_spelled_differently_is_one_server():
    assert rm._norm_endpoint("http://localhost:11434/") == rm._norm_endpoint("http://127.0.0.1:11434")
    assert rm._norm_endpoint("http://127.0.0.1:11435") != rm._norm_endpoint("http://127.0.0.1:11434")


def test_malformed_endpoint_urls_normalise_to_themselves_not_a_crash():
    for bad in ("http://h:abc", "http://localhost:99999"):
        assert rm._norm_endpoint(bad) == bad


def test_default_server_from_ollama_url_env_keeps_capabilities_known(servers, tmp_path, monkeypatch):
    """The writer's default is OLLAMA_URL; with no LLM_ROUTER_LOCAL_MODEL_URL the reader must not call it foreign."""
    only = servers(TOOLS)
    for k in ("LLM_ROUTER_LOCAL_MODEL_URL", "LLM_ROUTER_OLLAMA_URL", "OLLAMA_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OLLAMA_URL", only.url)
    data = rm.build(_inputs("", extra_env={"OLLAMA_URL": only.url}))
    assert _row(data)["endpoint"] == only.url
    assert _view(tmp_path, data).caps_by_id[f"ollama/{MODEL}"][0] is True


def test_a_local_model_url_without_a_scheme_is_ignored_by_the_reader(monkeypatch):
    """The writer and the runtime ignore a scheme-less LLM_ROUTER_LOCAL_MODEL_URL; the reader must too, or every
    local capability fact would read as unknown."""
    from llm_router import map_reader

    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", "localhost:11435")
    assert map_reader._main_endpoint_env() == ""
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL_URL", "http://localhost:11435")
    assert map_reader._main_endpoint_env() != ""
