"""SUITE-GUARD-2: a child Python started by a test keeps the live-Ollama guard (static scan, no subprocess).

2026-11-29 01:43Z the child guard of tests/_child_ollama_guard.py was bypassed twice over: hook_env() rebuilt
PYTHONPATH from ``src`` alone, and the canary wrote its own ``sitecustomize.py`` that shadowed the guard's.
The playwright-compress.py cases loaded a 24B model on the live :11434 and the :11435 runner died of Metal OOM.

These tests read the source of tests/ with ``ast`` and start no process.

LIMITS: the scanner is a lint for the common forms, not a boundary. It does NOT see a ``sitecustomize.py`` made with
``shutil.copy``/``copyfile``/``copytree``, ``os.replace``/``os.rename``/``os.link`` or ``symlink``, a file name built
by concatenation or ``format`` (``"site" + "customize.py"``), a PYTHONPATH set through an alias of ``os.environ`` that
is not a plain name/subscript/``setdefault``/``putenv``/``update``, or a write to a handle opened earlier than the
statement that writes it.
"""

from __future__ import annotations

import ast
import functools
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _bind_support, _child_ollama_guard as guard

TESTS = Path(__file__).resolve().parent
#: Each rule accepts only its own helper: a PYTHONPATH value needs guard_pythonpath, a sitecustomize write needs
#: guarded_sitecustomize (the other one proves nothing about that site).
PATH_HELPER = "guard_pythonpath"
SITE_HELPER = "guarded_sitecustomize"

#: (file, text on the site's own line, reason). A site is excused only when its file AND line match, so a new
#: unguarded site in the same file still fails. An entry that matches no site fails ``test_exceptions_are_all_used``.
PYTHONPATH_EXCEPTIONS: list[tuple[str, str, str]] = [
    ("_child_ollama_guard.py", 'os.environ["PYTHONPATH"] = guard_dir', "install(): the guard puts its own dir on this process's path"),
    ("test_sec002_untrusted_endpoints.py", 'os.environ.get("PYTHONPATH", "")',
     "setenv of the variable's own current value, only so monkeypatch restores it; nothing changes"),
    ("test_synthetic_replay.py", "str(guard_dir)",
     "the child's path holds only the replay netguard as sitecustomize; it connects to its own listener, one closed "
     "ephemeral port and example.org, and that guard refuses every address off its allowlist (a prepended Ollama "
     "guard would shadow it)"),
    ("test_suite_guard_hand_built_env.py", '"PYTHONPATH": pp', "the control child that must stay unguarded"),
]

#: Same shape, for a ``sitecustomize.py`` written without ``guarded_sitecustomize``.
SITECUSTOMIZE_EXCEPTIONS: list[tuple[str, str, str]] = [
    ("_child_ollama_guard.py", 'os.path.join(guard_dir, "sitecustomize.py")', "install(): writes the guard itself"),
    ("_child_ollama_guard.py", 'os.path.join(forced_dir, "sitecustomize.py")', "install(): writes the forced guard itself"),
    ("test_synthetic_replay.py", 'guard_dir / "sitecustomize.py"',
     "writes scripts/_replay_netguard.py as sitecustomize (a module with its own docstring and imports); that guard "
     "refuses every connection off its allowlist, and the child connects only to a local listener, a closed port "
     "and example.org"),
    ("test_toolkit_verifier_integrity.py", '"src" / "sitecustomize.py"',
     "the file IS the attack under test (a workspace sitecustomize the verifier must detect); composing would change "
     "the artifact. Its child runs a toy `add` project's pytest in the verifier's scrubbed env, never llm_router"),
    ("test_suite_guard_hand_built_env.py", 'old / "sitecustomize.py"', "the control shim that must stay unguarded"),
]


def _files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("*.py") if "__pycache__" not in p.parts)


