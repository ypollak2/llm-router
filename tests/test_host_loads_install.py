"""PARITY-HOST-INSTALL-PATHS: the host itself must load what `llm-router install --host X` wrote.

For each of OpenCode, OpenClaw and Copilot CLI: run the installer into a temp HOME, then run
only the host's `mcp list` (verified in each host's --help) with the same HOME, dead model
ports and no stdin, and assert llm_router is listed. Skipped when the binary is absent
(CI). Point LLM_ROUTER_TEST_HOST_PREFIX at a prefix holding node_modules/.bin/<host> to
test a binary that is not on PATH; the prefix may hold one dir per host ("<prefix>/<host>").
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest

_HOSTS = {
    # host id: (binary, installer function, `mcp list` argv tail)
    "opencode": ("opencode", "_install_opencode_files", ["mcp", "list"]),
    "openclaw": ("openclaw", "_install_openclaw_files", ["mcp", "list"]),
    "copilot-cli": ("copilot", "_install_copilot_cli_files", ["mcp", "list"]),
}


def _find_binary(host: str, binary: str) -> str | None:
    prefix = os.environ.get("LLM_ROUTER_TEST_HOST_PREFIX")
    if prefix:
        for base in (pathlib.Path(prefix) / host, pathlib.Path(prefix)):
            cand = base / "node_modules" / ".bin" / binary
            if cand.exists():
                return str(cand)
    return shutil.which(binary)


@pytest.mark.parametrize("host", sorted(_HOSTS))
def test_host_lists_llm_router_after_install(host, tmp_path, monkeypatch):
    binary, installer, tail = _HOSTS[host]
    exe = _find_binary(host, binary)
    if exe is None:
        pytest.skip(f"{binary} not installed (set LLM_ROUTER_TEST_HOST_PREFIX to a prefix that has it)")

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    for var in ("COPILOT_HOME", "OPENCLAW_CONFIG_PATH", "OPENCLAW_WORKSPACE_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "state"))

    import llm_router.commands.install as install_mod

    getattr(install_mod, installer)()

    env = {
        "HOME": str(home), "TMPDIR": str(tmp_path), "LANG": "en_US.UTF-8",
        "PATH": os.pathsep.join([str(pathlib.Path(exe).resolve().parent), os.path.dirname(shutil.which("node") or "/usr/bin/node"), "/usr/bin", "/bin"]),
        # No host may reach a model while we only list servers.
        "OLLAMA_HOST": "127.0.0.1:9", "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
    }
    proc = subprocess.run([exe, *tail], env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)
    out = proc.stdout + proc.stderr
    assert "llm_router" in out, f"{host} did not list llm_router after install:\n{out}"


def test_doctor_reports_config_in_unread_location_and_never_writes(tmp_path, monkeypatch):
    """Report-only: a llm_router entry only in a path the host does not read is named; once the
    host's own file has it the finding disappears; no file is created or changed."""
    import json

    from llm_router.commands import doctor

    for var in ("COPILOT_HOME", "OPENCLAW_CONFIG_PATH"):
        monkeypatch.delenv(var, raising=False)
    old = {
        ".config/opencode/config.json": {"mcpServers": {"llm_router": {}}},
        ".openclaw/mcp.json": {"mcpServers": {"llm_router": {}}},
        ".config/gh/copilot/mcp.json": {"mcpServers": {"llm_router": {}}},
    }
    for rel, body in old.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(body))
    before = sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file())

    findings = doctor._host_config_findings(tmp_path)
    assert len(findings) == 3
    assert all("llm-router install --host" in f for f in findings)
    assert sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()) == before

    (tmp_path / ".config/opencode/opencode.json").write_text(json.dumps({"mcp": {"llm_router": {}}}))
    (tmp_path / ".openclaw/openclaw.json").write_text(json.dumps({"mcp": {"servers": {"llm_router": {}}}}))
    (tmp_path / ".copilot").mkdir()
    (tmp_path / ".copilot/mcp-config.json").write_text(json.dumps({"mcpServers": {"llm_router": {}}}))
    assert doctor._host_config_findings(tmp_path) == []
