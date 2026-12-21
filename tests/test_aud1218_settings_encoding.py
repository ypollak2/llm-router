"""AUD1218-SETTINGS-ENCODING: the installer reads Claude's settings.json as UTF-8 (BOM allowed), writes UTF-8,
and never replaces a settings file it could not read.

Before the fix:
- the file was read and written in the machine's default encoding. On Western Windows (cp1252) ``José`` came
  back as ``JosÃ©`` with no error, and a Hebrew value killed the install with ``UnicodeDecodeError``;
- a UTF-8 BOM (Notepad, PowerShell 5 ``Out-File -Encoding utf8``) made ``_load_settings()`` return ``{}``,
  and the installer then wrote a file holding only its own entries over the user's settings;
- ``.claude.json`` with a BOM was replaced the same way, with no backup.

``forced_cp1252`` simulates the Windows default on any OS, so these tests fail on the old code on Linux and
macOS too. ``test_non_ascii_survives_the_real_default_encoding`` is the same check with no simulation; it
only means something on Windows, so it is skipped elsewhere.
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

import llm_router.install_hooks as ih

BOM = b"\xef\xbb\xbf"
USER_SETTINGS = {"permissions": {"allow": ["Bash(git status)"]}, "model": "opus", "env": {"MY_VAR": "1"}}


@pytest.fixture
def claude_home(tmp_path, monkeypatch):
    """An install target under tmp_path (the supported override), with settings.json and .claude.json inside."""
    home = tmp_path / "claude"
    home.mkdir()
    monkeypatch.setattr(ih, "_CLAUDE_DIR", home)
    monkeypatch.setattr(ih, "_CLAUDE_JSON_PATH", tmp_path / ".claude.json")
    return home


@pytest.fixture
def forced_cp1252(monkeypatch):
    """Path.read_text / write_text use cp1252 whenever the caller passes no encoding: the default of Python
    3.11-3.14 on Western Windows without PYTHONUTF8. A caller that passes ``encoding=`` is untouched."""
    real_read, real_write = pathlib.Path.read_text, pathlib.Path.write_text

    def read_text(self, encoding=None, errors=None, **kw):
        return real_read(self, encoding=encoding or "cp1252", errors=errors, **kw)

    def write_text(self, data, encoding=None, errors=None, **kw):
        return real_write(self, data, encoding=encoding or "cp1252", errors=errors, **kw)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(pathlib.Path, "write_text", write_text)


def _tree(root: pathlib.Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _round_trip() -> None:
    """What install() does to settings.json: load, add its entries, save."""
    settings = ih._load_settings()
    settings.setdefault("hooks", {})
    ih._save_settings(settings)


# ── BOM ──────────────────────────────────────────────────────────────────────────────────────────────

def test_bom_settings_keys_survive_an_install(claude_home):
    path = claude_home / "settings.json"
    path.write_bytes(BOM + json.dumps(USER_SETTINGS).encode("utf-8"))

    ih.install()

    after = json.loads(path.read_bytes().decode("utf-8-sig"))
    for key, value in USER_SETTINGS.items():
        assert after.get(key) == value, f"the user's {key!r} was lost: {sorted(after)}"
    assert after["hooks"], "the install did not register its hooks"
    assert not list(claude_home.glob("settings.json.corrupt.*")), "a readable file was treated as corrupt"


def test_bom_claude_json_keeps_claude_codes_own_state(claude_home, tmp_path):
    path = tmp_path / ".claude.json"
    own_state = {"oauthAccount": {"present": True}, "projects": {"/work": {"history": ["x"]}}}
    path.write_bytes(BOM + json.dumps(own_state).encode("utf-8"))

    ih._install_claude_code_cli({"command": "llm-router", "args": []})

    after = json.loads(path.read_bytes().decode("utf-8-sig"))
    assert after["oauthAccount"] == own_state["oauthAccount"] and after["projects"] == own_state["projects"]
    assert after["mcpServers"]["llm_router"] == {"command": "llm-router", "args": []}


# ── a file that does not parse: stop, change nothing ───────────────────────────────────────────────

INVALID = b'{"permissions": {"allow": ["Bash(git status)"]},, "model": "opus"}\n'


def test_invalid_json_stops_the_install_and_leaves_the_file_alone(claude_home):
    path = claude_home / "settings.json"
    path.write_bytes(INVALID)
    before_tree = _tree(claude_home)

    with pytest.raises(Exception) as caught:  # the old code raises nothing here: that is the bug
        ih.install()

    assert type(caught.value).__name__ == "SettingsUnreadable"
    assert path.read_bytes() == INVALID
    assert _tree(claude_home) == before_tree, "something was written before the install stopped"
    message = str(caught.value)
    assert str(path) in message and "Nothing was changed" in message and "\n" not in message


def test_undecodable_settings_stop_the_install_too(claude_home):
    path = claude_home / "settings.json"
    raw = b'{"env": {"NOTE": "\xff\xfe not utf-8"}}'
    path.write_bytes(raw)
    with pytest.raises(Exception) as caught:
        ih.install()
    assert type(caught.value).__name__ == "SettingsUnreadable"
    assert path.read_bytes() == raw


def test_install_hooks_entry_point_prints_one_line_and_exits_1(claude_home, tmp_path, monkeypatch, capsys):
    path = claude_home / "settings.json"
    path.write_bytes(INVALID)
    work = tmp_path / "empty-cwd"  # not a project root: the entry point must not write IDE configs anywhere real
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(sys, "argv", ["llm_router-install-hooks"])

    with pytest.raises(SystemExit) as caught:
        ih.main()

    assert caught.value.code == 1
    err = capsys.readouterr().err.strip()
    assert err.count("\n") == 0 and str(path) in err and "Nothing was changed" in err
    assert path.read_bytes() == INVALID


def test_llm_router_install_stops_before_any_host_is_wired(claude_home, monkeypatch, capsys):
    """`llm-router install --auto`: one plain line, exit 1, nothing written. (On the old code the first line
    fails, so the old full install never runs inside this test.)"""
    assert issubclass(ih.SettingsUnreadable, Exception)
    from llm_router import cli

    path = claude_home / "settings.json"
    path.write_bytes(INVALID)
    before_tree = _tree(claude_home)
    monkeypatch.setattr(sys, "argv", ["llm-router", "install", "--auto"])

    with pytest.raises(SystemExit) as caught:
        cli.main()

    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert str(path) in captured.err and "Nothing was changed" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == INVALID and _tree(claude_home) == before_tree


def test_invalid_claude_json_is_left_alone_with_a_warning(claude_home, tmp_path):
    path = tmp_path / ".claude.json"
    raw = b'{"oauthAccount": {"present": true},, }'
    path.write_bytes(raw)

    actions = ih._install_claude_code_cli({"command": "llm-router", "args": []})

    assert path.read_bytes() == raw
    assert len(actions) == 1 and actions[0].startswith("WARNING") and str(path) in actions[0]


def test_an_empty_settings_file_is_still_an_empty_dict(claude_home):
    (claude_home / "settings.json").write_bytes(b"")
    assert ih._load_settings() == {}


# ── non-ASCII content under a non-UTF-8 default encoding ────────────────────────────────────────────

def test_non_ascii_path_is_not_corrupted_under_a_cp1252_default(claude_home, forced_cp1252):
    """Old code: no error, and ``José`` is saved back as ``JosÃ©``."""
    path = claude_home / "settings.json"
    user = {"permissions": {"additionalDirectories": ["C:/Users/José/work"]}}
    path.write_bytes(json.dumps(user, ensure_ascii=False).encode("utf-8"))

    _round_trip()

    after = json.loads(path.read_bytes().decode("utf-8"))
    assert after["permissions"] == user["permissions"]


def test_hebrew_value_does_not_kill_the_install_under_a_cp1252_default(claude_home, forced_cp1252):
    """Old code: ``UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d``."""
    path = claude_home / "settings.json"
    user = {"env": {"NOTE": "שלום"}}
    path.write_bytes(json.dumps(user, ensure_ascii=False).encode("utf-8"))

    _round_trip()

    assert json.loads(path.read_bytes().decode("utf-8"))["env"] == user["env"]


@pytest.mark.skipif(sys.platform != "win32", reason="the real default encoding is only non-UTF-8 on Windows")
def test_non_ascii_survives_the_real_default_encoding(claude_home):
    path = claude_home / "settings.json"
    user = {"permissions": {"additionalDirectories": ["C:/Users/José/work"]}, "env": {"NOTE": "שלום"}}
    path.write_bytes(json.dumps(user, ensure_ascii=False).encode("utf-8"))

    _round_trip()

    after = json.loads(path.read_bytes().decode("utf-8"))
    assert after["permissions"] == user["permissions"] and after["env"] == user["env"]
