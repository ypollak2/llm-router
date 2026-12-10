"""PARITY-HERMES: Hermes Agent / Hermes Desktop wiring.

Payload fixtures (tests/fixtures/hermes_*): ``*_0.19.0.json`` are written from source -- the shape
``agent.shell_hooks._serialize_payload`` produces, with the kwargs ``agent/turn_context.py`` and
``hermes_cli/plugins.py`` pass at the two hook sites (hermes-agent 0.19.0); ``*_1.0.0.json`` add the two
fields v1.0.0's ``_payload_fields`` adds (``profile``, ``extra.kanban_task_id``), read from the v1.0.0 tag.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import llm_router
from llm_router.hooks import hook_payload
from llm_router.hosts import hermes
from tests._child_ollama_guard import guard_pythonpath

FIX = Path(__file__).parent / "fixtures"
VERSIONS = ("0.19.0", "1.0.0")
HOOK = Path(llm_router.__file__).parent / "hooks" / "hermes-hook.py"
LONG_ASK = "Explain how the TCP three-way handshake works and why each step is needed"


def fixture(event: str, version: str) -> dict:
    return json.loads((FIX / f"hermes_{event}_{version}.json").read_text())


# ── the hermes dialect of hook_payload ───────────────────────────────────────

@pytest.mark.parametrize("version", VERSIONS)
def test_normalize_reads_both_hermes_versions(version):
    llm = hook_payload.hermes_normalize(fixture("pre_llm_call", version), "hermes")
    assert llm["event"] == "pre_llm_call" and llm["prompt"] == LONG_ASK
    assert llm["session_id"] == "20261209_101010_ab12cd" and llm["tool_name"] == "" and llm["tool_input"] == {}
    tool = hook_payload.hermes_normalize(fixture("pre_tool_call", version), "hermes")
    assert (tool["tool_name"], tool["tool_input"]) == ("web_search", {"query": "tcp handshake"})
    assert tool["prompt"] == ""


def test_normalize_is_total_and_refuses_an_unknown_dialect():
    assert hook_payload.hermes_normalize({"extra": "x", "tool_input": "y", "tool_name": 3})["tool_input"] == {}
    assert hook_payload.hermes_normalize(None)["prompt"] == ""
    with pytest.raises(ValueError):
        hook_payload.hermes_normalize({}, "claude")
    with pytest.raises(ValueError):
        hook_payload.hermes_render("nope", "x")


def test_render_uses_the_shapes_hermes_parses():
    assert hook_payload.hermes_render("context", "t") == {"context": "t"}
    assert hook_payload.hermes_render("block", "m") == {"action": "block", "message": "m"}


# ── the hooks, through a real subprocess ─────────────────────────────────────

@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    src = str(Path(llm_router.__file__).resolve().parents[1])
    return {
        "HOME": str(home), "LLM_ROUTER_HOME": str(home / ".llm-router"),
        "PATH": "/usr/bin:/bin", "LLM_ROUTER_NO_DETACHED_SPAWN": "1",
        **{k: "http://127.0.0.1:9" for k in ("OLLAMA_HOST", "OLLAMA_URL", "OLLAMA_BASE_URL", "OLLAMA_API_BASE")},
        "PYTHONPATH": guard_pythonpath(src), "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_hook(event, payload, env, **extra):
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOK), event], input=stdin, env={**env, **extra},
                          capture_output=True, text=True, timeout=60)


def pending_files(env):
    d = Path(env["LLM_ROUTER_HOME"]) / "hermes_pending"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def wired_mcp(hh, command=sys.executable):
    """An llm_router MCP entry, as ``install`` writes it, in the HERMES_HOME config.yaml. The command is
    an absolute path that exists (the hook checks it; the child PATH has no ``llm-router``)."""
    hh.mkdir(parents=True, exist_ok=True)
    (hh / "config.yaml").write_text(yaml.safe_dump({"mcp_servers": {"llm_router": {"command": command, "args": []}}}))


@pytest.mark.parametrize("version", VERSIONS)
def test_pre_llm_call_injects_a_route_and_opens_a_hold(env, hh, version):
    wired_mcp(hh)
    r = run_hook("pre_llm_call", fixture("pre_llm_call", version), env, HERMES_HOME=str(hh))
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert set(out) == {"context"} and "ROUTE:" in out["context"] and "web_search" in out["context"]
    assert len(pending_files(env)) == 1


def test_tool_hold_blocks_then_a_door_call_that_carries_the_prompt_releases_it(env, hh):
    wired_mcp(hh)
    env = {**env, "HERMES_HOME": str(hh)}
    run_hook("pre_llm_call", fixture("pre_llm_call", "1.0.0"), env)
    held = run_hook("pre_tool_call", fixture("pre_tool_call", "1.0.0"), env)
    out = json.loads(held.stdout)
    assert out["action"] == "block" and "mcp__llm_router__llm" in out["message"] and "llm-router set-enforce off" in out["message"]
    # a probe that does not carry the request leaves the hold in place
    probe = dict(fixture("pre_tool_call", "1.0.0"), tool_name="mcp__llm_router__llm", tool_input={"prompt": "Reply OK"})
    assert run_hook("pre_tool_call", probe, env).stdout == ""
    assert json.loads(run_hook("pre_tool_call", fixture("pre_tool_call", "1.0.0"), env).stdout)["action"] == "block"
    # the owner's request, routed, releases it
    door = dict(probe, tool_input={"task": "analyze", "prompt": LONG_ASK})
    assert run_hook("pre_tool_call", door, env).stdout == ""
    assert run_hook("pre_tool_call", fixture("pre_tool_call", "1.0.0"), env).stdout == ""
    assert pending_files(env) == []


def test_a_tool_that_is_not_held_passes_and_a_new_prompt_resets(env, hh):
    wired_mcp(hh)
    env = {**env, "HERMES_HOME": str(hh)}
    run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env)
    read = dict(fixture("pre_tool_call", "0.19.0"), tool_name="read_file")
    assert run_hook("pre_tool_call", read, env).stdout == ""
    short = fixture("pre_llm_call", "0.19.0")
    short["extra"]["user_message"] = "keep going"
    assert run_hook("pre_llm_call", short, env).stdout == ""      # hold_policy: not a request
    assert pending_files(env) == []                               # ... and the old hold is gone


@pytest.mark.parametrize("mode,hold", [("off", False), ("soft", False), ("advise", False), ("hard", True)])
def test_enforce_mode_decides_hold(env, hh, mode, hold):
    wired_mcp(hh)
    r = run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env, HERMES_HOME=str(hh), LLM_ROUTER_ENFORCE=mode)
    assert (r.stdout != "") == (mode != "off")
    assert bool(pending_files(env)) == hold
    tool = run_hook("pre_tool_call", fixture("pre_tool_call", "0.19.0"), env, HERMES_HOME=str(hh), LLM_ROUTER_ENFORCE=mode)
    assert (tool.stdout != "") == hold


def test_no_mcp_server_configured_no_hold_and_a_stale_record_does_not_veto(env, hh):
    """PARITY-HERMES review 1: with no router MCP entry there is no routing door, so no hold may open."""
    hint = json.loads(run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env).stdout)["context"]
    assert "ROUTE:" in hint and "held" not in hint          # the hint still comes; the hold does not
    assert pending_files(env) == []
    # a record written while the MCP server WAS configured must not veto once it is gone
    wired_mcp(hh)
    run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env, HERMES_HOME=str(hh))
    assert len(pending_files(env)) == 1
    (hh / "config.yaml").write_text(yaml.safe_dump({"mcp_servers": {"other": {"command": "x"}}}))
    blocked = run_hook("pre_tool_call", fixture("pre_tool_call", "0.19.0"), env, HERMES_HOME=str(hh))
    assert blocked.stdout == ""
    assert json.loads(run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env, HERMES_HOME=str(hh)).stdout)["context"]
    assert pending_files(env) == []


@pytest.mark.parametrize("entry", [{"enabled": False}, {"command": "no-such-router-binary"}])
def test_an_unroutable_llm_router_entry_is_no_door(env, hh, entry):
    wired_mcp(hh)
    cfg = yaml.safe_load((hh / "config.yaml").read_text())
    cfg["mcp_servers"]["llm_router"].update(entry)
    (hh / "config.yaml").write_text(yaml.safe_dump(cfg))
    hint = json.loads(run_hook("pre_llm_call", fixture("pre_llm_call", "0.19.0"), env, HERMES_HOME=str(hh)).stdout)["context"]
    assert "ROUTE:" in hint and "held" not in hint
    assert pending_files(env) == []


def test_hard_mode_holds_the_terminal_and_smart_does_not(env, hh):
    wired_mcp(hh)
    env = {**env, "HERMES_HOME": str(hh)}
    term = dict(fixture("pre_tool_call", "0.19.0"), tool_name="terminal", tool_input={"command": "ls"})
    code_ask = fixture("pre_llm_call", "0.19.0")
    code_ask["extra"]["user_message"] = "Refactor the parser module so that every function takes a context argument and add tests"
    run_hook("pre_llm_call", code_ask, env, LLM_ROUTER_ENFORCE="hard")
    assert json.loads(run_hook("pre_tool_call", term, env, LLM_ROUTER_ENFORCE="hard").stdout)["action"] == "block"
    assert run_hook("pre_tool_call", term, env, LLM_ROUTER_ENFORCE="smart").stdout == ""


@pytest.mark.parametrize("stdin", ["", "not json", "[]", "null", '{"extra": 1}'])
def test_garbage_in_prints_nothing_and_exits_zero(env, stdin):
    for event in ("pre_llm_call", "pre_tool_call", "post_tool_call", ""):
        r = run_hook(event, stdin, env)
        assert r.returncode == 0 and r.stdout == ""


def test_path_traversal_session_id_writes_nothing(env):
    payload = fixture("pre_llm_call", "0.19.0")
    payload["session_id"] = "../../escape"
    assert json.loads(run_hook("pre_llm_call", payload, env).stdout)["context"]
    assert pending_files(env) == [] and not (Path(env["LLM_ROUTER_HOME"]).parent / "escape.json").exists()


# ── install / uninstall against a temp HERMES_HOME ───────────────────────────

@pytest.fixture
def hh(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "lr"))
    return home


USER_CFG = """\
# my hermes config
model:
  default: anthropic/claude-sonnet-4.6
