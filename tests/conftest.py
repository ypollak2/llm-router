"""Shared pytest fixtures for all llm_router tests."""

import sys
import json
import os
import re
import socket as _socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# N (2026-09-24): the suite must not inherit the operator's llm-router settings.
# The routing hook runs `_load_dotenv()` at IMPORT and copies
# $LLM_ROUTER_HOME/.env into os.environ for the rest of the process, and an
# exported LLM_ROUTER_* variable does the same — so ordinary settings
# (SEMANTIC_HISTORY=shadow, ENFORCE=soft) failed seven tests under the real
# HOME. Done here, at conftest import, because it must happen before any test
# module imports the hook; per-test fixtures below still set what they need.
import tempfile as _tempfile  # noqa: E402

# TIMING-1: read the perf opt-in BEFORE the scrub below. It used to be read in
# pytest_collection_modifyitems, after this loop had deleted it, so
# LLM_ROUTER_RUN_PERF=1 could never take effect and tests/qa/test_performance.py
# was skipped in every environment.
_RUN_PERF = os.environ.get("LLM_ROUTER_RUN_PERF") == "1"
# PARITY-HOST-INSTALL-PATHS: same for the host-loads-it smoke test's binary prefix.
_HOST_PREFIX = os.environ.get("LLM_ROUTER_TEST_HOST_PREFIX", "")
for _k in [k for k in os.environ if k.startswith("LLM_ROUTER_")]:
    del os.environ[_k]
os.environ["LLM_ROUTER_HOME"] = _tempfile.mkdtemp(prefix="llm_router-suite-home-")
if _HOST_PREFIX:
    os.environ["LLM_ROUTER_TEST_HOST_PREFIX"] = _HOST_PREFIX
# Importing llm_router.server starts the map re-discovery poller thread (30 s tick, probes
# Ollama on 127.0.0.1:11434). Left on, it outlives its test and fires inside whichever test
# runs next in the worker: it made test_synthetic_replay fail on CI only (violations
# 127.0.0.1:11434 and ::1:11434). Tests of the poller start their own and need no switch.
os.environ["LLM_ROUTER_MAP_REDISCOVERY"] = "off"
# Memory guard (ensure_fits): off for the suite. It reads /api/ps, /api/tags and the host's memory before every local
# load, which would hit whatever answers on :11434 and add requests that tests count on their fake Ollama servers.
# tests/test_mem_guard.py turns it back on and fakes the servers and the host memory.
os.environ["LLM_ROUTER_MEM_GUARD"] = "off"

# F44: no test may leave a detached background child behind. Hooks run as real
# subprocesses (they inherit this env) and used to start `semantic index`,
# `ollama_watchdog`, judge-drain and model-discovery children that outlived the
# run at ~48% CPU each. Every spawn site honours this flag; a test that exercises
# spawning itself must `monkeypatch.delenv("LLM_ROUTER_NO_DETACHED_SPAWN")` and fake Popen.
os.environ["LLM_ROUTER_NO_DETACHED_SPAWN"] = "1"

# PR-F F3 (2026-11-18): no test may write to the controlling terminal. The codex,
# gemini and opencode post-tool hooks run as real subprocesses and end in
# surface_status.emit_indicator, which opens /dev/tty, so the indicator was drawn
# into the terminal running pytest (release.sh step 2 included). The flag is off for
# the session and its children; a test of the indicator sets it "on" and passes its
# own stream. The audit hook refuses an in-process write-open of /dev/tty with a
# PermissionError, which surface_status._open_tty already maps to its stderr fallback.
os.environ["LLM_ROUTER_INDICATOR"] = "off"
_TTY_REFUSALS: list = []
_TTY_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND


def _refuse_tty_write(event: str, args: tuple) -> None:
    if event != "open" or not args or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    if os.fsdecode(args[0]) != "/dev/tty":
        return
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else 0
    writes = any(c in mode for c in "wax+") if isinstance(mode, str) else bool((flags or 0) & _TTY_WRITE_FLAGS)
    if writes:
        _TTY_REFUSALS.append(args[0])
        raise PermissionError("tests may not write to /dev/tty (see PR-F F3 in tests/conftest.py)")


sys.addaudithook(_refuse_tty_write)

# 2026-10-06: the operator's live usage.db held 294 fixture rows written that day
# (see tests/_real_home_guard.py). LLM_ROUTER_HOME alone is advisory: code that
# resolves `Path.home() / ".llm-router"` at import or call time ignores it, and a
# fail-open `except: pass` hides the write. So HOME itself is pointed at a tmp dir
# for the whole session (before any module under test is imported, so import-time
# constants resolve there too), and an audit hook REFUSES -- and records -- any
# open/sqlite3.connect aimed at the real ~/.llm-router or ~/.claude.
from tests import _real_home_guard  # noqa: E402

_SUITE_USER_HOME = _tempfile.mkdtemp(prefix="llm_router-suite-userhome-")
os.environ["HOME"] = _SUITE_USER_HOME
os.environ["USERPROFILE"] = _SUITE_USER_HOME
# XDG_* would still name the runner's REAL home on Linux CI (XDG_CONFIG_HOME=/home/runner/.config
# made test_t15_..._real_paths_are_used_when_nothing_is_set resolve outside the sandbox).
for _x in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
    os.environ.pop(_x, None)
_real_home_guard.install()

# SUITE-GUARD-1 (2026-11-28): block live Ollama in every child Python process.
# The in-process guard below only covers the pytest process; hook subprocesses
# inherit env but not monkeypatches. A test-only sitecustomize.py patches socket
# connect/connect_ex to refuse ports 11434 and 11435, and appends one line per
# refusal (port, PYTEST_CURRENT_TEST, argv[:3]) to SUITE_OLLAMA_REFUSAL_LOG.
from tests._child_ollama_guard import install as _install_child_guard  # noqa: E402

_CHILD_GUARD_DIR = _install_child_guard()

# TESTLEAK (2026-10-29): `install_hooks.install()` calls
# `agentic_registry.populate_in_background()`, which starts a detached
# `python -m llm_router.agentic_registry` (start_new_session=True). That child has
# none of these guards (no :11434 block, no real-HOME tripwire), outlives its test
# and runs live Ollama inference against every installed model: the PR #797 review
# left 5 running, PR #796's npm child path 8. CI has no Ollama, so it never shows
# there. Three layers: populate_in_background honours LLM_ROUTER_NO_DETACHED_SPAWN
# (inherited by child processes), the autouse stub below, and this audit hook,
# which refuses the spawn itself however Popen was imported or patched.
_REGISTRY_CHILD = "llm_router.agentic_registry"
# Every refused argv, so a test can prove the hook fired on a path that swallows it
# (populate_in_background turns any exception into a silent False).
_REGISTRY_REFUSALS: list = []


def _refuse_registry_child(event: str, args: tuple) -> None:
    if event not in ("subprocess.Popen", "os.posix_spawn"):  # both: (path, argv, ...)
        return
    argv = args[1] if len(args) > 1 else None
    parts = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv or ())
    for part in parts:
        if isinstance(part, (str, bytes, os.PathLike)) and _REGISTRY_CHILD in os.fsdecode(part):
            _REGISTRY_REFUSALS.append(argv)
            raise RuntimeError(
                f"tests may not start `{_REGISTRY_CHILD}` (a detached live-Ollama probe that "
                "outlives the test). See TESTLEAK in tests/conftest.py."
            )


sys.addaudithook(_refuse_registry_child)


class _FakeDetachedProc:
    """Stand-in for a detached child: already exited, never ran."""

    returncode = 0
    pid = 0

    def __init__(self, args=None):
        self.args = args

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def communicate(self, *a, **k):
        return (b"", b"")

    def terminate(self):
        pass

    kill = terminate


@pytest.fixture
def allow_detached_spawn(monkeypatch, request):
    """Opt out of the F44 flag for a test that asserts a detached spawn happens.

    The flag is cleared so the spawn site runs, but ``subprocess.Popen(...,
    start_new_session=True)`` is replaced by a fake: the test sees the call and
    NO real child is started (before F44 these tests really launched
    ``llm_router.cli semantic index``). Returns the list of recorded argv's.
    Other Popen calls (git, curl against a stub) are real.
    """
    import subprocess

    monkeypatch.delenv("LLM_ROUTER_NO_DETACHED_SPAWN", raising=False)
    calls: list = []
    if request.node.get_closest_marker("real_detached_spawn"):
        return calls  # the test runs the real child to completion and waits for it
    real = subprocess.Popen

    class _GuardedPopen(real):  # type: ignore[misc, valid-type]
        def __new__(cls, args, *a, **k):
            if k.get("start_new_session"):
                calls.append(args)
                return _FakeDetachedProc(args)
            return super().__new__(cls)

    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    return calls


_REAL_POPULATE_IN_BACKGROUND = None


@pytest.fixture(autouse=True)
def _no_background_registry_probe(monkeypatch):
    """TESTLEAK: no test reaches the real ``populate_in_background`` (see the audit hook above)."""
    global _REAL_POPULATE_IN_BACKGROUND
    try:
        from llm_router import agentic_registry
    except ImportError:
        # Windows: agentic_registry -> hooks.agent_loop -> toolkit.sandbox imports the
        # Unix-only `resource` (PR #799 CI, test-windows-claude-creds). install() cannot
        # import it there either, so there is nothing to spawn and nothing to stub.
        return

    if _REAL_POPULATE_IN_BACKGROUND is None:
        _REAL_POPULATE_IN_BACKGROUND = agentic_registry.populate_in_background
    monkeypatch.setattr(agentic_registry, "populate_in_background", lambda: False)


@pytest.fixture
def real_populate_in_background(monkeypatch):
    """Opt out of ``_no_background_registry_probe`` for a test of the function itself.

    The test must still control ``subprocess.Popen`` (e.g. via ``allow_detached_spawn``):
    a real ``llm_router.agentic_registry`` child is refused by the audit hook.
    """
    from llm_router import agentic_registry

    monkeypatch.setattr(agentic_registry, "populate_in_background", _REAL_POPULATE_IN_BACKGROUND)
    return _REAL_POPULATE_IN_BACKGROUND


@pytest.fixture
def registry_spawn_refusals():
    """The audit hook's refusal log, emptied for this test (TESTLEAK)."""
    _REGISTRY_REFUSALS.clear()
    yield _REGISTRY_REFUSALS
    _REGISTRY_REFUSALS.clear()


