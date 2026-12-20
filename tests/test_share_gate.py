"""FIX1220 D3: the release gate on the routable served share (scripts/release/share_gate.py).

The replay runs the production proxy (``build_app``, ``--serve local-agent``, code defaults, an available fake local
backend, a mocked Anthropic upstream). No network, no owner state: every run uses its own HOME and state dir.
The end-to-end PR test patches a COPY of the source tree that widens an exemption (a headless main thread is exempt,
as the live plist's ``LLM_ROUTER_LOCAL_EXEMPT=main`` does) and checks that the gate fails it without a stated share
line, passes it with the measured line, and fails it with a wrong line.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "release" / "share_gate.py"
FIXTURE = REPO / "tests" / "fixtures" / "share_gate" / "requests.jsonl"
FIXTURE_KEYS = {"id", "session_kind", "main", "step", "model", "filler_chars"}
STEPS = {"continuation", "turn_first", "subagent_first", "subagent_turn", "harness_turn", "side_call"}


def _load():
    spec = importlib.util.spec_from_file_location("share_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sg = _load()


def _meas(share, exempt_share, n=100, routable=100):
    return {"n": n, "routable_n": routable, "routable_served": round(share * routable / 100),
            "share_pct": share, "exempt_n": round(exempt_share * routable / 100),
            "exempt_share_pct": exempt_share, "problems": []}


# -- fixture: shape only, sized like the traffic ----------------------------------------------------------------


def test_fixture_is_shape_only_and_in_range():
    rows = sg.load_fixture(FIXTURE)
    assert 150 <= len(rows) <= 400
    for row in rows:
        assert set(row) == FIXTURE_KEYS
        assert row["step"] in STEPS and row["model"].startswith("claude-")
        assert row["session_kind"] in (None, "headless", "organic", "harness", "research")
    text = FIXTURE.read_text(encoding="utf-8")
    for banned in ("/Users", "/home", "http", "@"):
        assert banned not in text


def test_fixture_covers_every_step_class_and_session_kind():
    rows = sg.load_fixture(FIXTURE)
    assert {r["step"] for r in rows} == STEPS
    assert {r["session_kind"] for r in rows} >= {"headless", "harness", "research"}


# -- the replay is the production path: its labels are the fixture's intended shape -------------------------------


def test_server_labels_equal_the_fixture_shape_and_the_check_sees_rows():
    rows = sg.load_fixture(FIXTURE, 60)
    m = sg.summarize(sg.replay(rows))
    assert m["n"] == 60 and m["row_errors"] == 0 and m["shape_mismatch"] == 0
    assert m["routable_n"] > 0 and m["problems"] == []
    assert m["routable_served"] > 0, "the check found no served row to compare: the set is not exercising the gate"


def test_a_request_alone_gets_the_same_decision_as_in_the_batch():
    """Isolation parity: each request run alone in a fresh proxy state equals its result in the batch, for 12 rows."""
    rows = sg.load_fixture(FIXTURE)
    picked = [rows[i] for i in (0, 1, 2, 3, 4, 5, 6, 13, 15, 21, 36, 60)]
    batch = sg.replay(picked)
    alone = [sg.replay([r])[0] for r in picked]
    keys = ("decision", "reason", "detail", "step_class", "is_main_thread", "shape_ok")
    assert [{k: a.get(k) for k in keys} for a in alone] == [{k: b.get(k) for k in keys} for b in batch]
    assert len({b["reason"] for b in batch}) >= 2, "the 12 rows do not exercise two different server decisions"


# -- empty-set guards: never a pass ------------------------------------------------------------------------------


def test_an_empty_set_is_a_problem_not_a_zero_share():
    m = sg.summarize([])
    assert m["n"] == 0 and m["share_pct"] is None and "empty set (n == 0)" in m["problems"]
    ok, _ = sg.check_release(m, {"share_pct": 1.0, "tolerance_pts": 2.0})
    assert ok is False
    passed, _, _ = sg.check_pr(m, m, "")
    assert passed is False


def test_no_routable_row_is_a_fail():
    side = [{"id": "s1", "reason": "not_eligible", "step_class": "side_call", "decision": "forwarded"}]
    m = sg.summarize(side)
    assert m["routable_n"] == 0 and "no routable row" in m["problems"]
    ok, _ = sg.check_release(m, {"share_pct": 0.0, "tolerance_pts": 2.0})
    assert ok is False


# -- release mode: fails below baseline minus the tolerance, passes at baseline -------------------------------


def test_release_fails_below_baseline_minus_tolerance():
    base = {"share_pct": 20.0, "tolerance_pts": 2.0}
    ok, report = sg.check_release(_meas(17.9, 0.0), base)
    assert ok is False and report["floor_pct"] == 18.0


def test_release_passes_at_the_floor_and_at_baseline():
    base = {"share_pct": 20.0, "tolerance_pts": 2.0}
    assert sg.check_release(_meas(18.0, 0.0), base)[0] is True
    assert sg.check_release(_meas(20.0, 0.0), base)[0] is True


def test_the_recorded_baseline_has_no_tolerance_so_one_served_row_lost_fails():
    recorded = json.loads((REPO / "docs" / "measurements" / "share_baseline.json").read_text(encoding="utf-8"))
    assert recorded["tolerance_pts"] == 0.0 and "empty" in recorded["overrides_assumption"]
    served, routable = recorded["routable_n"] and round(recorded["share_pct"] * recorded["routable_n"] / 100), \
        recorded["routable_n"]
    one_row_less = round((served - 1) / routable * 100, 2)
    head = _meas(one_row_less, 0.0)
    head["fixture_sha256"] = recorded["fixture_sha256"]
    assert sg.check_release(head, recorded)[0] is False
    head["share_pct"] = recorded["share_pct"]
    assert sg.check_release(head, recorded)[0] is True


def test_release_fails_when_the_fixture_differs_from_the_baselines():
    base = {"share_pct": 20.0, "tolerance_pts": 0.0, "fixture_sha256": "aaa"}
    head = _meas(20.0, 0.0)
    head["fixture_sha256"] = "bbb"
    ok, report = sg.check_release(head, base)
    assert ok is False and any("fixture" in p for p in report["problems"])
    head["fixture_sha256"] = "aaa"
    assert sg.check_release(head, base)[0] is True


# -- PR mode: a widened exemption must state the measured share ---------------------------------------------------


def test_pr_without_a_share_change_passes_and_prints_the_line():
    base = head = _meas(5.0, 70.0)
    ok, findings, line = sg.check_pr(base, head, "no numbers here")
    assert ok is True and findings == [] and line == "Share gate: 5.0% -> 5.0%"


def test_widened_exemption_fails_without_a_stated_line():
    ok, findings, _ = sg.check_pr(_meas(5.0, 70.0), _meas(1.0, 80.0), "a PR body with no share line")
    assert ok is False and any("must state" in f for f in findings)


def test_widened_exemption_passes_with_the_measured_line():
    ok, findings, line = sg.check_pr(_meas(5.0, 70.0), _meas(1.0, 80.0), "x\nShare gate: 5.0% -> 1.0%\n")
    assert ok is True and findings == [] and line == "Share gate: 5.0% -> 1.0%"


def test_widened_exemption_fails_with_wrong_numbers():
    ok, findings, _ = sg.check_pr(_meas(5.0, 70.0), _meas(1.0, 80.0), "Share gate: 5.0% -> 4.0%")
    assert ok is False and any("differ from the measured" in f for f in findings)


def test_a_drop_of_more_than_half_a_point_needs_the_line_and_a_smaller_one_does_not():
    assert sg.check_pr(_meas(5.0, 70.0), _meas(4.6, 70.0), "")[0] is True
    assert sg.check_pr(_meas(5.0, 70.0), _meas(4.4, 70.0), "")[0] is False


# -- end to end: the production path on a PR that widens an exemption ----------------------------------------------


def _run(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True, timeout=900)


def _widened_src(dest: pathlib.Path) -> pathlib.Path:
    """A copy of src/ where a headless MAIN thread is exempt (the live plist's main token, as a code change)."""
    shutil.copytree(REPO / "src", dest / "src")
    path = dest / "src" / "llm_router" / "proxy" / "local_mode.py"
    text = path.read_text(encoding="utf-8")
    anchor = "    effective, coord_exempt, sub_exempt, _ = policy if policy is not None else exempt_policy()\n"
    assert text.count(anchor) == 1
    patch = ("    if session_kind.kind_of(session_id) == session_kind.KIND_HEADLESS and not is_subagent_request(body):\n"
             "        return EXEMPT_MAIN, None  # widened for the test: a headless main thread\n")
    path.write_text(text.replace(anchor, anchor + patch), encoding="utf-8")
    return dest / "src"


@pytest.mark.timeout(300)
def test_pr_gate_end_to_end_on_a_widened_exemption(tmp_path):
    subset = tmp_path / "subset.jsonl"
    subset.write_text("".join(FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)[:40]), encoding="utf-8")
    head_src = _widened_src(tmp_path / "head")
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True,
                              check=True).stdout.strip()
    body = tmp_path / "body.txt"

    def check(text: str) -> tuple[int, dict]:
        body.write_text(text, encoding="utf-8")
        proc = _run(["--check-pr", "--base-ref", base_sha, "--pr-body-file", str(body), "--fixture", str(subset),
                     "--head-src", str(head_src), "--limit", "40"], REPO)
        return proc.returncode, json.loads(proc.stdout)

    code, out = check("a PR body with no share line")
    assert code == 1 and out["pass"] is False
    base, head = out["base"], out["head"]
    assert base["share_pct"] > head["share_pct"] and head["exempt_share_pct"] > base["exempt_share_pct"]
    assert base["n"] == 40 and base["routable_served"] > 0, "the subset must hold served rows the patch removes"
    line = f"Share gate: {base['share_pct']:.1f}% -> {head['share_pct']:.1f}%"
    assert check(f"notes\n{line}\n")[0] == 0
    wrong = f"Share gate: {base['share_pct']:.1f}% -> {head['share_pct'] + 3:.1f}%"
    assert check(wrong)[0] == 1


