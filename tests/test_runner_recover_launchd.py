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