mcp_servers:
  other:
    command: other-mcp
    args: [--flag]
hooks:
  pre_tool_call:
    - command: /usr/local/bin/mine.sh
      matcher: terminal
  output_spill:
    max_chars: 1000
hooks_auto_accept: false
"""


def load(path):
    return yaml.safe_load(path.read_text())


def test_install_into_a_fresh_home(hh):
    actions = hermes.install()
    cfg = load(hh / "config.yaml")
    assert cfg["mcp_servers"]["llm_router"]["command"] and "args" in cfg["mcp_servers"]["llm_router"]
    for event in ("pre_llm_call", "pre_tool_call"):
        [entry] = cfg["hooks"][event]
        assert entry["command"].endswith(f"hermes-hook.py {event}") and (hh.parent / "lr/hooks/hermes-hook.py").is_file()
    allow = json.loads((hh / "shell-hooks-allowlist.json").read_text())["approvals"]
    assert {(a["event"], a["command"]) for a in allow} == {(e, load(hh / "config.yaml")["hooks"][e][0]["command"]) for e in ("pre_llm_call", "pre_tool_call")}
    assert not (hh / "config.yaml.llm-router.bak").exists() and any("Added mcp_servers" in a for a in actions)


def test_install_merges_without_clobbering_backs_up_and_is_idempotent(hh):
    hh.mkdir()
    (hh / "config.yaml").write_text(USER_CFG)
    (hh / "shell-hooks-allowlist.json").write_text(json.dumps({"approvals": [{"event": "pre_tool_call", "command": "/usr/local/bin/mine.sh"}], "x": 1}))
    first = hermes.install()
    cfg = load(hh / "config.yaml")
    assert (hh / "config.yaml.llm-router.bak").read_text() == USER_CFG and any("YAML comments" in a for a in first)
    assert cfg["model"] == {"default": "anthropic/claude-sonnet-4.6"} and cfg["mcp_servers"]["other"]["args"] == ["--flag"]
    assert cfg["hooks"]["output_spill"] == {"max_chars": 1000} and cfg["hooks_auto_accept"] is False
    assert cfg["hooks"]["pre_tool_call"][0] == {"command": "/usr/local/bin/mine.sh", "matcher": "terminal"}
    assert len(cfg["hooks"]["pre_tool_call"]) == 2
    allow = json.loads((hh / "shell-hooks-allowlist.json").read_text())
    assert allow["x"] == 1 and len(allow["approvals"]) == 3
    snapshot = {p.name: (p.read_text(), p.stat().st_mtime_ns) for p in (hh / "config.yaml", hh / "shell-hooks-allowlist.json")}
    second = hermes.install()
    assert any("not rewritten" in a for a in second)
    assert snapshot == {p.name: (p.read_text(), p.stat().st_mtime_ns) for p in (hh / "config.yaml", hh / "shell-hooks-allowlist.json")}
    owned = cfg["mcp_servers"]["llm_router"][hermes.OWNED_KEY]
    assert sorted(owned) == [x["command"] for e in ("pre_llm_call", "pre_tool_call") for x in cfg["hooks"][e] if "hermes-hook.py" in x["command"]]


def test_uninstall_keeps_a_foreign_hook_that_names_the_script_and_takes_only_our_entry(hh):
    """PARITY-HERMES review 5: a hand-written llm_router entry is left as is at install, but uninstall
    takes the entry (it carries no ownership record); a foreign hook command is removed only when it
    matches the record in our entry, or mentions the script name when there is no record."""
    hh.mkdir()
    foreign = "/usr/bin/env python3 /tmp/hermes-hook.py pre_llm_call"
    (hh / "config.yaml").write_text(
        yaml.safe_dump({"mcp_servers": {"llm_router": {"command": "my-own-router"}},
                        "hooks": {"pre_llm_call": [{"command": foreign, "timeout": 5}]}}))
    actions = hermes.install()
    assert any("already configured" in a for a in actions)
    assert any("Registered hooks.pre_llm_call" in a for a in actions)
    cfg = load(hh / "config.yaml")
    assert cfg["mcp_servers"]["llm_router"]["command"] == "my-own-router"
    assert len(cfg["hooks"]["pre_llm_call"]) == 2
    actions = hermes.uninstall()
    cfg = load(hh / "config.yaml")
    assert "mcp_servers" not in cfg                                # the entry (record or none) went with it
    assert any(f"Removed the mcp_servers.{hermes.SERVER} entry" in a for a in actions)
    assert cfg["hooks"]["pre_llm_call"] == [{"command": foreign, "timeout": 5}]  # foreign hook stayed: no record matched it
    assert not (hh / "hermes-hooks-owned.json").exists()


def test_without_the_ownership_record_uninstall_falls_back_to_the_script_name(hh):
    hermes.install()
    cfg = load(hh / "config.yaml")
    del cfg["mcp_servers"]["llm_router"][hermes.OWNED_KEY]          # a hand-written entry: no record
    (hh / "config.yaml").write_text(yaml.safe_dump(cfg))
    hermes.uninstall()
    assert "hooks" not in (load(hh / "config.yaml") or {})


def test_uninstall_restores_everything_that_is_not_ours(hh):
    hh.mkdir()
    (hh / "config.yaml").write_text(USER_CFG)
    (hh / "shell-hooks-allowlist.json").write_text(json.dumps({"approvals": [{"event": "pre_tool_call", "command": "/usr/local/bin/mine.sh"}]}))
    hermes.install()
    actions = hermes.uninstall()
    assert load(hh / "config.yaml") == yaml.safe_load(USER_CFG) and any("Removed the mcp_servers.llm_router entry" in a for a in actions)
    assert json.loads((hh / "shell-hooks-allowlist.json").read_text())["approvals"] == [{"event": "pre_tool_call", "command": "/usr/local/bin/mine.sh"}]
    assert hermes.uninstall() == []                      # nothing left to remove


def test_uninstall_of_a_fresh_install_leaves_no_mapping_and_no_record(hh):
    hermes.install()
    hermes.uninstall()
    assert (load(hh / "config.yaml") or {}) == {}


def test_a_stale_hook_command_is_replaced_not_duplicated(hh):
    hermes.install()
    cfg = load(hh / "config.yaml")
    old_cmd = "/old/python /old/hooks/hermes-hook.py pre_llm_call"   # an earlier install, from another prefix
    recorded = cfg["mcp_servers"]["llm_router"][hermes.OWNED_KEY]
    cfg["mcp_servers"]["llm_router"][hermes.OWNED_KEY] = recorded + [old_cmd]
    cfg["hooks"]["pre_llm_call"][0]["command"] = old_cmd
    (hh / "config.yaml").write_text(yaml.safe_dump(cfg))
    hermes.install()
    assert len(load(hh / "config.yaml")["hooks"]["pre_llm_call"]) == 1


@pytest.mark.parametrize("text,why", [("a: [unclosed", "not valid YAML"), ("- a\n- b\n", "not a YAML mapping"),
                                       ("mcp_servers: [x]\n", "not a mapping"), ("hooks: nope\n", "not a mapping")])
def test_a_config_it_cannot_merge_is_left_alone(hh, text, why):
    hh.mkdir()
    (hh / "config.yaml").write_text(text)
    [action] = hermes.install()
    assert action.startswith("SKIP ") and why in action and (hh / "config.yaml").read_text() == text
    assert not (hh / "config.yaml.llm-router.bak").exists()


def test_a_symlinked_config_is_left_alone(hh, tmp_path):
    hh.mkdir()
    target = tmp_path / "dotfiles.yaml"
    target.write_text("model: x\n")
    (hh / "config.yaml").symlink_to(target)
    [action] = hermes.install()
    assert action.startswith("SKIP ") and "symlink" in action and target.read_text() == "model: x\n"


def test_a_broken_allowlist_is_reported_not_overwritten(hh):
    hh.mkdir()
    (hh / "shell-hooks-allowlist.json").write_text("{nope")
    actions = hermes.install()
    assert any("--accept-hooks" in a for a in actions) and (hh / "shell-hooks-allowlist.json").read_text() == "{nope"


def test_hermes_home_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "x"))
    assert hermes.hermes_home() == tmp_path / "x"
    monkeypatch.delenv("HERMES_HOME")
    assert hermes.config_path() == Path.home() / ".hermes" / "config.yaml"


# ── the CLI surface ──────────────────────────────────────────────────────────

def test_aliases_map_desktop_and_agent_to_the_one_installer():
    from llm_router.commands import install

    assert install._HOST_ALIASES["hermes-agent"] == install._HOST_ALIASES["hermes-desktop"] == "hermes"
    assert "hermes" in install._HOST_SNIPPETS


@pytest.mark.parametrize("alias", ["hermes", "hermes-agent", "hermes-desktop"])
def test_install_host_writes_through_every_alias(hh, alias, capsys):
    from llm_router.commands import install

    install._run_install(["--host", alias])
    assert "llm_router" in load(hh / "config.yaml")["mcp_servers"]
    assert "hermes mcp test llm_router" in capsys.readouterr().out


def test_host_all_skips_hermes_when_it_is_not_installed(hh, monkeypatch, capsys):
    from llm_router.commands import install

    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)
    from llm_router import host_detect
    monkeypatch.setattr(host_detect, "detect_hosts", lambda: {"pi": host_detect.HostInfo("pi", None, None)})
    monkeypatch.setattr(install, "_install_codex_files", lambda **_k: [])
    for name in ("_install_opencode_files", "_install_gemini_cli_files", "_install_copilot_cli_files", "_install_openclaw_files",
                 "_install_trae_files", "_install_factory_files", "_install_vscode_files", "_install_cursor_files",
                 "_install_windsurf_files", "_install_pi_files"):
        monkeypatch.setattr(install, name, lambda: [])
    install._install_host("all")
    assert "hermes: not detected" in capsys.readouterr().out and not (hh / "config.yaml").exists()


def test_uninstall_host_integrations_removes_hermes(hh):
    from llm_router.commands import install

    hermes.install()
    actions = install.uninstall_host_integrations()
    assert any("Removed the mcp_servers.llm_router entry" in a for a in actions) and any("Removed the llm-router pre_llm_call, pre_tool_call" in a for a in actions)
    assert "mcp_servers" not in (load(hh / "config.yaml") or {})


# ── the host loads it (isolated Hermes prefix; skipped when absent) ──────────

HERMES = os.environ.get("HERMES_BIN") or shutil.which("hermes")
REQUIRE = os.environ.get("HERMES_SMOKE_REQUIRED", "") not in ("", "0", "false", "no")


@pytest.fixture(scope="module")
def smoke(tmp_path_factory):
    if HERMES is None or not Path(HERMES).exists():
        if REQUIRE:
            pytest.fail("HERMES_SMOKE_REQUIRED is set but no hermes binary (HERMES_BIN / PATH)")
        pytest.skip("no hermes binary (set HERMES_BIN to an isolated install; HERMES_SMOKE_REQUIRED=1 makes this a failure)")
    home = tmp_path_factory.mktemp("hermes_smoke_home")
    src = str(Path(llm_router.__file__).resolve().parents[1])
    env = {
        "HOME": str(home), "LLM_ROUTER_HOME": str(home / ".llm-router"), "NO_COLOR": "1",
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), str(Path(HERMES).parent), "/usr/bin", "/bin"]),
        "LLM_ROUTER_NO_DETACHED_SPAWN": "1", "PYTHONDONTWRITEBYTECODE": "1",
        **{k: "http://127.0.0.1:9" for k in ("OLLAMA_HOST", "OLLAMA_URL", "OLLAMA_BASE_URL", "OLLAMA_API_BASE")},
        "OPENAI_BASE_URL": "http://127.0.0.1:9", "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "PYTHONPATH": guard_pythonpath(src),
    }
    assert shutil.which("llm-router", path=env["PATH"]), "llm-router not on the child PATH"
    run = lambda argv: subprocess.run(argv, env=env, cwd=home, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)  # noqa: E731
    out = {"home": home, "install": run(["llm-router", "install", "--host", "hermes"])}
    out["mcp"] = run([HERMES, "mcp", "test", "llm_router"])
    out["hooks"] = run([HERMES, "hooks", "list"])
    payload = home / "payload.json"
    payload.write_text(json.dumps({"user_message": LONG_ASK, "session_id": "smoke1"}))  # kwargs, as invoke_hook passes them
    out["fire"] = run([HERMES, "hooks", "test", "pre_llm_call", "--payload-file", str(payload)])
    out["veto"] = run([HERMES, "hooks", "test", "pre_tool_call", "--for-tool", "web_search", "--payload-file", str(payload)])
    for key in ("install", "mcp", "hooks", "fire", "veto"):
        print(f"--- {key} rc={out[key].returncode}\n{out[key].stdout}{out[key].stderr}")
    return out


def test_host_wrote_config_the_isolated_hermes_can_read(smoke):
    cfg = yaml.safe_load((smoke["home"] / ".hermes" / "config.yaml").read_text())
    assert "llm_router" in cfg["mcp_servers"] and set(cfg["hooks"]) == {"pre_llm_call", "pre_tool_call"}


def test_hermes_mcp_test_connects_to_llm_router(smoke):
    assert smoke["mcp"].returncode == 0, smoke["mcp"].stdout + smoke["mcp"].stderr
    assert "Connected" in smoke["mcp"].stdout and "Tools discovered" in smoke["mcp"].stdout


def test_hermes_lists_both_hooks_as_approved(smoke):
    text = smoke["hooks"].stdout
    assert "pre_llm_call" in text and "pre_tool_call" in text and "hermes-hook.py" in text


def test_hermes_runs_our_hook_and_gets_context_back(smoke):
    text = smoke["fire"].stdout
    assert smoke["fire"].returncode == 0 and "ROUTE:" in text, text + smoke["fire"].stderr


def test_hermes_applies_our_veto_to_a_held_tool(smoke):
    text = smoke["veto"].stdout
    assert smoke["veto"].returncode == 0 and '"action": "block"' in text and "mcp__llm_router__llm" in text, text
