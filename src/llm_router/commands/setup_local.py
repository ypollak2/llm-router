"""``llm-router setup-local [--yes]`` — opt-in local routing, sized to this machine's RAM.

Installs a supervised, dedicated Ollama on 127.0.0.1:11435, pulls the model that
``local_profile.resolve`` picks for this machine (``qwen3.6:35b-a3b-coding`` from 45 GiB,
``qwen3.5:latest`` from 9.1 GiB, otherwise "cloud only"), pins it resident at the profile's window, writes the
profile file and the ``.env`` keys the proxy reads. It then tells you to run ``llm-router install --proxy-default``,
which (because this command left a sentinel) gives the main proxy the local-agent arguments.

Order is chosen so a refusal changes nothing: RAM gate, ollama binary, peer GPU-memory check and
consent all come first; the service file is written only after them. The core, ``run_setup_local``,
takes every side effect (launchctl, HTTP, the pull, prompts, the RAM probe) as a required keyword
argument, so a test cannot reach the machine by forgetting one. Only ``cmd_setup_local`` builds the
real ones.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import sys
from pathlib import Path

from llm_router import failopen, local_ollama as lo, local_profile as lp, paths, proxy_default as pd, state_files
from llm_router.commands.proxy_default import _bold, _green, _red, _stale_plist_note, _read_or_none

_HELP = f"""\
llm-router setup-local — opt-in local routing, sized to this machine's RAM

Usage:
  llm-router setup-local          Ask, then install (a terminal is required to be asked)
  llm-router setup-local --yes    Consent to the download and the background service
  llm-router setup-local --preload  Reload the model after a reboot (run by the login job; exits non-zero on failure)
  llm-router setup-local --ensure   Load the model if it is not resident (idempotent; never restarts the proxy)
  llm-router setup-local --help   Show this help (no changes made)

Installs a supervised Ollama on 127.0.0.1:{lo.PORT} with the model that fits this machine (Apple silicon: 75% of
RAM must hold the measured peak plus 15%):
{chr(10).join(f"  {p['model']} @ {p['window']}: from {lp.min_ram_gib(p):.1f} GiB RAM, about {p['download_gib']:.0f} GiB download, "
              f"{p['peak_gib']} GiB peak ({p['status']})" for p in lp.PROFILES)}
