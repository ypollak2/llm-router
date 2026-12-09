"""Answer a tool call locally so its output never reaches Claude.

80.5% of tool-output tokens on this machine over 5 days were images; 14.3% were
shell output. Neither can be reduced after the call — a PostToolUse hook cannot
replace a tool result (verified live: `updatedOutput` ignored,
`additionalContext` appends). Preventing the call is the only mechanism, and a
PreToolUse `deny` carrying the answer in `permissionDecisionReason` was verified
in-session: the file was never loaded and the substitute text arrived.

The rule every test here enforces: any uncertainty returns None and the call
proceeds to Claude. The expensive right answer beats the cheap wrong one.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_router.hooks import tool_intercept as ti
from tests._child_ollama_guard import guard_pythonpath, guarded_sitecustomize


@pytest.fixture(autouse=True)
def _off_by_default(monkeypatch, tmp_path):
    """Clearing the env vars is not enough to isolate these.

    The flags also resolve from ~/.llm-router/routing.yaml — deliberately, since
    a hook never sees a shell export. That means a developer who has turned
    interception ON for real would have flipped these tests' answers, and the
    suite would pass or fail based on machine configuration rather than code.
    LLM_ROUTER_HOME points the lookup at an empty tmp dir.
    """
    monkeypatch.delenv("LLM_ROUTER_IMAGE_INTERCEPT", raising=False)
    monkeypatch.delenv("LLM_ROUTER_BASH_INTERCEPT", raising=False)
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))


# ── gating ──────────────────────────────────────────────────────────────────

def test_both_intercepts_are_off_by_default():
    """A description is not a substitute for looking, and running a command in
    the hook makes the hook the executor. Both are decisions the user makes."""
    assert ti.image_intercept_enabled() is False
    assert ti.bash_intercept_enabled() is False


@pytest.mark.parametrize("val", ["1", "on", "true", "yes", "ON"])
def test_the_flags_accept_the_usual_spellings(monkeypatch, val):
    monkeypatch.setenv("LLM_ROUTER_IMAGE_INTERCEPT", val)
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", val)
    assert ti.image_intercept_enabled() and ti.bash_intercept_enabled()


def test_nothing_is_intercepted_while_off():
    assert ti.try_intercept_read(
        {"tool_name": "Read", "tool_input": {"file_path": "a.png"}}) is None
    assert ti.try_intercept_bash(
        {"tool_name": "Bash", "tool_input": {"command": "ls -la"}}) is None


# ── images ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path,expected", [
    ("a.png", True), ("a.PNG", True), ("a.jpg", True), ("a.jpeg", True),
    ("a.webp", True), ("a.gif", True),
    ("a.svg", False),   # text, not an image to a vision model
    ("a.pdf", False), ("a.py", False), ("a", False), ("", False),
])
def test_only_real_raster_images_qualify(path, expected):
    assert ti.is_image(path) is expected


def test_a_non_read_tool_is_never_intercepted_as_an_image(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_IMAGE_INTERCEPT", "1")
    assert ti.try_intercept_read(
        {"tool_name": "Write", "tool_input": {"file_path": "a.png"}}) is None


def test_no_proven_vision_model_means_claude_reads_it(monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_IMAGE_INTERCEPT", "1")
    monkeypatch.setattr("llm_router.vision_registry.best_vision_model",
                        lambda **k: None)
    assert ti.try_intercept_read(
        {"tool_name": "Read", "tool_input": {"file_path": "a.png"}}) is None


def test_an_oversized_image_falls_through(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"\x00" * (ti.MAX_IMAGE_BYTES + 1))
    assert ti.describe_image(str(big), "any:model") is None


def test_a_missing_file_falls_through():
    assert ti.describe_image("/nonexistent/x.png", "any:model") is None


def test_a_two_word_reply_is_treated_as_failure(monkeypatch, tmp_path):
    """A terse reply is a failure wearing a success's clothes: it would be
    substituted for the image and look like an answer."""
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"message": {"content": "a form"}}).encode()

    monkeypatch.setattr(ti.urllib.request, "urlopen", lambda *a, **k: _R())
    assert ti.describe_image(str(img), "m") is None


def test_an_unreachable_model_falls_through(monkeypatch, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    monkeypatch.setattr(ti.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert ti.describe_image(str(img), "m") is None


# ── the substitute message ──────────────────────────────────────────────────

def test_the_message_says_it_is_not_an_error():
    """The substitute arrives wrapped as an ERROR. Text that does not say
    'this is your result, continue' invites a retry, and a retry loop costs
    more than the interception saves."""
    msg = ti.substitute_message("/x/a.png", "m:1", "a long description " * 5)
    assert "not an error" in msg.lower()
    assert "continue" in msg.lower()


def test_the_message_attributes_the_description():
    """Without this the model may report the description as its own observation
    of an image it never saw."""
    msg = ti.substitute_message("/x/a.png", "m:1", "desc " * 20)
    assert "m:1" in msg
    assert "do not present it as your own" in msg.lower()


def test_the_message_carries_the_escape_hatch():
    """The model is the only party that can judge the description insufficient,
    and it cannot ask for the real image unless it is told how."""
    msg = ti.substitute_message("/x/a.png", "m:1", "desc " * 20)
    assert "LLM_ROUTER_IMAGE_INTERCEPT=off" in msg


# ── bash ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command", [
    "git status --porcelain", "git log --oneline -20", "ls -la src",
    "cat pyproject.toml", "wc -l x.py", "find . -name '*.py'", "git diff --stat",
])
def test_readonly_allowlisted_commands_qualify(command):
    assert ti._interceptable(command) is True


@pytest.mark.parametrize("command", [
    "git commit -m x",       # mutates
    "git push",              # mutates
    "rm -rf build",          # not allowlisted
    "pytest -q",             # not allowlisted: output shape matters to the model
    "curl http://x",         # network
])
def test_mutating_or_unlisted_commands_do_not_qualify(command):
    assert ti._interceptable(command) is False


@pytest.mark.parametrize("command", [
    "git status && rm -rf build",
    "git status; rm -rf build",
    "ls | rm",
    "cat x > y",
    "git status `rm -rf /`",
    "ls $(rm -rf /)",
])
def test_a_compound_command_is_refused_outright(command):
    """`git status && rm -rf build` starts with an allowlisted verb. Deciding
    which half is safe is exactly the judgement that must not live in a cost
    optimisation — so the whole thing is handed back."""
    assert ti._interceptable(command) is False


def test_a_failing_command_is_handed_back(monkeypatch, tmp_path):
    """A non-zero exit is information the model needs, and a denial reason is a
    poor place to convey a failure."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    out = ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": "cat definitely_missing_file.txt"}})
    assert out is None


