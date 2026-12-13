#!/usr/bin/env python3
"""D3 auto-scout PostToolUse + UserPromptSubmit hook. Stdlib only, Python 3.9+, fail-open.

usage (bench): /usr/bin/python3 -I hook.py <on|shadow|off> <ext|qwen> <run_dir>
Env fallback (no argv): LLM_ROUTER_AUTOSCOUT=off|shadow|on (default off), AUTOSCOUT_ARM=ext|qwen,
AUTOSCOUT_RUN_DIR (state in <run_dir>/hookstate/<session_id>.json, ledger <run_dir>/autoscout.jsonl).

Contract (G0, PLAN.md s0/s1): stdout is empty (original served) or exactly one JSON object
{"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": <deep copy of tool_response, only the text
field replaced>}}. Any exception -> empty stdout, exit 0. The transcript file is never opened.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import time

try:
    from . import calls as CA, compact as CP, constants as K, ledger as LG, protect as PR, validate_raw as VR
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import calls as CA  # type: ignore
    import compact as CP  # type: ignore
    import constants as K  # type: ignore
    import ledger as LG  # type: ignore
    import protect as PR  # type: ignore
    import validate_raw as VR  # type: ignore


def _load_model():
    try:
        from . import model as MD
    except ImportError:
        import model as MD  # type: ignore
    return MD


def resolve_config(argv, environ):
    mode = (argv[1] if len(argv) > 1 else environ.get("LLM_ROUTER_AUTOSCOUT", "off")).strip().lower()
    arm = (argv[2] if len(argv) > 2 else environ.get("AUTOSCOUT_ARM", "ext")).strip().lower()
    run_dir = argv[3] if len(argv) > 3 else environ.get("AUTOSCOUT_RUN_DIR", "")
    if mode not in ("on", "shadow"):
        mode = "off"
    if arm not in ("ext", "qwen"):
        arm = "ext"
    return mode, arm, run_dir


def extract_text(an: dict, tool: str, tr):
    """-> (text, reason). text is the primary text field of the tool_response for this call class."""
    if not isinstance(tr, dict):
        return None, "response_not_object"
    if tool == "Read":
        f = tr.get("file")
        if tr.get("type") != "text" or not isinstance(f, dict) or not isinstance(f.get("content"), str):
            return None, "read_not_text"
        if f.get("startLine") not in (None, 1):
            return None, "read_not_from_start"
        return f["content"], ""
    if tool == "Grep":
        return (tr["content"], "") if isinstance(tr.get("content"), str) else (None, "grep_no_content")
    if tool == "Glob":
        fn = tr.get("filenames")
        return ("\n".join(fn), "") if isinstance(fn, list) and all(isinstance(x, str) for x in fn) else (None, "glob_no_list")
    if tool == "Bash":
        if not isinstance(tr.get("stdout"), str) or tr.get("stderr") or tr.get("interrupted") or tr.get("isImage"):
            return None, "bash_stderr_or_interrupted"
        return tr["stdout"], ""
    return None, "not_served_tool"


def replace_text(tool: str, tr: dict, compact: str) -> dict:
    new = copy.deepcopy(tr)
    if tool == "Read":
        new["file"]["content"] = compact
    elif tool == "Grep":
        new["content"] = compact
    elif tool == "Glob":
        new["filenames"] = compact.split("\n")
    elif tool == "Bash":
        new["stdout"] = compact
    return new


def process_post(p: dict, arm: str, mode: str, run_dir: str, selector_factory=None):
    """-> (output_obj | None, ledger_row). Never raises past the caller's try."""
    t0 = time.monotonic()
    tool, tin, tr = p.get("tool_name"), p.get("tool_input") or {}, p.get("tool_response")
    cwd, sid = p.get("cwd") or "", p.get("session_id") or ""
    row = {"event": "PostToolUse", "session_id": sid, "tool_use_id": p.get("tool_use_id"), "tool": tool, "arm": arm,
           "mode": mode, "cls": None, "decision": "raw", "reason": ""}
    sp = PR.state_path(os.path.join(run_dir, "hookstate"), sid)
    try:
        st = PR.load(sp)
        corrupt = False
    except PR.StateCorrupt:
        st, corrupt = None, True
    an = CA.analyze(tool, tin, cwd)
    row["cls"], row["path"] = an["cls"], an["path"][:300]
    out_obj = None
    compact, info = None, {}
    if corrupt:
        row["reason"] = "state_corrupt"
    elif an["cls"] is None:
        row["reason"] = an["reason"]
    else:
        text, why = extract_text(an, tool, tr)
        if text is None:
            row["reason"] = why
        else:
            raw_tok = K.est_tokens(text)
            row["raw_tok"] = raw_tok
            is_view = an["cls"] == "view"
            ppath = an["path"] if is_view else ""
            ok, reason = PR.decide(st, ppath, raw_tok, an["ranged"], is_path=is_view and (tool != "Bash" or os.path.isabs(ppath)))
            row["reason"] = reason
            if ok:
                try:
                    if an["cls"] == "view":
                        terms = CP.weighted_terms(an["own"], st["inputs"], st["prompts"])
                        rf = None
                        if arm == "qwen":
                            MD = _load_model()
                            intent = "\n".join([an["own"]] + st["prompts"][-3:])
                            sel = selector_factory(intent) if selector_factory else MD.Selector(intent)
                            rf = sel.ranges
                        compact, info = CP.compact_view("view", an["path"], text, terms, rf)
                        if arm == "qwen" and getattr(sel, "latency_s", None) is not None:
                            row["model_latency_s"] = sel.latency_s
                    elif an["cls"] == "grep":
                        compact, info = CP.compact_grep(an["path"] or an["own"], text)
                    else:
                        rows = text.split("\n")
                        compact, info = CP.compact_list(an["path"] or an["own"], rows, text, cwd)
                except VR.ModelError as e:
                    compact, row["reason"] = None, "qw_" + e.kind
                if compact is not None:
                    v_ok, v_reason = VR.check(compact, text, raw_tok)
                    if not v_ok:
                        compact, row["reason"] = None, v_reason
                    else:
                        row["decision"] = "served" if mode == "on" else "shadow"
                        row["reason"] = "ok"
                        row["compact_tok"] = K.est_tokens(compact)
                        row["served_bytes"] = len(compact.encode("utf-8"))
                        row["marker"] = compact.split("\n", 1)[0][:160]
                        row["served_sha16"] = hashlib.sha256(compact.encode("utf-8")).hexdigest()[:16]
                        if mode == "on":
                            out_obj = {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                              "updatedToolOutput": replace_text(tool, tr, compact)}}
                elif row["reason"] == "ok":
                    row["reason"] = info.get("reason", "no_compact")
    # state update (every PostToolUse), unless corrupt
    if not corrupt:
        if st is None:
            st = PR.new_state()
        PR.record_tool(st, tool, tin, cwd, viewed_path=an["path"] if an["cls"] == "view" or an["reason"] == "ranged_view" else "")
        try:
            PR.save(sp, st)
        except OSError:
            row["state_write"] = "failed"
    row["latency_ms"] = int((time.monotonic() - t0) * 1000)
    return out_obj, row


