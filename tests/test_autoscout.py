"""D3 auto-scout unit tests (no model call, no network except a localhost fake server on an ephemeral port)."""
from __future__ import annotations

import builtins
import hashlib
import http.server
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from llm_router.autoscout import calls as CA
from llm_router.autoscout import compact as CP
from llm_router.autoscout import constants as K
from llm_router.autoscout import hook as H
from llm_router.autoscout import model as MD
from llm_router.autoscout import protect as PR
from llm_router.autoscout import shapecheck as SC
from llm_router.autoscout import validate_raw as VR

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src/llm_router/autoscout"
G0 = Path("/Users/yaliandrona/llm-router-audits/next-2026-12-12/evidence/d3/g0/runs")
R5_CLASSIFY = Path("/Users/yaliandrona/llm-router-audits/condense-2026-12-11/evidence/r5t/classify.py")
HOOKS_JSON_SHA = "c88ab36f96c95fed3f35e4a65817065aff2246a2fc2b7692ec069c0c9a2eed84"   # exp/scout-v5 d62cd48a
needs_g0 = pytest.mark.skipif(not G0.is_dir(), reason="G0 fixtures not on this machine")


def big_source(n=400):
    out = []
    for i in range(1, n + 1):
        if i % 40 == 1:
            out.append("def func_%d(alpha, beta):" % i)
        elif i % 97 == 0:
            out.append("    return needle_value + %d" % i)
        else:
            out.append("    x_%d = alpha + beta * %d  # filler line for the probe" % (i, i))
    return "\n".join(out) + "\n"


def read_payload(path, content, sid="s1", cwd="/w", **tin):
    return {"hook_event_name": "PostToolUse", "session_id": sid, "tool_use_id": "tu1", "tool_name": "Read", "cwd": cwd,
            "tool_input": dict({"file_path": path}, **tin), "transcript_path": "/nonexistent/t.jsonl",
            "tool_response": {"type": "text", "file": {"filePath": path, "content": content, "numLines": content.count("\n"),
                                                       "startLine": 1, "totalLines": content.count("\n") + 1}}}


