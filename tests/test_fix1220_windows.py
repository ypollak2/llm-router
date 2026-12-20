"""FIX1220-WINDOWS: the parts of llm-router that run on a Windows machine must not need POSIX.

Four defects, one test each (all four fail on the commit before this change):
  1. POSIX-only modules (fcntl, pwd, resource, termios, tty) imported with no guard.
  2. Text files opened in the machine's default encoding (cp1252 on Windows).
  3. Console output that cp1252 cannot encode (box drawing, check marks).
  4. A hook command whose interpreter path holds a space, which PowerShell cannot run.

Windows itself is covered by the `windows-hooks` job in .github/workflows/ci.yml. These
tests simulate the Windows side on any OS, so a regression shows up in the ordinary run.
"""

from __future__ import annotations

import ast
import builtins
import json
import os
import pathlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests._child_ollama_guard import guard_pythonpath

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PKG = SRC / "llm_router"

# What Windows lacks. Setting sys.modules[name] = None makes `import name` raise ImportError.
POSIX_ONLY = ("fcntl", "pwd", "grp", "resource", "termios", "tty")

# Every module the install, the hooks, the CLI and the MCP server start import, plus the
# ones that hold the POSIX imports found by the A2 scan (SCAN.md A2-7).
MODULES = (
    "llm_router.install_hooks",
    "llm_router.cli",
    "llm_router.commands.install",
    "llm_router.commands.verify",
    "llm_router.file_lock",
    "llm_router.redo_label",
    "llm_router.toolkit.sandbox",
    "llm_router.check_sandbox",
    "llm_router.discovery_rescan",
    "llm_router.verify_queue",
    "llm_router.proxy.shadow_text",
    "llm_router.local_check.runner",
    "llm_router.statusline_tick",
    "llm_router.statusline_segments",
    "llm_router.local_profile",
    "llm_router.context_summary",
    "llm_router.text_job_bind.engine",
)


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_ROUTER_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        LLM_ROUTER_HOME=str(home / ".llm-router"),
        LLM_ROUTER_CLAUDE_DIR=str(home / ".claude"),
        PYTHONPATH=guard_pythonpath(str(SRC)),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.update(extra)
    return env


def _python(code: str, home: Path, cwd: Path | None = None, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", textwrap.dedent(code)],
        env=_env(home, **extra),
        cwd=cwd or home,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


_BLOCK = f"import sys\nfor _m in {POSIX_ONLY!r}:\n    sys.modules[_m] = None\n"


# 1. POSIX-only imports ---------------------------------------------------------------


@pytest.mark.parametrize("module", MODULES)
def test_module_imports_when_the_posix_modules_are_missing(tmp_path, module):
    r = _python(_BLOCK + f"import importlib; importlib.import_module({module!r}); print('IMPORTED')", tmp_path)
    assert r.returncode == 0 and "IMPORTED" in r.stdout, r.stderr[-800:]


def test_posix_only_calls_are_safe_no_ops_without_the_posix_modules(tmp_path):
    code = _BLOCK + textwrap.dedent(
        """
        from llm_router import check_sandbox, discovery_rescan
        from llm_router.toolkit import sandbox

        sandbox.make_preexec(1, 0, 1024)()           # no rlimit: must not raise
        check_sandbox.resource_limiter()()
        assert isinstance(check_sandbox._account_home(), str)
        first = discovery_rescan._claim_attempt(1000.0, 60.0)
        second = discovery_rescan._claim_attempt(1010.0, 60.0)
        print("CLAIMS", first, second)
        """
    )
    r = _python(code, tmp_path)
    assert r.returncode == 0, r.stderr[-800:]
    assert "CLAIMS True False" in r.stdout, r.stdout


# 2. UTF-8 text I/O -------------------------------------------------------------------


def _force_cp1252_default(monkeypatch) -> None:
    """Python 3.11-3.14 on Windows: a text open with no encoding= uses the ANSI code page."""
    real_read, real_write = pathlib.Path.read_text, pathlib.Path.write_text
    real_open, real_builtin_open = pathlib.Path.open, builtins.open

    def read_text(self, encoding=None, errors=None):
        return real_read(self, encoding=encoding or "cp1252", errors=errors)

    def write_text(self, data, encoding=None, errors=None, newline=None):
        return real_write(self, data, encoding=encoding or "cp1252", errors=errors, newline=newline)

    def path_open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if "b" not in mode and encoding is None:
            encoding = "cp1252"
        return real_open(self, mode, buffering, encoding, errors, newline)

    def builtin_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, *a, **k):
        if isinstance(mode, str) and "b" not in mode and encoding is None:
            encoding = "cp1252"
        return real_builtin_open(file, mode, buffering, encoding, errors, newline, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(pathlib.Path, "write_text", write_text)
    monkeypatch.setattr(pathlib.Path, "open", path_open)
    monkeypatch.setattr(builtins, "open", builtin_open)


def test_mcp_config_merge_keeps_non_ascii_under_a_cp1252_default(monkeypatch, tmp_path):
    from llm_router import cli

    config = tmp_path / "mcp.json"
    # Hebrew: its UTF-8 bytes include 0x9d, which cp1252 cannot decode.
    config.write_bytes(json.dumps({"mcpServers": {"\u05e9\u05dc\u05d5\u05dd": {"command": "x"}}}, ensure_ascii=False).encode("utf-8"))
    _force_cp1252_default(monkeypatch)
    cli._merge_json_mcp_block(config, "llm_router", {"command": "llm-router"})
    data = json.loads(config.read_bytes().decode("utf-8"))
    assert "\u05e9\u05dc\u05d5\u05dd" in data["mcpServers"]
    assert data["mcpServers"]["llm_router"] == {"command": "llm-router"}


# Files whose text I/O must name its encoding. The settings.json readers and writers are
# deliberately left out: the CLAUDE_CONFIG_DIR / utf-8-sig change owns them.
_ENCODING_FILES = (
    [PKG / "install_hooks.py", PKG / "cli.py", PKG / "commands" / "install.py"]
    + sorted((PKG / "hooks").glob("*.py"))
)
_NOT_TEXT_OPEN_RECEIVERS = {"os", "webbrowser", "tarfile", "zipfile", "gzip", "bz2", "lzma", "socket", "sqlite3"}


def _text_opens_without_encoding(path: Path) -> list[str]:
    tree = ast.parse(path.read_bytes())
    owned = {  # the settings.json load/save: the CLAUDE_CONFIG_DIR / utf-8-sig change owns them
        id(inner)
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef) and fn.name in ("_load_settings", "_save_settings")
        for inner in ast.walk(fn)
    }
    found = []
    for node in ast.walk(tree):
        if id(node) in owned:
            continue
        if not isinstance(node, ast.Call) or any(k.arg in ("encoding", None) for k in node.keywords):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        receiver = ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""
        if "settings" in receiver or receiver == "_kit":  # _kit.read_text is not a Path method
            continue
        if name in ("read_text", "write_text") and isinstance(func, ast.Attribute):
            found.append(f"{path.name}:{node.lineno} {name}")
        elif name == "open" and receiver not in _NOT_TEXT_OPEN_RECEIVERS:
            index = 0 if isinstance(func, ast.Attribute) else 1
            mode = node.args[index].value if len(node.args) > index and isinstance(node.args[index], ast.Constant) else "r"
            if "b" not in str(mode):
                found.append(f"{path.name}:{node.lineno} open")
    return found