def process_prompt(p: dict, run_dir: str):
    sp = PR.state_path(os.path.join(run_dir, "hookstate"), p.get("session_id") or "")
    row = {"event": "UserPromptSubmit", "session_id": p.get("session_id"), "decision": "state", "reason": "ok"}
    try:
        st = PR.load(sp)
    except PR.StateCorrupt:
        row["reason"] = "state_corrupt"
        return row
    st = st or PR.new_state()
    PR.add_prompt(st, p.get("prompt"))
    PR.save(sp, st)
    return row


def main(argv=None, environ=None, stdin=None, stdout=None):
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    mode, arm, run_dir = resolve_config(argv, environ)
    if mode == "off":
        return 0
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    ledger_path = os.path.join(run_dir or ".", "autoscout.jsonl")
    try:
        p = json.loads(stdin.read())
        if not isinstance(p, dict):
            raise ValueError("payload not an object")
        ev = p.get("hook_event_name")
        if ev == "UserPromptSubmit":
            LG.append(ledger_path, process_prompt(p, run_dir))
            return 0
        if ev == "PostToolUse":
            out_obj, row = process_post(p, arm, mode, run_dir)
            LG.append(ledger_path, row)
            if out_obj is not None:
                stdout.write(json.dumps(out_obj))
            return 0
        LG.append(ledger_path, {"event": str(ev), "decision": "ignored"})
    except Exception as e:  # noqa: BLE001  fail-open
        LG.append(ledger_path, {"event": "error", "decision": "raw", "reason": "exception:%s" % type(e).__name__})
    return 0


if __name__ == "__main__":
    sys.exit(main())
