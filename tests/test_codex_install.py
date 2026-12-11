"""The Codex writer: config.toml MCP table, trusted hooks, AGENTS.md, legacy cleanup.

Codex 0.153 reads `~/.codex/config.toml` for MCP servers and silently skips any
hooks.json hook without a matching `[hooks.state."…"] trusted_hash` record. The
previous installers wrote config.yaml / config.json / rules/*.md / instructions.md,
none of which Codex reads, so Codex -> llm-router never worked for anyone.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from llm_router import codex_host, install_manifest
from llm_router.commands import install


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    # LLM_ROUTER_HOME now takes precedence over HOME/Path.home() (paths.py),
    # and the autouse isolation fixture exports it to a different tmp dir.
    # install_manifest.py resolves state via paths.state_path(), so it must
    # agree with the Path.home() patch above or uninstall can't find what
    # install wrote.
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / ".llm-router"))
    monkeypatch.setattr(
        "llm_router.install_hooks._build_mcp_entry",
        lambda: ({"command": "/opt/llm/bin/llm-router", "args": []}, []),
    )
    monkeypatch.setattr("llm_router.install_hooks._python_exe", lambda: "/opt/py/bin/python3")
    return tmp_path


def _toml(home):
    return (home / ".codex" / "config.toml").read_text()


def _hooks(home):
    return json.loads((home / ".codex" / "hooks.json").read_text())


# ── MCP ─────────────────────────────────────────────────────────────────────

def test_mcp_server_lands_in_config_toml_with_absolute_command(home):
    install._install_codex_files()
    entry = codex_host.read_mcp_server(_toml(home))
    assert entry["command"] == "/opt/llm/bin/llm-router" and entry["args"] == []
    assert not (home / ".codex" / "config.yaml").exists()
    assert not (home / ".codex" / "config.json").exists()


def test_routing_doors_are_auto_approved_for_codex_exec(home):
    """`codex exec` runs with approval policy "never"; an unapproved MCP tool fails
    with 'MCP tool call requires approval' instead of routing (observed live)."""
    import tomllib
    install._install_codex_files()
    tools = tomllib.loads(_toml(home))["mcp_servers"]["llm_router"]["tools"]
    assert tools["llm"] == {"approval_mode": "approve"}
    assert tools["llm_act"] == {"approval_mode": "approve"}
    assert "llm_router_admin" not in tools, "admin tools keep prompting"


def test_hand_edited_config_toml_survives_byte_for_byte(home):
    user = (
        '# mine\nmodel = "gpt-5.5"\nmodel_reasoning_effort = "medium"\n\n'
        '[model_providers.gemini]\nname = "Gemini"\nbase_url = "https://x/v1"\n\n'
        '[projects."/Users/me/proj"]\ntrust_level = "trusted"\n\n'
        '[mcp_servers.other_mcp]\ncommand = "/x/other_mcp"\nargs = []\n'
    )
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(user)
    install._install_codex_files()
    text = _toml(home)
    assert text.startswith(user)
    assert codex_host.read_mcp_server(text)["command"] == "/opt/llm/bin/llm-router"
    # the other MCP server is still there and still parses
    import tomllib
    assert tomllib.loads(text)["mcp_servers"]["other_mcp"]["command"] == "/x/other_mcp"


def test_missing_router_binary_warns_and_installs_nothing_unrunnable(home, monkeypatch):
    monkeypatch.setattr("llm_router.install_hooks._build_mcp_entry", lambda: (None, ["WARN no binary"]))
    actions = install._install_codex_files()
    assert any("WARN no binary" in a for a in actions)
    assert codex_host.read_mcp_server(_toml(home)) is None


# ── Hooks + trust ───────────────────────────────────────────────────────────

def test_hooks_are_registered_and_trusted(home):
    install._install_codex_files()
    doc = _hooks(home)
    route_cmd = f"/opt/py/bin/python3 {home}/.llm-router/hooks/codex-auto-route.py"
    post_cmd = f"/opt/py/bin/python3 {home}/.llm-router/hooks/codex-post-tool.py"
    stop_cmd = f"/opt/py/bin/python3 {home}/.llm-router/hooks/codex-stop.py"
    assert doc["hooks"]["UserPromptSubmit"] == [{"hooks": [{"type": "command", "command": route_cmd}]}]
    assert doc["hooks"]["PostToolUse"] == [{"matcher": "Bash", "hooks": [{"type": "command", "command": post_cmd}]}]
    assert doc["hooks"]["Stop"] == [{"hooks": [{"type": "command", "command": stop_cmd}]}]
    assert doc["hooks"]["PreToolUse"] == [{"hooks": [{"type": "command", "timeout": 30,
        "command": f"/opt/py/bin/python3 {home}/.llm-router/hooks/codex-pre-tool.py"}]}]
    assert (home / ".llm-router" / "hooks" / "codex-pre-tool.py").exists()
    assert (home / ".llm-router" / "hooks" / "codex-stop.py").exists()
    assert (home / ".llm-router" / "hooks" / "codex-auto-route.py").exists()
    assert (home / ".llm-router" / "hooks" / "llm_router_tool_surface.py").exists()

    hooks_json = home / ".codex" / "hooks.json"
    records = codex_host.read_trust_records(_toml(home))
    expected = codex_host.trust_records(hooks_json, doc)
    assert records == expected and len(records) == 4, "every hook we wrote must carry its trust record"
    assert records[f"{hooks_json}:user_prompt_submit:0:0"] == codex_host.hook_trust_hash(
        "UserPromptSubmit", {"type": "command", "command": route_cmd})


def test_existing_user_hooks_keep_their_index_and_are_not_trusted_by_us(home):
    (home / ".codex").mkdir()
    (home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/theirs.sh"}]}],
        "PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "/theirs2.sh"}]}],
    }}))
    install._install_codex_files()
    doc = _hooks(home)
    assert doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "/theirs.sh"
    assert "codex-auto-route.py" in doc["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"]
    records = codex_host.read_trust_records(_toml(home))
    hooks_json = home / ".codex" / "hooks.json"
    assert f"{hooks_json}:user_prompt_submit:1:0" in records
    assert f"{hooks_json}:post_tool_use:1:0" in records
    assert f"{hooks_json}:user_prompt_submit:0:0" not in records, "we must not vouch for someone else's hook"


def test_rerun_is_idempotent(home):
    install._install_codex_files()
    first_toml, first_hooks = _toml(home), _hooks(home)
    actions = install._install_codex_files()
    assert _toml(home) == first_toml
    assert _hooks(home) == first_hooks
    assert any("already" in a.lower() for a in actions)


def test_moved_python_updates_the_trust_record(home, monkeypatch):
    install._install_codex_files()
    old = codex_host.read_trust_records(_toml(home))
    monkeypatch.setattr("llm_router.install_hooks._python_exe", lambda: "/new/python3")
    install._install_codex_files()
    doc = _hooks(home)
    cmds = [h["command"] for g in doc["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    assert len(cmds) == 2, "a new interpreter path is a new hook entry, the old one is left for the user"
    new = codex_host.read_trust_records(_toml(home))
    assert set(old) < set(new)


def _all_hook_commands(doc):
    return [(event, h["command"]) for event, groups in doc["hooks"].items()
            for g in groups for h in g["hooks"]]


def test_every_codex_hook_runs_on_the_stable_interpreter(home):
    """CODEX-POSTTOOL-INTERP-1: PostToolUse was written as the bare script path; its
    `env python3` shebang resolved to a python without llm_router and the hook did nothing."""
    install._install_codex_files()
    cmds = _all_hook_commands(_hooks(home))
    assert {e for e, _ in cmds} == {"UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"}
    hooks_dir = f"{home}/.llm-router/hooks/"
    for event, cmd in cmds:
        interp, _, script = cmd.partition(" ")
        assert interp == "/opt/py/bin/python3", f"{event} hook does not run on the stable interpreter: {cmd!r}"
        assert script.startswith(hooks_dir) and script.endswith(".py"), (event, cmd)


def test_reinstall_rewrites_an_old_bare_post_tool_entry_in_place(home):
    post = f"{home}/.llm-router/hooks/codex-post-tool.py"
    (home / ".codex").mkdir()
    (home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {
        "PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "/theirs.sh"}]},
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": post}]}],
    }}))
    hooks_json = home / ".codex" / "hooks.json"
    (home / ".codex" / "config.toml").write_text(codex_host.upsert_toml_table(
        "", codex_host.hook_state_table(f"{hooks_json}:post_tool_use:1:0"), 'trusted_hash = "sha256:old"'))
    install._install_codex_files()
    doc = _hooks(home)
    assert doc["hooks"]["PostToolUse"] == [
        {"matcher": "Write", "hooks": [{"type": "command", "command": "/theirs.sh"}]},
        {"matcher": "Bash", "hooks": [{"type": "command", "command": f"/opt/py/bin/python3 {post}"}]},
    ], "the old entry is rewritten at its index, not duplicated"
    records = codex_host.read_trust_records(_toml(home))
    assert records == codex_host.trust_records(
        hooks_json, doc, only_commands={c for _, c in _all_hook_commands(doc) if c != "/theirs.sh"})
    assert len(records) == 4, "one trust record per hook of ours"
    assert records[f"{hooks_json}:post_tool_use:1:0"] == codex_host.hook_trust_hash(
        "PostToolUse", {"type": "command", "command": f"/opt/py/bin/python3 {post}"}, "Bash")
    assert f"{hooks_json}:post_tool_use:0:0" not in records
    header = codex_host.hook_state_table(f"{hooks_json}:post_tool_use:1:0")
    assert _toml(home).count(header) == 1, "the old entry's trust record is rewritten, not doubled"
    install._install_codex_files()
    assert _hooks(home) == doc, "a second run changes nothing"


def test_corrupt_hooks_json_is_left_alone(home):
    (home / ".codex").mkdir()
    (home / ".codex" / "hooks.json").write_text("{not json")
    actions = install._install_codex_files()
    assert (home / ".codex" / "hooks.json").read_text() == "{not json"
    assert any("not valid JSON" in a for a in actions)
    assert codex_host.read_trust_records(_toml(home)) == {}


# ── AGENTS.md ───────────────────────────────────────────────────────────────

def test_agents_md_block_is_upserted_and_user_text_preserved(home):
    (home / ".codex").mkdir()
    (home / ".codex" / "AGENTS.md").write_text("# House rules\n\nBe brief.\n")
    install._install_codex_files()
    text = (home / ".codex" / "AGENTS.md").read_text()
    assert text.startswith("# House rules\n\nBe brief.\n")
    assert codex_host.AGENTS_BLOCK_START in text and codex_host.AGENTS_BLOCK_END in text
    assert "llm_router" in text.lower() or "llm-router" in text.lower()
    assert not (home / ".codex" / "instructions.md").exists()
    assert not (home / ".codex" / "rules" / "llm_router.md").exists()
    install._install_codex_files()
    assert (home / ".codex" / "AGENTS.md").read_text().count(codex_host.AGENTS_BLOCK_START) == 1


# ── Legacy cleanup ──────────────────────────────────────────────────────────

def test_legacy_files_codex_never_read_are_cleaned(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.yaml").write_text("other: 1\n" + install._CODEX_LEGACY_YAML_BLOCK)
    (codex / "config.json").write_text(json.dumps({"mcpServers": {
        "other_mcp": {"command": "other_mcp", "args": []},
        "llm-router": {"command": "uvx", "args": ["claude-code-llm-router"]},
        "llm_router": {"command": "llm-router", "args": []},
    }}))
    (codex / "rules").mkdir()
    (codex / "rules" / "llm_router.md").write_text("<!-- llm_router-rules-version: 2 -->\n# rules\n")
    (codex / "rules" / "mine.md").write_text("keep\n")
    (codex / "instructions.md").write_text("<!-- llm_router-rules-version: 2 -->\n# rules\n")
    install_manifest.record("created_file", codex / "instructions.md")

    actions = install._install_codex_files()
    assert (codex / "config.yaml").read_text() == "other: 1\n"
    assert json.loads((codex / "config.json").read_text()) == {"mcpServers": {"other_mcp": {"command": "other_mcp", "args": []}}}
    assert not (codex / "rules" / "llm_router.md").exists()
    assert (codex / "rules" / "mine.md").exists()
    assert not (codex / "instructions.md").exists()
    assert sum(a.startswith("✓ Removed legacy") for a in actions) == 4


def test_legacy_cleanup_leaves_files_that_are_not_ours(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.yaml").write_text("mcp:\n  servers:\n    llm_router:\n      command: /custom\n")
    (codex / "instructions.md").write_text("# my own instructions mentioning llm_router\n")
    (codex / "rules").mkdir()
    (codex / "rules" / "llm_router.md").write_text("# hand-written\n")
    install._install_codex_files()
    assert "/custom" in (codex / "config.yaml").read_text()
    assert (codex / "instructions.md").read_text() == "# my own instructions mentioning llm_router\n"
    assert (codex / "rules" / "llm_router.md").read_text() == "# hand-written\n"


# ── Uninstall ───────────────────────────────────────────────────────────────

def test_uninstall_removes_only_what_we_wrote(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text('model = "gpt-5.5"\n\n[mcp_servers.other_mcp]\ncommand = "/x"\n')
    (codex / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/theirs"}]}]}}))
    (codex / "AGENTS.md").write_text("# mine\n")
    install._install_codex_files()
    install_manifest.apply_uninstall()

    text = _toml(home)
    assert 'model = "gpt-5.5"' in text and "[mcp_servers.other_mcp]" in text
    assert codex_host.read_mcp_server(text) is None
    assert codex_host.read_trust_records(text) == {}
    doc = _hooks(home)
    assert doc["hooks"]["Stop"] == [{"hooks": [{"type": "command", "command": "/theirs"}]}]
    assert doc["hooks"].get("UserPromptSubmit", []) == []
    assert (codex / "AGENTS.md").read_text() == "# mine\n"
    assert not (home / ".llm-router" / "hooks" / "codex-auto-route.py").exists()
    assert not (home / ".llm-router" / "hooks" / "codex-stop.py").exists()



def test_uninstall_takes_tool_tables_codex_wrote_itself(home):
    """"Always allow" in Codex writes [mcp_servers.llm_router.tools.<x>] that the
    manifest never recorded. Leaving it without the server table makes Codex
    refuse to start: config.toml:<line>:14 invalid transport."""
    install._install_codex_files()
    cfg = home / ".codex" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[mcp_servers.llm_router.tools.llm_set_profile]\napproval_mode = "approve"\n')
    install_manifest.apply_uninstall()
    assert "llm_router" not in _toml(home)


def test_install_without_binary_clears_orphaned_tool_tables(home, monkeypatch):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text('[mcp_servers.llm_router.tools.llm]\napproval_mode = "approve"\n')
    monkeypatch.setattr("llm_router.install_hooks._build_mcp_entry", lambda: (None, ["WARN no binary"]))
    actions = install._install_codex_files()
    assert "mcp_servers.llm_router" not in _toml(home)
    assert not codex_host.has_orphan_mcp_tables(_toml(home))
    assert any(a.startswith("✓ Removed orphaned") for a in actions)


# A dotted key whose value spans lines cannot be cut line by line without
# corrupting config.toml, so removal leaves it; the message must say so.
_UNREMOVABLE = '[a]\nk = 1\n\n[mcp_servers]\nllm_router.args = [\n  "x",\n]\n'


def test_install_without_binary_reports_orphans_it_could_not_remove(home, monkeypatch):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(_UNREMOVABLE)
    monkeypatch.setattr("llm_router.install_hooks._build_mcp_entry", lambda: (None, ["WARN no binary"]))
    actions = install._install_codex_files()
    assert not any("✓ Removed orphaned" in a for a in actions), actions
    assert any("⚠" in a and "by hand" in a for a in actions), actions
    assert "llm_router.args = [" in _toml(home)


def test_legacy_uninstall_clears_orphaned_tool_tables(home):
    """No manifest (a pre-manifest install, or one Codex extended): the legacy
    host cleanup is the only path that sees the tool tables Codex wrote."""
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(
        '[a]\nk = 1\n\n[mcp_servers.llm_router.tools.llm]\napproval_mode = "approve"\n')
    actions = install.uninstall_host_integrations()
    assert "llm_router" not in _toml(home)
    assert "[a]\nk = 1" in _toml(home)
    assert any(a.startswith("✓ Removed orphaned") for a in actions), actions


def test_legacy_uninstall_reports_orphans_it_could_not_remove(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(_UNREMOVABLE)
    actions = install.uninstall_host_integrations()
    assert not any("✓ Removed orphaned" in a for a in actions), actions
    assert any("⚠" in a and "by hand" in a for a in actions), actions
    assert _toml(home) == _UNREMOVABLE


# CODEX-2: a nested array line inside our table reads as a header to the
# line-based cut, so the cut output does not parse. Only the tomllib re-parse
# catches it; without it the corrupt text was written under a "✓ Removed".
_NESTED_ARRAY = '[a]\nk = 1\n\n[mcp_servers.llm_router.tools.x]\nw = [\n[1, 2]\n]\n'


def test_orphan_cleanup_refuses_an_edit_that_would_not_parse(home):
    import tomllib
    tomllib.loads(_NESTED_ARRAY)                      # valid before
    assert codex_host.has_orphan_mcp_tables(_NESTED_ARRAY)
    text, actions = install._clear_codex_orphan_tables(_NESTED_ARRAY, "config.toml")
    assert text == _NESTED_ARRAY
    assert len(actions) == 1 and actions[0].startswith("⚠") and "by hand" in actions[0], actions


def test_legacy_uninstall_leaves_a_nested_array_table_unchanged(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(_NESTED_ARRAY)
    actions = install.uninstall_host_integrations()
    assert _toml(home) == _NESTED_ARRAY
    assert not any("✓ Removed orphaned" in a for a in actions), actions
    assert any(a.startswith("⚠") and "by hand" in a for a in actions), actions


def test_manifest_replay_refuses_a_cut_that_would_not_parse(home):
    """CODEX-2: manifest replay of [mcp_servers.llm_router] wrote the cut
    unchecked and printed ✓. Same nested-array input, server table this time."""
    import tomllib
    install._install_codex_files()
    cfg = home / ".codex" / "config.toml"
    header = f"[{codex_host.MCP_TABLE}]\n"
    cfg.write_text(cfg.read_text().replace(header, header + "w = [\n[1, 2]\n]\n", 1))
    tomllib.loads(_toml(home))
    actions = install_manifest.apply_uninstall()
    after = _toml(home)
    tomllib.loads(after)                              # never left corrupt
    assert codex_host.read_mcp_server(after)["w"] == [[1, 2]]
    assert not any(f"✓ Removed [{codex_host.MCP_TABLE}]" in a for a in actions), actions
    assert any(a.startswith(f"⚠ [{codex_host.MCP_TABLE}] left in") and "by hand" in a for a in actions), actions


def test_manifest_replay_reports_a_multiline_dotted_key_it_left(home):
    """The recorded server rewritten in dotted form, args spanning lines: the cut
    takes `command` and leaves `args`, a server with no transport. Refuse it."""
    install._install_codex_files()
    cfg = home / ".codex" / "config.toml"
    rewritten = '[mcp_servers]\nllm_router.command = "/opt/llm/bin/llm-router"\nllm_router.args = [\n  "x",\n]\n'
    cfg.write_text(rewritten)
    actions = install_manifest.apply_uninstall()
    assert _toml(home) == rewritten
    assert any(a.startswith(f"⚠ [{codex_host.MCP_TABLE}] left in") and "entries would remain" in a
               for a in actions), actions


def test_reinstall_repairs_orphaned_tool_tables(home):
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text('[mcp_servers.llm_router.tools.llm_set_profile]\napproval_mode = "approve"\n')
    install._install_codex_files()
    entry = codex_host.read_mcp_server(_toml(home))
    assert entry["command"] == "/opt/llm/bin/llm-router"
    assert entry["tools"]["llm_set_profile"] == {"approval_mode": "approve"}

# ── Autodetect from the plain install ──────────────────────────────────────

def test_plain_install_wires_codex_when_detected(home, monkeypatch, capsys):
    from llm_router import host_detect, seats as S
    monkeypatch.setattr("llm_router.install_hooks.install", lambda force=False: ["claude ok"])
    monkeypatch.setattr("llm_router.install_hooks.install_claw_code", lambda: [])
    monkeypatch.setattr("llm_router.install_hooks.claw_code_settings_path", lambda: None)
    monkeypatch.setattr("llm_router.install_hooks.check_api_keys", lambda: [])
    monkeypatch.setattr(host_detect, "detect_hosts", lambda **kw: {
        "claude-code": host_detect.HostInfo("claude-code", "/bin/claude", None),
        "codex": host_detect.HostInfo("codex", "/bin/codex", None),
        "gemini-cli": host_detect.HostInfo("gemini-cli", None, None),
    })
    fake = S.Seats(claude=S.Seat(kind="claude.ai", plan="max"), codex=S.Seat(kind="chatgpt", plan="pro"),
                   detected_at="2026-09-04T00:00:00+00:00")
    monkeypatch.setattr(S, "refresh_seats", lambda **kw: fake)
    hook_files = install._receipt_hook_files  # the fake Claude install writes no hook files (P212-1)
    monkeypatch.setattr(install, "_receipt_hook_files", lambda h: {} if h == "claude-code" else hook_files(h))

    install._run_install([])
    out = capsys.readouterr().out
    assert "Codex CLI detected" in out
    assert codex_host.read_mcp_server(_toml(home)) is not None
    assert "Seats" in out and "claude.ai(max)" in out and "free bucket: claude, codex" in out
    assert "Every Claude Code and Codex CLI session" in out


def test_plain_install_marks_a_carried_seat(home, monkeypatch, capsys):
    """MAP-FIX-2d: an install that cannot find the claude CLI saves the seat another
    process saw connected 10 min ago (the carry). The Seats summary and the free-bucket
    line mark it "(carried)"; the codex seat it sees itself prints as before."""
    import time
    from datetime import datetime, timezone

    from llm_router import host_detect, seats as S
    monkeypatch.setattr("llm_router.install_hooks.install", lambda force=False: ["claude ok"])
    monkeypatch.setattr("llm_router.install_hooks.install_claw_code", lambda: [])
    monkeypatch.setattr("llm_router.install_hooks.claw_code_settings_path", lambda: None)
    monkeypatch.setattr("llm_router.install_hooks.check_api_keys", lambda: [])
    monkeypatch.setattr(host_detect, "detect_hosts", lambda **kw: {})
    seen = datetime.fromtimestamp(time.time() - 600, tz=timezone.utc).isoformat()
    codex = S.Seat(kind="chatgpt", plan="pro")
    S.save_seats(S.Seats(claude=S.Seat(kind="claude.ai", plan="max"), codex=codex, detected_at=seen))
    blind = S.Seats(claude=S.Seat(reason="claude CLI not found"), codex=codex,
                    detected_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(S, "detect_seats", lambda **_kw: blind)

    install._run_install([])
    out = capsys.readouterr().out
    assert "claude=claude.ai(max) (carried) · codex=chatgpt(pro) · " in out
    assert "free bucket: claude (carried), codex" in out
    assert S.load_seats().claude.status == "connected"         # the carry is still saved


def test_plain_install_skips_codex_with_no_hosts_or_when_absent(home, monkeypatch, capsys):
    from llm_router import host_detect
    monkeypatch.setattr("llm_router.install_hooks.install", lambda force=False: [])
    monkeypatch.setattr("llm_router.install_hooks.install_claw_code", lambda: [])
    monkeypatch.setattr("llm_router.install_hooks.claw_code_settings_path", lambda: None)
    monkeypatch.setattr("llm_router.install_hooks.check_api_keys", lambda: [])
    monkeypatch.setattr("llm_router.seats.refresh_seats", lambda **kw: (_ for _ in ()).throw(OSError("no")))
    present = {"codex": host_detect.HostInfo("codex", "/bin/codex", None),
               "claude-code": host_detect.HostInfo("claude-code", None, None),
               "gemini-cli": host_detect.HostInfo("gemini-cli", None, None)}
    monkeypatch.setattr(host_detect, "detect_hosts", lambda **kw: present)
    install._run_install(["--no-hosts"])
    assert not (home / ".codex" / "config.toml").exists()

    absent = {k: host_detect.HostInfo(k, None, None) for k in present}
    monkeypatch.setattr(host_detect, "detect_hosts", lambda **kw: absent)
    install._run_install([])
    assert not (home / ".codex" / "config.toml").exists()
    assert "Codex CLI detected" not in capsys.readouterr().out