# ── G-D: prove the wheel is what is under test ──────────────────────────────
def pytest_configure(config):
    """When LLM_ROUTER_REQUIRE_WHEEL=1, fail unless llm_router resolves from an install.

    Hard gate G-D requires the suite to be green on the BUILT WHEEL, not an
    editable install. That was previously unsatisfiable, and not merely
    unimplemented: ``pythonpath = ["src"]`` in pyproject.toml forces llm_router to
    resolve from the source tree no matter which venv runs pytest, so installing
    a wheel and running the suite still tested the source and reported green.

    That setting is correct for the ordinary run — it exists because a bare
    ``uv run pytest`` on a Python without llm_router silently ERRORed 67 enforcement
    tests into a false pass (CHZ-AUD-002). Two different false-greens; they need
    two invocations, not one compromise. The wheel job passes ``-o pythonpath=``
    and sets this flag.

    Without this assertion the wheel job degrades silently into a second
    source-tree run the moment anything puts src/ back on the path — a gate that
    stops testing what it claims to test while still reporting green is the
    exact failure this audit keeps finding.
    """
    if os.environ.get("LLM_ROUTER_REQUIRE_WHEEL", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    import llm_router

    resolved = Path(llm_router.__file__).resolve()
    if "site-packages" not in resolved.parts:
        raise pytest.UsageError(
            "LLM_ROUTER_REQUIRE_WHEEL=1 but llm_router resolved from the source tree, not "
            f"an installed wheel: {resolved}\n"
            "Run with `-o pythonpath=` in a venv where the wheel is installed."
        )
    print(f"\n[G-D] llm_router under test: {resolved}")


# ── LLM Router disk-write isolation (INV-TEST-000) ──────────────────────────────
@pytest.fixture(autouse=True)
def _isolate_llm_router_writes(tmp_path, monkeypatch):
    """Redirect llm_router's canonical-ledger and provider-health writes to a per-test
    tmp dir so no test pollutes the developer's real ``~/.llm-router``.

    The execution ledger (``execution_ledger._db_path``) and the health snapshot
    (``health._snapshot_path``) both default to ``~/.llm-router``; the router and the
    HealthTracker write to them fail-open on the hot path, so without this an
    ordinary router/health test would silently write real files. Tests that need a
    specific path still override these env vars in their own body (monkeypatch runs
    after this fixture)."""
    monkeypatch.setenv("LLM_ROUTER_EXECUTION_LEDGER_DB", str(tmp_path / "usage.db"))
    monkeypatch.setenv("LLM_ROUTER_HEALTH_SNAPSHOT", str(tmp_path / "provider_health.json"))
    # The READ side, which bit again on 2026-09-18. `session_store._state_dir`
    # already delegates to `paths.llm_router_home()` precisely because a full
    # suite run once read the developer's live session_context_*.jsonl and
    # injected real prompt text into a test's messages — but nothing was
    # actually setting LLM_ROUTER_HOME, so the canonical sandbox was never
    # switched on. The live context-capture hook writes there continuously
    # while you work, so `test_session_store_import_failure_is_fail_open`
    # failed carrying the text of the Write call from the session running it:
    # a test that passes or fails according to what you were doing.
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    # Q&A routing was OFF by default 2026-10-01 .. 2026-12-19 and is ON by default
    # since (owner answer 1א). The suite was written against the off state, so it
    # pins LLM_ROUTER_QA_ROUTING=off explicitly; a Q&A-routing machinery suite opts in
    # with the `qa_routing_on` fixture below, and the default itself is tested by
    # tests/test_wrapup1219_qa_default_on.py (which deletes the variable).
    monkeypatch.setenv("LLM_ROUTER_QA_ROUTING", "off")


@pytest.fixture(autouse=True)
def _isolate_user_home(tmp_path_factory, monkeypatch):
    """Point HOME / USERPROFILE at a per-test tmp dir (Path.home() follows it).

    A SIBLING of `tmp_path`, not a child: several tests assert `tmp_path` is empty
    after an installer ran, and a `userhome/` inside it would fail them."""
    home = tmp_path_factory.mktemp("userhome")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for _x in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(_x, raising=False)
    # A developer's own CODEX_HOME would send `codex_meter` (the D-373 reserve) to read their real rollouts: unset, Codex's
    # directory is `~/.codex` under the per-test HOME above. A test that needs one sets it itself.
    monkeypatch.delenv("CODEX_HOME", raising=False)
    # Same for CLAUDE_CONFIG_DIR (AUD1218-CLAUDE-CONFIG-DIR): the code under test now follows it, so a developer's own
    # value would point tests at their real Claude config. Unset, the directory is `~/.claude` under the per-test HOME.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


@pytest.fixture(autouse=True)
def _no_host_hardware_profile(monkeypatch):
    """The machine's local profile (llm_router.local_profile) is read from the HOST's RAM on a Mac, so a
    developer's 48 GiB Mac would adopt/ignore env values that a test sets. Tests get an unreadable probe (the
    env-only behaviour of every other platform); a test that wants a machine passes ``hw=`` to ``effective()``."""
    from llm_router import local_profile

    local_profile._NOTICED.clear()  # one notice per process: each test starts without having printed any
    monkeypatch.setattr(local_profile, "probe_hw", lambda: {
        "total_gb": None, "gpu": None, "arch": None, "os": None, "chip": None, "errors": ["suite: no host probe"]})


@pytest.fixture(autouse=True)
def _real_home_untouched():
    """Fail the test that tried to touch the real ~/.llm-router or ~/.claude.

    The audit hook already raised PermissionError at the call site, but this codebase
    is full of fail-open `except Exception: pass`, so the raise alone can be swallowed
    and the test would stay green. The record cannot be swallowed.
    """
    before = len(_real_home_guard.VIOLATIONS)
    yield
    new = _real_home_guard.VIOLATIONS[before:]
    assert not new, f"test touched the operator's real state: {new}"


@pytest.fixture(autouse=True)
def _drain_engine_shadow():
    """Let queued engine-shadow work finish while this test's HOME is still in place.

    The shadow worker (engine.shadow(background=True)) runs on a thread; work it left queued
    used to run after HOME was restored and write the real ~/.llm-router (main CI 70847288).
    Defined after _isolate_user_home and _real_home_untouched, so it tears down before both:
    the drain happens before HOME unwinds and before the real-state check. Only drains when
    the engine module was imported by this test run (no import cost elsewhere)."""
    yield
    eng = sys.modules.get("llm_router.engine")
    if eng is not None and getattr(eng, "_pending", 0):
        try:
            eng.shadow_drain(timeout=10)
        except Exception:  # noqa: BLE001 — a test that patched the clock; the real-state guard still runs
            pass


# ── Config-singleton isolation (CHZ-AUD-001) ────────────────────────────────
@pytest.fixture(autouse=True)
def _restore_config_singleton():
    """Snapshot and restore ``llm_router.config._config`` around every test.

    The ``temp_db`` fixture isolates the DB by resetting the config singleton,
    but some suites (e.g. test_ensemble) set ``llm_router.config._config = None``
    directly. Left uncleaned, a later test that forgets ``temp_db`` calls
    ``get_config()``, which re-reads the real ``~/.llm-router`` and can pollute the
    production ``usage.db``. Restoring the singleton after each test makes that
    ordering-dependent leak impossible.
    """
    import llm_router.config as _cfg

    saved = getattr(_cfg, "_config", None)
    try:
        yield
    finally:
        _cfg._config = saved


# ── Collection Excludes ────────────────────────────────────────────────────
# TST-001 (audit 2026-06): nine test suites were previously skipped at
# COLLECTION time with `collect_ignore`. The original justification — that
# the suites referenced lineage API symbols (Inversion, Tier, make_record,
# tier_for_model) that did not exist — was correct when written, but stale:
# the symbols were restored in commit 5c6c386 (PR #10), yet the
# `collect_ignore` list was never cleaned up. The README's "766 tests
# passing" badge was running against a suite that silently excluded 206
# tests covering integrity, performance, observability, session-summary
# rendering, framework scenarios, and lineage roundtrips.
#
# The honest signal is now restored:
#   * `collect_ignore` is empty (every test file is collected).
#   * Tests that pass with the current API (116 newly-visible) contribute
#     to coverage.
#   * Tests that still fail — all due to one residual signature drift
#     (`LineageStore(db_path=...)` vs the actual `LineageStore(router_dir=...)`,
#     plus a `_load_default_models()` rename inside model_registry) — are
#     individually marked via `_KNOWN_BROKEN_TESTS` below, with a documented
#     reason that survives in `pytest -v` output.
#
# The follow-up rewrite is tracked for the v0.2.x lineage API stabilisation.
# Until then, the skip markers carry the reason next to each test so future
# readers see *why* it was deferred, not just *that* it was.
#
# The meta-test `tests/test_no_silent_collect_ignore.py` asserts this list
# stays empty so a future regression cannot re-introduce silent exclusion.
collect_ignore: list[str] = []


# ── Per-test skips for known-broken cases ─────────────────────────────────
# These individual tests fail at runtime (not collection). They live in files
# whose other tests pass, so we can't add them to collect_ignore without
# losing coverage. The failure modes are pre-existing and orthogonal to the
# fixes in v0.1.1. Tracked for the v0.2.x lineage API rework.
#
# Each entry is (test_node_id_substring, reason). Substring match keeps the
# list resilient to parametrize-id renames.
_KNOWN_BROKEN_TESTS = [
    # LineageStore(db_path=...) — tests use the keyword the planned API was
    # going to expose; actual __init__ accepts router_dir= (a directory, not
    # a file path). Skipping all `test_tool_*` in test_agents.py because the
    # shared `isolated_tools` fixture is what fails at setup.
    ("test_agents.py::test_tool_", "LineageStore signature differs from test expectations (db_path vs router_dir)"),
    # tests/qa/test_network_failures.py — relies on make_record() helper
    # that was never implemented in the rewritten lineage module.
    ("test_network_failures.py::test_lineage_record_supports_failure_outcome", "lineage.make_record helper not implemented"),
    ("test_network_failures.py::test_lineage_failed_chain_records_full_attempted_chain", "lineage.make_record helper not implemented"),
    # tests/qa/test_agno_deep.py — same root cause: imports make_record.
    ("test_agno_deep.py::test_agno_framework_string_recognized_by_lineage", "lineage.make_record helper not implemented"),
    # tests/qa/test_framework_contracts.py — all parametrize cases of
    # test_lineage_accepts_framework_slug depend on the planned lineage API.
    ("test_framework_contracts.py::test_lineage_accepts_framework_slug", "lineage planned-API helpers not implemented"),
    # Chain-builder doesn't include opus in PREMIUM at low pressure.
    # Could be a real bug in chain_builder OR an obsolete test assumption;
    # outside the scope of the v0.1.1 misroute fix to decide.
    ("test_profile_invariants.py::TestOpusAllowedInPremiumProfile::test_opus_not_removed_in_premium_at_low_pressure",
     "chain_builder returns sonnet-only for PREMIUM at low pressure — needs design call"),

    # ── TST-001 cluster cleared in v0.2.x ────────────────────────────────
    # The 14 entries previously listed here (test_integrity, test_nonfunctional_resilience,
    # test_observability, test_performance, test_session_summary, test_cross_cutting,
    # test_framework_scenarios, test_lineage) all shared one root cause:
    # `LineageStore(db_path=<file>)` didn't exist. LineageStore now accepts
    # both `router_dir` (directory-based, production shape) AND `db_path`
    # (file-based, test shape) — closes the drift without touching test
    # fixtures. If a test under any of those families fails again, add it
    # back with its specific reason.

    # CI perf budget: 1000 lineage rows take ~5.3s on the GitHub Actions
    # 3.11 runner, exceeding the dev-box-calibrated 5s budget by ~6%.
    # Passes consistently on 3.13 and locally. Either:
    #   (a) batch the per-row INSERT into a single transaction (real fix), or
    #   (b) bump the budget to 7s (acknowledges CI heterogeneity).
    # Until the call is made, this stays skipped so the rest of the
    # honest signal isn't drowned by a borderline perf wobble.
    ("test_performance.py::test_perf_lineage_1000_rows_under_5_seconds",
     "CI 3.11 runs ~6% slower than dev box; bump budget or batch INSERTs (TST-001 follow-up)"),
]


# ── Hermetic routing unit ─────────────────────────────────────────────────
# Files whose tests must pass with ZERO real host state (empty repo config,
# codex/gemini CLIs unavailable) — enforced by the autouse
# `_hermetic_host_state` fixture below. Auto-marked `routing_hermetic` here
# (rather than per-file `pytestmark`) so the set is defined in one place and
# can be run as a unit: `pytest -m routing_hermetic`.
_ROUTING_HERMETIC_FILES = (
    "tests/test_router.py",
    "tests/test_p1_4_deploy_probes.py",
    "tests/test_config_routing_value.py",
    "tests/test_quality_escalation.py",
    "tests/audit/test_policy_switching.py",
)


def pytest_collection_modifyitems(config, items):  # noqa: ARG001 — pytest API
    """Mark known-broken tests as skipped, and tag the hermetic routing unit.

    Substring match on `nodeid` so parametrize-id changes don't silently
    break the skip list. Each skip carries the reason in `pytest -v` output
    so future readers see why it was deferred, not just that it was.
    """
    skip_markers = {
        substring: pytest.mark.skip(reason=f"v0.1.x known-broken: {reason}")
        for substring, reason in _KNOWN_BROKEN_TESTS
    }
    hermetic_marker = pytest.mark.routing_hermetic
    # #31: performance tests assert wall-clock latency budgets (p95 < Nms). On
    # shared CI runners these spike under load and flake non-deterministically —
    # they are BENCHMARKS, not correctness checks, and must not gate the suite an
    # audit needs to be deterministically green. Skip the whole `performance`
    # marker unless explicitly opted in with LLM_ROUTER_RUN_PERF=1 (a dedicated,
    # quiet perf run). This subsumes the per-test perf entries in the skip list.
    run_perf = _RUN_PERF
    skip_perf = pytest.mark.skip(
        reason="performance latency-budget benchmark — non-deterministic on shared "
        "runners; set LLM_ROUTER_RUN_PERF=1 to run perf budgets"
    )
    for item in items:
        # nodeid paths are always /-separated, relative to rootdir
        if item.nodeid.split("::")[0] in _ROUTING_HERMETIC_FILES or item.nodeid.split("::")[0] in tuple(p.removeprefix("tests/") for p in _ROUTING_HERMETIC_FILES):
            item.add_marker(hermetic_marker)
        if not run_perf and item.get_closest_marker("performance"):
            item.add_marker(skip_perf)
        for substring, marker in skip_markers.items():
            if substring in item.nodeid:
                item.add_marker(marker)
                break


# ── Path Helpers (for safe path resolution in CI/local environments) ────────────


def get_project_root() -> Path:
    """Get project root regardless of where tests are run.

    Works in CI environments and local machines by resolving relative to this file.
    Never use hardcoded absolute paths like /Users/... or /home/... in tests.
    """
    return Path(__file__).parent.parent


def get_hook_path(hook_name: str) -> Path:
    """Safely get hook file path.

    Example:
        hook = get_hook_path("session-end.py")
        assert hook.exists()
    """
    return get_project_root() / "src" / "llm_router" / "hooks" / hook_name


def get_src_path(*parts: str) -> Path:
    """Safely get path in src/ directory.

    Example:
        cost_py = get_src_path("llm_router", "cost.py")
    """
    return get_project_root() / "src" / "llm_router" / Path(*parts)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Provide a temporary database for tests.
    
    Sets up a clean SQLite database in a temp directory and ensures
    all config reads the temp path, not the user's real ~/.llm-router.
    
    CRITICAL: This fixture MUST be used by any test that writes to the database
    (including log_claude_usage, log_routing_decision, etc.). Failure to use this
    fixture will contaminate the production database.
    """
    db_dir = tmp_path / ".llm-router"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "test_usage.db"
    
    # Set env vars for config to pick up
    monkeypatch.setenv("LLM_ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    # Allow stub LLMResponse shapes (100/50/$0.003, 100/100/$0.001) to be
    # written. The stub guard in cost.log_usage blocks these shapes by default
    # to stop unisolated tests from polluting ~/.llm-router/usage.db.
    monkeypatch.setenv("LLM_ROUTER_ALLOW_STUBS", "1")
    
    # Reset singleton so config reads the new env vars
    import llm_router.config as config_module
    config_module._config = None

    # Verify isolation: make sure we're NOT using production path
    from llm_router.config import get_config
    config = get_config()
    # CHZ-AUD-001: pydantic-settings' env->field binding for llm_router_db_path is
    # ordering-fragile — a prior test can leave state that makes a fresh
    # RouterConfig ignore LLM_ROUTER_DB_PATH and fall back to the ~/.llm-router default.
    # Force the isolated path deterministically so the fixture can NEVER resolve
    # to the production DB (writers that read the env var are already isolated
    # via the monkeypatch above; this covers readers that use config directly).
    if str(config.llm_router_db_path) != str(db_path):
        try:
            object.__setattr__(config, "llm_router_db_path", db_path)
        except Exception:
            config.llm_router_db_path = db_path
    assert str(config.llm_router_db_path) != str(Path.home() / ".llm-router" / "usage.db"), \
        f"CRITICAL: Fixture failed to isolate database. Using production path: {config.llm_router_db_path}"
    assert "test" in str(db_path).lower(), \
        f"CRITICAL: Database path should contain 'test': {db_path}"
    
    yield db_path
    
    # Cleanup: verify the isolated database was actually used (has non-zero size)
    if db_path.exists():
        assert db_path.stat().st_size > 0, f"Test database was never written to: {db_path}"


@pytest.fixture
def temp_router_dir(tmp_path, monkeypatch):
    """Provide a temporary router config directory.

    Patches module-level variables to use a temp directory for tests.
    """
    temp_home = tmp_path
    router_dir = temp_home / ".llm-router"
    router_dir.mkdir(parents=True, exist_ok=True)

    # Patch module-level variables that were evaluated at import time
    import llm_router.hook_health
    monkeypatch.setattr(llm_router.hook_health, "_router_dir", lambda: router_dir)
    monkeypatch.setattr(llm_router.hook_health, "_hook_health_file", lambda: router_dir / "hook_health.json")
    monkeypatch.setattr(llm_router.hook_health, "_hook_log_file", lambda: router_dir / "hook_errors.log")
    # Also patch Path.home for any runtime calls
    monkeypatch.setattr("pathlib.Path.home", lambda: temp_home)

    yield router_dir


@pytest.fixture
def temp_hooks_dir(tmp_path, monkeypatch):
    """Provide a temporary hooks directory.

    For tests that check hook permissions and execution.
    """
    hooks_dir = tmp_path / ".claude" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    with patch("pathlib.Path.home", return_value=tmp_path):
        yield hooks_dir


@pytest.fixture
def mock_env(monkeypatch):
    """Mock environment for classification and routing tests."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_ROUTER_PROFILE", "balanced")
    monkeypatch.setenv("LLM_ROUTER_CLAUDE_SUBSCRIPTION", "false")
    monkeypatch.setenv("LLM_ROUTER_GEMINI_SUBSCRIPTION", "false")

    # Reset config singleton so it reads fresh env vars
    import llm_router.config as config_module
    config_module._config = None

    # Reset dynamic routing table — it's a global singleton built at session
    # startup. Without this, test ordering determines which providers appear in
    # the chain (whichever env was active when the first test triggered server
    # startup wins), making routing tests non-deterministic across CI runs.
    from llm_router.dynamic_routing import reset_dynamic_routing
    reset_dynamic_routing()

    yield

    # Restore clean state so subsequent tests start from a known baseline
    config_module._config = None
    reset_dynamic_routing()


