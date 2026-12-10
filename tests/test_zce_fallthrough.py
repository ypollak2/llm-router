"""PARITY-ZC-FALLTHROUGH: the scoped zero-Claude hook must never leave a turn unanswered.

2026-12-09 host-parity audit: with ``LLM_ROUTER_ZERO_CLAUDE_SCOPE=edit`` the UserPromptSubmit hook
intercepted 10 of 12 probe prompts and BLOCKED 6 of them after 3 failed local attempts (4 Q&A, the
write-a-test probe, the log summary), so nobody answered. Two causes:

* classifier: "Do not modify any files" supplied the only edit verb ("modify"), so read-only prompts
  looked edit-shaped;
* fail-closed path: a local edit that failed returned ``block``.

Contract: a prompt that is not edit-shaped is not intercepted; an edit that was tried and failed lets
the turn through with a one-line note as additionalContext; a successful edit is unchanged.

The owner's live config sets ``LLM_ROUTER_ZERO_CLAUDE_SCOPE=edit`` and not ``LLM_ROUTER_ZERO_CLAUDE``
(checked in ~/.claude/settings.json), so the Q&A cases run that way. ``LLM_ROUTER_ZERO_CLAUDE=1`` is the
separate strict mode that blocks every unrouted turn by design; the failed-edit note is asserted under both.

The hook runs as a real subprocess on a Claude Code UserPromptSubmit payload. No model is reachable:
OLLAMA_HOST / LLM_ROUTER_OLLAMA_URL point at 127.0.0.1:9 (discard), or at a local stub that answers
nothing useful.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from tests._child_ollama_guard import guard_pythonpath

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "src" / "llm_router" / "hooks" / "auto-route.py"
FIXTURE = ROOT / "tests" / "fixtures" / "parity_zc_probe_prompts.json"

sys.path.insert(0, str(ROOT / "src"))

from llm_router import zero_claude_edit as zce  # noqa: E402

PROMPTS = json.loads(FIXTURE.read_text(encoding="utf-8"))["prompts"]
BLOCKED_PROBES = ["P01", "P02", "P03", "P04", "P10", "P11"]  # blocked in the audit; none is an edit request
EDIT_PROBES = ["P05", "P07"]                                  # genuine edits
DEAD_MODEL_URL = "http://127.0.0.1:9"                        # discard port: refuses connections
MODEL = "unreachable-model:latest"

NOTE_MARKERS = ("ZERO_CLAUDE", "BLOCKED", "CHZ-", "claude:")  # internal ids / escape hatch must not leak


def test_fixture_is_the_audit_prompts():
    assert sorted(PROMPTS) == sorted(BLOCKED_PROBES + EDIT_PROBES)
    assert "Do not modify any files" in PROMPTS["P01"]


# ── classifier, unit ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("probe", BLOCKED_PROBES)
def test_blocked_probe_prompts_are_not_edit_shaped(probe):
    result = zce.classify_edit_prompt(PROMPTS[probe])
    assert not result.is_edit, (probe, result.reason)


@pytest.mark.parametrize("probe", EDIT_PROBES)
def test_genuine_edit_prompts_stay_edit_shaped(probe):
    result = zce.classify_edit_prompt(PROMPTS[probe])
    assert result.is_edit, (probe, result.reason)


@pytest.mark.parametrize(
    "prompt",
    [
        "Explain how to fix app/config.py. Do not modify any files.",
        "Don't change any file. What does retry.py do when it fails?",
        "Describe app/cart.py and never edit any files.",
    ],
)
def test_blanket_no_file_changes_makes_the_prompt_read_only(prompt):
    assert not zce.classify_edit_prompt(prompt).is_edit


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix app/stats.py median(). Do not edit the existing tests.",
        "Add remove() to app/cart.py. Don't modify any file outside app/.",
        "Fix a.py. Never touch any file except a.py and its test.",
        "Rename foo to bar in a.py. Don't change anything else.",
        "Fix a.py. Don't modify any files without asking me first.",
        "Fix a.py. Never change any file unless I name it.",
        "Fix a.py. Do not touch any file named conftest.py.",
        "Fix a.py. Don't edit any files save a.py.",
    ],
)
def test_scoped_limiters_still_leave_a_real_edit(prompt):
    result = zce.classify_edit_prompt(prompt)
    assert result.is_edit, result.reason


def test_a_forbidden_verb_is_not_the_edit_verb():
    assert not zce.classify_edit_prompt("Summarise logs/server.log. Do not modify the file.").is_edit
    assert not zce.classify_edit_prompt("Write tests in tests/test_x.py. Do not modify app/x.py.").is_edit


# ── hook, real subprocess ────────────────────────────────────────────────────


class _GarbageOllama(BaseHTTPRequestHandler):
    """Answers /api/tags with the model and every generation with prose, so each attempt fails."""

    def log_message(self, *_a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"models": [{"name": MODEL}]} if self.path.startswith("/api/tags") else {"ok": True})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        self._send({"model": MODEL, "done": True, "message": {"role": "assistant", "content": "I cannot do that."}})


@pytest.fixture
def garbage_ollama():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GarbageOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield "http://%s:%d" % server.server_address
    finally:
        server.shutdown()
        server.server_close()


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path):
    """The audit's small Python project: a clean git repo holding the files the prompts name."""
    root = tmp_path / "proj"
    for rel, text in {
        "README.md": "# small project\n",
        "app/config.py": "def parse_config(text):\n    return {}\n",
        "app/textutil.py": "def slugify(s):\n    return s\n\n\ndef truncate(s, max_len):\n    return s[:max_len]\n",
        "app/cart.py": "class Cart:\n    pass\n",
        "logs/server.log": "2026-01-01 INFO start\n",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _run_hook(prompt: str, home: Path, cwd: Path, ollama_url: str, extra_env: dict | None = None):
    (home / ".llm-router").mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    env.update({
        "HOME": str(home),
        "LLM_ROUTER_HOME": str(home / ".llm-router"),
        "PYTHONPATH": guard_pythonpath(str(ROOT / "src")),
        "LLM_ROUTER_OLLAMA_URL": ollama_url,
        "OLLAMA_HOST": ollama_url,
        "LLM_ROUTER_OLLAMA_MODEL": MODEL,
        "OPENAI_BASE_URL": DEAD_MODEL_URL,
        "ANTHROPIC_BASE_URL": DEAD_MODEL_URL,
        "LLM_ROUTER_DISABLE_LLM_CLASSIFIERS": "1",
        "LLM_ROUTER_ZERO_CLAUDE_SCOPE": "edit",
        "OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "",
    })
    env.update(extra_env or {})
    if env.get("LLM_ROUTER_ZERO_CLAUDE") is None:
        env.pop("LLM_ROUTER_ZERO_CLAUDE", None)
    payload = {"hook_event_name": "UserPromptSubmit", "prompt": prompt, "session_id": "zcf", "cwd": str(cwd)}
    result = subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
        env=env, cwd=str(home), timeout=90,
    )
    out = result.stdout.strip()
    return (json.loads(out) if out else None), result


