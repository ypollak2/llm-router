"""Tests for the dashboard command (UX-TUI-1: one terminal dashboard, no web mode)."""

from __future__ import annotations

import pytest


class TestDashboardArguments:
    def test_web_flag_is_gone_with_a_short_message(self, capsys):
        from llm_router.commands.dashboard import REMOVED_WEB, cmd_dashboard

        assert cmd_dashboard(["--web"]) == 2
        err = capsys.readouterr().err
        assert REMOVED_WEB in err
        assert "llm-router dashboard" in err and len(err.splitlines()) <= 3

    @pytest.mark.parametrize("args", [["--port", "8000"], ["--web", "--port", "8000"], ["--port=8000"]])
    def test_port_flag_is_gone_too(self, args, capsys):
        from llm_router.commands.dashboard import cmd_dashboard

        assert cmd_dashboard(args) == 2
        assert "removed" in capsys.readouterr().err

    def test_unknown_argument_prints_usage(self, capsys):
        from llm_router.commands.dashboard import cmd_dashboard

        assert cmd_dashboard(["bogus"]) == 2
        assert "usage: llm-router dashboard" in capsys.readouterr().err


class TestDashboardLaunch:
    def test_cmd_dashboard_exists(self):
        from llm_router.commands.dashboard import cmd_dashboard

        assert callable(cmd_dashboard)

    def test_default_launches_the_one_tui(self, monkeypatch):
        from llm_router.commands.dashboard import cmd_dashboard

        calls: list[str] = []
        monkeypatch.setattr("llm_router.dashboard.tui.run", lambda: calls.append("run"))
        assert cmd_dashboard([]) == 0
        assert calls == ["run"]

    def test_ctrl_c_exits_zero(self, monkeypatch):
        from llm_router.commands.dashboard import cmd_dashboard

        def boom() -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr("llm_router.dashboard.tui.run", boom)
        assert cmd_dashboard([]) == 0
