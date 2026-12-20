"""FU1220-WINDOWS-FU item 4: the rescan claim is locked on Windows too.

`_claim_attempt` used to take flock (POSIX) and, on Windows, run with no lock at all, so two
processes could both claim the same retry window. Now the Windows branch takes the file_lock
exclusive lock (msvcrt there), without waiting: a lock held by another process is no claim.

The Windows branch is selected by making `import fcntl` fail; file_lock keeps its own
platform primitive, so on this machine the lock is a real flock and the test is meaningful.
"""

from __future__ import annotations

import sys

import pytest

from llm_router import discovery_rescan, file_lock, paths


@pytest.fixture
def no_fcntl(monkeypatch):
    """What a Windows process sees: `import fcntl` raises ImportError."""
    monkeypatch.setitem(sys.modules, "fcntl", None)


def _sibling_lock() -> object:
    return paths.state_path("discovery.rescan_attempt.lock")


def test_windows_claim_is_refused_while_another_process_holds_the_lock(monkeypatch, tmp_path, no_fcntl):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    with file_lock.exclusive_lock(_sibling_lock(), timeout=0.0) as held:
        assert held is True  # the other holder really has it
        assert discovery_rescan._claim_attempt(1000.0, 60.0) is False


def test_windows_claim_is_taken_once_the_lock_is_free(monkeypatch, tmp_path, no_fcntl):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    assert discovery_rescan._claim_attempt(1000.0, 60.0) is True
    assert discovery_rescan._claim_attempt(1010.0, 60.0) is False  # inside the gap
    assert discovery_rescan._claim_attempt(1100.0, 60.0) is True  # gap passed


def test_posix_claim_path_is_unchanged(monkeypatch, tmp_path):
    """With fcntl present the claim is the same flock and the same gap logic as before."""
    pytest.importorskip("fcntl")
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path / "home"))
    assert discovery_rescan._claim_attempt(1000.0, 60.0) is True
    assert discovery_rescan._claim_attempt(1010.0, 60.0) is False
    assert discovery_rescan._claim_attempt(1100.0, 60.0) is True