def _assert_not_blocked(out):
    if out is None:
        return
    assert isinstance(out, dict)
    assert out.get("decision") != "block", out
    assert out.get("continue") is not False, out
    assert "ZERO_CLAUDE_EDIT BLOCKED" not in json.dumps(out)


@pytest.mark.parametrize("probe", BLOCKED_PROBES)
def test_blocked_probe_is_not_intercepted(tmp_path, project, probe):
    """Not edit-shaped: the edit lever does not touch it (no note, no block), model unreachable."""
    out, result = _run_hook(PROMPTS[probe], tmp_path, project, DEAD_MODEL_URL)
    _assert_not_blocked(out)
    assert "FAILED_FALLTHROUGH" not in _debug_log(tmp_path)  # the lever never tried an edit
    assert "not edit-class" in _debug_log(tmp_path), _debug_log(tmp_path)[-600:]
    assert result.returncode == 0


@pytest.mark.parametrize("strict", [None, "1"], ids=["scope-only", "strict-zero-claude"])
@pytest.mark.parametrize("probe", EDIT_PROBES)
def test_failed_edit_falls_through_with_a_note(tmp_path, project, garbage_ollama, probe, strict):
    """Edit-shaped, three attempts fail: Claude gets the turn and a one-line note, no block."""
    before = {p: p.read_text() for p in project.glob("app/*.py")}
    out, result = _run_hook(
        PROMPTS[probe], tmp_path, project, garbage_ollama, {"LLM_ROUTER_ZERO_CLAUDE": strict},
    )
    _assert_not_blocked(out)
    assert out is not None, result.stderr[-400:]
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert ctx == zce.FAILED_ATTEMPT_NOTE
    assert "\n" not in ctx
    assert not any(m in ctx for m in NOTE_MARKERS), ctx
    assert {p: p.read_text() for p in project.glob("app/*.py")} == before  # nothing half-applied
    assert "FAILED_FALLTHROUGH" in _debug_log(tmp_path)


@pytest.mark.parametrize("probe", EDIT_PROBES)
def test_unreachable_model_falls_through_with_a_note(tmp_path, project, probe):
    out, _ = _run_hook(PROMPTS[probe], tmp_path, project, DEAD_MODEL_URL, {"LLM_ROUTER_ZERO_CLAUDE": "1"})
    _assert_not_blocked(out)
    assert out is not None and out["hookSpecificOutput"]["additionalContext"] == zce.FAILED_ATTEMPT_NOTE


def test_successful_edit_still_blocks_with_the_applied_message(tmp_path, project):
    """(c) unchanged: an applied local edit replaces the turn and says what changed."""

    class _Good(_GarbageOllama):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            edit = [{"file": "app/cart.py", "old_string": "class Cart:\n    pass\n",
                     "new_string": "class Cart:\n    pass\n\n    def remove(self, sku):\n        pass\n",
                     "description": "add remove"}]
            self._send({"model": MODEL, "done": True, "message": {"role": "assistant", "content": json.dumps(edit)}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Good)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out, _ = _run_hook(
            "Add a method remove(sku) to the Cart class in app/cart.py.", tmp_path, project,
            "http://%s:%d" % server.server_address,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert out is not None and out.get("decision") == "block"
    assert "ZERO_CLAUDE_EDIT APPLIED" in out["reason"]
    assert "def remove" in (project / "app" / "cart.py").read_text()


def _debug_log(home: Path) -> str:
    return "".join(p.read_text() for p in (home / ".llm-router").glob("auto-route-debug*.log"))