def test_text_opens_name_their_encoding():
    assert len(_ENCODING_FILES) > 20, "the check must find the hook files"
    bad = [hit for f in _ENCODING_FILES for hit in _text_opens_without_encoding(f)]
    assert not bad, "text I/O without encoding= (Windows reads it as cp1252):\n" + "\n".join(bad)


# 3. A console that cannot encode the output ---------------------------------------------


@pytest.mark.parametrize("entry", ["llm_router.install_hooks:main", "llm_router.onboard:main", "llm_router.quickstart:main"])
def test_console_entry_points_survive_a_cp1252_console(tmp_path, entry):
    module, func = entry.split(":")
    args = {"llm_router.install_hooks": ["ide", str(tmp_path)]}.get(module, ["--help"])
    code = f"import sys; sys.argv = ['x'] + {args!r}\nfrom {module} import {func} as m\nm()\n"
    r = _python(code, tmp_path, PYTHONIOENCODING="cp1252")
    assert "UnicodeEncodeError" not in r.stderr, r.stderr[-800:]


# 4. A hook command with a space in the interpreter path ---------------------------------


def test_windows_command_uses_the_short_path_for_a_spaced_part(monkeypatch):
    import llm_router.install_hooks as ih

    long_exe = "C:\\Program Files (x86)\\pipx\\venvs\\llm-routing\\Scripts\\python.exe"
    monkeypatch.setattr(ih, "_windows_short_path", lambda p: "C:/PROGRA~2/pipx/venvs/LLM-RO~1/Scripts/python.exe")
    command = ih._hook_command("C:/Users/runner/.claude/hooks/h.py", exe=long_exe, windows=True)
    assert command == "C:/PROGRA~2/pipx/venvs/LLM-RO~1/Scripts/python.exe C:/Users/runner/.claude/hooks/h.py"


def test_windows_command_keeps_quotes_when_there_is_no_short_path(monkeypatch):
    import llm_router.install_hooks as ih

    monkeypatch.setattr(ih, "_windows_short_path", lambda p: p)
    assert ih._quote_command_part("C:\\Program Files\\Python\\python.exe", windows=True, shorten=True) == '"C:/Program Files/Python/python.exe"'


def test_install_receipt_finds_a_windows_hook_registered_with_forward_slashes(tmp_path):
    """The command is registered as `C:/Users/...`; the installed path is `C:\\Users\\...`.
    The receipt called every Windows install an error (hook "not registered")."""
    from pathlib import PureWindowsPath

    from llm_router.commands.install import _unregistered

    registry = tmp_path / "settings.json"
    registry.write_bytes(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"command": 'C:/PROGRA~1/x/python.exe "C:/Users/Jane Doe/.claude/hooks/llm_router-session-end.py"'}]}]}}).encode())
    files = {
        "session-end.py": PureWindowsPath(r"C:\Users\Jane Doe\.claude\hooks\llm_router-session-end.py"),
        "absent.py": PureWindowsPath(r"C:\Users\Jane Doe\.claude\hooks\llm_router-absent.py"),
    }
    assert _unregistered(files, registry) == ["absent.py"]
