"""FIX1220-CLI-WHICH: CLIs found on PATH; a logged-out Codex is labelled, not "none"."""
from __future__ import annotations

import stat

import pytest

from llm_router import claude_agent, codex_agent, gemini_cli_agent
from tests.test_seats_detection import CODEX_CHATGPT, CODEX_OUT, _detect, _runner


def _fake_cli(directory, name):
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.mark.parametrize(
    "name, module, finder, paths, override",
    [
        ("codex", codex_agent, "find_codex_binary", "CODEX_PATHS", "CODEX_PATH"),
        ("claude", claude_agent, "find_claude_binary", "CLAUDE_PATHS", "CLAUDE_CODE_PATH"),
        ("gemini", gemini_cli_agent, "find_gemini_binary", "GEMINI_PATHS", "GEMINI_CLI_PATH"),
    ],
)
def test_cli_only_on_path_is_found(tmp_path, monkeypatch, name, module, finder, paths, override):
    exe = _fake_cli(tmp_path, name)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv(override, raising=False)
    monkeypatch.setattr(module, paths, [])
    assert getattr(module, finder)() == exe


def test_logged_out_codex_is_labelled_and_not_a_seat(tmp_path):
    seats = _detect(tmp_path, runner=_runner({"codex login": CODEX_OUT}))
    assert seats.codex.logged_out
    assert not seats.codex.present
    assert "codex (logged out)" in seats.summary_line()
    assert "codex=none" not in seats.summary_line()
    assert "codex" not in seats.free_bucket()


def test_logged_in_codex_label_is_unchanged(tmp_path):
    seats = _detect(tmp_path, runner=_runner({"codex login": CODEX_CHATGPT}))
    assert not seats.codex.logged_out
    assert "codex=chatgpt(" in seats.summary_line()


def test_codex_not_installed_stays_none(tmp_path):
    seats = _detect(tmp_path, runner=_runner({}))
    assert not seats.codex.logged_out
    assert "codex=none" in seats.summary_line()