def _has_helper_call(node: ast.AST, helper: str) -> bool:
    """True when ``node`` contains an actual CALL of ``helper`` (naming it is not enough)."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            if (isinstance(f, ast.Name) and f.id == helper) or (isinstance(f, ast.Attribute) and f.attr == helper):
                return True
    return False


def _is_const(node: ast.AST, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def pythonpath_sites(tree: ast.AST) -> list[tuple[int, ast.AST]]:
    """(line, value expression) of every place the source sets a PYTHONPATH: a dict key, a keyword argument,
    ``env["PYTHONPATH"] = ...`` / ``+= ...``, or ``setenv`` / ``setdefault`` / ``putenv("PYTHONPATH", ...)``."""
    out: list[tuple[int, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            out += [(k.lineno, v) for k, v in zip(node.keys, node.values) if k is not None and _is_const(k, "PYTHONPATH")]
        elif isinstance(node, ast.Call):
            out += [(kw.value.lineno, kw.value) for kw in node.keywords if kw.arg == "PYTHONPATH"]
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr in ("setenv", "setdefault", "putenv") and len(node.args) >= 2
                    and _is_const(node.args[0], "PYTHONPATH")):
                out.append((node.lineno, node.args[1]))
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Subscript) and _is_const(node.target.slice, "PYTHONPATH"):
                out.append((node.lineno, node.value))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Subscript) and _is_const(t.slice, "PYTHONPATH"):
                    out.append((node.lineno, node.value))
    return out


def sitecustomize_writes(tree: ast.AST) -> list[tuple[int, ast.AST]]:
    """(line, the node that must contain a helper call) of every write to a ``sitecustomize.py``:

    * ``<path>.write_text(text)`` / ``write_bytes`` -- the node is the text argument;
    * ``open(<path>, ...)`` (also ``Path.open``) -- one entry per ``.write(...)``/``writelines(...)`` call in the
      statement it sits in (``with open(...) as fh: fh.write(...)``, ``open(...).write(...)``), the node being that
      call's argument; a statement with no write call gets an empty node, so it is flagged.

    ``<path>`` is an expression naming "sitecustomize.py", or a variable assigned from one.
    """
    tainted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and any(
                _is_const(c, "sitecustomize.py") for c in ast.walk(node.value)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            tainted |= {t.id for t in targets if isinstance(t, ast.Name)}

    def refers(expr: ast.AST) -> bool:
        return any(_is_const(c, "sitecustomize.py") or (isinstance(c, ast.Name) and c.id in tainted) for c in ast.walk(expr))

    statements: dict[int, ast.stmt] = {}
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.stmt):
            for sub in ast.walk(stmt):
                statements[id(sub)] = stmt  # the innermost statement wins: ast.walk is breadth-first, so later = deeper
    out: list[tuple[int, ast.AST]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("write_text", "write_bytes") and refers(f.value):
            out.append((node.lineno, node.args[0] if node.args else node))
        elif (isinstance(f, ast.Name) and f.id == "open" and node.args and refers(node.args[0])) or (
                isinstance(f, ast.Attribute) and f.attr == "open" and refers(f.value)):
            writes = [w for w in ast.walk(statements[id(node)])
                      if isinstance(w, ast.Call) and isinstance(w.func, ast.Attribute)
                      and w.func.attr in ("write", "writelines") and w.args]
            out += [(node.lineno, w.args[0]) for w in writes] or [(node.lineno, ast.Constant(None))]
    return out


def unguarded(text: str) -> tuple[list[int], list[int]]:
    """Lines of the PYTHONPATH sites and of the sitecustomize writes in ``text`` that carry no helper call."""
    tree = ast.parse(text)
    return ([n for n, v in pythonpath_sites(tree) if not _has_helper_call(v, PATH_HELPER)],
            [n for n, v in sitecustomize_writes(tree) if not _has_helper_call(v, SITE_HELPER)])


@functools.lru_cache(maxsize=1)
def _scan() -> tuple[dict[str, list[int]], dict[str, list[int]], int, set[tuple[str, str]]]:
    """(unexcused PYTHONPATH sites, unexcused sitecustomize writes, sites seen, exceptions used).

    Parses every file under tests/ (~5 s locally); cached so the four tests that read it share one
    scan per worker. On a loaded CI worker four separate scans crashed an xdist worker at the 30 s
    timeout (#999, run 46226127131). Callers only read the result."""
    bad_path: dict[str, list[int]] = {}
    bad_site: dict[str, list[int]] = {}
    used: set[tuple[str, str]] = set()
    seen = 0
    for path in _files():
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        lines = text.splitlines()
        rel = str(path.relative_to(TESTS))
        for sites, bad, exceptions, helper in ((pythonpath_sites(tree), bad_path, PYTHONPATH_EXCEPTIONS, PATH_HELPER),
                                               (sitecustomize_writes(tree), bad_site, SITECUSTOMIZE_EXCEPTIONS, SITE_HELPER)):
            for line, value in sites:
                seen += 1
                if _has_helper_call(value, helper):
                    continue
                hit = [(f, t) for f, t, _ in exceptions if f == rel and t in lines[line - 1]]
                if hit:
                    used.update(hit)
                else:
                    bad.setdefault(rel, []).append(line)
    return bad_path, bad_site, seen, used


@pytest.mark.timeout(120)  # one whole-tree parse per worker (see _scan)
def test_the_scan_finds_something_to_check():
    """An empty scan passes everything: the scanner must see the sites known to exist."""
    _, _, seen, _ = _scan()
    assert seen >= 20, seen
    canary = ast.parse((TESTS / "test_bind_hooks_stdout_canary.py").read_text(encoding="utf-8"))
    assert sitecustomize_writes(canary) and pythonpath_sites(canary)
    support = ast.parse((TESTS / "_bind_support.py").read_text(encoding="utf-8"))
    assert pythonpath_sites(support)


@pytest.mark.timeout(120)  # one whole-tree parse per worker (see _scan)
def test_every_pythonpath_a_test_builds_keeps_the_guard_dir():
    bad, _, _, _ = _scan()
    assert not bad, (
        "PYTHONPATH set without a call of tests._child_ollama_guard.guard_pythonpath(...) -- a child on it can reach "
        f"the live Ollama. Wrap the value, or add a (file, line text, reason) entry to PYTHONPATH_EXCEPTIONS: {bad}"
    )


@pytest.mark.timeout(120)  # one whole-tree parse per worker (see _scan)
def test_every_sitecustomize_a_test_writes_carries_the_guard():
    _, bad, _, _ = _scan()
    assert not bad, (
        "sitecustomize.py written without a call of tests._child_ollama_guard.guarded_sitecustomize(...) -- it shadows "
        f"the guard's. Compose it, or add a (file, line text, reason) entry to SITECUSTOMIZE_EXCEPTIONS: {bad}"
    )


@pytest.mark.timeout(120)  # one whole-tree parse per worker (see _scan)
def test_exceptions_are_all_used():
    _, _, _, used = _scan()
    listed = {(f, t) for f, t, _ in (*PYTHONPATH_EXCEPTIONS, *SITECUSTOMIZE_EXCEPTIONS)}
    assert listed - used == set(), f"exceptions that match no site (stale): {sorted(listed - used)}"
    assert all(reason.strip() for _, _, reason in (*PYTHONPATH_EXCEPTIONS, *SITECUSTOMIZE_EXCEPTIONS))


_REJECTED_WRITES = {
    "write_text through a variable": 'p = shim / "sitecustomize.py"\np.write_text(src)\n',
    "open() context manager": 'with open(os.path.join(d, "sitecustomize.py"), "w") as fh:\n    fh.write(src)\n',
    "open().write()": 'open(shim / "sitecustomize.py", "w").write(src)\n',
    "Path.open": 'with (shim / "sitecustomize.py").open("w") as fh:\n    fh.write(src)\n',
    "helper named, not called": '(shim / "sitecustomize.py").write_text(guarded_sitecustomize)\n',
    "wrong helper": '(shim / "sitecustomize.py").write_text(guard_pythonpath(src))\n',
    "helper elsewhere in the with-body": ('with open(shim / "sitecustomize.py", "w") as fh:\n'
                                          '    other = guarded_sitecustomize(a)\n    fh.write(src)\n'),
    "open with no write call": 'fh = open(shim / "sitecustomize.py", "w")\n',
    "direct write_text": '(shim / "sitecustomize.py").write_text("x = 1\\n")\n',
}
_ACCEPTED_WRITES = {
    "write_text through a variable": 'p = shim / "sitecustomize.py"\np.write_text(guarded_sitecustomize(src))\n',
    "open() context manager": 'with open(shim / "sitecustomize.py", "w") as fh:\n    fh.write(guarded_sitecustomize(src))\n',
    "attribute call": '(shim / "sitecustomize.py").write_text(guard.guarded_sitecustomize(src))\n',
    "an unrelated file": '(shim / "conftest.py").write_text(src)\nopen("x.txt", "w").write(src)\n',
}


@pytest.mark.parametrize("name", sorted(_REJECTED_WRITES))
def test_the_scanner_rejects_an_unguarded_sitecustomize_write(name):
    assert unguarded(_REJECTED_WRITES[name])[1], name


@pytest.mark.parametrize("name", sorted(_ACCEPTED_WRITES))
def test_the_scanner_accepts_a_guarded_sitecustomize_write(name):
    assert unguarded(_ACCEPTED_WRITES[name]) == ([], []), name


@pytest.mark.parametrize("text, bad", [
    ('env["PYTHONPATH"] = "x"', True),
    ('env["PYTHONPATH"] = guarded_sitecustomize(x)', True),
    ('env["PYTHONPATH"] += ":x"', True),
    ('env.setdefault("PYTHONPATH", "x")', True),
    ('os.putenv("PYTHONPATH", "x")', True),
    ('env["PYTHONPATH"] += guard_pythonpath(x)', False),
    ('env.setdefault("PYTHONPATH", guard_pythonpath(x))', False),
    ('os.putenv("PYTHONPATH", guard_pythonpath(x))', False),
    ('env = {"PYTHONPATH": guard_pythonpath}', True),
    ('env = dict(os.environ, PYTHONPATH=str(src))', True),
    ('monkeypatch.setenv("PYTHONPATH", SRC)', True),
    ('env["PYTHONPATH"] = guard_pythonpath(str(src))', False),
    ('env = {"PYTHONPATH": guard.guard_pythonpath("", ahead=str(shim))}', False),
    ('monkeypatch.setenv("PYTHONPATH", guard_pythonpath(SRC))', False),
])
def test_the_scanner_pythonpath_rule(text, bad):
    assert bool(unguarded(text)[0]) is bad, text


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
    compile(composed, "sitecustomize.py", "exec")


def test_guarded_sitecustomize_takes_a_future_import_and_runs_both_parts(tmp_path):
    """A source starting with ``from __future__`` is a SyntaxError behind any other statement; both the guard and the
    test's code must still run. Read by function name, so no connection is made."""
    own = "from __future__ import annotations\nimport builtins\nbuiltins.SHIM_RAN = (lambda x: x)(1)\n"
    compile(guard.guarded_sitecustomize(own), "sitecustomize.py", "exec")
    (tmp_path / "sitecustomize.py").write_text(guard.guarded_sitecustomize(own))
    code = "import builtins, socket; print(socket.socket.connect.__name__, getattr(builtins, 'SHIM_RAN', 0))"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "PYTHONPATH": guard.guard_pythonpath("", ahead=str(tmp_path))})
    assert r.stdout.split() == ["_connect", "1"], (r.stdout, r.stderr[-300:])


def test_guard_pythonpath_keeps_empty_components(monkeypatch, tmp_path):
    g = str(tmp_path / "g")
    monkeypatch.setenv(guard.FLAG, "1")
    monkeypatch.setenv(guard.DIR_ENV, g)
    assert guard.guard_pythonpath("a::b").split(os.pathsep) == [g, "a", "", "b"]
    assert guard.guard_pythonpath("a", ahead="s::t").split(os.pathsep) == ["s", "", "t", g, "a"]
    monkeypatch.delenv(guard.FLAG)
    assert guard.guard_pythonpath("a::b") == "a::b"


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
