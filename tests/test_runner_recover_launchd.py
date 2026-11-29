"""16.1.2 F2: the runner repair resolves the server pid from the launchd job (no pidfile). Fakes only:
the ``run`` seam answers `launchctl print`, lsof, pgrep and ps; nothing real runs."""
import signal

from llm_router.proxy import runner_recover as rr

LABEL = "com.llm_router.local-ollama"
PRINT = "com.llm_router.local-ollama = {{\n\tstate = running\n\tpid = {pid}\n}}\n"


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


class Fake:
    def __init__(self, pid=50274, listener="p50274\n", children="60001\n", ps="50274 /x/llama-server --port 5\n"):
        self.print_out = PRINT.format(pid=pid) if pid else "x = {\n\tstate = spawn scheduled\n}\n"
        self.out = {"lsof": listener, "pgrep": children, "ps": ps}
        self.argvs, self.killed, self.posts = [], [], []

    async def run(self, argv):
        self.argvs.append(argv)
        return self.print_out if argv[0] == "launchctl" else self.out[argv[0]]

    def kill(self, pid, sig):
        self.killed.append((pid, sig))

    async def reload(self, url, body):
        self.posts.append((url, body))
        return True


def make(f, *, pidfile="", label=LABEL):
    return rr.RunnerRecover(pidfile, "http://127.0.0.1:11435", "ollama/qwen3", 131072, run=f.run, kill=f.kill,
                            reload=f.reload, clock=Clock(), launchd_label=label, uid=501)


async def test_pid_comes_from_launchctl_print_and_repair_runs():
    f = Fake()
    r = await make(f)()
    assert (r["runner_recover"], r["reason"]) == ("ok", "reloaded")
    assert f.argvs[0] == ["launchctl", "print", f"gui/501/{LABEL}"]
    assert f.killed == [(60001, signal.SIGTERM)] and len(f.posts) == 1


async def test_the_listener_must_still_be_exactly_the_launchd_pid():
    f = Fake(listener="p999\n")   # someone else holds the port
    r = await make(f)()
    assert r["reason"] == "listener_not_pidfile_pid" and f.killed == [] and f.posts == []


async def test_a_job_with_no_pid_skips_without_signalling():
    f = Fake(pid=0)
    r = await make(f)()
    assert (r["runner_recover"], r["reason"]) == ("skipped", "launchd_pid_missing")
    assert f.killed == [] and f.posts == [] and [a[0] for a in f.argvs] == ["launchctl"]


async def test_only_runner_children_are_signalled():
    f = Fake(ps="50274 /bin/sleep 5\n")
    r = await make(f)()
    assert r["reason"] == "no_runner_child" and f.killed == []


async def test_hourly_cap_still_applies():
    f = Fake()
    rec = make(f)
    for _ in range(rr.MAX_PER_HOUR):
        assert (await rec())["runner_recover"] == "ok"
    r = await rec()
    assert r["reason"] == "hourly_cap" and r["alarm"] is True and len(f.killed) == rr.MAX_PER_HOUR


async def test_pid_is_read_at_repair_time_not_construction():
    f = Fake(pid=50274)
    rec = make(f)
    f.print_out = PRINT.format(pid=777)           # job restarted since the proxy started
    f.out["lsof"] = "p777\n"
    f.out["ps"] = "777 /x/llama-server --port 5\n"
    assert (await rec())["reason"] == "reloaded"


async def test_a_pidfile_path_wins_over_the_label(tmp_path):
    p = tmp_path / "x.pid"
    p.write_text("50274\n")
    f = Fake()
    r = await make(f, pidfile=str(p))()
    assert r["reason"] == "reloaded" and all(a[0] != "launchctl" for a in f.argvs)


def test_env_helpers(monkeypatch):
    for k in ("LLM_ROUTER_RUNNER_PIDFILE", "LLM_ROUTER_RUNNER_LAUNCHD_LABEL"):
        monkeypatch.delenv(k, raising=False)
    assert not rr.repair_configured()
    monkeypatch.setenv("LLM_ROUTER_RUNNER_LAUNCHD_LABEL", f" {LABEL} ")
    assert rr.launchd_label() == LABEL and rr.repair_configured()


def test_the_new_env_var_is_registered():
    from llm_router import env_registry
    assert "LLM_ROUTER_RUNNER_LAUNCHD_LABEL" in env_registry.registered_names()


