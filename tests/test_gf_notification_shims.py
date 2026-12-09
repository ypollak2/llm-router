"""UX-01 / UX-09: the former OS-notification shims are gone; what is left is in-band.

This file used to pin the platform dispatch and binary names of `cost.fire_budget_alert`
(`osascript`, `notify-send`) and `router._native_notify`, for the G-F mutation campaign.
Both were OS popups (the second on every routed call, with no off switch), which the
owner ruled out: nothing leaves the Terminal. `_native_notify` is deleted;
`fire_budget_alert` now only logs and returns the in-band text.

The behaviour tests for the replacement live in `tests/test_ux_no_os_popups.py`.
"""

from __future__ import annotations

import subprocess
import sys

from llm_router import cost, router


def test_native_notify_is_deleted():
    assert not hasattr(router, "_native_notify")


def test_fire_budget_alert_logs_and_returns_the_text_without_any_subprocess(monkeypatch, caplog):
    spawned: list = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    for platform in ("darwin", "linux", "win32"):
        monkeypatch.setattr(sys, "platform", platform)
        with caplog.at_level("WARNING", logger="llm_router.cost"):
            out = cost.fire_budget_alert("Daily spend $4.600 is at 92% of the $5.00 limit.")
        assert out == "Daily spend $4.600 is at 92% of the $5.00 limit."
    assert spawned == []
    assert any("92%" in r.getMessage() for r in caplog.records)