@pytest.mark.timeout(300)
def test_release_mode_end_to_end_against_a_recorded_baseline(tmp_path):
    subset = tmp_path / "subset.jsonl"
    subset.write_text("".join(FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)[:40]), encoding="utf-8")
    measured = json.loads(_run(["--fixture", str(subset), "--limit", "40"], REPO).stdout)
    baseline = tmp_path / "baseline.json"

    def check(share: float) -> int:
        baseline.write_text(json.dumps({"share_pct": share, "tolerance_pts": 2.0}), encoding="utf-8")
        return _run(["--check-release", "--fixture", str(subset), "--limit", "40", "--baseline", str(baseline)],
                    REPO).returncode

    assert check(measured["share_pct"]) == 0
    assert check(measured["share_pct"] + 2.5) == 1


@pytest.mark.timeout(300)
def test_a_pr_that_deletes_served_rows_from_the_fixture_fails_without_a_stated_line(tmp_path):
    """Base is measured with BASE's fixture (the committed one), head with HEAD's: dropping served rows moves only
    the head, so the PR needs its stated line."""
    lines = FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)[:40]  # a small head fixture, base is full
    served = {r["id"] for r in sg.replay(sg.load_fixture(FIXTURE, 40)) if r.get("decision") == "served"}
    assert served
    head_fixture = tmp_path / "head.jsonl"
    head_fixture.write_text("".join(x for x in lines if json.loads(x)["id"] not in served), encoding="utf-8")
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True,
                              check=True).stdout.strip()
    body = tmp_path / "body.txt"
    body.write_text("no share line", encoding="utf-8")
    proc = _run(["--check-pr", "--base-ref", base_sha, "--pr-body-file", str(body), "--fixture", str(head_fixture)],
                REPO)
    out = json.loads(proc.stdout)
    assert proc.returncode == 1 and out["pass"] is False
    assert out["base"]["n"] == 308 and out["head"]["routable_served"] == 0 and out["base"]["routable_served"] > 0
    assert any("share falls" in f for f in out["findings"])


def test_check_pr_without_its_inputs_is_a_usage_error_not_a_pass():
    assert _run(["--check-pr"], REPO).returncode == 2