Below the smallest tier it refuses: "cloud only on this machine". It also refuses when another Ollama's resident
models plus this one would pass {lo.GPU_MEMORY_FRACTION:.0%} of RAM. Measurements and their limits:
docs/measurements/local_profiles_20261202.md. Then run `llm-router install --proxy-default` to point Claude Code at it.
Undo with `llm-router uninstall` (models are kept; `--purge-models` removes the model).
"""


def run_setup_local(
    *, yes: bool, stdin_tty: bool, system: str, home: Path, environ: dict[str, str],
    probe_fn, which, fetch, post, runner, stream, ask, sleep, peer_urls: list[str], python: str,
    ready_retries: int = 30, ready_interval_s: float = 1.0,
) -> dict:
    """Returns ``{"ok": bool, "actions": [...], "error": str | None}``. Every dependency is injected."""
    actions: list[str] = []

    def fail(msg: str) -> dict:
        return {"ok": False, "actions": actions, "error": msg}

    hw = lo.apple_hw(probe_fn() or {}, system)
    total_gb = hw.get("total_gb")
    profile, refusal = lo.choose(hw)
    if refusal or profile is None:
        return fail(refusal or "no local profile fits this machine")
    model, window = profile["model"], profile["window"]
    try:
        pd.service_target(system, home, label=lo.LABEL)
    except RuntimeError as exc:
        return fail(str(exc))
    ollama_bin = which("ollama")
    if not ollama_bin:
        from llm_router.runtime_offer import runtime_offer

        return fail("the `ollama` program was not found on PATH. " + runtime_offer(system, api_keys=False)
                    + "\nThen run `llm-router setup-local` again. Nothing was changed.")
    own_resident = lo.is_resident(fetch, model=model)
    conflict = lo.peer_conflict([u for u in peer_urls if u.rstrip("/") != lo.URL], fetch, total_gb,
                                own_resident=own_resident, model=model, peak_gib=profile["peak_gib"])
    if conflict:
        return fail(conflict)

    # Something already answers on our port. If our supervised job is not the listener, the job we are about
    # to start would crash-loop on the bind (KeepAlive) while every probe below succeeded against the foreign
    # server and setup reported success. Refuse before changing anything.
    if lo.is_ready(fetch) and (why := lo.owner_problem(runner, system)):
        if why.startswith(lo.PROBE_FAILED):
            return fail(f"127.0.0.1:{lo.PORT} already answers and setup-local could not check which process "
                        f"owns it ({why}). Nothing was changed.")
        return fail(f"another server already answers on 127.0.0.1:{lo.PORT} and it is not the "
                    f"{lo.LABEL} service ({why}), so that service could not bind "
                    f"the port. `ollama stop` only unloads a model; the server itself must be quit (the process "
                    f"listening on :{lo.PORT}). Then re-run `llm-router setup-local`. Nothing was changed.")

    have_model = any((m.get("model") or m.get("name")) == model
                     for m in ((fetch(f"{lo.URL}/api/tags") or {}).get("models") or []))
    download = "already downloaded" if have_model else f"download about {profile['download_gib']:.0f} GiB"
    plan = (f"{model} @ {window} on 127.0.0.1:{lo.PORT}: {download}, up to {profile['peak_gib']} GiB of memory "
            f"kept resident ({profile['status']}), a background service ({lo.LABEL}) that starts at login")
    if profile["status"] != "measured":
        plan += (f". ESTIMATED: simulated on a 48 GiB Mac, quality on real agent turns not measured, and a "
                 f"90k-token turn takes about 3 minutes to read on the measuring Mac ({profile['source']})")
    if not yes:
        if not stdin_tty:
            return fail(f"not interactive: nothing was changed. This would set up {plan}. "
                        "Re-run with `--yes` to consent.")
        print(f"\n  {_bold('Local routing')}\n  {plan}")
        try:
            answer = ask("  Go ahead? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer not in ("y", "yes"):
            return fail("declined: nothing was changed")

    dest = pd.service_target(system, home, label=lo.LABEL)[0]
    before = _read_or_none(dest)
    dest, activate = lo.install_service(ollama_bin, system=system, home=home, window=window)
    actions.append(f"Wrote {dest}")
    note = _stale_plist_note(dest, before, lo.LABEL)
    if note:
        actions.append(note)
    pre = lo.install_preload_service(python, system=system, home=home)
    actions.append(f"Wrote {pre} (reloads the model at login; not started now)")
    # Recorded before the service starts: if anything below fails, `llm-router uninstall` can still stop it.
    lo.write_sentinel(system=system, ollama_bin=ollama_bin, env_written={}, preload_label=lo.PRELOAD_LABEL,
                      model=model, window=window)
    lp.write_resolved({**hw, "os": hw.get("os") or system}, profile)
    actions.append(f"Wrote {lp.profile_path()} ({model} @ {window}, {profile['status']})")
    ok, detail = pd.activate_service(dest, activate, runner=runner)
    if not ok:
        return fail(f"could not start the local Ollama service (`{activate}`): {detail or 'unknown error'}")
    actions.append(f"Started via `{activate}`")
    if not lo.wait_ready(fetch, sleep, retries=ready_retries, interval_s=ready_interval_s):
        return fail(f"the local Ollama service did not answer on {lo.URL} within "
                    f"{ready_retries * ready_interval_s:.0f}s. Check {home}/.llm-router/logs/local-ollama.err.log, "
                    "then re-run `llm-router setup-local`.")
    problem = lo.owner_problem(runner, system)
    if problem and problem.startswith(lo.PROBE_FAILED):
        return fail(f"{lo.URL} answers but setup-local could not check which process owns it ({problem}). "
                    "Re-run `llm-router setup-local` once `lsof` works.")
    if problem:
        return fail(f"{lo.URL} answers but {problem}: another server holds :{lo.PORT} and the service cannot "
                    f"bind it. Quit that server, then re-run `llm-router setup-local`. "
                    f"Check {home}/.llm-router/logs/local-ollama.err.log")
    actions.append(f"Local Ollama answers on {lo.URL} (service pid {lo.job_pid(runner, system)})")

    if have_model:
        actions.append(f"{model} already downloaded")
    else:
        from llm_router import model_pull

        res = model_pull.pull_model(model, approved=True, stream=stream, base_url=lo.URL)
        if res.status != "success":
            return fail(f"pulling {model} failed ({res.detail or res.status}). Re-run `llm-router "
                        "setup-local`; a partial download resumes.")
        actions.append(f"Pulled {model}")

    if not lo.preload(post, model=model, window=window):
        return fail(f"{model} did not load at a {window}-token window; check "
                    f"{home}/.llm-router/logs/local-ollama.err.log")
    if not lo.is_resident(fetch, model=model):
        return fail(f"{model} is not resident after the preload; check "
                    f"{home}/.llm-router/logs/local-ollama.err.log")
    # The pull and the preload can take minutes: confirm the port is still ours before reporting success.
    problem = lo.owner_problem(runner, system)
    if problem and problem.startswith(lo.PROBE_FAILED):
        return fail(f"the model was loaded but setup-local could not check which process owns {lo.URL} "
                    f"({problem}), so success is not reported. Re-run `llm-router setup-local` once `lsof` works.")
    if problem:
        return fail(f"the model was loaded but {problem}: the port changed hands during setup. Quit the other "
                    "server, then re-run `llm-router setup-local`.")
    actions.append(f"{model} resident at window {window}, kept loaded (keep_alive -1)")

    written, kept = lo.write_env(environ, home, model=model, window=window)
    lo.write_sentinel(system=system, ollama_bin=ollama_bin, env_written=written, preload_label=lo.PRELOAD_LABEL,
                      model=model, window=window)
    for key, value in written.items():
        actions.append(f"Set {key}={value} in {paths.state_path('.env')}")
    for key in kept:
        actions.append(f"Kept your existing {key} (an explicit value is never overridden)")
    return {"ok": True, "actions": actions, "error": None}


def _log_preload(line: str) -> None:
    import time

    try:
        p = paths.state_path("logs", "local-ollama-preload.log")
        with state_files.open_private(p, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
    except OSError as exc:
        failopen.record("SETUP-LOCAL-PRELOAD-LOG-WRITE", exc)


def _restart_command(system: str, dest: Path) -> str:
    if system == "Linux":
        return f"systemctl --user restart {pd._SYSTEMD_UNITS[pd.LABEL]}"  # noqa: SLF001
    return pd.launchd_activate_command(dest, pd.LABEL)  # kickstart -k when loaded


def _last_wins(argv: list[str]) -> tuple[str | None, str | None]:
    """(--serve value, --ollama-url value) as argparse resolves repeats: the later one wins."""
    serve = url = None
    for i, a in enumerate(argv):
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if a == "--serve":
            serve = nxt
        elif a.startswith("--serve="):
            serve = a.split("=", 1)[1]
        elif a == "--ollama-url":
            url = nxt
        elif a.startswith("--ollama-url="):
            url = a.split("=", 1)[1]
    return serve, url


def _loaded_proxy_argv(system: str, runner) -> tuple[list[str] | None, str]:
    """Arguments of the LOADED proxy job (not the file on disk, which may have been rewritten since the job
    started). ``(None, why)`` when the job is not loaded or the output cannot be parsed."""
    if system == "Darwin":
        cmd = f"launchctl print gui/$(id -u)/{pd.LABEL}"
    else:
        cmd = f"systemctl --user show -p ExecStart --value {pd._SYSTEMD_UNITS[pd.LABEL]}"  # noqa: SLF001
    try:
        res = runner(cmd, shell=True, capture_output=True, text=True, timeout=15)
    except Exception as exc:  # noqa: BLE001
        return None, f"could not query the proxy job ({exc})"
    if res.returncode != 0:
        return None, "the proxy job is not loaded"
    out = res.stdout or ""
    if system == "Darwin":
        m = re.search(r"^\s*arguments = \{\n(.*?)^\s*\}", out, re.M | re.S)
        argv = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()] if m else []
    else:
        m = re.search(r"argv\[\]=(.*?)(?: ; |\s*\}|$)", out)
        try:
            argv = shlex.split(m.group(1)) if m else []
        except ValueError:
            argv = []
    return (argv, "") if argv else (None, "the loaded proxy job's arguments could not be parsed")


def _proxy_serves_local(system: str, runner) -> tuple[bool, str]:
    """``(True, "")`` when the LOADED proxy runs ``--serve local-agent`` with an ``--ollama-url`` on our
    port (a hand-installed local-agent proxy has no proxy-default sentinel); else ``(False, why)``."""
    from urllib.parse import urlparse

    argv, why = _loaded_proxy_argv(system, runner)
    if argv is None:
        return False, why
    serve, url = _last_wins(argv)
    if serve != "local-agent":
        return False, f"the loaded proxy is not --serve local-agent (serve={serve})"
    try:
        port = urlparse(url or "").port
    except ValueError:
        port = None
    if port != lo.PORT:
        return False, f"the loaded proxy's --ollama-url is not on :{lo.PORT} ({url})"
    return True, ""


def run_preload(*, system: str, home: Path, probe_fn, fetch, post, runner, sleep, peer_urls: list[str],
                retries: int = 120, interval_s: float = 1.0) -> int:
    """``setup-local --preload``: after a reboot, wait for :11435, check peer memory, load the model
    pinned at the proxy's window, then restart the proxy so its start-up preflight sees it resident.
    One log line per run; any failure returns non-zero (never 0 on failure)."""
    def done(rc: int, msg: str) -> int:
        _log_preload(f"rc={rc} {msg}")
        if rc:
            print(f"llm-router setup-local --preload: {msg}", file=sys.stderr)
        return rc

    if lo.read_sentinel() is None:
        return done(1, "local routing is not set up (no sentinel); run `llm-router setup-local`")
    if not lo.wait_ready(fetch, sleep, retries=retries, interval_s=interval_s):
        return done(1, f"{lo.URL} did not answer within {retries * interval_s:.0f}s; model not loaded")
    model, window = lo.active_model(), lo.active_window()
    if not model or not window:
        return done(1, "cloud only on this machine: no local model to load (`llm-router doctor`)")
    conflict = lo.peer_conflict([u for u in peer_urls if u.rstrip("/") != lo.URL], fetch,
                                (probe_fn() or {}).get("total_gb"), own_resident=lo.is_resident(fetch, model=model),
                                model=model)
    if conflict:
        return done(1, f"not loading: {conflict}")
    if not lo.preload(post, model=model, window=window) or not lo.is_resident(fetch, model=model):
        return done(1, f"{model} did not load at window {window}")
    msg = f"{model} resident at window {window}"
    # The proxy decides local serving ONCE, at start (proxy/server.py:2663 sets local_disabled for the
    # process lifetime; :565 hands it to LocalModeState), so a proxy that started before the model was
    # loaded stays tier-only until restarted. Restart it when proxy-default is installed, or when the
    # installed proxy is a local-agent proxy on our port (a hand-installed one has no sentinel).
    restart = pd.read_sentinel() is not None
    if not restart:
        restart, why = _proxy_serves_local(system, runner)
        if not restart:
            msg += f"; proxy not restarted: {why}"
    if restart:
        dest = pd.service_target(system, home, label=pd.LABEL)[0]
        ok, detail = pd.activate_service(dest, _restart_command(system, dest), runner=runner)
        if not ok:
            return done(1, f"{msg}; could not restart the proxy: {detail or 'unknown error'}")
        msg += "; proxy restarted"
    return done(0, msg)


def _default_fits(model: str, window: int) -> str | None:
    """None when the memory guard lets ``model`` load on :11435 at ``window``, else why not."""
    from llm_router.toolkit.adapters import ollama as oa

    # --ensure must never unload anything: force the guard's refuse mode for this call (the default is evict
    # when LLM_ROUTER_LOCAL_MODEL is set), then restore the caller's value.
    key = "LLM_ROUTER_MEM_ON_PRESSURE"
    prev = os.environ.get(key)
    os.environ[key] = "refuse"
    try:
        oa.ensure_fits(model, lo.URL, "setup-local --ensure", num_ctx=window)
    except Exception as exc:  # noqa: BLE001 - LocalModelConflict, MemoryBudgetExceeded, CloudOnly: all mean "do not load"
        return f"{type(exc).__name__}: {exc}"[:200]
    finally:
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev
    return None


def run_ensure(*, fetch, post, peer_urls: list[str], total_gb: float | None = None, kill_path: Path | None = None,
               fits=_default_fits) -> int:
    """``setup-local --ensure``: load the configured single model when it is not resident on :11435.

    Idempotent and conservative: it never restarts the proxy, never kills a process and never loads any model but
    ``lo.active_model()``. It loads only when (a) the kill-switch file is absent (an operator stop is respected),
    (b) every peer server (:11434 ...) answers ``/api/ps`` (an unreadable one fails closed), none holds this model,
    the 75%-of-RAM peer rule of ``--preload`` passes, and :11435 holds no other model, and (c) the memory guard,
    run in refuse mode (nothing is ever unloaded), says it fits. Prints one status line (``already_resident`` | ``loaded`` | ``skipped_<reason>``);
    exit 0 for all of those, 1 for a load that did not take or an unexpected error. ``already_resident`` is not logged.
    """
    def done(rc: int, status: str) -> int:
        if status != "already_resident":
            _log_preload(f"ensure rc={rc} {status}")
        print(status.split(" ", 1)[0] if rc == 0 else f"llm-router setup-local --ensure: {status}",
              file=sys.stdout if rc == 0 else sys.stderr)
        return rc

    try:
        if lo.read_sentinel() is None:
            return done(0, "skipped_not_set_up")
        model, window = lo.active_model(), lo.active_window()
        if not model or not window:
            return done(0, "skipped_cloud_only")
        if not lo.is_ready(fetch):
            return done(0, "skipped_server_down")
        ps = fetch(f"{lo.URL}/api/ps") or {}
        held = [m.get("model") or m.get("name") for m in ps.get("models", []) or []]
        if model in held:
            return done(0, "already_resident")
        if kill_path is None:
            from llm_router.proxy import local_mode

            kill_path = local_mode.kill_switch_path()
        if kill_path.exists():
            return done(0, "skipped_kill_switch")
        if held:
            return done(0, "skipped_other_model_resident")
        peers = [u for u in peer_urls if u.rstrip("/") != lo.URL]
        for url in peers:
            pps = fetch(f"{url.rstrip('/')}/api/ps")
            if pps is None:  # timeout / error: we cannot prove the other server is empty, so fail closed
                return done(0, "skipped_peer_unreadable")
            if model in [m.get("model") or m.get("name") for m in pps.get("models", []) or []]:
                return done(0, "skipped_peer_resident")  # never the same model on two servers
        conflict = lo.peer_conflict(peers, fetch, total_gb, model=model)  # same 75%-of-RAM rule as --preload
        if conflict:
            return done(0, f"skipped_peer_conflict ({conflict[:160]})")
        why = fits(model, window)
        if why:
            return done(0, f"skipped_memory ({why})")
        if not lo.preload(post, model=model, window=window) or not lo.is_resident(fetch, model=model):
            return done(1, f"{model} did not load at window {window}")
        return done(0, "loaded")
    except Exception as exc:  # noqa: BLE001 - fail open: change nothing, say so
        return done(1, f"error {type(exc).__name__}: {exc}")


def _real_fetch(url: str) -> dict | None:
    import json
    import urllib.request
    from urllib.parse import urlparse

    if (urlparse(url).hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        return None
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - loopback checked above
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - a probe answers yes or no
        return None


def _real_post(url: str, body: dict) -> dict | None:
    import json
    import urllib.request
    from urllib.parse import urlparse

    if (urlparse(url).hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        return None
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:  # noqa: S310 - loopback checked above
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def cmd_setup_local(args: list[str]) -> int:
    if any(a in ("--help", "-h", "help") for a in args):
        print(_HELP)
        return 0
    unknown = [a for a in args if a not in ("--yes", "--preload", "--ensure")]
    if unknown:
        print(f"llm-router setup-local: unknown argument {unknown[0]!r}; see `llm-router setup-local --help`",
              file=sys.stderr)
        return 2
    import shutil
    import subprocess
    import time

    from llm_router import hardware, model_pull

    if "--ensure" in args:
        return run_ensure(fetch=_real_fetch, post=_real_post, peer_urls=lo.peer_urls(),
                          total_gb=(hardware.probe() or {}).get("total_gb"))

    if "--preload" in args:
        return run_preload(system=platform.system(), home=Path.home(), probe_fn=hardware.probe,
                           fetch=_real_fetch, post=_real_post, runner=subprocess.run, sleep=time.sleep,
                           peer_urls=lo.peer_urls())

    def _progress_stream(url: str, body: dict):
        last = -1
        for obj in model_pull.default_stream(url, body):
            done, total = obj.get("completed"), obj.get("total")
            if isinstance(done, int) and isinstance(total, int) and total:
                pct = done * 100 // total
                if pct != last and pct % 5 == 0:
                    print(f"  downloading {lo.active_model()}: {pct}%", flush=True)
                    last = pct
            yield obj

    print(f"\n{_bold('Local routing: setting up...')}")
    result = run_setup_local(
        yes="--yes" in args, stdin_tty=sys.stdin.isatty() and sys.stdout.isatty(),
        system=platform.system(), home=Path.home(), environ=dict(os.environ),
        probe_fn=hardware.probe, which=shutil.which, fetch=_real_fetch, post=_real_post,
        runner=subprocess.run, stream=_progress_stream, ask=input, sleep=time.sleep,
        peer_urls=lo.peer_urls(), python=sys.executable,
    )
    for a in result["actions"]:
        print(f"  {_green('✓')}  {a}")
    if not result["ok"]:
        print(f"\n  {_red('✗')}  {result['error']}\n")
        return 1
    print(f"\n{_green('✓')} {_bold('The local model is installed and loaded.')}")
    print("  Next: run `llm-router install --proxy-default` so Claude Code uses it, then restart Claude Code.")
    print("  If the proxy was already installed, that command writes the new arguments and tells you the")
    print(f"  one step to apply them: unload then load {shlex.quote(str(pd.service_target(platform.system(), Path.home())[0]))}.")
    print("  `llm-router doctor` shows whether local routing is live.\n")
    return 0


def uninstall_local_ollama(*, home: Path, system: str, runner, purge_models: bool = False) -> list[str]:
    """Stop and remove what ``setup-local`` installed: the service, its file, the sentinel, and the
    ``.env`` lines it wrote (only those exact lines). The downloaded model stays unless
    ``purge_models``. Nothing is done when there is no sentinel. ``runner`` is injected."""
    sentinel = lo.read_sentinel()
    if sentinel is None:
        return []
    actions: list[str] = []
    model = sentinel.get("model") or lp.effective_model() or lo.MODEL
    if purge_models:
        # `ollama rm` is a client call: it needs the server, so it runs before the service is stopped.
        try:
            res = runner([sentinel.get("ollama_bin") or "ollama", "rm", model], capture_output=True, text=True,
                         timeout=60, env={**os.environ, "OLLAMA_HOST": f"127.0.0.1:{lo.PORT}"})
            actions.append(f"Removed model {model}" if res.returncode == 0
                           else f"WARN could not remove model {model}: {(res.stderr or res.stdout or '').strip()}")
        except Exception as exc:  # noqa: BLE001
            actions.append(f"WARN could not remove model {model}: {exc}")
    # The preload job first: nothing should reload the model while the server goes away.
    for label, what in ((lo.PRELOAD_LABEL, "model preload job"), (lo.LABEL, "local Ollama service")):
        try:
            dest, _ = pd.service_target(system, home, label=label)
        except (RuntimeError, KeyError):
            continue
        ok, detail = pd.deactivate_service(system, dest, runner=runner, label=label)
        actions.append(f"Stopped the {what}{'' if ok else f' (best-effort: {detail})'}")
        if dest.exists():
            try:
                dest.unlink()
                actions.append(f"Removed {dest}")
            except OSError as exc:
                actions.append(f"WARN could not remove {dest}: {exc}")
    for line in lo.remove_env(sentinel.get("env_written") or {}):
        actions.append(f"Removed {line} from {paths.state_path('.env')}")
    lo.remove_sentinel()
    lp.remove_profile()
    actions.append("Removed local-routing state sentinel and profile")
    if not purge_models:
        actions.append(f"Kept the downloaded model {model} (`llm-router uninstall --purge-models` removes it)")
    return actions
