"""Keep the test suite, and every Python child it starts, away from a live Ollama.

2026-11-28: the full suite loaded real models (devstral-small-2:24b, 15 GB) on the
operator's Ollama at :11434 while qwen3.6 sat pinned on :11435, and the :11435 runner hit
Metal OutOfMemory. The in-process guard in conftest (`_hermetic_reachability`) only covers
the pytest process; hook subprocesses inherit the environment, not the monkeypatch.

Mechanism (test-only, no product code): ``install()`` writes a ``sitecustomize.py`` into a
temp dir, prepends that dir to PYTHONPATH and sets ``SUITE_BLOCK_LIVE_OLLAMA=1``. Every child
Python then patches ``socket.connect``/``connect_ex`` to refuse ports 11434 and 11435 and
appends one line per refusal (port, PYTEST_CURRENT_TEST, argv[:3]) to
``SUITE_OLLAMA_REFUSAL_LOG``, because many probes swallow the exception.
A test that really needs the daemon is marked ``requires_ollama``; its fixture clears the flag.
Children started with a hand-built env that drops PYTHONPATH (or run with ``-I``/``-S``)
are not covered.

SUITE-GUARD-2 (2026-11-29): two ways around the guard were found. (1) ``_bind_support.hook_env``
rebuilt PYTHONPATH from the repo ``src`` alone, dropping the guard dir. (2) A test that writes its
own ``sitecustomize.py`` earlier on PYTHONPATH shadows the guard's (Python imports only the first
one). The playwright-compress.py canary cases did both and loaded devstral-small-2:24b on the live
:11434, which OOM-crashed the :11435 runner. ``guard_pythonpath`` keeps the guard dir on a
hand-built PYTHONPATH and ``guarded_sitecustomize`` composes the guard with a test's own source;
tests/test_suite_guard_hand_built_env.py scans tests/ so a new site cannot skip them.
"""

from __future__ import annotations

import os
import tempfile

FLAG = "SUITE_BLOCK_LIVE_OLLAMA"
LOG_ENV = "SUITE_OLLAMA_REFUSAL_LOG"
DIR_ENV = "SUITE_OLLAMA_GUARD_DIR"
PORTS = (11434, 11435)
MESSAGE = "live Ollama connection blocked in tests"

SITECUSTOMIZE_SOURCE = '''\
import os as _os
import socket as _socket
import sys as _sys

if _os.environ.get("SUITE_BLOCK_LIVE_OLLAMA") == "1":
    _PORTS = (11434, 11435)

    def _refuse_if_ollama(address):
        try:
            port = int(address[1]) if isinstance(address, tuple) and len(address) >= 2 else None
        except (TypeError, ValueError):
            port = None
        if port not in _PORTS:
            return
        try:
            log = _os.environ.get("SUITE_OLLAMA_REFUSAL_LOG")
            if log:
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write("%s\\t%s\\t%r\\n" % (port, _os.environ.get("PYTEST_CURRENT_TEST", "-"), _sys.argv[:3]))
        except Exception:
            pass
        raise OSError(
            "live Ollama connection blocked in tests (localhost:%d) [child guard]. "
            "Mark the test @pytest.mark.requires_ollama if it genuinely needs the daemon; "
            "otherwise stub the call. See tests/_child_ollama_guard.py." % port
        )

    _real_connect = _socket.socket.connect
    _real_connect_ex = _socket.socket.connect_ex

    def _connect(self, address):
        _refuse_if_ollama(address)
        return _real_connect(self, address)

    def _connect_ex(self, address):
        _refuse_if_ollama(address)
        return _real_connect_ex(self, address)

    _socket.socket.connect = _connect
    _socket.socket.connect_ex = _connect_ex
'''


def _forced_source(log: str) -> str:
    """The guard with the env checks baked in: it blocks whatever the child's env says.

    A hand-built child env (``{"PATH": ..., "PYTHONPATH": ...}``) carries neither the flag nor the log path, so the
    conditional guard would stay inert in it. The parent's decision (flag on) is made once, when the text is written.
    """
    src = SITECUSTOMIZE_SOURCE.replace('_os.environ.get("SUITE_BLOCK_LIVE_OLLAMA") == "1"', "True")
    return src.replace('_os.environ.get("SUITE_OLLAMA_REFUSAL_LOG")',
                       '(_os.environ.get("SUITE_OLLAMA_REFUSAL_LOG") or %r)' % log)