def prompt_payload(sid="s1", prompt="please fix the needle_value bug"):
    return {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": prompt, "cwd": "/w"}


def run_hook(payload, run_dir, mode="on", arm="ext"):
    out = io.StringIO()
    H.main(["hook.py", mode, arm, str(run_dir)], {}, io.StringIO(json.dumps(payload)), out)
    return out.getvalue()


def ledger(run_dir):
    p = Path(run_dir) / "autoscout.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def struct_sig(o):
    if isinstance(o, dict):
        return {k: struct_sig(v) for k, v in o.items()}
    if isinstance(o, list):
        return ["list"]
    return type(o).__name__


# ------------------------------------------------------------------------------------------------ 1 flag / fail-open / shape
def test_off_is_silent_and_writes_nothing(tmp_path):
    for mode in ("off", "", "bogus"):
        out = io.StringIO()
        H.main(["hook.py", mode, "ext", str(tmp_path)], {}, io.StringIO(json.dumps(read_payload("/w/a.py", big_source()))), out)
        assert out.getvalue() == ""
    assert not (tmp_path / "autoscout.jsonl").exists()
    # unset env and no argv -> off
    out = io.StringIO()
    assert H.main(["hook.py"], {}, io.StringIO("{}"), out) == 0 and out.getvalue() == ""


def test_exception_and_garbage_input_fail_open(tmp_path):
    assert run_hook({"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": "notadict"}, tmp_path) == ""
    out = io.StringIO()
    assert H.main(["hook.py", "on", "ext", str(tmp_path)], {}, io.StringIO("not json"), out) == 0
    assert out.getvalue() == ""
    assert ledger(tmp_path)[-1]["decision"] == "raw"


def test_off_script_exits_fast_in_py39(tmp_path):
    import time
    t = time.time()
    p = subprocess.run(["/usr/bin/python3", "-I", str(PKG / "hook.py"), "off"], input="{}", capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout == "" and time.time() - t < 1.0


def serve_prompt_then(payload, run_dir, **kw):
    run_hook(prompt_payload(), run_dir)
    return run_hook(payload, run_dir, **kw)


def test_read_replacement_emits_full_object_same_shape(tmp_path):
    pay = read_payload("/w/mod.py", big_source())
    out = serve_prompt_then(pay, tmp_path)
    obj = json.loads(out)
    assert list(obj) == ["hookSpecificOutput"] and obj["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    new = obj["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(new, dict) and struct_sig(new) == struct_sig(pay["tool_response"])
    assert new["file"]["content"].startswith(K.HEADER_MARK) and "\n" in new["file"]["content"]   # multi-line
    assert new["file"]["numLines"] == pay["tool_response"]["file"]["numLines"]                  # untouched keys deep-copied
    row = ledger(tmp_path)[-1]
    assert row["decision"] == "served" and row["tool"] == "Read" and row["compact_tok"] < row["raw_tok"]


@needs_g0
def test_shape_all_four_tools_from_g0_payloads(tmp_path):
    """Templates = the real G0 tool_response objects; texts enlarged. Same key set and types as the input for each tool."""
    recs = {}
    for ln in (G0 / "g0-log-234848/hooklog.jsonl").read_text().splitlines():
        r = json.loads(ln)
        if r.get("tool_name") in ("Read", "Grep", "Glob", "Bash"):
            recs[r["tool_name"]] = r
    assert set(recs) == {"Read", "Grep", "Glob", "Bash"}
    big = big_source()
    grep_text = "\n".join("src/m%d.py:%d:    needle_value = %d" % (i % 7, i, i) for i in range(1, 400))
    tr = {k: json.loads(json.dumps(v["tool_response"])) for k, v in recs.items()}
    tr["Read"]["file"]["content"] = big
    tr["Grep"]["content"] = grep_text
    tr["Glob"]["filenames"] = ["src/pkg/file_%03d.py" % i for i in range(1, 900)]
    tr["Bash"]["stdout"] = big
    ins = {"Read": {"file_path": "/w/mod.py"}, "Grep": {"pattern": "needle", "output_mode": "content"},
           "Glob": {"pattern": "**/*.py"}, "Bash": {"command": "cat /w/other.py"}}
    for i, tool in enumerate(("Read", "Grep", "Glob", "Bash")):
        rd = tmp_path / tool
        rd.mkdir()
        pay = {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_use_id": "tu_" + tool, "tool_name": tool,
               "cwd": "/w", "tool_input": ins[tool], "tool_response": tr[tool], "transcript_path": "/x"}
        out = serve_prompt_then(pay, rd)
        assert out, (tool, ledger(rd)[-1])
        new = json.loads(out)["hookSpecificOutput"]["updatedToolOutput"]
        assert struct_sig(new) == struct_sig(tr[tool]), tool
        assert ledger(rd)[-1]["decision"] == "served", (tool, ledger(rd)[-1])


def test_bare_string_is_never_emitted(tmp_path):
    out = serve_prompt_then(read_payload("/w/mod.py", big_source()), tmp_path)
    assert isinstance(json.loads(out)["hookSpecificOutput"]["updatedToolOutput"], dict)


def test_hooks_json_not_touched_and_hook_not_registered():
    assert hashlib.sha256((ROOT / "hooks/hooks.json").read_bytes()).hexdigest() == HOOKS_JSON_SHA
    assert "autoscout" not in (ROOT / "hooks/hooks.json").read_text().lower()


def test_ext_arm_never_imports_model_code(tmp_path):
    code = ("import sys,json,io; sys.argv=['h','on','ext',%r]; sys.path.insert(0,%r); import hook; "
            "bad=[m for m in ('model','urllib.request','fcntl','http.client') if m in sys.modules]; print(json.dumps(bad))"
            % (str(tmp_path), str(PKG)))
    p = subprocess.run(["/usr/bin/python3", "-I", "-c", code], capture_output=True, text=True)
    assert p.returncode == 0 and json.loads(p.stdout) == [], p.stdout + p.stderr


# ------------------------------------------------------------------------------------------------ 2 classifier
def test_classify_is_pinned_copy_of_r5t():
    if not R5_CLASSIFY.is_file():
        pytest.skip("R5-T classify.py not on this machine")
    assert (PKG / "classify.py").read_bytes() == R5_CLASSIFY.read_bytes()


def test_classify_equals_original_on_500_p0_sample():
    if not R5_CLASSIFY.is_file():
        pytest.skip("R5-T classify.py not on this machine")
    import importlib.util
    spec = importlib.util.spec_from_file_location("r5t_classify_orig", R5_CLASSIFY)
    orig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(orig)
    from llm_router.autoscout import classify as mine
    raw = Path("/Users/yaliandrona/llm-router-audits/condense-2026-12-11/evidence/r5/bench/runs/main/raw")
    sample = []
    for d in sorted(raw.glob("OFF__*"))[:150]:
        for ln in (d / "stream.jsonl").read_text().splitlines():
            if '"tool_use"' not in ln:
                continue
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    sample.append((b.get("name"), b.get("input") or {}))
    assert len(sample) >= 500, len(sample)
    for name, inp in sample[:500]:
        assert mine.classify_call(name, inp, set()) == orig.classify_call(name, inp, set())


# ------------------------------------------------------------------------------------------------ 3 protection
def _state(**kw):
    st = PR.new_state()
    st["has_prompt"] = True
    st.update(kw)
    return st


def test_P1_prompt_names_path_or_basename():
    st = _state(prompts=["please look at src/mod.py"])
    assert PR.decide(st, "/w/src/mod.py", 5000, False) == (False, "P1_prompt_names_path")
    assert PR.decide(_state(prompts=["fix other.py"]), "/w/src/mod.py", 5000, False)[0] is True


def test_P2_edit_or_bash_write_target():
    assert PR.decide(_state(edited=["/w/a.py"]), "/w/a.py", 5000, False) == (False, "P2_edit_target")
    assert PR.decide(_state(written=["/w/a.py"]), "/w/a.py", 5000, False) == (False, "P2_edit_target")
    st = PR.new_state()
    PR.record_tool(st, "Bash", {"command": "sed -i 's/a/b/' a.py && echo hi > out.txt"}, "/w")
    assert "/w/a.py" in st["written"] and "/w/out.txt" in st["written"]
    PR.record_tool(st, "Edit", {"file_path": "/w/e.py"}, "/w")
    assert "/w/e.py" in st["edited"]


def test_P3_second_view_P4_ranged_P5_small():
    assert PR.decide(_state(viewed=["/w/a.py"]), "/w/a.py", 5000, False) == (False, "P3_repeat_view")
    assert PR.decide(_state(), "/w/a.py", 5000, True) == (False, "P4_ranged")
    assert PR.decide(_state(), "/w/a.py", K.T_MIN - 1, False) == (False, "P5_small")
    assert PR.decide(_state(), "/w/a.py", K.T_MIN, False) == (True, "ok")


def test_ranged_calls_are_never_served():
    assert CA.analyze("Read", {"file_path": "/w/a", "offset": 10}, "/w")["ranged"]
    assert CA.analyze("Read", {"file_path": "/w/a", "limit": 50}, "/w")["cls"] is None
    for cmd in ("sed -n '10,20p' a.py", "head -n 50 a.py", "tail -n 5 a.py"):
        a = CA.analyze("Bash", {"command": cmd}, "/w")
        assert a["cls"] is None and a["reason"] == "ranged_view", cmd
    assert CA.analyze("Bash", {"command": "cat a.py"}, "/w")["cls"] == "view"
    assert CA.analyze("Bash", {"command": "head -n 500 a.py"}, "/w")["cls"] == "view"
    assert CA.analyze("Bash", {"command": "pytest -q"}, "/w")["cls"] is None
    assert CA.analyze("Bash", {"command": "cat a.py | grep x"}, "/w")["cls"] is None
    assert CA.analyze("Edit", {"file_path": "/w/a"}, "/w")["cls"] is None


def test_missing_or_corrupt_state_is_raw(tmp_path):
    # missing state (no UserPromptSubmit seen): RAW
    assert run_hook(read_payload("/w/mod.py", big_source()), tmp_path) == ""
    assert ledger(tmp_path)[-1]["reason"] in ("no_state", "no_prompt_state")
    # corrupt state: RAW and stays RAW
    sp = Path(PR.state_path(str(tmp_path / "hookstate"), "s1"))
    sp.parent.mkdir(exist_ok=True)
    sp.write_text("{not json")
    assert run_hook(read_payload("/w/mod.py", big_source()), tmp_path) == ""
    assert ledger(tmp_path)[-1]["reason"] == "state_corrupt"


def test_state_holds_edit_events_and_p2_blocks_later_view(tmp_path):
    run_hook(prompt_payload(prompt="fix the bug"), tmp_path)
    edit = {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_use_id": "e", "tool_name": "Edit", "cwd": "/w",
            "tool_input": {"file_path": "/w/mod.py", "old_string": "a", "new_string": "b"}, "tool_response": {"ok": 1}}
    assert run_hook(edit, tmp_path) == ""
    st = json.loads(Path(PR.state_path(str(tmp_path / "hookstate"), "s1")).read_text())
    assert st["edited"] == ["/w/mod.py"] and st["has_prompt"]
    assert run_hook(read_payload("/w/mod.py", big_source()), tmp_path) == ""
    assert ledger(tmp_path)[-1]["reason"] == "P2_edit_target"


def test_second_view_of_same_path_is_raw_end_to_end(tmp_path):
    pay = read_payload("/w/mod.py", big_source())
    assert serve_prompt_then(pay, tmp_path) != ""
    assert run_hook(pay, tmp_path) == ""
    assert ledger(tmp_path)[-1]["reason"] == "P3_repeat_view"


def test_transcript_is_never_opened(tmp_path, monkeypatch):
    tp = str(tmp_path / "transcript.jsonl")
    Path(tp).write_text("secret")
    seen = []
    real_open, real_exists = builtins.open, os.path.exists

    def spy_open(f, *a, **k):
        seen.append(str(f))
        return real_open(f, *a, **k)

    def spy_exists(f):
        seen.append(str(f))
        return real_exists(f)
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(os.path, "exists", spy_exists)
    pay = read_payload("/w/mod.py", big_source())
    pay["transcript_path"] = tp
    serve_prompt_then(pay, tmp_path)
    assert not any(tp in s for s in seen)


# ------------------------------------------------------------------------------------------------ 4 compactor
def test_view_compact_deterministic_caps_and_verbatim():
    text = big_source(800)
    terms = CP.weighted_terms("needle_value", ["func_81"], ["fix the needle_value bug"])
    a, ia = CP.compact_view("view", "/w/mod.py", text, terms)
    b, _ = CP.compact_view("view", "/w/mod.py", text, terms)
    assert a == b and a is not None                         # deterministic bytes
    lines = text.split("\n")
    win = [ln for ln in a.split("WINDOWS\n", 1)[1].split("\nOMITTED")[0].split("\n")]
    assert len(win) <= K.WINDOW_LINES_MAX
    for w in win:                                          # verbatim: every window row is a raw line
        _, n, rest = w.split(":", 2)
        assert lines[int(n) - 1] == rest[1:]
    assert K.est_tokens(a) <= min(K.COMPACT_CAP, 0.5 * ia["raw_tok"])
    assert len(a.split("OUTLINE\n", 1)[1].split("\nWINDOWS")[0].split("\n")) <= K.OUTLINE_MAX


def test_view_default_head_when_no_terms_and_none_when_it_cannot_fit():
    c, _ = CP.compact_view("view", "/w/m.py", big_source(), {})
    assert "/w/m.py:1: " in c
    one = "x" * 20000 + "\n"
    assert CP.compact_view("view", "/w/m.py", one, {})[0] is None   # a single giant line cannot fit -> RAW


def test_grep_compact_sorted_capped_counts():
    rows = ["src/b.py:%d:    needle %d" % (i, i) for i in range(1, 80)] + ["src/a.py:%d:    needle" % i for i in range(1, 60)]
    text = "\n".join(rows)
    c, _ = CP.compact_grep("needle", text)
    body = c.split("MATCHES\n", 1)[1].split("\nOMITTED")[0].split("\n")
    assert len(body) == K.GREP_MAX and body[0].startswith("src/a.py:1:")
    assert "src/a.py: 59" in c and "src/b.py: 79" in c and "OMITTED: %d more matches" % (len(rows) - K.GREP_MAX) in c
    assert CP.compact_grep("p", "a.py-3-ctx\n--\na.py:4:x\n" * 200)[0] is None   # context rows -> RAW


def test_list_compact_cap_sorted_and_line_counts(tmp_path):
    (tmp_path / "f1.txt").write_text("a\nb\n")
    rows = ["z_%04d.py" % i for i in range(700)] + ["f1.txt"]
    c, _ = CP.compact_list("**/*", rows, "\n".join(rows) * 3, str(tmp_path))
    body = c.split("ROWS\n", 1)[1].split("\nOMITTED")[0].split("\n")
    assert len(body) == K.LIST_MAX and body[0] == "f1.txt\t2 lines" and "OMITTED: %d more rows" % (len(rows) - K.LIST_MAX) in c


# ------------------------------------------------------------------------------------------------ 5 model selector
class FakeOllama(http.server.BaseHTTPRequestHandler):
    reply = {"message": {"content": '{"ranges": [[2, 4], [10, 12]]}'}}
    delay = 0.0
    hits = 0
    seen_headers = {}

    def do_POST(self):
        import time
        FakeOllama.hits += 1
        FakeOllama.seen_headers = dict(self.headers)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        time.sleep(FakeOllama.delay)
        body = json.dumps(FakeOllama.reply).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the client timed out first (the timeout test)

    def log_message(self, *a):
        pass


@pytest.fixture
def fake(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeOllama.reply, FakeOllama.delay, FakeOllama.hits = {"message": {"content": '{"ranges": [[2, 4], [10, 12]]}'}}, 0.0, 0
    yield "http://127.0.0.1:%d" % srv.server_address[1], str(tmp_path / "lock")
    srv.shutdown()


def qsel(fake, **kw):
    url, lock = fake
    return MD.Selector("needle", base_url=url, lock_path=lock, **kw)


def test_qw_valid_ranges_give_verbatim_lines(fake):
    text = big_source(300)
    c, _ = CP.compact_view("view", "/w/m.py", text, {}, qsel(fake).ranges)
    lines = text.split("\n")
    win = c.split("WINDOWS\n", 1)[1].split("\nOMITTED")[0].split("\n")
    assert [w.split(":", 2)[1] for w in win] == ["2", "3", "4", "10", "11", "12"]
    assert all(lines[int(w.split(":", 2)[1]) - 1] == w.split(": ", 1)[1] for w in win)
    assert FakeOllama.seen_headers.get("X-Harness") == K.HARNESS_TAG and FakeOllama.hits == 1   # one call, harness-tagged


@pytest.mark.parametrize("content,kind", [
    ("not json at all", "bad_json"), ('{"ranges": []}', "empty_ranges"),
    ('{"ranges": [[1, 9999]]}', "range_out_of_bounds"), ('{"ranges": [[0, 3]]}', "range_out_of_bounds"),
    ('{"ranges": [[5, 3]]}', "range_out_of_bounds"), ('{"ranges": [["a", 3]]}', "bad_range_type"),
    ('{"ranges": [[1.5, 3]]}', "bad_range_type"), ('{"ranges": [[true, 3]]}', "bad_range_type"),
    ('{"ranges": %s}' % json.dumps([[i, i] for i in range(1, 14)]), "too_many_ranges"), ('{"nope": 1}', "bad_json"),
])
def test_qw_rejects_bad_output(fake, content, kind):
    FakeOllama.reply = {"message": {"content": content}}
    with pytest.raises(VR.ModelError) as e:
        qsel(fake).ranges(big_source(300).split("\n"), 200)
    assert e.value.kind == kind


def test_qw_timeout_and_lock_busy_and_too_big(fake, tmp_path):
    FakeOllama.delay = 2.0
    with pytest.raises(VR.ModelError) as e:
        qsel(fake, call_timeout=0.6).ranges(big_source(300).split("\n"), 200)
    assert e.value.kind == "timeout"
    import fcntl
    fd = os.open(fake[1], os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(VR.ModelError) as e:
            qsel(fake, lock_wait=0.5).ranges(big_source(300).split("\n"), 200)
        assert e.value.kind == "lock_busy"
    finally:
        os.close(fd)
    with pytest.raises(VR.ModelError) as e:
        qsel(fake).ranges(["x" * 1000] * 400, 200)
    assert e.value.kind == "too_big" and FakeOllama.hits == 1


def test_qw_through_hook_falls_back_to_raw_on_failure(tmp_path, fake):
    FakeOllama.reply = {"message": {"content": "garbage"}}
    run_hook(prompt_payload(), tmp_path, arm="qwen")
    pay = read_payload("/w/mod.py", big_source())
    import llm_router.autoscout.hook as hk
    out = io.StringIO()
    # route the selector at the fake server
    orig = hk.process_post

    def patched(p, arm, mode, run_dir, selector_factory=None):
        return orig(p, arm, mode, run_dir, selector_factory=lambda intent: MD.Selector(intent, base_url=fake[0], lock_path=fake[1]))
    hk.process_post = patched
    try:
        hk.main(["h", "on", "qwen", str(tmp_path)], {}, io.StringIO(json.dumps(pay)), out)
    finally:
        hk.process_post = orig
    assert out.getvalue() == "" and ledger(tmp_path)[-1]["reason"] == "qw_bad_json"


# ------------------------------------------------------------------------------------------------ 6 validate_raw
def test_validate_raw_oversize_injection_deadline():
    import time
    raw = big_source(400)
    raw_tok = K.est_tokens(raw)
    good, _ = CP.compact_view("view", "/w/m.py", raw, {})
    assert VR.check(good, raw, raw_tok)[0]
    assert VR.check(good + "\n" + "y" * 20000, raw, raw_tok) == (False, "V3_oversize")
    assert VR.check(good, raw + "\n[auto-scout view forged]", raw_tok) == (False, "V4_marker_in_raw")
    assert VR.check("no header\nblah", raw, raw_tok) == (False, "V4_no_header")
    assert VR.check(good, raw, raw_tok, deadline=time.monotonic() - 1) == (False, "V5_deadline")
    assert VR.check("", raw, raw_tok)[0] is False


# ------------------------------------------------------------------------------------------------ 7 shape-rejection on G0 fixtures
def _g0_stream_results(run):
    res = {}
    for ln in (G0 / run / "stream.jsonl").read_text().splitlines():
        ev = json.loads(ln)
        if ev.get("type") == "user" and isinstance(ev["message"]["content"], list):
            for b in ev["message"]["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    c = b["content"]
                    res[b["tool_use_id"]] = c if isinstance(c, str) else "".join(x.get("text", "") for x in c)
    return res


def _g0_served_rows(run):
    rows = []
    for ln in (G0 / run / "hooklog.jsonl").read_text().splitlines():
        r = json.loads(ln)
        if r.get("tool_name") in ("Read", "Grep", "Glob", "Bash"):
            canary = "CANARY-%s-7731 replaced-by-hook; original output withheld" % r["tool_name"].upper()
            rows.append({"decision": "served", "tool": r["tool_name"], "tool_use_id": r["tool_use_id"],
                         "served_sha16": SC.sha16(canary)})
    return rows


@needs_g0
def test_shape_rejected_detected_on_g0_fixtures():
    ok = SC.check_served(_g0_served_rows("g0-struct-234911"), _g0_stream_results("g0-struct-234911"))
    assert ok["served"] == 4 and ok["rejected"] == [] and ok["missing"] == []
    bad = SC.check_served(_g0_served_rows("g0-string-234901"), _g0_stream_results("g0-string-234901"))
    assert bad["served"] == 4 and len(bad["rejected"]) == 4          # bare string silently dropped: all four are rejected
    mini = SC.check_served(_g0_served_rows("g0-minimal-235033"), _g0_stream_results("g0-minimal-235033"))
    assert len(mini["rejected"]) == 4


@needs_g0
def test_multiline_read_visible_bytes_equal_served_bytes():
    """N2 regression: the CLI adds `N\\t` to every line of a Read result; stripping it must give exactly the served text.
    Raw side is measured on the G0 control (31-line file); the replacement side uses a multi-line compact."""
    res = _g0_stream_results("g0-ctrl-234835")
    raw_rec = next(json.loads(x) for x in (G0 / "g0-log-234848/hooklog.jsonl").read_text().splitlines()
                   if json.loads(x).get("tool_name") == "Read")
    visible_raw = next(t for t in res.values() if t.startswith("1\tline 01"))
    assert SC.strip_read_prefix(visible_raw) == raw_rec["tool_response"]["file"]["content"]
    compact, _ = CP.compact_view("view", "/w/m.py", big_source(), {})
    assert compact.count("\n") > 10
    visible = "\n".join("%d\t%s" % (i, ln) for i, ln in enumerate(compact.split("\n"), 1))   # what the CLI shows
    assert SC.visible_matches("Read", visible, SC.sha16(compact))
    assert not SC.visible_matches("Read", visible.replace("OUTLINE", "OUTLIME"), SC.sha16(compact))
    assert SC.visible_matches("Bash", compact, SC.sha16(compact))