def test_short_output_is_not_worth_intercepting(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    (tmp_path / "small.txt").write_text("one\ntwo\n")
    assert ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": "cat small.txt"}}) is None


class _ShrinkingAdapter:
    """Stands in for the compressor so the elided-line arithmetic is pinned.

    Real compression keeps a content-dependent number of lines (its generic
    filter keeps 20 + 20, its git filters vary); a test that asserted a real
    count would be testing the filter, not the message.
    """

    def __init__(self, enable: bool = True):
        pass

    def compress(self, command, output):
        from llm_router.compression.rtk_adapter import CompressionResult
        lines = output.split("\n")
        kept = lines[:2] + lines[-1:]
        return CompressionResult(
            original_tokens=len(output) // 4, compressed_tokens=len(kept) // 4,
            compression_ratio=0.1, output="\n".join(kept), strategy="test")


def _listing_dir(tmp_path, n=60):
    """A directory of n files: bulky, repetitive, and NOT a named-file read."""
    d = tmp_path / "listing"
    d.mkdir(exist_ok=True)
    for i in range(n):
        (d / f"entry-{i:03d}.txt").write_text("line x\n")
    return d


def test_an_intercepted_command_reports_lines_lost_not_tokens(monkeypatch, tmp_path):
    """The message used to claim "~377 tokens saved" — a chars/4 projection
    about a cost the caller never sees, in a line the host renders as a hook
    ERROR. What the caller can act on is the number of lines that are gone."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    monkeypatch.setattr("llm_router.compression.rtk_adapter.RTKAdapter",
                        _ShrinkingAdapter)
    _listing_dir(tmp_path)
    out = ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": "ls -la listing"}})
    assert out is not None, "a 60-entry listing should intercept"
    assert "not an error" in out.lower()
    assert "LLM_ROUTER_BASH_INTERCEPT=off" in out
    # raw = `total` + `.` + `..` + 60 entries = 63; the stub keeps 2.
    assert "61 of 63 lines were elided" in out, out[:300]
    assert "tokens saved" not in out


# ── explicit reads are never elided (UX-18) ─────────────────────────────────

@pytest.mark.parametrize("command", [
    "cat big.txt",
    "sed -n '1,60p' big.txt",
    "head -n 20 big.txt",
    "tail big.txt",
    "nl big.txt",
    "cat big.txt | head -5",
    "cat big.txt | sed -n '2,4p'",
    "head -n 3 big.txt | tail -1",
])
def test_a_read_of_a_named_file_is_handed_back(monkeypatch, tmp_path, command):
    """These are Reads. The caller asked for the file's content, and the
    compressor's cut is data loss wearing a cost saving: `sed -n '1,120p'
    notes.md` came back as `... (80 lines omitted) ...` under a
    "PreToolUse:Bash hook error" line (UX-18). None is the answer: no decision
    is emitted, and the real Bash tool runs."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(60)))
    assert ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": command}}) is None, command


@pytest.mark.parametrize("command", [
    "grep -rn line listing",           # a search over a tree
    "find listing -name '*.txt'",      # a walk of a tree
    "ls -la listing",                  # a listing of a directory
])
def test_a_listing_is_still_intercepted(monkeypatch, tmp_path, command):
    """The other side: the bulky, side-effect-free commands this feature
    exists for must keep being intercepted, or the fix costs the whole
    feature. These name a DIRECTORY or a search, never one file's content."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    monkeypatch.setattr("llm_router.compression.rtk_adapter.RTKAdapter",
                        _ShrinkingAdapter)
    _listing_dir(tmp_path)
    out = ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": command}})
    assert out is not None, command


def test_a_named_read_inside_a_conjunction_is_handed_back(monkeypatch, tmp_path):
    """`ls -la listing && cat big.txt` still ends in a Read, so the whole
    command goes back to the real Bash tool rather than half of it being
    compressed."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    _listing_dir(tmp_path)
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(60)))
    assert ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": "ls -la listing && cat big.txt"}}) is None


def test_a_grep_of_a_real_file_stays_intercepted(monkeypatch, tmp_path):
    """`grep pattern notes.txt` is a search far more often than a read, and
    telling the two apart is a judgement that must not live here. Documented
    as deliberate: this is the one place a caller may still get an elided
    search, and the message names the line count."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    monkeypatch.setattr("llm_router.compression.rtk_adapter.RTKAdapter",
                        _ShrinkingAdapter)
    (tmp_path / "notes.txt").write_text("\n".join(f"line {i}" for i in range(60)))
    assert ti.try_intercept_bash({
        "tool_name": "Bash", "cwd": str(tmp_path),
        "tool_input": {"command": "grep line notes.txt"}}) is not None


def test_a_sed_without_a_print_command_is_not_a_read(monkeypatch, tmp_path):
    """`sed '1d' f` edits: it must not be mistaken for the read form."""
    monkeypatch.setenv("LLM_ROUTER_BASH_INTERCEPT", "1")
    (tmp_path / "f.txt").write_text("\n".join(f"line {i}" for i in range(60)))
    plan = ti.plan_for("sed '1d' f.txt")
    assert plan is not None
    assert ti._named_file_reads(plan.groups, str(tmp_path)) is False


# ── through the real hook entry ─────────────────────────────────────────────

SRC = Path(__file__).resolve().parent.parent / "src"
HOOK = SRC.parent / "hooks" / "enforce-route.py"

#: The compressor the subprocess tests run with. Kept as source text because it
#: is written into a sitecustomize.py, and as a string it cannot drift from the
#: in-process fake's arithmetic.
_STUB_SOURCE = (
    "class _Stub:\n"
    "    def __init__(self, enable=True):\n"
    "        pass\n"
    "    def compress(self, command, output):\n"
    "        from llm_router.compression.rtk_adapter import CompressionResult\n"
    "        lines = output.split(chr(10))\n"
    "        kept = lines[:2] + lines[-1:]\n"
    "        return CompressionResult(\n"
    "            original_tokens=len(output) // 4, compressed_tokens=3,\n"
    "            compression_ratio=0.1, output=chr(10).join(kept), strategy='stub')\n"
    "rtk_adapter.RTKAdapter = _Stub\n"
)


def _hook_run(command: str, tmp_path: Path) -> subprocess.CompletedProcess:
    """Run the installed PreToolUse hook exactly as Claude Code runs it.

    A hook's stdout must be EMPTY or exactly one JSON object; anything else is
    rendered by the host as a hook error. So the behaviour that matters to the
    user — "was my read elided" — is only observable here, not by calling
    `try_intercept_bash` in-process.
    """
    # `sitecustomize` stands the deterministic compressor in, so the subprocess
    # asserts the same arithmetic as the in-process tests. It has to be a
    # sitecustomize and it has to put `src` on sys.path first: the hook imports
    # `llm_router` itself, and a shim anywhere else is loaded AFTER it has.
    d = tmp_path / "stub"
    d.mkdir()
    (d / "sitecustomize.py").write_text(guarded_sitecustomize(
        "import sys\n"
        "sys.path.insert(0, %r)\n" % str(SRC)
        + "from llm_router.compression import rtk_adapter\n"
        + _STUB_SOURCE
    ))
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("LLM_ROUTER_")
    }
    env.update({
        "HOME": str(tmp_path),
        "LLM_ROUTER_HOME": str(tmp_path),
        "LLM_ROUTER_BASH_INTERCEPT": "1",
        "LLM_ROUTER_MEM_GUARD": "off",
        "LLM_ROUTER_MAP_REDISCOVERY": "off",
        "PYTHONPATH": guard_pythonpath(str(SRC), ahead=str(d)),
    })
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "cwd": str(tmp_path), "tool_input": {"command": command}}
    return subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(payload),
        capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=120)


@pytest.mark.parametrize("command", [
    "cat big.txt",
    "sed -n '1,60p' big.txt",
    "cat big.txt | head -5",
])
def test_an_explicit_read_produces_no_hook_output_at_all(tmp_path, command):
    """The strongest form of the fix: the host shows NOTHING. Not a quieter
    message — no decision object, so the real Bash tool runs and the full file
    arrives."""
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(60)))
    proc = _hook_run(command, tmp_path)
    assert proc.stdout == "", proc.stdout[:400]


def test_an_intercepted_command_emits_one_json_object_with_the_line_count(tmp_path):
    (tmp_path / "listing").mkdir()
    for i in range(60):
        (tmp_path / "listing" / f"entry-{i:03d}.txt").write_text("x")
    proc = _hook_run("ls -la listing", tmp_path)
    decision = json.loads(proc.stdout)          # raises unless it is one object
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "61 of 63 lines were elided" in reason, reason[:300]
    assert "tokens saved" not in reason


# ── the deny payload ────────────────────────────────────────────────────────

def test_the_deny_payload_is_the_verified_shape():
    """PreToolUse deny + permissionDecisionReason is the ONLY mechanism that
    delivers substitute content — PostToolUse updatedOutput is ignored."""
    payload = ti.deny_payload("hello")
    out = payload["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == "hello"


def test_try_intercept_dispatches_by_tool(monkeypatch):
    monkeypatch.setattr(ti, "try_intercept_read", lambda h: "IMG" if h.get("tool_name") == "Read" else None)
    monkeypatch.setattr(ti, "try_intercept_bash", lambda h: "BASH" if h.get("tool_name") == "Bash" else None)
    assert ti.try_intercept({"tool_name": "Read"}) == "IMG"
    assert ti.try_intercept({"tool_name": "Bash"}) == "BASH"
    assert ti.try_intercept({"tool_name": "Edit"}) is None


# ── configuration ───────────────────────────────────────────────────────────

def test_the_flags_resolve_from_the_config_file(monkeypatch, tmp_path):
    """A hook inherits the environment the HOST was launched with, so a shell
    export never reaches it — the same reason enforce_config reads routing.yaml.
    Without file config these features cannot actually be turned on."""
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_ROUTER_IMAGE_INTERCEPT", raising=False)
    monkeypatch.delenv("LLM_ROUTER_BASH_INTERCEPT", raising=False)
    (tmp_path / "routing.yaml").write_text("image_intercept: on\nbash_intercept: on\n")
    assert ti.image_intercept_enabled() is True
    assert ti.bash_intercept_enabled() is True


def test_an_env_var_overrides_the_config_file(monkeypatch, tmp_path):
    """Priority matches enforce_config: an explicit export is the strongest
    signal a user can give in the moment."""
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    (tmp_path / "routing.yaml").write_text("image_intercept: on\n")
    monkeypatch.setenv("LLM_ROUTER_IMAGE_INTERCEPT", "off")
    assert ti.image_intercept_enabled() is False


def test_a_missing_or_broken_config_leaves_them_off(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_ROUTER_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_ROUTER_IMAGE_INTERCEPT", raising=False)
    assert ti.image_intercept_enabled() is False
    (tmp_path / "routing.yaml").write_text("\x00 not: yaml: at all\n")
    assert ti.image_intercept_enabled() is False