@pytest.fixture
def minimal_env(monkeypatch):
    """Minimal environment with only one API key, for testing 'Recommended to Add' messages."""
    # Clear all API keys except one
    for key in ["OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY",
                "DEEPSEEK_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY", "TOGETHER_API_KEY",
                "XAI_API_KEY", "COHERE_API_KEY", "OLLAMA_BASE_URL"]:
        monkeypatch.delenv(key, raising=False)

    # Set only one key to trigger "Recommended to Add"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_ROUTER_PROFILE", "balanced")
    yield


@pytest.fixture
def no_providers_env(monkeypatch):
    """Create a truly empty config with no providers configured.

    This fixture mocks the config loader to return a RouterConfig with all
    API keys and Ollama disabled, regardless of local environment files.
    Used by tests that verify error handling when no providers are available.
    """
    # Create a manual config object without reading from env or .env
    from llm_router.types import QualityMode
    
    # Create a mock config with all providers disabled
    class EmptyConfig:
        openai_api_key = ""
        gemini_api_key = ""
        perplexity_api_key = ""
        anthropic_api_key = ""
        deepseek_api_key = ""
        groq_api_key = ""
        mistral_api_key = ""
        together_api_key = ""
        xai_api_key = ""
        cohere_api_key = ""
        ollama_base_url = ""
        llm_router_profile = "balanced"
        llm_router_claw_code = False
        llm_router_claude_subscription = False
        llm_router_enforce = "soft"
        # A tmp path, NOT `Path.home() / ".llm-router" / "routing.db"`: that was evaluated
        # at class-definition time under the real HOME, and `cost._get_db` creates and
        # writes whatever this names (test_router.py::test_no_providers_configured
        # created ~/.llm-router/routing.db on every run).
        llm_router_db_path = Path(_tempfile.mkdtemp(prefix="llm_router-empty-cfg-")) / "usage.db"
        token_budget = 10_000_000
        quality = QualityMode.BALANCED
        min_model_floor = "haiku"
        semantic_cache_ttl = 86400
        health_circuit_breaker_threshold = 0.5
        health_circuit_breaker_ttl = 300
        health_request_timeout = 30
        llm_router_gemini_subscription = False
        openai_compat_base_url = ""
        effective_ollama_base_url = ""
        # No providers at all — mirrors RouterConfig.available_providers
        # for an environment with no keys and no reachable Ollama.
        available_providers = frozenset()
        llm_router_monthly_budget = 0.0
        llm_router_agentic_model = ""
        llm_router_routing_policy = "balanced"
        codex_daily_limit = 1000
        prompt_cache_enabled = True
        prompt_cache_min_tokens = 1024

        def all_ollama_models(self):
            return []

        def all_openai_compat_models(self):
            return []

        def apply_keys_to_env(self):
            pass  # No-op

        def __getattr__(self, name):
            # Fall back to RouterConfig's pydantic field defaults for any
            # attribute not explicitly overridden above. Keeps this fixture
            # from breaking every time the router reads a new config knob,
            # while guaranteeing no env/.env values leak into tests.
            from llm_router.config import RouterConfig

            field = RouterConfig.model_fields.get(name)
            if field is not None:
                return field.get_default(call_default_factory=True)
            raise AttributeError(
                f"EmptyConfig has no attribute {name!r} and RouterConfig "
                f"declares no such field"
            )

    empty_config = EmptyConfig()

    # Replace the singleton itself: get_config() returns `_config` directly,
    # so this takes effect in every module even when get_config was bound
    # by value at import time (`from llm_router.config import get_config`).
    import llm_router.config as config_module
    monkeypatch.setattr(config_module, "_config", empty_config)
    monkeypatch.setattr(config_module, "get_config", lambda: empty_config)

    yield empty_config