def install() -> str:
    """Create the guard dirs, export the env, return the dir. Call once, at conftest import.

    Two dirs: the returned one holds the flag-conditional guard that goes on this process's PYTHONPATH (children
    that copy ``os.environ`` inherit it, and a ``requires_ollama`` test turns it off by clearing the flag); the
    ``forced`` one under it (exported as ``SUITE_OLLAMA_GUARD_DIR``) blocks unconditionally and is what
    ``guard_pythonpath`` hands to a hand-built env.
    """
    guard_dir = tempfile.mkdtemp(prefix="llm_router-suite-childguard-")
    with open(os.path.join(guard_dir, "sitecustomize.py"), "w", encoding="utf-8") as fh:
        fh.write(SITECUSTOMIZE_SOURCE)
    log = os.environ.get(LOG_ENV) or os.path.join(guard_dir, "refusals.log")  # a preset path lets a run collect its refusals
    open(log, "a", encoding="utf-8").close()
    forced_dir = os.path.join(guard_dir, "forced")
    os.mkdir(forced_dir)
    with open(os.path.join(forced_dir, "sitecustomize.py"), "w", encoding="utf-8") as fh:
        fh.write(_forced_source(log))
    prior = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = guard_dir + (os.pathsep + prior if prior else "")
    os.environ[FLAG] = "1"
    os.environ[LOG_ENV] = log
    os.environ[DIR_ENV] = forced_dir
    return guard_dir


def guarded_sitecustomize(own_source: str) -> str:
    """The text for a test's own ``sitecustomize.py``: the guard first, then ``own_source``.

    Python imports the first ``sitecustomize`` on sys.path only, so a test shim ahead of the guard dir
    would otherwise switch the guard off. While the guard is on, the composed guard blocks whatever env the
    child gets (see ``_forced_source``); with it off (a ``requires_ollama`` test) it stays flag-conditional.

    ``own_source`` is compiled as a unit of its own and run in the module namespace, so a source that starts with
    ``from __future__ import ...`` (a SyntaxError after any other statement) still works. A syntax error in
    ``own_source`` is raised when the child starts (``site`` prints "Error in sitecustomize" and carries on without
    the shim), not when this text is built: ``compile`` the result in the test to catch it early.
    """
    guard = SITECUSTOMIZE_SOURCE
    if os.environ.get(FLAG) == "1" and os.environ.get(LOG_ENV):
        guard = _forced_source(os.environ[LOG_ENV])
    return guard + "\nexec(compile(%r, __file__, 'exec'))\n" % own_source


def guard_pythonpath(path: str = "", ahead: str = "") -> str:
    """``path`` with the live-Ollama guard dir in front, for a hand-built child env (unchanged when the guard is off).

    ``ahead`` entries go in front of the guard dir: a test shim dir whose ``sitecustomize.py`` was written with
    ``guarded_sitecustomize`` must come first, because only the first ``sitecustomize`` on the path is imported.
    Empty components are kept (``a::b`` still names the current directory).
    """
    guard_dir = os.environ.get(DIR_ENV)
    if os.environ.get(FLAG) != "1" or not guard_dir:
        return os.pathsep.join(p for p in (ahead, path) if p)
    front = [p for p in ahead.split(os.pathsep)] if ahead else []
    rest = [p for p in path.split(os.pathsep) if p != guard_dir] if path else []
    return os.pathsep.join([*(p for p in front if p != guard_dir), guard_dir, *rest])


def record_refusal(port: int) -> None:
    """In-process twin of the child guard's log line."""
    import sys

    log = os.environ.get(LOG_ENV)
    if not log:
        return
    try:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("%s\t%s\t%r\n" % (port, os.environ.get("PYTEST_CURRENT_TEST", "-"), sys.argv[:3]))
    except Exception:
        pass
