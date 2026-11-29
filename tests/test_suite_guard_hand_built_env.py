"""SUITE-GUARD-2: a child Python started by a test keeps the live-Ollama guard (static scan, no subprocess).

2026-11-29 01:43Z the child guard of tests/_child_ollama_guard.py was bypassed twice over: hook_env() rebuilt
PYTHONPATH from ``src`` alone, and the canary wrote its own ``sitecustomize.py`` that shadowed the guard's.
The playwright-compress.py cases loaded a 24B model on the live :11434 and the :11435 runner died of Metal OOM.

These tests read the source of tests/ with ``ast`` and start no process.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _bind_support, _child_ollama_guard as guard

TESTS = Path(__file__).resolve().parent
HELPERS = ("guard_pythonpath", "guarded_sitecustomize")

#: file -> why a PYTHONPATH it builds may leave the guard dir out. A file listed here is not scanned for
#: PYTHONPATH; an entry that no longer matches a file with such a site fails the test (no stale entries).
PYTHONPATH_EXCEPTIONS: dict[str, str] = {
    "_child_ollama_guard.py": "the guard itself prepends its dir",
    "test_suite_guard_hand_built_env.py": "this scanner",
    "test_sec002_untrusted_endpoints.py": "setenv(\"PYTHONPATH\", <its own current value>) only so monkeypatch restores it; "
                                          "no value changes, and the child it later spawns is a .env-loader probe",
    "test_synthetic_replay.py": "the child's PYTHONPATH holds only the replay netguard as sitecustomize; the child "
                                "connects to its own listener, one closed ephemeral port and example.org, and that guard "
                                "refuses every address off its allowlist (a prepended Ollama guard would shadow it)",
}

#: file -> why a ``sitecustomize.py`` it writes need not carry the guard.
SITECUSTOMIZE_EXCEPTIONS: dict[str, str] = {
    "_child_ollama_guard.py": "the guard itself",
    "test_suite_guard_hand_built_env.py": "this scanner",
    "test_synthetic_replay.py": "writes scripts/_replay_netguard.py itself as sitecustomize (a module with a docstring "
                                "and its own imports, so it cannot be composed); that guard refuses every connection "
                                "off its allowlist, and the child connects only to a local listener, a closed port and "
                                "example.org",
    "test_toolkit_verifier_integrity.py": "the file IS the attack under test (a workspace src/sitecustomize.py the "
                                          "verifier must detect); composing would change the artifact. Its child runs a "
                                          "toy `add` project's pytest in the verifier's scrubbed env, never llm_router",
}


def _files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("*.py") if "__pycache__" not in p.parts)


def _mentions_helper(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in HELPERS:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in HELPERS:
            return True
    return False


def _is_const(node: ast.AST, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def pythonpath_sites(tree: ast.AST) -> list[tuple[int, ast.AST | None]]:
    """(line, value expression) of every place the source sets a PYTHONPATH: a dict key, a keyword argument,
    ``env["PYTHONPATH"] = ...`` or ``setenv("PYTHONPATH", ...)``. ``None`` when the value is not an expression
    here (a pop or a delete does not set one)."""
    out: list[tuple[int, ast.AST | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            out += [(k.lineno, v) for k, v in zip(node.keys, node.values) if k is not None and _is_const(k, "PYTHONPATH")]
        elif isinstance(node, ast.Call):
            out += [(kw.value.lineno, kw.value) for kw in node.keywords if kw.arg == "PYTHONPATH"]
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "setenv" and len(node.args) >= 2 and _is_const(node.args[0], "PYTHONPATH"):
                out.append((node.lineno, node.args[1]))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Subscript) and _is_const(t.slice, "PYTHONPATH"):
                    out.append((node.lineno, node.value))
    return out


def sitecustomize_writes(tree: ast.AST) -> list[tuple[int, ast.AST | None]]:
    """(line, written text) of every ``<path ending in "sitecustomize.py">.write_text(text)`` / ``open(...).write``."""
    out: list[tuple[int, ast.AST | None]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("write_text", "write_bytes")):
            continue
        if any(isinstance(s, ast.Constant) and s.value == "sitecustomize.py" for s in ast.walk(node.func.value)):
            out.append((node.lineno, node.args[0] if node.args else None))
    return out


def _scan() -> tuple[dict[str, list[int]], dict[str, list[int]], int]:
    bad_path: dict[str, list[int]] = {}
    bad_site: dict[str, list[int]] = {}
    seen = 0
    for path in _files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = str(path.relative_to(TESTS))
        for line, value in pythonpath_sites(tree):
            seen += 1
            if rel not in PYTHONPATH_EXCEPTIONS and not (value is not None and _mentions_helper(value)):
                bad_path.setdefault(rel, []).append(line)
        for line, value in sitecustomize_writes(tree):
            seen += 1
            if rel not in SITECUSTOMIZE_EXCEPTIONS and not (value is not None and _mentions_helper(value)):
                bad_site.setdefault(rel, []).append(line)
    return bad_path, bad_site, seen


def test_the_scan_finds_something_to_check():
    """An empty scan passes everything: the scanner must see the sites known to exist."""
    _, _, seen = _scan()
    assert seen >= 20, seen
    canary = ast.parse((TESTS / "test_bind_hooks_stdout_canary.py").read_text(encoding="utf-8"))
    assert sitecustomize_writes(canary) and pythonpath_sites(canary)
    support = ast.parse((TESTS / "_bind_support.py").read_text(encoding="utf-8"))
    assert pythonpath_sites(support)


def test_every_pythonpath_a_test_builds_keeps_the_guard_dir():
    bad, _, _ = _scan()
    assert not bad, (
        "PYTHONPATH set without tests._child_ollama_guard.guard_pythonpath(...) -- a child on it can reach the live "
        f"Ollama. Wrap the value, or add the file to PYTHONPATH_EXCEPTIONS with a reason: {bad}"
    )


def test_every_sitecustomize_a_test_writes_carries_the_guard():
    _, bad, _ = _scan()
    assert not bad, (
        "sitecustomize.py written without tests._child_ollama_guard.guarded_sitecustomize(...) -- it shadows the "
        f"guard's. Compose it, or add the file to SITECUSTOMIZE_EXCEPTIONS with a reason: {bad}"
    )


def test_exceptions_name_files_that_still_need_them():
    stale = []
    for rel in PYTHONPATH_EXCEPTIONS:
        tree = ast.parse((TESTS / rel).read_text(encoding="utf-8"))  # FileNotFoundError = a stale name
        if not pythonpath_sites(tree) and rel not in ("_child_ollama_guard.py", "test_suite_guard_hand_built_env.py"):
            stale.append(rel)
    for rel in SITECUSTOMIZE_EXCEPTIONS:
        tree = ast.parse((TESTS / rel).read_text(encoding="utf-8"))
        if not sitecustomize_writes(tree) and rel not in ("_child_ollama_guard.py", "test_suite_guard_hand_built_env.py"):
            stale.append(rel)
    assert not stale, f"exceptions that no longer match a site: {stale}"
    assert all(reason.strip() for reason in (*PYTHONPATH_EXCEPTIONS.values(), *SITECUSTOMIZE_EXCEPTIONS.values()))


def test_guard_pythonpath_prepends_the_guard_dir_once(monkeypatch, tmp_path):
    monkeypatch.setenv(guard.FLAG, "1")
    monkeypatch.setenv(guard.DIR_ENV, str(tmp_path / "g"))
    out = guard.guard_pythonpath(os.pathsep.join(["/a", str(tmp_path / "g"), "/b"]))
    assert out.split(os.pathsep) == [str(tmp_path / "g"), "/a", "/b"]
    assert guard.guard_pythonpath("") == str(tmp_path / "g")
    monkeypatch.delenv(guard.FLAG)
    assert guard.guard_pythonpath("/a") == "/a"  # a requires_ollama test: the guard is off, the path is untouched


def test_the_live_guard_dir_is_exported_and_blocks_whatever_the_env_says():
    assert os.environ.get(guard.FLAG) == "1"
    text = (Path(os.environ[guard.DIR_ENV]) / "sitecustomize.py").read_text()
    assert "live Ollama connection blocked in tests" in text and "if True:" in text  # env check baked in
    assert repr(os.environ[guard.LOG_ENV]) in text  # a hand-built env has no SUITE_OLLAMA_REFUSAL_LOG: the path is baked in too


def _connect_name(env: dict[str, str]) -> str:
    """Name of ``socket.socket.connect`` in a child, read without opening any connection."""
    r = subprocess.run([sys.executable, "-c", "import socket; print(socket.socket.connect.__name__)"],
                       capture_output=True, text=True, env=env, timeout=30)
    return r.stdout.strip()


def test_a_hand_built_env_with_guard_pythonpath_is_guarded_without_the_flag():
    """The shape of the 2026-11-29 bypass: an env that carries only PATH and PYTHONPATH. Read by function name, so this
    test never connects to a live port."""
    bare = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    assert _connect_name(bare) == "connect"  # control: the unguarded child
    assert _connect_name({**bare, "PYTHONPATH": guard.guard_pythonpath("")}) == "_connect"


def test_a_shim_sitecustomize_written_with_guarded_sitecustomize_keeps_the_guard(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(guard.guarded_sitecustomize("import builtins\nbuiltins.SHIM_RAN = 1\n"))
    bare = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    code = "import builtins, socket; print(socket.socket.connect.__name__, getattr(builtins, 'SHIM_RAN', 0))"
    run = lambda pp: subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,  # noqa: E731
                                    env={**bare, "PYTHONPATH": pp}, timeout=30).stdout.split()
    assert run(guard.guard_pythonpath("", ahead=str(shim))) == ["_connect", "1"]
    # control: the old shape (shim alone ahead of an unguarded path) loses the guard
    old = tmp_path / "old"
    old.mkdir()
    (old / "sitecustomize.py").write_text("import builtins\nbuiltins.SHIM_RAN = 1\n")
    assert run(str(old)) == ["connect", "1"]


def test_hook_env_keeps_the_guard_dir_and_its_flags(tmp_path):
    env = _bind_support.hook_env(tmp_path)
    first, *rest = env["PYTHONPATH"].split(os.pathsep)
    assert first == os.environ[guard.DIR_ENV]
    assert str(_bind_support.REPO / "src") in rest
    assert env[guard.FLAG] == "1" and env[guard.LOG_ENV] == os.environ[guard.LOG_ENV]


def test_guarded_sitecustomize_is_the_guard_then_the_tests_own_code():
    composed = guard.guarded_sitecustomize("OWN = 1\n")
    assert "_PORTS = (11434, 11435)" in composed and composed.index("_PORTS") < composed.index("OWN = 1")
    assert composed.rstrip().endswith("OWN = 1")
    compile(composed, "sitecustomize.py", "exec")


def test_the_canary_sitecustomize_carries_the_guard():
    from tests import test_bind_hooks_stdout_canary as canary

    text = canary.canary_sitecustomize()
    assert "live Ollama connection blocked in tests" in text and "_PORTS = (11434, 11435)" in text
    assert "CANARY-LOG-LINE" in text
    compile(text, "sitecustomize.py", "exec")


@pytest.mark.parametrize("rel", ["test_bind_hooks_stdout_canary.py"])
def test_the_canary_file_uses_both_helpers(rel):
    text = (TESTS / rel).read_text(encoding="utf-8")
    assert "guarded_sitecustomize" in text and "guard_pythonpath" in text
