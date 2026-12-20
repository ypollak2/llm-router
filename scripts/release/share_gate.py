#!/usr/bin/env python3
"""Release gate on the routable served share (FIX1220 D3; WHY.md part B, cause 2).

Replays a fixed set of request contexts (tests/fixtures/share_gate/requests.jsonl) through the PRODUCTION
proxy (``llm_router.proxy.server.build_app``, ``--serve local-agent``, code defaults, a fake local backend that
is available, a mocked Anthropic upstream, an EMPTY session_kind_overrides.json as `llm-router install` writes it) and reads the decision, reason and step_class that the server writes
to its ledger row. Nothing re-implements the exemption or the serve rules.

Share formula copied from llm-router-audits/canary-2026-12-19/bin/canary.py lines 7-9:
  day        = UTC day of the numeric `ts` (rows without a numeric ts are skipped)
  routable   = NOT (reason == "not_eligible" AND step_class == "side_call")
  served     = decision == "served"
  share      = routable_served / routable * 100

Modes:
  share_gate.py                       print the measurement as JSON (n, routable, share, exempt, reasons)
  share_gate.py --check-release       FAIL when share_pct < baseline - tolerance (docs/measurements/share_baseline.json;
                                      tolerance 0: the gate is deterministic, so any served row lost fails) or when
                                      the fixture's sha256 differs from the baseline's (re-record with --write-baseline)
  share_gate.py --write-baseline      print the current measurement as a baseline; save it as
                                      docs/measurements/share_baseline.json with the release
  share_gate.py --check-pr --base-ref <sha> --pr-body-file <f>
                                      measure base and head; FAIL when exempt share rises or share falls by more
                                      than 0.5 points (base measured with the BASE fixture, head with the HEAD fixture) unless the PR body states "Share gate: <base>% -> <head>%"
                                      with both numbers within 0.5 of the measured ones.
Exit 0 = PASS, 1 = FAIL. An empty set (n == 0) or no routable row (routable == 0) is always a FAIL.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests" / "fixtures" / "share_gate" / "requests.jsonl"
BASELINE = REPO / "docs" / "measurements" / "share_baseline.json"
#: A PR may move the measured share by this much without stating it (rounding and the stated-number check).
PR_TOLERANCE_PTS = 0.5
MODEL = "ollama/fake:1"
STEP_SIDE_CALL = "side_call"
DECISION_SERVED = "served"
EXEMPT_PREFIX = "exempt"

#: Request-context shapes. Each is built from these constants only: no prompt text, paths or ids of a real session.
MAIN_SYSTEM = [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}]
SUBAGENT_SYSTEM = [{"type": "text", "text": "You are an agent for Claude Code, Anthropic's official CLI for Claude."},
                   {"type": "text", "text": "Agent threads always have their cwd reset between bash calls."}]
CLIENT_TOOLS = [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
                for n in ("Read", "Bash", "Edit")]
LAUNCHER = {"name": "Agent", "description": "Launch a sub-agent", "input_schema": {"type": "object", "properties": {}}}
FILLER = "The quick brown fox jumps over the lazy dog while the build runs. "
#: Session tags: the (cwd, entrypoint) pair that session_kind.classify reads to give each kind.
SESSION_SIGNALS = {
    "headless": ("/fixture/app", "sdk-cli"),
    "organic": ("/fixture/app", "cli"),
    "harness": ("/private/tmp/share-gate-fixture", "cli"),
    "research": ("/private/tmp/share-gate-fixture/scratchpad", "cli"),
}
#: Steps whose first request is the conversation's first call: the proxy has seen their start, nothing to prime.
FIRST_CALL_STEPS = frozenset({"turn_first", "subagent_first", "side_call"})


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _text(ident: str, filler_chars: int, head: str = "") -> str:
    reps = filler_chars // len(FILLER) + 1
    return f"[share-gate {ident}] {head}" + (FILLER * reps)[:max(0, filler_chars)]


def build_body(ctx: dict) -> dict:
    """The Anthropic request for one fixture context. ``ctx``: id, step, main, model, filler_chars."""
    ident, step, main = ctx["id"], ctx["step"], bool(ctx["main"])
    size = int(ctx["filler_chars"])
    if step == "side_call":
        tools, system = [], MAIN_SYSTEM
    else:
        tools = CLIENT_TOOLS + ([LAUNCHER] if main else [])
        system = MAIN_SYSTEM if main else SUBAGENT_SYSTEM
    if step in FIRST_CALL_STEPS:  # one user text, no reply yet: the conversation's start carries the size
        msgs = [{"role": "user", "content": [{"type": "text", "text": _text(ident, size)}]}]
    else:
        # A conversation starts small and grows: the first message is short (the same first message keys the
        # conversation and is what the priming call sends), and the size sits in the newest turn.
        first = {"role": "user", "content": [{"type": "text", "text": f"[share-gate {ident}] start"}]}
        if step == "continuation":
            msgs = [first,
                    {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_fx", "name": "Read",
                                                       "input": {"file_path": "/fixture/a.py"}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_fx",
                                                  "content": _text(ident, size)}]}]
        else:  # subagent_turn, harness_turn: a human or harness text as the newest turn
            later = "<task-notification>" + _text(ident, size) + "</task-notification>" \
                if step == "harness_turn" else _text(ident, size)
            msgs = [first, {"role": "assistant", "content": [{"type": "text", "text": "ack"}]},
                    {"role": "user", "content": [{"type": "text", "text": later}]}]
    return {"model": ctx["model"], "max_tokens": 1024, "stream": False, "system": system, "tools": tools,
            "messages": msgs, "metadata": {"user_id": json.dumps({"session_id": f"share-gate-{ident}"})}}


def _priming(body: dict) -> dict:
    """The first call of the same conversation: the proxy sees its start before the step under test."""
    return dict(body, messages=body["messages"][:1])


@contextlib.contextmanager
def isolated_env(home: Path):
    """Code defaults only: every LLM_ROUTER_* variable removed, HOME and the state dir inside ``home``."""
    saved = dict(os.environ)
    for key in [k for k in os.environ if k.startswith("LLM_ROUTER_")]:
        del os.environ[key]
    os.environ["HOME"] = str(home)
    os.environ["LLM_ROUTER_HOME"] = str(home / ".llm-router")
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def replay(contexts: list[dict]) -> list[dict]:
    """Run each context through the production server and return one record per context:
    ``decision``, ``reason``, ``detail``, ``step_class`` as the server wrote them, plus ``session_kind`` and the
    shape check (``shape_ok``: the server's labels equal the context's intended step and main-thread flag)."""
    import asyncio
    import httpx

    from llm_router import session_kind, state_files
    from llm_router.paths import state_path
    from llm_router.proxy import server as ps

    class FakeBackend:
        """An available local model with a text answer (no network)."""

        async def complete(self, body, timeout_s):
            from llm_router.proxy.translate import from_ollama
            reply = {"message": {"role": "assistant", "content": "done", "tool_calls": []},
                     "done_reason": "stop", "prompt_eval_count": 100, "eval_count": 5}
            message, err = from_ollama(reply, body)
            return message, err, {"prompt_tokens": 10, "output_tokens": 2}

    class Breaker:
        def __call__(self, lever, task_type):
            return type("D", (), {"allowed": True, "reason": "replay"})()

    def upstream(request):
        return httpx.Response(200, stream=httpx.ByteStream(b'{"type":"message"}'),
                              headers={"content-type": "application/json"})

    out: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="share-gate-") as tmp:
        home = Path(tmp)
        with isolated_env(home):
            state = state_path()
            state.mkdir(parents=True, exist_ok=True)
            with state_files.open_private(state / session_kind.OVERRIDES_FILENAME, "w") as fh:
                fh.write("{}")  # a configured machine: the overrides file is readable and empty
            ledger_path = home / "proxy_calls.jsonl"
            cfg = ps.ProxyConfig(model=MODEL, trim="none", serve="local-agent", hedge_s=None, warm_up=False,
                                 upstream="http://127.0.0.1:9", ledger_path=ledger_path,
                                 kill_switch=home / "kill")
            app = ps.build_app(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
                               backend_factory=lambda m: FakeBackend(), breaker_fn=Breaker())
            headers = {"authorization": "Bearer replay-dummy", "anthropic-version": "2023-06-01",
                       "content-type": "application/json"}

            def ledger_lines() -> list[str]:
                return ledger_path.read_text(encoding="utf-8").splitlines() if ledger_path.exists() else []

            async def run() -> None:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://127.0.0.1:8787") as client:
                    for ctx in contexts:
                        body = build_body(ctx)
                        sid = body["metadata"]["user_id"]
                        kind = ctx.get("session_kind")
                        if kind is not None:
                            cwd, entry = SESSION_SIGNALS[kind]
                            session_kind.tag_session(json.loads(sid)["session_id"], cwd,
                                                     env={"CLAUDE_CODE_ENTRYPOINT": entry})
                        if ctx["step"] not in FIRST_CALL_STEPS:
                            await client.post("/v1/messages?beta=true", content=json.dumps(_priming(body)),
                                              headers=headers)
                        before = len(ledger_lines())
                        await client.post("/v1/messages?beta=true", content=json.dumps(body), headers=headers)
                        new = ledger_lines()[before:]
                        rows = [json.loads(x) for x in new]
                        rows = [r for r in rows if not r.get("event") and "decision" in r]
                        if len(rows) != 1:
                            out.append({"id": ctx["id"], "error": f"expected 1 step row, got {len(rows)}"})
                            continue
                        row = rows[0]
                        out.append({"id": ctx["id"], "session_kind": kind,
                                    "is_main_thread": row.get("is_main_thread"),
                                    "step_class": row.get("step_class"), "decision": row.get("decision"),
                                    "reason": row.get("reason"),
                                    "detail": (row.get("local_mode") or {}).get("detail") or row.get("detail"),
                                    "shape_ok": row.get("step_class") == ctx["step"]
                                    and row.get("is_main_thread") is bool(ctx["main"])})

            # The server prints one "SENT TO ANTHROPIC" notice per exempt step to stderr: ~600 lines here. Silenced
            # for the replay only; a crash still reaches the caller as an exception.
            with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
                asyncio.run(run())
    return out


def summarize(results: list[dict]) -> dict:
    """The share measurement. Guards: n == 0 or routable == 0 is an error, never a pass."""
    n = len(results)
    errors = [r for r in results if "error" in r]
    scored = [r for r in results if "error" not in r]
    routable = [r for r in scored if not (r.get("reason") == "not_eligible" and r.get("step_class") == STEP_SIDE_CALL)]
    served = [r for r in routable if r.get("decision") == DECISION_SERVED]
    exempt = [r for r in scored if str(r.get("reason") or "").startswith(EXEMPT_PREFIX)]
    reasons = collections.Counter(str(r.get("reason") or DECISION_SERVED) for r in scored)
    details = collections.Counter(str(r.get("detail")) for r in exempt)
    share = round(len(served) / len(routable) * 100, 2) if routable else None
    exempt_share = round(len(exempt) / len(routable) * 100, 2) if routable else None
    problems = []
    if n == 0:
        problems.append("empty set (n == 0)")
    if not routable:
        problems.append("no routable row")
    if errors:
        problems.append(f"{len(errors)} row(s) did not produce exactly one ledger row")
    shape_bad = sum(1 for r in scored if not r.get("shape_ok"))
    if shape_bad:
        problems.append(f"{shape_bad} row(s) whose server labels differ from the fixture shape")
    return {"n": n, "routable_n": len(routable), "routable_served": len(served), "share_pct": share,
            "exempt_n": len(exempt), "exempt_share_pct": exempt_share, "reasons": dict(reasons),
            "exempt_details": dict(details), "row_errors": len(errors), "shape_mismatch": shape_bad,
            "problems": problems}


def load_fixture(path: Path, limit: int | None = None) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows[:limit] if limit else rows


def measure(path: Path, limit: int | None = None) -> dict:
    result = summarize(replay(load_fixture(path, limit)))
    result["fixture"] = path.name
    result["fixture_sha256"] = _sha256(path)
    return result


def _measure_subprocess(src: Path, script: Path, fixture: Path, limit: int | None = None) -> dict:
    """Measure one source tree in a clean process: PYTHONPATH is that tree's src, code defaults, its own HOME."""
    with tempfile.TemporaryDirectory(prefix="share-gate-run-") as tmp:
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(src), "HOME": tmp,
               "LLM_ROUTER_HOME": str(Path(tmp) / ".llm-router"), "LANG": "C.UTF-8"}
        cmd = [sys.executable, str(script), "--measure", "--fixture", str(fixture)]
        if limit:
            cmd += ["--limit", str(limit)]
        proc = subprocess.run(cmd, env=env, cwd=tmp, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise SystemExit(f"measurement failed for {src}:\n{proc.stderr[-2000:]}")
    return json.loads(proc.stdout)


def export_tree(sha: str, dest: Path) -> Path:
    """Export ``sha`` to ``dest`` with read-tree + checkout-index: ``git archive`` honours export-ignore and drops
    src/llm_router/agents, which the deploy script learnt the hard way."""
    dest.mkdir(parents=True, exist_ok=True)
    index = dest.parent / (dest.name + ".index")
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    try:
        subprocess.run(["git", "read-tree", sha], cwd=REPO, env=env, check=True)
        subprocess.run(["git", "checkout-index", "-a", "-f", f"--prefix={dest}/"], cwd=REPO, env=env, check=True)
    finally:
        index.unlink(missing_ok=True)
    return dest


STATED = re.compile(r"^\s*Share gate:\s*(\d+(?:\.\d+)?)%\s*->\s*(\d+(?:\.\d+)?)%\s*$", re.M)


def check_pr(base: dict, head: dict, body: str) -> tuple[bool, list[str], str]:
    """(passed, findings, the line to paste). ``base`` / ``head`` are measurements; ``body`` the PR body."""
    findings = []
    for side, m in (("base", base), ("head", head)):
        findings += [f"{side}: {p}" for p in m["problems"]]
    if findings:
        return False, findings, ""
    b, h = base["share_pct"], head["share_pct"]
    line = f"Share gate: {b:.1f}% -> {h:.1f}%"
    widened = round(head["exempt_share_pct"] - base["exempt_share_pct"], 2) > 0
    fell = round(b - h, 2) > PR_TOLERANCE_PTS
    stated = [(float(x), float(y)) for x, y in STATED.findall(body or "")]
    wrong = [s for s in stated if abs(s[0] - b) > PR_TOLERANCE_PTS or abs(s[1] - h) > PR_TOLERANCE_PTS]
    if wrong:
        findings.append(f"stated Share gate line(s) differ from the measured {b:.2f}% -> {h:.2f}%: {wrong}")
    if (widened or fell) and not (stated and not wrong):
        why = []
        if widened:
            why.append(f"exempt share rises {base['exempt_share_pct']:.2f}% -> {head['exempt_share_pct']:.2f}%")
        if fell:
            why.append(f"share falls {b:.2f}% -> {h:.2f}%")
        findings.append("; ".join(why) + f": the PR body must state '{line}' (measured numbers, within "
                        f"{PR_TOLERANCE_PTS} points)")
    return not findings, findings, line


def check_release(head: dict, base: dict, tolerance: float | None = None) -> tuple[bool, dict]:
    """Release gate: FAIL when the head share is below the baseline share minus the tolerance, or when the
    measurement itself has a problem (empty set, no routable row). ``tolerance`` defaults to the baseline's."""
    tol = float(base.get("tolerance_pts", 0.0)) if tolerance is None else float(tolerance)
    problems = list(head["problems"])
    if base.get("fixture_sha256") and head.get("fixture_sha256") != base["fixture_sha256"]:
        problems.append("the fixture differs from the one the baseline was recorded on (fixture_sha256): a changed "
                        "fixture changes the number; re-record with --write-baseline as a deliberate release decision")
    floor = None
    if base.get("share_pct") is not None:
        floor = round(float(base["share_pct"]) - tol, 2)
        if head["share_pct"] is not None and head["share_pct"] < floor:
            problems.append(f"share {head['share_pct']:.2f}% is below baseline {float(base['share_pct']):.2f}% "
                            f"- {tol} = {floor:.2f}%")
    report = {"share_pct": head["share_pct"], "baseline_pct": base.get("share_pct"), "tolerance_pts": tol,
              "floor_pct": floor, "n": head["n"], "routable_n": head["routable_n"], "problems": problems}
    return not problems, report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--measure", action="store_true", help="print the measurement JSON (used by --check-pr)")
    ap.add_argument("--fixture", type=Path, default=FIXTURE)
    ap.add_argument("--limit", type=int, default=None, help="first N fixture rows (tests only)")
    ap.add_argument("--check-release", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--tolerance-pts", type=float, default=None,
                    help="release tolerance in points (default: the value stored in the baseline file)")
    ap.add_argument("--baseline", type=Path, default=None, help="baseline file (default: docs/measurements/...)")
    ap.add_argument("--check-pr", action="store_true")
    ap.add_argument("--base-ref", default=None)
    ap.add_argument("--pr-body-file", type=Path, default=None)
    ap.add_argument("--head-src", type=Path, default=None, help="head src tree (default: this checkout)")
    args = ap.parse_args(argv)

    if args.measure:
        print(json.dumps(measure(args.fixture, args.limit), sort_keys=True))
        return 0

    if args.check_release or args.write_baseline:
        head = _measure_subprocess(REPO / "src", Path(__file__), args.fixture, args.limit)
        if args.write_baseline:
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
            data = {"share_pct": head["share_pct"], "exempt_share_pct": head["exempt_share_pct"],
                    "n": head["n"], "routable_n": head["routable_n"], "reasons": head["reasons"],
                    "tolerance_pts": 0.0,
                    "tolerance_why": f"0 points: the replay is deterministic (3 runs byte-identical), so there is no "
                    f"noise to absorb; any served row lost fails ({head['routable_served']} of {head['routable_n']} "
                    f"routable rows served; one row = {100 / head['routable_n']:.2f} points)",
                    "overrides_assumption": "code defaults + an empty session_kind_overrides.json, as "
                    "`llm-router install` writes it after PR #1090; with the file missing every step is "
                    "exempt_session/missing",
                    "git_sha": sha, "fixture": args.fixture.name, "fixture_sha256": head["fixture_sha256"]}
            if head["problems"]:
                print(json.dumps({"FAIL": head["problems"]}))
                return 1
            # Printed, not written: the baseline is a committed release file, saved by hand with the release.
            print(json.dumps(data, indent=2, sort_keys=True))
            return 0
        baseline_path = args.baseline or BASELINE
        if not baseline_path.exists():
            print(json.dumps({"FAIL": "no baseline file; record one with --write-baseline"}))
            return 1
        base = json.loads(baseline_path.read_text(encoding="utf-8"))
        ok, report = check_release(head, base, args.tolerance_pts)
        print(json.dumps(report, sort_keys=True))
        return 0 if ok else 1

    if args.check_pr:
        if not args.base_ref or not args.pr_body_file:
            ap.error("--check-pr needs --base-ref and --pr-body-file")
        body = args.pr_body_file.read_text(encoding="utf-8")
        head_src = (args.head_src or REPO / "src").resolve()
        with tempfile.TemporaryDirectory(prefix="share-gate-base-") as tmp:
            base_tree = export_tree(args.base_ref, Path(tmp) / "base")
            base_src = base_tree / "src"
            # BASE's own fixture for the base measurement: a PR that edits the fixture (drops served rows) moves
            # the head number, not both. A base without the fixture (first PR of the gate) uses the head's.
            base_fixture = base_tree / FIXTURE.relative_to(REPO)
            if not base_fixture.exists():
                base_fixture = args.fixture
            base = _measure_subprocess(base_src, Path(__file__), base_fixture, args.limit)
            head = _measure_subprocess(head_src, Path(__file__), args.fixture, args.limit)
        ok, findings, line = check_pr(base, head, body)
        print(json.dumps({"pass": ok, "base": base, "head": head, "findings": findings,
                          "paste": line}, sort_keys=True))
        return 0 if ok else 1

    print(json.dumps(measure(args.fixture, args.limit), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