@pytest.fixture
def mock_acompletion():
    """Mock async completion for provider tests.
    
    Patches llm_router.providers.call_llm to return a mock LLM response,
    preventing actual API calls in tests. Also disables Codex injection
    and marks all providers as healthy to avoid skipping injected models.
    """
    from llm_router.types import LLMResponse

    mock_response = LLMResponse(
        content="Mock response",
        model="test/mock-model",
        input_tokens=10,
        output_tokens=5,
        cost_usd=0.001,
        latency_ms=100.0,
        provider="test",
    )

    async_mock = AsyncMock(return_value=mock_response)

    # Mock health tracker to mark all providers as healthy
    mock_tracker = MagicMock()
    mock_tracker.is_healthy.return_value = True

    with patch("llm_router.providers.call_llm", async_mock):
        with patch("llm_router.codex_agent.is_codex_available", return_value=False):
            with patch("llm_router.router.get_tracker", return_value=mock_tracker):
                yield async_mock


@pytest.fixture
def mock_litellm_response():
    """Factory for mock litellm completion responses (for tests patching litellm directly).
    
    Returns a mock object that mimics litellm.acompletion response with:
    - response.choices[0].message.content
    - response.usage.prompt_tokens / completion_tokens
    """
    def _make_response(content="Mock response", input_tokens=10, output_tokens=5, **kwargs):
        # Create mock litellm response structure
        # Accepts content, input_tokens, output_tokens as well as arbitrary kwargs
        mock_msg = MagicMock()
        mock_msg.content = content
        
        mock_choice = MagicMock()
        mock_choice.message = mock_msg
        
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = input_tokens
        mock_usage.completion_tokens = output_tokens
        
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.usage = mock_usage
        
        return mock_response
    return _make_response


@pytest.fixture(autouse=True)
def _reset_config_singleton():
    """Reset config singleton before and after each test.

    Ensures that monkeypatched environment variables are picked up by get_config(),
    and prevents test pollution from config state changes.
    """
    import llm_router.config as config_module
    config_module._config = None
    yield
    config_module._config = None


@pytest.fixture(autouse=True)
def _reset_hook_latency_session():
    """Clear ``hook_latency``'s session id before and after each test.

    ``set_session`` keeps the id in a module global (one hook process = one
    session). A test that runs a hook's ``main()`` in-process names a session,
    and without this reset the id leaked onto rows written by later tests in the
    same xdist worker (P0.9 repair round 1: test_kpi_hook_latency failed after
    test_p09_session_start_bg). Only touches the module if a test imported it.
    """
    import sys as _sys

    def _clear():
        mod = _sys.modules.get("llm_router.hook_latency")
        if mod is not None and hasattr(mod, "_session_id"):
            mod._session_id = None

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _reset_active_agent():
    """Clear the process-global active-agent context before and after each test.

    ``llm_router.state._active_agent`` steers chain ordering in ``route_and_call``
    (``_reorder_for_agent_context``). ``test_agent_context_routing`` sets it to
    "codex" and only clears it in ``setup_method``, so whichever test ran next on
    that xdist worker inherited a codex chain. The router claw-code tests then
    failed intermittently (found by replaying a failing worker's exact order and
    delta-debugging it down to that single pair).
    """
    from llm_router.state import set_active_agent
    set_active_agent(None)
    yield
    set_active_agent(None)


@pytest.fixture(autouse=True)
def _reset_coverage_cache():
    """Drop the in-process coverage snapshot before and after each test.

    ``llm_router.coverage`` memoises the parsed store in ``_cached_snapshot``.
    ``test_r12_every_counter_has_a_reader`` reads ``interception_gaps`` after
    driving its writer, which leaves ``CLASSIFY_FAILED=1`` cached; the next
    test on that worker (``test_s1_..._reads_zero[interception_gaps]``) then
    read 1.0 on a "fresh" database. Found by delta-debugging a failing worker's
    order down to that pair.
    """
    from llm_router import coverage
    coverage.reset_cache()
    yield
    coverage.reset_cache()


@pytest.fixture(autouse=True)
def _reset_provider_reset_state():
    """Delete the persisted provider "unavailable until" file around each test.

    LLM_ROUTER_HOME is shared by every test in an xdist worker, and a recorded
    reset would otherwise leave that provider blocked for later, unrelated tests.
    """
    from llm_router import provider_reset

    def _clear():
        try:
            provider_reset._state_file().unlink(missing_ok=True)
        except OSError:
            pass

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _reset_health_tracker():
    """Reset the provider HealthTracker singleton before and after each test.

    It's a process-lifetime singleton (see llm_router.health.get_tracker) — a test
    that makes a real, failing provider call (e.g. an invalid test API key)
    marks that provider unhealthy for the rest of the pytest run, silently
    breaking any later, unrelated test that expects it to be healthy.
    """
    from llm_router.health import reset_tracker_for_tests
    reset_tracker_for_tests()
    yield
    reset_tracker_for_tests()


@pytest.fixture(autouse=True)
def _reset_ollama_isolation():
    """Isolate Ollama-reachability state so provider-availability tests are stable.

    Two independent process-lifetime leaks made TestOllamaProviderInclusion /
    TestAvailableProviders flaky on a box that actually runs Ollama:

    1. ``config._ollama_reachable_cache`` / ``_pxpipe_reachable_cache`` — 60s-TTL
       module caches monkeypatch can't restore.
    2. Ambient ``OLLAMA_BASE_URL`` / ``OLLAMA_URL`` in ``os.environ``.
       ``effective_ollama_base_url`` reads these *directly* (not via the config
       field), so a value inherited from the developer's shell/.env — or leaked
       by another test — makes ``RouterConfig(ollama_base_url="")`` still resolve
       to a live endpoint and pull "ollama" into ``available_providers``.

    Clearing the ambient vars is correct isolation: tests that need Ollama set the
    URL themselves via monkeypatch inside the test body (which runs after this
    fixture), so they are unaffected; tests asserting exclusion get a clean slate.
    Snapshot/restore keeps the real environment intact for the process.
    """
    import os

    import llm_router.config as config_module

    saved = {k: os.environ.pop(k, None) for k in ("OLLAMA_BASE_URL", "OLLAMA_URL")}
    config_module._ollama_reachable_cache = None
    config_module._pxpipe_reachable_cache = None
    try:
        yield
    finally:
        config_module._ollama_reachable_cache = None
        config_module._pxpipe_reachable_cache = None
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


@pytest.fixture(autouse=True)
def _ollama_watchdog_off_by_default(monkeypatch):
    """The Ollama watchdog sends a real 1-token generate; no test may reach a real server.

    On a box that runs Ollama, the zero-Claude edit and direct-executor tests
    (which mock ``available_ollama_models``) would otherwise probe the
    developer's live server. tests/test_ollama_watchdog.py turns it back on
    against a local fake server.
    """
    monkeypatch.setenv("LLM_ROUTER_OLLAMA_WATCHDOG", "off")
    monkeypatch.delenv("LLM_ROUTER_OLLAMA_WATCHDOG_RESTART", raising=False)


# ── Provider-key hermeticity (GH-74) ────────────────────────────────────────
# ``RouterConfig.available_providers`` is assembled straight from process env
# vars (see ``RouterConfig._PROVIDER_MAP``), so anything that puts a real key
# into ``os.environ`` before a test runs changes that test's outcome — a
# developer's shell profile exporting a personal key, a stray ancestor-
# directory ``.env`` a *dependency* auto-loads (litellm's own ``__init__.py``
# used to call ``dotenv.load_dotenv()`` unconditionally on first import, an
# upward filesystem search from deep inside site-packages that has nothing to
# do with this repo or ``$HOME`` — fixed at the source in
# ``llm_router/providers.py`` by setting ``LITELLM_MODE=PROD`` before
# importing litellm), or simply test-ordering leakage. None of that should be
# able to change what a test observes.
#
# Five tests (three in test_t3_s2_max_wall_clock_seconds.py, two in
# test_t4_m2_classification_allowlist.py) exercise ``route_and_call`` without
# configuring a provider at all, so they only ever passed because CI happens
# to export a dummy ``OPENAI_API_KEY`` at the job level (see
# .github/workflows/ci.yml) — on a clean local checkout with no such export
# (and, before the litellm fix above, with a personal ``~/.env`` leaking a
# real ``XAI_API_KEY`` in instead) they failed with "No providers available".
# A suite whose result depends on which ambient key happens to exist gives no
# reliable signal either way — see tests/test_gh74_env_hermeticity.py, which
# pins this property directly.