async def test_build_app_builds_the_repair_from_the_label_alone(tmp_path, monkeypatch):
    from tests.test_proxy_backend_health import _app

    monkeypatch.delenv("LLM_ROUTER_BACKEND_RECYCLE_CMD", raising=False)
    monkeypatch.delenv("LLM_ROUTER_RUNNER_AUTORECOVER", raising=False)
    monkeypatch.delenv("LLM_ROUTER_RUNNER_PIDFILE", raising=False)
    monkeypatch.setenv("LLM_ROUTER_RUNNER_LAUNCHD_LABEL", LABEL)

    class Idle:
        async def complete(self, body, timeout_s):
            return None, "x", {}

        async def probe(self, timeout_s):
            return True, None

    app = _app(tmp_path, Idle(), model="ollama/fake:1", num_ctx=131072)
    action = app.state.recycler.action
    assert isinstance(action, rr.RunnerRecover) and action.launchd_label == LABEL
    monkeypatch.delenv("LLM_ROUTER_RUNNER_LAUNCHD_LABEL")
    app2 = _app(tmp_path, Idle(), model="ollama/fake:1", num_ctx=131072)
    assert app2.state.recycler is None or app2.state.recycler.action is None


# ── _run() through a fake subprocess (review: non-zero exit, timeout, misleading lines) ─────────────────

import asyncio  # noqa: E402

import pytest  # noqa: E402


class FakeProc:
    def __init__(self, out=b"", rc=0, hang=False):
        self.out, self.returncode, self.hang = out, rc, hang
        self.killed = self.waited = False

    async def communicate(self):
        if self.hang:
            await asyncio.sleep(30)
        return self.out, b""

    def kill(self):
        self.killed = True

    async def wait(self):
        self.waited = True
        return -9


def _patch_exec(monkeypatch, proc):
    async def fake_exec(*argv, **kw):
        return proc
    monkeypatch.setattr(rr.asyncio, "create_subprocess_exec", fake_exec)


async def test_run_returns_stdout_on_success(monkeypatch):
    _patch_exec(monkeypatch, FakeProc(b"pid = 5\n"))
    assert await rr._run(["x"]) == "pid = 5\n"


async def test_run_returns_empty_on_non_zero_exit_even_with_stdout(monkeypatch):
    _patch_exec(monkeypatch, FakeProc(b"state = running\n\tpid = 50274\n", rc=113))
    assert await rr._run(["launchctl", "print", "x"]) == ""


async def test_run_timeout_kills_and_reaps_the_child(monkeypatch):
    proc = FakeProc(hang=True)
    _patch_exec(monkeypatch, proc)
    monkeypatch.setattr(rr, "CMD_TIMEOUT_S", 0.01)
    assert await rr._run(["x"]) == ""
    assert proc.killed and proc.waited


async def test_failed_launchctl_with_a_pid_line_does_not_authorize_a_repair(monkeypatch):
    """End to end through the real _run and a fake subprocess: rc != 0 means no pid, nothing signalled."""
    _patch_exec(monkeypatch, FakeProc(b"\tpid = 50274\n", rc=1))
    killed = []
    rec = rr.RunnerRecover("", "http://127.0.0.1:11435", "m", 1, kill=lambda p, s: killed.append(p),
                           clock=Clock(), launchd_label=LABEL, uid=501)
    r = await rec()
    assert r["reason"] == "launchd_pid_missing" and killed == []


@pytest.mark.parametrize("out", [
    "x = {\n\tlast pid = 50274\n}\n", "x = {\n\tpid = 1\n}\n", "x = {\n\tpid = 0\n}\n",
    "x = {\n\tpid = 5027x\n}\n", "x = {\n\tsub = { pid = 50274 }\n}\n", "",
])
async def test_misleading_pid_lines_are_not_a_pid(out):
    f = Fake()
    f.print_out = out
    r = await make(f)()
    assert r["reason"] == "launchd_pid_missing" and f.killed == []


async def test_invalid_pidfile_alongside_a_valid_label_does_not_fall_back(tmp_path):
    p = tmp_path / "bad.pid"
    p.write_text("not-a-pid\n")
    f = Fake()
    r = await make(f, pidfile=str(p))()
    assert r["reason"] == "pidfile_missing_or_invalid" and f.killed == []
    assert all(a[0] != "launchctl" for a in f.argvs)
