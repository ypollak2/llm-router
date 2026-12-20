"""FIX1220-FRESH-DEFAULTS (item 4): a fresh install seeds ``session_kind_overrides.json`` as ``{}``.

Nothing else writes the file, and while it is missing the proxy refuses every session (fail closed).
An unreadable file must keep failing closed, so the seed never touches an existing file.
"""
from __future__ import annotations

import json
import stat
import sys

import pytest

from llm_router import session_kind
from llm_router.commands import install
from llm_router.proxy import local_mode
from tests.test_p212_four_path_receipt import _twin
from tests.test_proxy_local_with_tiers import opus, turn_body


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    monkeypatch.setattr(session_kind, "_OVERRIDES_CACHE", {})
    monkeypatch.setattr(session_kind, "_OVERRIDES_PROBLEM", {})
    monkeypatch.delenv(local_mode.EXEMPT_POLICY_ENV, raising=False)


def _organic_main_thread():
    return opus(turn_body(["fix the failing test"]))


def test_fresh_install_creates_the_overrides_file_and_the_proxy_stops_failing_closed(tmp_path, monkeypatch):
    _twin(tmp_path / "home", monkeypatch)
    path = session_kind.overrides_path()
    path.unlink(missing_ok=True)

    assert local_mode.exempt_reason(_organic_main_thread(), "s-1")[1] == "missing"  # the fresh-machine state

    assert install.cmd_install(["--auto"]) == 0

    assert json.loads(path.read_text()) == {}
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert local_mode.exempt_reason(_organic_main_thread(), "s-1") == (None, None)


def test_seed_never_touches_an_existing_file(tmp_path, monkeypatch):
    _twin(tmp_path / "home", monkeypatch)
    path = session_kind.overrides_path()
    path.write_text('{"s-9": {"kind": "research", "reason": "mine"}}')
    assert session_kind.ensure_overrides_file() is False
    assert json.loads(path.read_text()) == {"s-9": {"kind": "research", "reason": "mine"}}


def test_unreadable_file_still_fails_closed(tmp_path, monkeypatch):
    _twin(tmp_path / "home", monkeypatch)
    path = session_kind.overrides_path()
    path.write_text("[1, 2")
    assert session_kind.ensure_overrides_file() is False
    assert path.read_text() == "[1, 2"
    assert local_mode.exempt_reason(_organic_main_thread(), "s-1")[1] == "unreadable"