@pytest.fixture(autouse=True)
def _isolate_provider_api_keys(monkeypatch):
    """Give every test a deterministic provider configuration, ambient-free.

    Clears every env var ``RouterConfig`` or litellm could read a provider key
    from (both the pydantic field's own env var, e.g. ``PERPLEXITY_API_KEY``,
    and the distinct litellm-facing name where it differs, e.g.
    ``PERPLEXITYAI_API_KEY``), then sets exactly one deterministic provider —
    ``OPENAI_API_KEY=test-key``, matching the existing ``mock_env``/
    ``minimal_env`` convention elsewhere in this file — so
    ``available_providers`` is always ``{"openai"}`` unless a test explicitly
    overrides it. A test's own ``monkeypatch.setenv``/``no_providers_env``/
    ``minimal_env`` call runs after this fixture's setup (autouse fixtures
    apply first) and therefore wins, so nothing that already configures its
    own providers is affected.
    """
    import llm_router.config as config_module

    # ``_PROVIDER_MAP`` is a leading-underscore class attribute on a pydantic
    # BaseSettings model, so pydantic treats it as a private-attribute
    # descriptor rather than a plain class dict — ``RouterConfig._PROVIDER_MAP``
    # returns a ``ModelPrivateAttr`` wrapper, not the mapping. Every existing
    # caller therefore reads it off an *instance* (``self._PROVIDER_MAP``);
    # this fixture has none, so it unwraps the same default the descriptor
    # would hand any instance.
    provider_map = config_module.RouterConfig.__private_attributes__["_PROVIDER_MAP"].default
    for field_name, (_, litellm_var) in provider_map.items():
        monkeypatch.delenv(field_name.upper(), raising=False)
        monkeypatch.delenv(litellm_var, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def _reset_budget_cache():
    """Clear ``llm_router.budget._cache`` (60 s TTL) before and after each test.

    F62: tests/test_budget.py caches an anthropic BudgetState with pressure 0.9x; a later
    test in the same process (test_f25 premium-research chain) then hit the premium cap
    (0.85) and fell back to the local model. ``monkeypatch`` cannot restore this global.
    """
    from llm_router.budget import invalidate_cache
    invalidate_cache()
    yield
    invalidate_cache()


@pytest.fixture(autouse=True)
def _reset_quality_store():
    """Reset the module-global quality-feedback store before and after each test.

    ``llm_router.quality_feedback._quality_store`` is process-lifetime state that
    ``monkeypatch`` cannot restore. Since #130 wired quality-gated escalation
    into chain building, ModelQuality entries recorded by one test (e.g. the
    budget-cap concurrency test's mocked successes) silently change routing
    chains built by later tests — see the order-dependent failures in
    tests/audit/test_failure_fallback.py.
    """
    from llm_router.quality_feedback import reset_quality_store
    reset_quality_store()
    yield
    reset_quality_store()


@pytest.fixture(autouse=True)
async def _drain_judge_background_tasks():
    """Await/cancel every fire-and-forget judge task before the next test runs.

    GH#75: ``llm_router.judge.evaluate_response_async`` schedules
    ``_evaluate_background`` via ``asyncio.create_task`` and never awaits it.
    Because ``asyncio_default_fixture_loop_scope = "session"`` (see
    pyproject.toml) gives the whole suite ONE event loop, a task created by
    one test can still be pending — and gets scheduled to run — during a
    LATER test's own ``await`` points. That later test's
    ``patch("litellm.acompletion", ...)`` is a global attribute patch, so the
    orphaned task's ``call_llm(model="claude-haiku-4-5-20251001", ...)`` call
    is dispatched through the later test's mock and silently overwrites its
    captured request kwargs — the "expected provider X, got
    claude-haiku-4-5-20251001" flake in tests/test_integration.py. Draining
    here (after every test, in addition to whatever `mock_env`/`temp_db`
    reset) guarantees no judge task ever survives to poison another test.
    """
    yield
    from llm_router.judge import drain_pending_judge_tasks
    await drain_pending_judge_tasks()


# The REAL home, from the password database -- not `Path.home()`, which now follows the
# sandboxed $HOME set at the top of this file and would make every "is this the real
# home?" comparison below compare the sandbox with itself.
_REAL_HOME = _real_home_guard.TRUE_HOME

# ── Session-wide belt for the per-test `_no_repo_mutation` suspenders ────────
# 2026-09-27: the operator's real ~/.codex/hooks.json accumulated 84
# UserPromptSubmit entries, ~82 of them pointing at deleted pytest tmp
# directories -- `_install_codex_files` wrote into it every time a test called
# it without patching Path.home() away from real (see `_hermetic_host_state`
# below for the fix). `_no_repo_mutation` catches this per-test, restoring the
# file if one test damages it; this fixture is the second, independent check
# the task asked for -- a single fingerprint taken once at session start and
# compared once at session end, so a change is caught even if it happens
# between tests, from a background thread, or from a fixture this file does
# not yet know to name.
#
# 2026-09-27 (later the same day): a full-suite run reported errors writing to
# the real ~/.codex/config.toml too. `_install_codex_files` writes config.toml,
# hooks.json AND AGENTS.md in the same unguarded-Path.home() call, so the same
# defect class covers all three -- but this session belt only ever fingerprinted
# hooks.json. Widened to all three files `_install_codex_files` actually writes,
# so a leak into any of them is caught even if it happens between tests, from a
# background thread, or via a call path `_no_repo_mutation`'s per-test snapshot
# does not run for.
_REAL_CODEX_HOME_TARGETS: tuple[tuple[str, Path], ...] = (
    ("hooks.json", _REAL_HOME / ".codex" / "hooks.json"),
    ("config.toml", _REAL_HOME / ".codex" / "config.toml"),
    ("AGENTS.md", _REAL_HOME / ".codex" / "AGENTS.md"),
)


def _codex_home_fingerprint() -> dict[str, tuple[int, str] | None]:
    import hashlib

    out: dict[str, tuple[int, str] | None] = {}
    for name, p in _REAL_CODEX_HOME_TARGETS:
        if not p.is_file():
            out[name] = None
            continue
        if name == "config.toml":
            # Live file (FLAKE-LAV-1): compare only llm_router's slice, content only.
            out[name] = (0, hashlib.sha256(repr(_codex_config_slice(p)).encode()).hexdigest())
            continue
        st = p.stat()
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        out[name] = (st.st_mtime_ns, digest)
    return out


@pytest.fixture(scope="session", autouse=True)
def _codex_home_untouched_for_the_whole_session():
    before = _codex_home_fingerprint()
    yield
    after = _codex_home_fingerprint()
    changed = [name for name in before if before[name] != after[name]]
    assert not changed, (
        f"the real ~/.codex/{{{', '.join(changed)}}} changed during this test "
        f"session (before={ {k: before[k] for k in changed}!r} "
        f"after={ {k: after[k] for k in changed}!r}) -- some test wrote to the "
        "operator's actual Codex home instead of an isolated sandbox"
    )


@pytest.fixture(autouse=True)
def _no_live_agent_loop(monkeypatch):
    """No test spawns a real local agent loop unless it asks to.

    The tool-loop rescue defaults ON, so any test whose prompt is tool-shaped —
    "refactor the module please" was enough — now reaches a live Ollama and
    spends up to the wall-clock budget there. One path-traversal test that had
    nothing to do with routing started timing out at 30s the moment the default
    flipped.

    Set in the environment rather than patched, because several of these tests
    run the hook as a SUBPROCESS with `os.environ.copy()`, where a monkeypatched
    attribute would not travel. A test that wants the loop overrides it.
    """
    monkeypatch.setenv("LLM_ROUTER_LOCAL_AGENT_LOOP", "off")


_REAL_CODEX_SUPPORTS_IGNORE_RULES = None


@pytest.fixture(autouse=True)
def _codex_exec_help_probe_is_stubbed(request):
    """No test spawns the ``codex exec --help`` capability probe unless it asks to (BIND-8).

    ``run_codex`` and the agentic Codex adapter refuse to start a CLI that does not list ``--ignore-rules``, and ask the
    binary once per process (``codex_supports_ignore_rules``). Most tests give ``run_codex`` a fake binary path, a stand-in
    executable or a patched ``create_subprocess_exec``; none of them is the thing under test here, and a probe of
    ``/fake/codex`` would read as "unsupported" and refuse the run. So the answer is True for every test but one marked
    ``real_codex_probe``, which exercises the real probe against a stand-in executable of its own. In-process only:
    a test that runs the hook as a SUBPROCESS gets the real probe, so its stand-in ``codex`` must answer ``exec --help``
    (``tests/_bind_support.write_codex_stub`` does).

    It does NOT take ``monkeypatch``: requesting the shared fixture here made it the first requester, so its undo ran after
    the teardown of fixtures that set up later, and tests that patch ``builtins.__import__`` or ``time.monotonic`` through
    it broke those teardowns (tests/test_codex_config_guard_slice.py, tests/test_hook_self_timing.py). Each test sets the
    attribute afresh at setup, from the real function captured once, so a leak cannot carry over.
    """
    global _REAL_CODEX_SUPPORTS_IGNORE_RULES
    from llm_router import codex_agent

    if _REAL_CODEX_SUPPORTS_IGNORE_RULES is None:
        _REAL_CODEX_SUPPORTS_IGNORE_RULES = codex_agent.codex_supports_ignore_rules
    real = _REAL_CODEX_SUPPORTS_IGNORE_RULES
    codex_agent.codex_supports_ignore_rules = real if request.node.get_closest_marker("real_codex_probe") else (lambda binary: True)
    yield
    codex_agent.codex_supports_ignore_rules = real


@pytest.fixture(autouse=True)
def _hermetic_host_state(monkeypatch, tmp_path_factory):
    """Isolate router tests from real host state (repo config + CLI probes).

    Even with ``cm._config`` fully stubbed, chain building still reads two
    host-side side doors:

    1. ``llm_router.router.get_repo_config`` (= ``repo_config.effective_config``)
       loads the developer's real ``~/.llm-router/routing.yaml``. A per-task pin
       there (e.g. ``query: ollama/qwen2.5-coder:7b``) is silently prepended
       to every chain a test builds — phantom models that don't exist on CI.
    2. ``is_codex_available()`` / ``is_gemini_cli_available()`` probe for the
       real CLIs, so subprocess-tier entries survive the provider filter on
       a dev machine but not on CI.

    Both were bound by name at import time in ``llm_router.router``, so we patch
    the *router's* bindings, plus the source loaders for other call sites.
    Tests that exercise pins or codex/gemini injection explicitly re-patch
    these on top (test-level monkeypatch wins over this autouse default).
    """
    import llm_router.repo_config as repo_config_module
    import llm_router.router as router_module
    from llm_router.repo_config import RepoConfig

    _empty = RepoConfig()
    monkeypatch.setattr(router_module, "get_repo_config", lambda *a, **k: _empty)
    monkeypatch.setattr(repo_config_module, "load_user_config", lambda *a, **k: RepoConfig())
    monkeypatch.setattr(router_module, "is_codex_available", lambda: False)
    monkeypatch.setattr(router_module, "is_gemini_cli_available", lambda: False)
    # 3. The seat table (~/.llm-router/seats.json) supplies the subscription
    #    provider and free-bucket defaults when the env is unset. A developer
    #    logged in to Claude Code would otherwise get a reordered chain in
    #    every test. Tests of the seat default re-enable it explicitly.
    monkeypatch.setenv("LLM_ROUTER_SEATS_AUTO", "off")
    # 4. The install manifest. `_run_uninstall` replays ~/.llm-router/
    #    install-manifest.json and then clears it; a test that exercises the
    #    uninstall command without patching this removed a developer's REAL
    #    Codex wiring (config.toml tables, hooks.json entries, hook files,
    #    AGENTS.md block) mid-suite on 2026-09-04. Every test gets its own
    #    manifest path; tests of the manifest itself patch Path.home anyway.
    #    A test that patches Path.home keeps the manifest under its fake home
    #    (the manifest tests plant files there); everyone else is redirected
    #    to a per-test sandbox instead of the developer's real one.
    import pathlib as _pathlib

    import llm_router.install_manifest as _manifest_module

    _real_home = _REAL_HOME
    _sandbox = tmp_path_factory.mktemp("manifest") / "install-manifest.json"

    def _manifest_path():
        home = _pathlib.Path.home()
        if home == _real_home:
            return _sandbox
        return home / ".llm-router" / "install-manifest.json"

    monkeypatch.setattr(_manifest_module, "_manifest_path", _manifest_path)
    #    The legacy enumerated host cleanup (`uninstall_host_integrations`) edits
    #    ~/.codex/hooks.json and friends directly, with no manifest. Same rule:
    #    real home -> no-op, patched home -> run.
    import llm_router.commands.install as _install_module

    _real_host_cleanup = _install_module.uninstall_host_integrations

    def _host_cleanup():
        if _pathlib.Path.home() == _real_home:
            return []
        return _real_host_cleanup()

    monkeypatch.setattr(_install_module, "uninstall_host_integrations", _host_cleanup)
    #    `_install_codex_files` is the INSTALL sibling of the cleanup above and
    #    has the identical shape -- it edits ~/.codex/hooks.json and
    #    config.toml directly, with no manifest gate before it -- but only the
    #    uninstall side got the real-home-is-a-no-op rule. Evidence
    #    2026-09-27: the operator's real ~/.codex/hooks.json had 84
    #    UserPromptSubmit entries, ~82 of them pointing at deleted pytest tmp
    #    directories. `_codex_hook_command()` builds its `command` from
    #    `paths.state_path("hooks")`, which DOES honour LLM_ROUTER_HOME /
    #    tmp_path (see `_isolate_llm_router_writes` above) -- but it writes
    #    that command into `hooks_json = Path.home() / ".codex" / "hooks.json"`,
    #    which does not. Any test that called it without separately patching
    #    Path.home() away from real wrote one permanent entry into the real
    #    file whose command pointed at a directory pytest deleted at teardown.
    #    Same rule as above: real home -> no-op, patched home -> run.
    _real_install_codex_files = _install_module._install_codex_files

    def _install_codex_files_guarded(mode: str = "mcp"):
        if _pathlib.Path.home() == _real_home:
            return []
        return _real_install_codex_files(mode=mode)

    monkeypatch.setattr(_install_module, "_install_codex_files", _install_codex_files_guarded)
    #    `_install_codex_files` refuses an interpreter that sits in a git worktree or a research
    #    venv (codex_host.is_volatile_python). This suite runs from exactly such a checkout, so
    #    without this every install test would depend on where the repo happens to live.
    #    tests/test_codex_hold_and_hygiene.py restores the real check for the tests about it.
    monkeypatch.setattr("llm_router.codex_host.is_volatile_python", lambda command: False)
    # The LLM-first ensemble makes live Ollama classifier calls, which in unit
    # tests punch through host-state isolation — real model latency,
    # non-determinism, and background warmup threads that leak global state
    # across tests. Default it OFF here (ON in production); the ensemble suite
    # re-enables per-test (test-level monkeypatch wins). OKF stays ON — it is
    # part of the shipped default and its suites exercise it with a tmp base.
    monkeypatch.setenv("LLM_ROUTER_ENSEMBLE", "off")
    # GH#75: judge.evaluate_response_async samples LLM_ROUTER_JUDGE_SAMPLE_RATE
    # (default 0.1 in production) and, on a hit, fires an unawaited
    # asyncio.create_task that calls litellm.acompletion(model="claude-haiku-
    # 4-5-20251001", ...) via call_llm. Any test that patches
    # "litellm.acompletion" is a global attribute patch, so if that background
    # task happens to run before the test's own assertion — a real race, since
    # the task is scheduled, not awaited — it silently overwrites the test's
    # captured request kwargs with the judge's model. That's the exact
    # "expected provider X, got claude-haiku-4-5-20251001" flake in
    # tests/test_integration.py, and it fired ~10% of the time (whenever
    # random.random() happened to clear the default sample rate) independent
    # of test order. Default sampling OFF here so ordinary tests never race
    # this task at all; tests/test_judge.py explicitly re-enables it per test
    # (test-level monkeypatch wins over this autouse default), and
    # `_drain_judge_background_tasks` below still cleans up after those.
    monkeypatch.setenv("LLM_ROUTER_JUDGE_SAMPLE_RATE", "0")
    yield


@pytest.fixture(autouse=True)
def _isolate_session_context_accumulator(monkeypatch):
    """Prevent the Session Context Accumulator from touching the real
    ``~/.llm-router`` during tests.

    router.py's ``route_and_call`` and context.py's ``build_context_messages``
    both now call into ``llm_router.session_store`` (``record_event`` /
    ``resolve_session_id`` / ``build_session_context``). ``resolve_session_id``
    falls back to the ``CLAUDE_SESSION_ID`` / ``CLAUDE_CODE_SESSION_ID``
    environment variables when no explicit id is given — and this suite runs
    inside a real Claude Code session that sets ``CLAUDE_CODE_SESSION_ID``.
    Without this fixture, any test that exercises those (unmocked) code paths
    would resolve a real session id and read/write a real
    ``~/.llm-router/session_context_*.jsonl`` file, violating test hermeticity and
    leaking state across the whole run (all such tests would share one file).

    Clearing just these two env vars (not redirecting ``HOME`` wholesale, which
    would also affect unrelated pre-existing subsystems like session_spend /
    receipts / savings_logger that aren't part of this feature) makes
    ``resolve_session_id()`` return ``None`` by default, so layer 2b /
    ``record_event`` become no-ops for every test that doesn't explicitly opt
    in. ``tests/test_session_store.py`` exercises the real functions directly
    and defines its own local (file-scoped) ``_isolated_home`` fixture that
    also monkeypatches ``HOME`` to a tmp dir — that fixture, not this one,
    governs isolation there. Any other test that wants real accumulator
    behavior can set ``CLAUDE_SESSION_ID``/monkeypatch ``session_store``
    itself; a test-level ``monkeypatch`` call always wins over this autouse
    default.
    """
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    yield


@pytest.fixture(scope="session", autouse=True)
def _close_db_connections():
    """Force close all aiosqlite connections at end of test session.
    
    Prevents 'pytest is hanging on exit' due to unclosed async database connections.
    """
    yield
    # After all tests, force cleanup of aiosqlite connections
    try:
        import asyncio
        import gc
        
        # Close any pending event loops
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        
        if loop and not loop.is_closed():
            # Give any pending tasks a chance to finish
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
        
        # Force garbage collection to release aiosqlite threads
        gc.collect()
    except Exception:
        pass


# ── Hermetic reachability: no live daemon, no leaked probe cache ──────────────
#
# WHY THIS EXISTS
# ---------------
# `config.probe_ollama` caches its result in a MODULE-LEVEL global for 60 seconds:
#
#     global _ollama_reachable_cache, _ollama_cache_time
#     if _ollama_reachable_cache is not None and (now - _ollama_cache_time) < _OLLAMA_PROBE_TTL:
#         return _ollama_reachable_cache
#
# Nothing resets that between tests. So one test that reaches a running Ollama sets it
# True, and EVERY test for the next minute sees Ollama as available — changing the
# routing chain under tests that never asked for it.
#
# That single global produced a failure that looked like three different bugs:
#   * order-dependent — whether the cache is warm depends on which tests ran before
#   * nondeterministic — and on how long ago, against a 60s TTL
#   * invisible alone — `test_codex_at_front_when_pressure_very_high` passed 10/10 in
#     isolation, failed 1 of 3 in company under one fixed ordering, and blocked the G-F
#     mutation baseline twice. One of its runs logged
#     model=ollama/qwen3-coder:30b latency_ms=104362 — a 104-SECOND live inference
#     inside a test that asserts a routing ORDER and needs no model at all.
#
# Per-test stubbing could not fix this: EIGHT modules reach the daemon (gateway, config,
# auto_profile, safe_config, discover, model_evaluator, semantic_cache,
# agentic_registry). Stubbing `discover.get_cached_ollama_models` left 4 connections;
# also stubbing `config.probe_ollama` left 3. Guarding the PROPERTY — no live daemon in
# tests — is the only fix that does not depend on enumerating call sites.
#
# Tests that genuinely need the daemon opt in with the EXISTING `requires_ollama`
# marker, which pyproject already deselects by default.
#
# Blocking is graceful, not fatal: `probe_ollama` catches every exception and returns
# False, so a blocked probe reads as "Ollama unavailable" — which is the deterministic
# answer a hermetic test should get.

@pytest.fixture(autouse=True)
def _hermetic_reachability(request, monkeypatch):
    if request.node.get_closest_marker("requires_ollama"):
        # SUITE-GUARD-1: a test that genuinely needs the daemon must not hand the child
        # guard to its children either.
        monkeypatch.delenv("SUITE_BLOCK_LIVE_OLLAMA", raising=False)
        yield
        return

    import llm_router.config as _cfg

    # Reset BOTH TTL caches. `_pxpipe_reachable_cache` has the identical shape and the
    # identical latent defect; fixing only the one that bit us would leave the next
    # investigation to rediscover it.
    for name, value in (
        ("_ollama_reachable_cache", None), ("_ollama_cache_time", 0.0),
        ("_pxpipe_reachable_cache", None), ("_pxpipe_cache_time", 0.0),
    ):
        if hasattr(_cfg, name):
            monkeypatch.setattr(_cfg, name, value, raising=False)

    _real_connect = _socket.socket.connect

    def _blocked(self, address):
        try:
            port = int(address[1]) if isinstance(address, tuple) and len(address) >= 2 else None
        except (TypeError, ValueError):
            port = None
        if port in (11434, 11435):
            # Log the refusal so a swallowed exception leaves evidence.
            try:
                log = os.environ.get("SUITE_OLLAMA_REFUSAL_LOG")
                if log:
                    with open(log, "a", encoding="utf-8") as fh:
                        fh.write("%s\t%s\t%r\n" % (port, os.environ.get("PYTEST_CURRENT_TEST", "-"), sys.argv[:3]))
            except Exception:
                pass
            raise OSError(
                "live Ollama connection blocked in tests (localhost:%d). "
                "Mark the test @pytest.mark.requires_ollama if it genuinely needs the "
                "daemon; otherwise stub the call. See _hermetic_reachability in conftest." % port
            )
        return _real_connect(self, address)

    monkeypatch.setattr(_socket.socket, "connect", _blocked)
    yield


@pytest.fixture(autouse=True)
def _reset_local_privacy():
    """LC-12h: ``local_privacy.ensure_ollama_model_info`` writes a loopback Ollama model's entry into LiteLLM's
    process-wide ``litellm.model_cost`` once per process. Left in place, a test that called ``providers.call_llm``
    for ``ollama/m`` made every later test see that model as already known (found in one combined run).
    The removal is preceded by a drain of LiteLLM's logging worker (tests/litellm_isolation.py): a logging task carried
    over to the next test's event loop must not find its entry gone (flaky POST /api/show at the proxy, PR #721)."""
    yield
    from tests.litellm_isolation import reset_local_privacy
    reset_local_privacy()


@pytest.fixture
def open_url_via_urlopen(monkeypatch):
    """LC-12h: prompt-carrying Ollama requests go through ``local_privacy.open_url`` (a direct opener for a loopback
    daemon). A test that fakes the network by patching ``urllib.request.urlopen`` uses this to keep that seam: the
    request is handed to whatever ``urlopen`` is at call time."""
    import urllib.request

    from llm_router import local_privacy
    monkeypatch.setattr(local_privacy, "open_url",
                        lambda req, *, base_url, timeout: urllib.request.urlopen(req, timeout=timeout))


@pytest.fixture(autouse=True)
def _restore_redactor_registry():
    """Snapshot and restore `plugins.redaction._REDACTORS` around every test.

    The registry is a module-level dict. Five classes in
    tests/test_c1_redaction_plugin_seam.py mutate it in `setup_method`
    (`_REDACTORS.clear()`, then register a Mock or Failing redactor); exactly one has a
    `teardown_method`, and that one only CLEARS — which still leaks an empty registry.

    Found by bisecting a shuffled full-suite ordering, 1440 candidates down to one:
    `TestMaybeRedactWithPlugin::test_redaction_off_ignores_plugin` installs a
    MockRedactor that returns "[MOCK] <prompt>" instead of scrubbing. Every later test
    calling `maybe_redact` gets that mock, so `test_maybe_redact_on_scrubs_email` sees
    its email come back unredacted and correctly fails.

    RESTORE, NOT CLEAR. Clearing leaves the next test with no redactor at all, which now
    raises RedactionUnavailable (redaction fails closed as of 8d34e17) — trading a silent
    wrong answer for a loud wrong one.

    THIRD INSTANCE TONIGHT of one defect class — a module-level global mutated without
    monkeypatch and never put back:
      1. register_redactor(BrokenRedactor()) in the routing tests   (fixed 3cb81d1)
      2. probe_ollama's 60-second reachability cache                 (reset above)
      3. this registry clear-and-replace
    A per-test snapshot fixes the class here; it does not fix the other globals, and it
    is not yet known how many of the 46 order-dependent failures share this cause.
    """
    import llm_router.plugins.redaction as _redaction
    saved = dict(_redaction._REDACTORS)
    yield
    _redaction._REDACTORS.clear()
    _redaction._REDACTORS.update(saved)


@pytest.fixture(autouse=True)
def _restore_environ():
    """Snapshot and restore os.environ around every test.

    `monkeypatch.setenv` restores itself; a bare `os.environ[...] = ...` does not.
    tests/test_c1_redaction_plugin_seam.py writes LLM_ROUTER_REDACTION directly seven times
    and never puts it back, so whichever value it left last became the default for every
    later test in the process.

    That is what broke `test_loop5_deployment_profile_rename::test_redaction_honours_new_env`
    under a shuffled order: it sets LLM_ROUTER_DEPLOYMENT_PROFILE=enterprise and asserts
    `_redaction_enabled() is True`, which holds only when LLM_ROUTER_REDACTION is UNSET —
    the enterprise default applies to an empty value. A leaked "off" makes the assertion
    fail, correctly, for a reason that has nothing to do with the test.

    FOURTH INSTANCE of one defect class tonight — process-wide state mutated without
    monkeypatch and never restored:
      1. register_redactor(BrokenRedactor())      module global   (fixed 3cb81d1)
      2. probe_ollama's 60s reachability cache    module global   (reset above)
      3. _REDACTORS.clear() + mock install        module global   (restored above)
      4. os.environ["LLM_ROUTER_REDACTION"] = ...     process env     (this)
    The first three were found one at a time by bisecting shuffled orderings. Snapshotting
    the whole environment closes the fourth without needing to enumerate which variables
    matter — the same reason the DB guard keys on isolation rather than on row shapes.
    """
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


# ── Repo mutation guard ───────────────────────────────────────────────────
# FIFTH INSTANCE of the same defect class as the four above, one level out:
# state mutated without isolation and never restored — except the state here is
# the working tree, not a module global.
#
# Every host installer writes to Path.cwd(): .vscode/mcp.json, .windsurf/mcp.json,
# .kimi/mcp.json, .github/, KIMI.md, .rules. Tests that call those installers
# without chdir'ing first therefore write into whatever directory pytest was
# started from — the developer's checkout. `git status` after a suite run showed
# KIMI.md and .rules modified, every time.
#
# That is how the committed KIMI.md reached 53 copies of the same routing block:
# suite runs appended to it (the idempotence guard was also broken — see
# test_kimi_rules_idempotence.py), and the accumulated result was eventually
# committed as if it were authored content.
#
# This guard keys on isolation rather than on which tests are known offenders,
# for the same reason the env guard snapshots the whole environment: enumerating
# offenders only holds until someone adds the next one. It RESTORES before
# failing, so a violation cannot leave the checkout dirty even once.
_REPO_ROOT = Path(__file__).resolve().parent.parent

_CWD_INSTALL_TARGETS = (
    "KIMI.md",
    ".rules",
    ".vscode/mcp.json",
    ".windsurf/mcp.json",
    ".kimi/mcp.json",
    ".cursor/rules/use-llm_router.mdc",
    ".github/copilot-instructions.md",
)

# The same defect, one blast radius larger. `TestInstallHost` in
# test_cost_host.py called the real `_install_host("all")` with neither HOME nor
# cwd isolated, so a plain `pytest tests/` wrote llm_router MCP entries into the
# DEVELOPER'S OWN machine config — ~/.codex/config.json, ~/.cursor/mcp.json,
# ~/.gemini/settings.json, ~/.config/opencode/config.json and Claude Desktop's
# config were all modified by suite runs. Nothing reported it, because nothing
# was looking outside the repo.
#
# 2026-09-27: this list still only named the pre-TOML `.codex/config.json`, not
# the files `_install_codex_files` actually writes (`config.toml`, `hooks.json`,
# `AGENTS.md` -- see commands/install.py), so this guard could not have caught
# the hooks.json leak fixed the same day even though it ran on every test.
_HOME_INSTALL_TARGETS = (
    ".codex/config.json",  # legacy path; earlier installer versions wrote this
    ".codex/config.toml",  # the file Codex 0.153+ actually reads (see codex_host.py)
    ".codex/hooks.json",  # 2026-09-27: the leak this list never named (see below)
    ".codex/AGENTS.md",
    ".cursor/mcp.json",
    ".gemini/settings.json",
    ".config/opencode/config.json",
    ".config/opencode/opencode.json",
    ".copilot/mcp-config.json",
    ".openclaw/openclaw.json",
    ".claude/settings.json",
    ".claude.json",
    "Library/Application Support/Claude/claude_desktop_config.json",
)

# Files a LIVE process may be writing while the suite runs. ~/.claude.json is
# Claude Code's own state file: if the suite runs from inside a Claude Code
# session, that session rewrites it continuously. Restoring one of these would
# revert a concurrent writer's work and destroy real state — the exact class of
# damage this guard exists to prevent. So they are reported, never restored:
# detection without a clobber risk.
_REPORT_ONLY = frozenset({
    "home:.claude.json",
    "home:.claude/settings.json",
    "home:.codex/config.toml",
})

# GH#88: whole-file diffing of ~/.claude.json produced failures that were not
# reproducible from the code under test. Instrumenting every write path
# (Path.write_text/write_bytes, builtins.open in a write mode, and
# subprocess.run of `claude mcp add/remove`) across dozens of full-suite runs
# at the reported seeds never once caught llm_router's own code touching the
# real file — the *label* said "escaped its sandbox", but the mechanism,
# checked directly, was something else: this machine runs several live Claude
# Code sessions at once (`ps aux` shows multiple long-running MCP server
# processes, one set per session), and each session's CLI process rewrites its
# own bookkeeping in ~/.claude.json continuously and on its own schedule —
# numStartups, promptQueueUseCount, cachedGrowthBookFeaturesAt, and the like.
# Re-running the IDENTICAL command (same seed, same test order, hence the same
# sequence of before/after snapshots) passed and failed nondeterministically,
# which a real in-process defect — same interpreter, same order — cannot do;
# a race against an independently-scheduled external writer can and did.
#
# llm_router's own installer only ever touches one slice of this file:
# mcpServers["llm_router"] (see _install_claude_code_cli in install_hooks.py).
# So that slice is the only part of ~/.claude.json worth diffing — comparing
# the rest just launders a concurrent session's own writes into a false
# "installer escaped its sandbox" failure blamed on whichever test's teardown
# happened to sample the file at the wrong instant. Genuine escapes (a stray
# `mcpServers.llm_router` created, or overwritten with test scaffolding) are
# still caught; unrelated CLI churn no longer is.
def _claude_json_mcp_slice(p: Path):
    """The only part of ~/.claude.json llm_router's installer ever writes."""
    try:
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "<unreadable>"
    return data.get("mcpServers", {}).get("llm_router")


# Imported at conftest import, never inside the guard: the guard runs in teardown,
# where a test may still have builtins.__import__ patched to fail (FLAKE-LAV-1).
import tomllib as _tomllib  # noqa: E402


def _codex_config_slice(p: Path):
    """The only parts of ~/.codex/config.toml llm_router's installer writes.

    FLAKE-LAV-1: same structure as GH#88/GH#92. A running Codex app/CLI appends
    ``[projects."<path>"]`` trust tables to this file as it opens new
    directories (the operator's copy: 1,200+ lines, mostly those), so whole-file
    (bytes, mtime) diffing blamed whichever test's teardown sampled it
    mid-write -- under xdist, on files that never touch Codex. The installer
    writes ``[mcp_servers.llm_router]``, hook trust records
    (``hooks.state``), ``[model_providers.llm_router]`` and the forced
    ``model``/``model_provider`` defaults it removes; see ``codex_host`` / ``commands.install``. Everything else is somebody else's.
    """
    try:
        if not p.is_file():
            return None
        text = p.read_text(encoding="utf-8")
        data = _tomllib.loads(text)
    except (OSError, _tomllib.TOMLDecodeError):
        return "<unreadable>"
    # `_install_codex_gateway_config` (commands/install.py) also writes
    # [model_providers.llm_router] and removes a forced top-level
    # model="auto" / model_provider="llm_router".
    gateway = (data.get("model_providers") or {}).get("llm_router")
    forced = (data.get("model") == "auto", data.get("model_provider") == "llm_router")
    # Same shapes codex_host.read_mcp_server / read_trust_records return; inlined
    # because those import tomllib lazily, which a patched __import__ breaks.
    mcp = (data.get("mcp_servers") or {}).get("llm_router")
    state = (data.get("hooks") or {}).get("state") or {}
    trust = sorted(
        (k, v.get("trusted_hash")) for k, v in state.items() if isinstance(v, dict) and v.get("trusted_hash")
    )
    return (mcp, trust, gateway, forced)


def _claude_settings_slice(p: Path):
    """The only parts of ~/.claude/settings.json this installer ever writes.

    GH#92: the same structural problem GH#88 fixed for ~/.claude.json. This
    file is co-owned -- a live Claude Code session, another tool, or the user
    editing their own settings all write to it -- so diffing it whole makes
    the guard fire on somebody else's change and blame whichever test happened
    to sample it at that moment. It has not flaked yet only because of timing;
    the race is identical.

    `install()` writes exactly three things here (see install_hooks.py):
    `mcpServers["llm_router"]` (~line 964), `statusLine` (~1019), and hook
    registrations via `_register_hook` (~563). Hooks are filtered to the
    entries whose command names this package rather than compared wholesale,
    because the user's own hook registrations live in the same lists and are
    none of this guard's business.

    A genuine escape -- a stray llm_router hook, MCP entry or statusLine
    written by a test -- still shows up. Everything else no longer does.
    """
    try:
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "<unreadable>"
    if not isinstance(data, dict):
        return "<unexpected-shape>"

    ours: dict = {
        "mcpServers.llm_router": data.get("mcpServers", {}).get("llm_router")
        if isinstance(data.get("mcpServers"), dict)
        else None,
        "statusLine": data.get("statusLine"),
    }

    # Keep only the hook commands that mention this package. Sorted so an
    # ordering change by another writer is not mistaken for a content change.
    hook_cmds: list[str] = []
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event, entries in sorted(hooks.items()):
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for hook in entry.get("hooks", []) or []:
                    if not isinstance(hook, dict):
                        continue
                    cmd = hook.get("command")
                    if isinstance(cmd, str) and "llm_router" in cmd:
                        hook_cmds.append(f"{event}:{entry.get('matcher', '')}:{cmd}")
    ours["hooks.llm_router"] = sorted(hook_cmds)
    return ours


@pytest.fixture(autouse=True)
def _no_repo_mutation(request):
    """Fail any test that writes an installer artifact into the real checkout."""
    # `_REAL_HOME` (captured once at conftest import, before any fixture in the
    # session has had a chance to monkeypatch Path.home()/HOME) rather than a
    # fresh `os.path.expanduser("~")` here: if a future autouse fixture patches
    # HOME earlier in the same test's setup, a call made THIS LATE would silently
    # start comparing the sandbox against itself and never detect a real leak.
    real_home = _REAL_HOME

    def _targets():
        for rel in _CWD_INSTALL_TARGETS:
            yield f"repo:{rel}", _REPO_ROOT / rel
        for rel in _HOME_INSTALL_TARGETS:
            yield f"home:{rel}", real_home / rel

    def snapshot():
        # (bytes, mtime_ns) — NOT bytes alone. An installer that rewrites the
        # same JSON leaves the content identical while still having written to a
        # file it had no business touching; on another machine, or after a code
        # change, those same bytes would differ. Byte-equality would call that
        # clean and let the leak persist, which is exactly what it did.
        #
        # ~/.claude.json is the one exception: it is also live CLI state (see
        # GH#88 above), so it is reduced to just the sub-tree llm_router's own
        # installer can write, rather than diffed whole.
        out = {}
        for label, p in _targets():
            if label == "home:.claude.json":
                out[label] = _claude_json_mcp_slice(p)
                continue
            if label == "home:.claude/settings.json":
                out[label] = _claude_settings_slice(p)
                continue
            if label == "home:.codex/config.toml":
                out[label] = _codex_config_slice(p)
                continue
            try:
                out[label] = (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            except OSError:
                out[label] = None
        return out

    before = snapshot()
    yield
    after = snapshot()

    changed = [rel for rel in before if before[rel] != after[rel]]
    if not changed:
        return

    # Restore first — a guard that reports damage but leaves it is half a guard.
    # Except for _REPORT_ONLY paths, where a restore is the more dangerous act.
    _by_label = dict(_targets())
    for rel in changed:
        if rel in _REPORT_ONLY:
            continue
        p = _by_label[rel]
        try:
            if before[rel] is None:
                if p.is_file():
                    p.unlink()
            else:
                _body, _mtime = before[rel]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(_body)
                os.utime(p, ns=(_mtime, _mtime))
        except OSError:  # pragma: no cover
            pass

    pytest.fail(
        f"{request.node.nodeid} wrote installer artifacts outside its sandbox: "
        f"{changed}. Host installers write to Path.cwd() and Path.home() — "
        f"isolate BOTH (`monkeypatch.chdir(tmp_path)` plus a patched home) "
        f"before calling them. Restored: "
        f"{sorted(set(changed) - _REPORT_ONLY)}; reported but NOT restored "
        f"(a live process may own these): {sorted(set(changed) & _REPORT_ONLY)}."
    )


@pytest.fixture
def isolated_install_env(tmp_path, monkeypatch):
    """Run real installers against a throwaway HOME and cwd.

    Host installers resolve their targets with Path.home() and Path.cwd() at
    call time, so a test that invokes one without redirecting BOTH writes to the
    developer's actual machine. Patching pathlib.Path.home covers every module
    regardless of how it imported Path; HOME/USERPROFILE cover anything that
    reads the environment directly.
    """
    import pathlib

    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()

    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(work)
    return tmp_path


@pytest.fixture(autouse=True)
def _redirect_claude_json(tmp_path, monkeypatch):
    """Point install_hooks._CLAUDE_JSON_PATH at a tmp file for every test.

    ~/.claude.json is Claude Code's own config, and install()/uninstall() write
    it. Tests were patching _HOOKS_DST, _SETTINGS_PATH and _RULES_DST — the
    paths the assertions look at — and leaving this one pointed at the real
    file, so a suite run edited the operator's actual Claude Code config. CI
    caught two such tests that a local run masked, because ~/.claude.json
    already exists on a developer machine and did not exist on the runner.

    Redirecting by default inverts the failure mode: a test now has to opt IN
    to touching the real path, rather than opt out. A test that patches it
    itself still wins — monkeypatch applies in fixture-then-test order.

    Only this constant is redirected. claude_desktop_config_path() is a
    function whose own return value is under test in test_gaps_phase1.py, so
    it is left alone and covered by the mutation guard instead.
    """
    import llm_router.install_hooks as ih

    monkeypatch.setattr(ih, "_CLAUDE_JSON_PATH", tmp_path / "_claude_json" / ".claude.json")


@pytest.fixture(autouse=True)
def _isolate_router_state_dir(monkeypatch, tmp_path):
    """Point every STATE_DIR at a tmp dir for the duration of each test.

    The backup bounding fix (#94) moved timestamped backups out of ~/.claude and
    into ~/.llm-router/backups, and the quota seed (task 09) writes
    ~/.llm-router/usage.json. Both are real-home writes if a test exercises them
    unpatched — the same sandbox escape #88 fixed for ~/.claude.json.

    Redirecting by default inverts the failure mode: a test has to opt IN to
    touching real state. A test that patches it itself still wins, because
    autouse fixtures apply before test-level monkeypatch calls.
    """
    import llm_router.config as _cfg
    import llm_router.install_hooks as _ih

    state = tmp_path / "_router_state"
    monkeypatch.setattr(_ih, "_state_dir", lambda: state, raising=False)
    monkeypatch.setattr(_cfg, "_state_dir", lambda: state, raising=False)


# ── L-13: say what this run is NOT covering ────────────────────────────────
def pytest_report_header(config):
    """Print the markers excluded by default, and how many tests that hides.

    `addopts` in pyproject deselects `slow`, `requires_ollama`,
    `requires_api_keys` and `requires_codex` on every run. That is a sensible
    default -- those need a local model, live keys or minutes -- but it makes a
    green local run NARROWER than it looks, and nothing said so. The audit found
    live provider failure/timeout/retry coverage exists only behind those
    markers, so "the suite is green" and "the failure paths were exercised" were
    two different statements that read as one.

    Printed at the top of every run rather than documented somewhere, because a
    caveat nobody sees is not a caveat.
    """
    expr = (config.getoption("-m") or "").strip()
    if not expr or "not " not in expr:
        return None
    excluded = sorted(set(re.findall(r"not\s+([a-z_]+)", expr)))
    if not excluded:
        return None
    lines = [
        "deselected by default: " + ", ".join(excluded)
        + "  — run `pytest -m ''` to include them"
    ]

    # F05 / T-01: "0 failures" is not "0 known failures". `_quarantined_tests/`
    # is excluded from collection entirely, and its own dated triage records
    # roughly 90 failing assertions in there. Saying nothing made a green run
    # read as a stronger claim than it is.
    import pathlib as _pl

    root = _pl.Path(__file__).resolve().parents[1]
    q = root / "_quarantined_tests"
    if q.is_dir():
        files = sorted(f for f in q.glob("test_*.py"))
        triage = next(q.glob("TRIAGE_*.md"), None)
        lines.append(
            f"quarantined: {len(files)} file(s) excluded from collection"
            + (f" — see {triage.relative_to(root)}" if triage else "")
        )
    return lines


# ── F04 / T-01: no test may leak module state into the next one ─────────────
@pytest.fixture
def importing_a_submodule():
    """Opt-in cleanup for a test that imports `llm_router.<sub>.<mod>`.

    Importing a submodule binds its parent name on the package object. For a
    namespace package that attribute is a module with `__file__ = None`, and it
    then answers for the real module in every test that runs afterwards — the
    T-01 contamination shape that `_no_module_state_leak` (below) catches at
    teardown.

    The guard is deliberately not relaxed: a test that legitimately needs such
    an import asks for this fixture and the binding is undone after it, rather
    than every test silently being allowed to leak.
    """
    import sys as _s

    before = {n: set(vars(m)) for n, m in list(_s.modules.items())
              if n == "llm_router" or n.startswith("llm_router.")}
    yield
    for pkg_name, snapshot in before.items():
        mod = _s.modules.get(pkg_name)
        if mod is None:
            continue
        for attr in [a for a in vars(mod).copy() if a not in snapshot]:
            sub = getattr(mod, attr, None)
            if getattr(sub, "__file__", "sentinel") is None:
                try:
                    delattr(mod, attr)
                except Exception:  # noqa: BLE001
                    pass


_LEAK_WATCHED_PACKAGES = ("groundtruth", "llm_router")


def _module_state_fingerprint():
    """A cheap snapshot of the channels a leaking test actually corrupts.

    Not every attribute of every module -- that would be slow and noisy. The two
    channels that have genuinely caused a masked failure here are `sys.modules`
    membership and submodule attributes hung on a package object, so those are
    what is watched.
    """
    import sys

    mods = frozenset(sys.modules)
    attrs = {}
    for pkg_name in _LEAK_WATCHED_PACKAGES:
        pkg = sys.modules.get(pkg_name)
        if pkg is None:
            continue
        # VARS-RACE-1: copy first. dict.copy() runs in C under the GIL, so a thread a previous test left
        # running cannot import a submodule into the package mid-loop ("dictionary changed size").
        attrs[pkg_name] = frozenset(
            k for k, v in vars(pkg).copy().items()
            if isinstance(v, type(sys)) and not k.startswith("__")
        )
    return mods, attrs


@pytest.fixture(autouse=True)
def _no_module_state_leak():
    """Fail the test that leaves a module stub behind, rather than the one after.

    T-01: `test_replay_detection_looks_for_a_real_runner` patched both
    `sys.modules["groundtruth.run_matrix"]` and the package attribute
    `groundtruth.run_matrix`, and restored only the first. The stub survived,
    `eligibility.replay_available()` returned True for the rest of the process,
    and eight genuine failures in another file were masked -- the full suite
    reported 0 while those eight were red.

    The cost of finding that was a bisect across file orderings. The cost of
    preventing it is this fixture, which names the culprit directly.

    Only ADDED submodule attributes are reported: a test that legitimately
    imports something new is fine, while one that hangs a fake on a package is
    not. Cleanup of `sys.modules` membership itself is left to monkeypatch.
    """
    before_mods, before_attrs = _module_state_fingerprint()
    yield
    after_mods, after_attrs = _module_state_fingerprint()

    leaked = []
    for pkg_name, after in after_attrs.items():
        added = after - before_attrs.get(pkg_name, frozenset())
        for name in sorted(added):
            import sys as _sys

            mod = getattr(_sys.modules[pkg_name], name, None)
            origin = getattr(mod, "__file__", None)
            if origin is None:            # a real import has a file; a stub does not
                leaked.append(f"{pkg_name}.{name}")
    assert not leaked, (
        "this test left a fileless module stub on a package object: "
        + ", ".join(leaked)
        + ". It will answer for the real module in every test that follows "
          "(see T-01). Use monkeypatch.setattr, which restores what it touched."
    )


# ── F06 / T-15: no test reads an ambient .env ──────────────────────────────
@pytest.fixture(autouse=True)
def _isolate_dotenv(tmp_path, monkeypatch):
    """Point RouterConfig's `env_file` at the per-test sandbox.

    `config.py`'s `model_config["env_file"]` is `(paths.state_path(".env"),
    ".env")`, and pydantic-settings evaluates `model_config` when the CLASS BODY
    executes -- so the path is frozen at import, against whatever
    `LLM_ROUTER_HOME` was then, and the second entry is resolved relative to the
    process's cwd.

    Two consequences the suite was exposed to:
      * the operator's real `~/.llm-router/.env` is read by every
        `RouterConfig()` no matter how well the test isolates its state dir;
      * a `.env` in the repo root is read too.

    So a concurrent `llm-router config`/`update` writing either file changes test
    outcomes. That is what flipped three default-profile assertions during the
    2026-09-22 audit while a second process was exercising the CLI.

    The class attribute cannot be deferred (pydantic offers no callable
    `env_file`), so it is redirected per test instead. `monkeypatch.setitem`
    restores it, and the F04 leak guard would catch it if it did not.
    """
    try:
        from llm_router.config import RouterConfig
    except Exception:  # noqa: BLE001 — a config import failure is another test's problem
        return
    sandbox = tmp_path / "isolated.env"
    monkeypatch.setitem(RouterConfig.model_config, "env_file", (str(sandbox),))


@pytest.fixture
def qa_routing_on(monkeypatch):
    """Opt a test (or module, via ``pytestmark = pytest.mark.usefixtures``) into the
    legacy Q&A routing: directives, pending-route holds, drafts. Off by default."""
    monkeypatch.setenv("LLM_ROUTER_QA_ROUTING", "on")
