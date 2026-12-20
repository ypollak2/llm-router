"""FIX1220-OLLAMA-URL: one Ollama URL for discovery and config, one installed model is THE model,
and session start never starts ``ollama serve``.

Scenario (owner's work Mac): macOS, one model ``qwen4:35b-a3b-q4_K_M``, OLLAMA_HOST in Ollama's own
``host:port`` form. Discovery asked a non-URL, config asked another daemon, and every session ran
``ollama serve`` and printed "started".
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from llm_router import config as cfg_mod
from llm_router import local_profile
from llm_router import model_discovery as md

MODEL = "qwen4:35b-a3b-q4_K_M"
HOOK = Path(__file__).parent.parent / "src" / "llm_router" / "hooks" / "session-start.py"
URL_ENVS = ("LLM_ROUTER_LOCAL_MODEL_URL", "LLM_ROUTER_OLLAMA_URL", "OLLAMA_BASE_URL", "OLLAMA_URL", "OLLAMA_HOST",
            "OLLAMA_API_BASE")  # OLLAMA_API_BASE: set by all_ollama_models via setdefault; monkeypatch undoes it
MODEL_ENVS = ("LLM_ROUTER_LOCAL_MODEL", "LLM_ROUTER_OLLAMA_MODEL", "OLLAMA_BUDGET_MODELS", "OLLAMA_MODELS")


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in URL_ENVS + MODEL_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(local_profile, "effective", lambda *a, **k: None)
    monkeypatch.setattr(cfg_mod, "_ollama_reachable_cache", None)
    return monkeypatch


def _both(monkeypatch) -> tuple[str, str]:
    monkeypatch.setattr(cfg_mod, "_ollama_reachable_cache", None)
    return md._ollama_url(), cfg_mod.RouterConfig().effective_ollama_base_url


@pytest.mark.parametrize("env, expected", [
    ({"OLLAMA_HOST": "127.0.0.1:11500"}, "http://127.0.0.1:11500"),
    ({"OLLAMA_HOST": "myhost"}, "http://myhost:11434"),
    ({"OLLAMA_HOST": "http://h:1"}, "http://h:1"),
    ({"OLLAMA_HOST": "0.0.0.0:11434"}, "http://127.0.0.1:11434"),
    ({"OLLAMA_HOST": ":11500"}, "http://127.0.0.1:11500"),
    ({"OLLAMA_HOST": "[::1]:11500"}, "http://[::1]:11500"),
    ({"OLLAMA_BASE_URL": "http://base:2"}, "http://base:2"),
    ({"OLLAMA_URL": "http://url:3"}, "http://url:3"),
    ({"OLLAMA_URL": "http://url:3", "OLLAMA_BASE_URL": "http://base:2"}, "http://base:2"),
    ({"OLLAMA_BASE_URL": "http://base:2", "OLLAMA_HOST": "other:9"}, "http://base:2"),
    ({"OLLAMA_BASE_URL": "http://A:1", "LLM_ROUTER_OLLAMA_URL": "http://B:2"}, "http://B:2"),
    ({"LLM_ROUTER_OLLAMA_URL": "http://own:4", "OLLAMA_BASE_URL": "http://base:2"}, "http://own:4"),
    ({"LLM_ROUTER_LOCAL_MODEL_URL": "http://big:5", "LLM_ROUTER_OLLAMA_URL": "http://own:4"}, "http://big:5"),
    ({}, "http://127.0.0.1:11434"),
])
def test_discovery_and_config_resolve_the_same_url(clean_env, env, expected):
    for k, v in env.items():
        clean_env.setenv(k, v)
    # config returns "" with no URL configured under pytest (it never probes by default); discovery has its default.
    # RouterConfig() is built with no ollama_base_url in code: an env-only value must resolve like discovery does.
    disc, conf = _both(clean_env)
    assert disc == expected
    assert conf == (expected if env else "")


def test_an_unsafe_url_is_refused_by_both(clean_env):
    clean_env.setenv("OLLAMA_HOST", "http://169.254.169.254:80")
    assert _both(clean_env) == ("", "")


def test_an_explicit_url_in_code_wins_over_the_environment(clean_env):
    clean_env.setenv("LLM_ROUTER_OLLAMA_URL", "http://own:4")
    assert cfg_mod.RouterConfig(ollama_base_url="http://code:9").effective_ollama_base_url == "http://code:9"


# ── one installed model ───────────────────────────────────────────────────────────────────────────────────

def _free_port() -> int:
    import socket
    for port in range(18400, 18999):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in 18400-18999")


@pytest.fixture
def stub_ollama():
    servers: list[HTTPServer] = []

    def start(models: list[str]) -> str:
        body = json.dumps({"models": [{"name": m} for m in models]}).encode()

        class H(BaseHTTPRequestHandler):
            def do_GET(self):                                          # noqa: N802
                self.send_response(200 if self.path == "/api/tags" else 404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body if self.path == "/api/tags" else b"{}")

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", _free_port()), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"127.0.0.1:{srv.server_address[1]}"

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def test_one_installed_model_is_the_local_model_with_zero_flags(clean_env, stub_ollama):
    clean_env.setenv("OLLAMA_HOST", stub_ollama([MODEL]))
    assert cfg_mod.RouterConfig().all_ollama_models() == [f"ollama/{MODEL}"]
    assert md.available_ollama_models() == [MODEL]


def test_an_embedding_model_next_to_the_one_chat_model_does_not_make_it_two(clean_env, stub_ollama):
    clean_env.setenv("OLLAMA_HOST", stub_ollama([MODEL, "nomic-embed-text:latest"]))
    assert cfg_mod.RouterConfig().all_ollama_models() == [f"ollama/{MODEL}"]


def test_zero_env_one_installed_model_is_the_local_model(clean_env, monkeypatch):
    """No OLLAMA_* or LLM_ROUTER_*URL variable at all: the default endpoint is probed (fetch stubbed, no socket)."""
    from llm_router import local_privacy

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)   # the test-only "no URL" branch is what we avoid
    body = json.dumps({"models": [{"name": MODEL}]}).encode()
    fetched: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return body

    def fake_fetch(req, *a, **k):
        url = getattr(req, "full_url", req)
        fetched.append(url)
        if not url.endswith("/api/tags"):
            raise AssertionError(f"unexpected fetch: {url}")
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_fetch)
    monkeypatch.setattr(local_privacy, "open_url", lambda req, *, base_url, timeout: fake_fetch(req))
    assert cfg_mod.RouterConfig().all_ollama_models() == [f"ollama/{MODEL}"]
    assert fetched and set(fetched) == {"http://127.0.0.1:11434/api/tags"}


def test_two_installed_models_keep_the_old_behaviour(clean_env, stub_ollama):
    clean_env.setenv("OLLAMA_HOST", stub_ollama([MODEL, "other:7b"]))
    assert md.sole_installed_model() == ""
    assert cfg_mod.RouterConfig().all_ollama_models() == []   # no budget list: as before
    assert md.available_ollama_models() == [MODEL, "other:7b"]


def test_an_explicit_model_wins_over_the_only_installed_one(clean_env, stub_ollama):
    clean_env.setenv("OLLAMA_HOST", stub_ollama([MODEL]))
    clean_env.setenv("LLM_ROUTER_OLLAMA_MODEL", "chosen:1b")
    assert md.sole_installed_model() == ""


# ── session start never starts the daemon ─────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_ollama(tmp_path, monkeypatch):
    """A fake ``ollama`` first on PATH that records its argv; returns the record file."""
    bindir, log = tmp_path / "bin", tmp_path / "argv.log"
    bindir.mkdir()
    exe = bindir / "ollama"
    exe.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    return log


def _hook():
    spec = importlib.util.spec_from_file_location("session_start_fix1220", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_no_ollama_binary_shows_the_install_offer_and_probes_nothing(clean_env, tmp_path, monkeypatch):
    from llm_router import local_privacy
    from llm_router.runtime_offer import runtime_offer

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))             # no `ollama` on PATH
    probed: list[object] = []

    def no_probe(*a, **k):
        probed.append(a)
        raise OSError("no probe expected")

    monkeypatch.setattr(urllib.request, "urlopen", no_probe)
    monkeypatch.setattr(local_privacy, "open_url", no_probe)
    line = _hook()._ensure_ollama_running()
    assert line == "\n" + runtime_offer()
    assert probed == []


def test_no_serve_when_an_ollama_already_answers(clean_env, stub_ollama, fake_ollama):
    clean_env.setenv("OLLAMA_HOST", stub_ollama([MODEL]))
    line = _hook()._ensure_ollama_running()
    assert line == "" and _calls(fake_ollama) == []


def test_no_serve_and_no_started_line_for_a_remote_host(clean_env, fake_ollama):
    import urllib.request

    def refuse(*a, **k):
        raise OSError("unreachable")
    clean_env.setattr(urllib.request, "urlopen", refuse)
    clean_env.setenv("OLLAMA_HOST", "ollama.invalid:11434")
    line = _hook()._ensure_ollama_running()
    assert _calls(fake_ollama) == []
    assert "started" not in line.lower() and "ollama.invalid" in line


def test_no_serve_for_a_loopback_daemon_that_is_down(clean_env, fake_ollama):
    clean_env.setenv("OLLAMA_HOST", f"127.0.0.1:{_free_port()}")
    line = _hook()._ensure_ollama_running()
    assert _calls(fake_ollama) == []
    assert "started" not in line.lower() and "ollama serve" in line
