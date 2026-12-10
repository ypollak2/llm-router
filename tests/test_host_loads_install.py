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
import re
import shutil
import subprocess
import tempfile

import pytest

_HOSTS = {
    # host id: (binary, installer function, `mcp list` argv tail)
    "opencode": ("opencode", "_install_opencode_files", ["mcp", "list"]),
    "openclaw": ("openclaw", "_install_openclaw_files", ["mcp", "list"]),
    "copilot-cli": ("copilot", "_install_copilot_cli_files", ["mcp", "list"]),
}

# What each host's `mcp list` prints, per host, for a listed server and for an empty install.
# A bare `"llm_router" in out` is not enough: OpenClaw's empty-state line names the config path
# and a pytest tmp dir name can contain "llm_router", so both would pass an empty install.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Shapes seen from the installed binaries (OpenCode 1.19.6, OpenClaw 2026.12.6, Copilot 1.0.123).
_LISTED = {
    "opencode": re.compile(r"^[│●▲\s]*[✓✗]\s+llm_router\b", re.M),     # "●  ✗ llm_router failed"
    "openclaw": re.compile(r"^- llm_router\s*$", re.M),                 # "- llm_router" under the header
    "copilot-cli": re.compile(r"^User servers:\n\s+llm_router \(local\)", re.M),
}
_EMPTY = {
    "opencode": "No MCP servers configured",
    "openclaw": "No OpenClaw-managed MCP servers configured",
    "copilot-cli": "",  # Copilot prints no "User servers:" block at all when there are none
}


def _assert_lists_server(host: str, out: str) -> None:
    text = _ANSI.sub("", out)
    assert not _EMPTY[host] or _EMPTY[host] not in text, f"{host} reports an empty install:\n{text}"
    assert _LISTED[host].search(text), f"{host} has no llm_router entry line:\n{text}"


def _find_binary(host: str, binary: str) -> str | None:
    prefix = os.environ.get("LLM_ROUTER_TEST_HOST_PREFIX")
    if prefix:
        for base in (pathlib.Path(prefix) / host, pathlib.Path(prefix)):
            cand = base / "node_modules" / ".bin" / binary
            if cand.exists():
                return str(cand)
    return shutil.which(binary)


@pytest.mark.parametrize("host", sorted(_HOSTS))
def test_host_lists_llm_router_after_install(host, request, monkeypatch):
    binary, installer, tail = _HOSTS[host]
    exe = _find_binary(host, binary)
    if exe is None:
        pytest.skip(f"{binary} not installed (set LLM_ROUTER_TEST_HOST_PREFIX to a prefix that has it)")

    # A neutral dir name: pytest's tmp_path embeds the test name, which contains "llm_router".
    work = pathlib.Path(tempfile.mkdtemp(prefix="hh")).resolve()
    request.addfinalizer(lambda: shutil.rmtree(work, ignore_errors=True))
    home = work / "home"
    home.mkdir()
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    for var in ("COPILOT_HOME", "OPENCLAW_CONFIG_PATH", "OPENCLAW_WORKSPACE_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_ROUTER_HOME", str(work / "state"))

    import llm_router.commands.install as install_mod

    getattr(install_mod, installer)()

    env = {
        "HOME": str(home), "TMPDIR": str(work), "LANG": "en_US.UTF-8",
        "PATH": os.pathsep.join([str(pathlib.Path(exe).resolve().parent), os.path.dirname(shutil.which("node") or "/usr/bin/node"), "/usr/bin", "/bin"]),
        # No host may reach a model while we only list servers.
        "OLLAMA_HOST": "127.0.0.1:9", "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
    }
    proc = subprocess.run([exe, *tail], env=env, cwd=str(work), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)
    out = proc.stdout + proc.stderr
    _assert_lists_server(host, out)


