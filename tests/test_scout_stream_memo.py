"""Scout STREAM increments (append-only, job id, scout_wait) and the memo (identical bytes for the same key)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from llm_router.scout import delegates as d
from llm_router.scout.server import Config, Scout


@pytest.fixture
def wd(tmp_path: Path) -> Path:
    w = tmp_path / "wd"
    (w / "pkg").mkdir(parents=True)
    (w / "pkg" / "mod.py").write_text("def total(x):\n    return x * 2\n\nVALUE = total(3)\n")
    return w


class SteppedDelegate:
    """Stands in for the local model: emits grep progress on demand, finishes when released."""

    model = "fake"

    def __init__(self):
        self.emit = threading.Event()
        self.release = threading.Event()
        self.pending: list[str] = []
        self.calls = 0

    def run(self, kind, question, paths, root, deadline, test=None, on_progress=None):
        self.calls += 1
        on_progress("pkg/mod.py:1: def total(x):")
        while not self.release.wait(0.02):
            if self.emit.is_set():
                for p in self.pending:
                    on_progress(p)
                self.pending = []
                self.emit.clear()
        return d.DelegateResult(text="ANSWER: defined in mod\nGROUNDING:\npkg/mod.py:1: def total(x):\n"
                                     "pkg/mod.py:4: VALUE = total(3)", steps=3, tokens_in=10, tokens_out=5,
                                model="fake")


def _emit(fake: SteppedDelegate, row: str) -> None:
    fake.pending.append(row)
    fake.emit.set()
    while fake.emit.is_set():
        threading.Event().wait(0.01)


def test_stream_increments_are_appended_never_rewritten(wd, tmp_path):
    fake = SteppedDelegate()
    log = tmp_path / "log.jsonl"
    s = Scout(Config(arm="qwen-stream", workdir=wd, log_path=str(log)), qwen=fake, stream_return_s=0.3)
    out0 = s.call("locate", "where is total?")
    job_id = out0.split("job ", 1)[1].split(",", 1)[0]
    assert out0.startswith(f"SCOUT PROGRESS (job {job_id}, increment 0): still running; call scout_wait")
    assert "pkg/mod.py:1: def total(x):" in out0
    job = s.jobs[job_id]
    history = [list(job.increments)]

    out1 = s.wait(job_id)  # nothing new yet
    assert out1.startswith(f"SCOUT PROGRESS (job {job_id}, increment 1)") and "No new validated findings" in out1
    history.append(list(job.increments))

    _emit(fake, "pkg/mod.py:4: VALUE = total(3)\npkg/mod.py:1: def total(x):")  # one new row, one repeat
    out2 = s.wait(job_id)
    assert "pkg/mod.py:4: VALUE = total(3)" in out2 and "pkg/mod.py:1:" not in out2
    history.append(list(job.increments))

    fake.release.set()
    out3 = s.wait(job_id)
    assert out3 == "defined in mod\n\nGROUNDING:\npkg/mod.py:1: def total(x):\npkg/mod.py:4: VALUE = total(3)"
    history.append(list(job.increments))
    assert s.wait(job_id) == f"SCOUT JOB {job_id} COMPLETE: no further increments."

    assert job.increments == [out0, out1, out2, out3]
    for before, after in zip(history, history[1:]):       # each step only appends
        assert after[:len(before)] == before and len(after) == len(before) + 1
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(r["tool"], r["increment"]) for r in rows] == [("scout", 0), ("scout_wait", 1), ("scout_wait", 2),
                                                          ("scout_wait", 3), ("scout_wait", None)]
    assert all(r["job_id"] == job_id for r in rows) and rows[3]["final"] is True and rows[3]["valid"] is True


def test_stream_that_finishes_in_time_returns_the_plain_result(wd):
    fake = SteppedDelegate()
    fake.release.set()
    s = Scout(Config(arm="qwen-stream", workdir=wd), qwen=fake, stream_return_s=5)
    assert s.call("locate", "q").startswith("defined in mod\n\nGROUNDING:\n")


def test_wait_on_unknown_job_fails():
    s = Scout(Config(arm="qwen-stream", workdir=Path("/tmp")), qwen=SteppedDelegate())
    assert s.wait("nope") == "SCOUT FAILED (unknown job id). Do this sub-task yourself."


class CountingDelegate:
    """Returns a different (valid) answer on every call: only the memo can make two results identical."""

    model = "fake"

    def __init__(self):
        self.calls = 0

    def run(self, kind, question, paths, root, deadline, test=None, on_progress=None):
        self.calls += 1
        return d.DelegateResult(text=f"ANSWER: call {self.calls}\nGROUNDING:\npkg/mod.py:1: def total(x):", steps=1,
                                model="fake")


def test_memo_returns_identical_bytes_for_the_same_key(wd, tmp_path):
    fake = CountingDelegate()
    log = tmp_path / "log.jsonl"
    s = Scout(Config(arm="qwen-end", workdir=wd, log_path=str(log)), qwen=fake)
    a = s.call("locate", "where is total?", ["pkg"])
    b = s.call("locate", "where is total?", ["pkg"])
    assert a == b and a.encode() == b.encode() and fake.calls == 1
    assert s.call("locate", "where is total?") != a and fake.calls == 2           # paths are part of the key
    (wd / "pkg" / "mod.py").write_text("def total(x):\n    return x * 3\n")         # content hash is part of the key
    c = s.call("locate", "where is total?", ["pkg"])
    assert fake.calls == 3 and c != a
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["memo_hit"] for r in rows] == [False, True, False, False]


def test_oracle_memo_is_byte_stable(wd):
    s = Scout(Config(arm="oracle", workdir=wd))
    a = s.call("search", "`total`")
    assert a == s.call("search", "`total`") and not a.startswith("SCOUT FAILED")
    s2 = Scout(Config(arm="oracle", workdir=wd))     # a fresh process gives the same bytes too (deterministic)
    assert s2.call("search", "`total`") == a