# Recorded `mcp list` output from the installed binaries (2026-12-09): the listing assertion must
# accept a listed server and reject an empty install, including an empty-state line that itself
# contains "llm_router" (OpenClaw prints the config path, which can sit under a dir of that name).
_RECORDED = {
    ("opencode", True): "┌  MCP Servers\n│\n●  ✗ llm_router \x1b[90mfailed\n│      Executable not found in $PATH\n└  1 server(s)\n",
    ("opencode", False): "┌  MCP Servers\n│\n▲  No MCP servers configured\n│\n└  Add servers with: opencode mcp add\n",
    ("openclaw", True): "OpenClaw-managed MCP servers (/t/llm_router/.openclaw/openclaw.json):\n- llm_router\n\nNote: x\n",
    ("openclaw", False): "No OpenClaw-managed MCP servers configured in /t/test_host_lists_llm_router_aft/home/.openclaw/openclaw.json. Add one.\n",
    ("copilot-cli", True): "User servers:\n  llm_router (local)\n\nBuiltin servers:\n  computer-use (local, disabled)\n\n",
    ("copilot-cli", False): "Builtin servers:\n  computer-use (local, disabled)\n\n",
}


@pytest.mark.parametrize("host,installed", sorted(_RECORDED))
def test_listing_assertion_separates_installed_from_empty(host, installed):
    if installed:
        _assert_lists_server(host, _RECORDED[(host, installed)])
    else:
        with pytest.raises(AssertionError):
            _assert_lists_server(host, _RECORDED[(host, installed)])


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


def test_doctor_reports_half_wired_host(tmp_path, monkeypatch):
    """Rules installed but no llm_router server in the host's own config: doctor names it."""
    import json

    from llm_router.commands import doctor

    for var in ("COPILOT_HOME", "OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME",
                "OPENCLAW_PROFILE", "OPENCLAW_WORKSPACE_DIR"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / ".copilot").mkdir()
    (tmp_path / ".copilot/copilot-instructions.md").write_text("use llm_router tools")
    (tmp_path / ".openclaw/workspace").mkdir(parents=True)
    (tmp_path / ".openclaw/workspace/AGENTS.md").write_text("use llm_router tools")
    rules = tmp_path / "rules.md"
    rules.write_text("use llm_router tools")
    oc = tmp_path / ".config/opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.json").write_text(json.dumps({"instructions": [str(rules)]}))

    findings = doctor._host_config_findings(tmp_path)
    assert len(findings) == 3 and all("half-wired" in f for f in findings)

    (tmp_path / ".copilot/mcp-config.json").write_text(json.dumps({"mcpServers": {"llm_router": {}}}))
    (tmp_path / ".openclaw/openclaw.json").write_text(json.dumps({"mcp": {"servers": {"llm_router": {}}}}))
    (oc / "opencode.json").write_text(json.dumps({"instructions": [str(rules)], "mcp": {"llm_router": {}}}))
    assert doctor._host_config_findings(tmp_path) == []


def test_openclaw_config_follows_the_hosts_env_vars(tmp_path, monkeypatch):
    """Resolution order verified against `openclaw mcp list` 2026.12.6: CONFIG_PATH, STATE_DIR,
    PROFILE (~/.openclaw-<profile>), HOME (replaces ~)."""
    from llm_router.commands.install import _openclaw_config_path

    for var in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME", "OPENCLAW_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    assert _openclaw_config_path(tmp_path) == tmp_path / ".openclaw/openclaw.json"
    monkeypatch.setenv("OPENCLAW_PROFILE", "dev")
    assert _openclaw_config_path(tmp_path) == tmp_path / ".openclaw-dev/openclaw.json"
    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "h"))
    assert _openclaw_config_path(tmp_path) == tmp_path / "h/.openclaw-dev/openclaw.json"
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "s"))
    assert _openclaw_config_path(tmp_path) == tmp_path / "s/openclaw.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(tmp_path / "c.json"))
    assert _openclaw_config_path(tmp_path) == tmp_path / "c.json"
