# SPDX-License-Identifier: MIT
"""The dedicated local-model Ollama that ``llm-router setup-local`` installs.

One model, chosen for this machine by ``local_profile.resolve`` (``qwen3.6:35b-a3b-coding`` on a
48 GiB Mac), one server (127.0.0.1:11435), one resident runner that never expires. This is the shape the owner's live setup runs by hand
(no supervisor, so a reboot silently turned local routing off). This module holds
everything that is a fact about that shape and nothing that touches the machine:
every probe takes an injected ``fetch`` / ``post`` so a test never opens a socket.

What window the proxy asks Ollama for (the question this module must answer, not guess):

* ``proxy/server.py`` ``ProxyConfig.__post_init__`` leaves ``num_ctx`` None when no
  ``--num-ctx`` is given and then calls ``local_models.num_ctx(model)``.
* ``local_models.num_ctx`` returns ``raised_window()`` for the shared model. On macOS arm64 that is the
  window of ``local_profile.effective()`` (the machine's profile file); elsewhere it is
  ``LLM_ROUTER_WINDOW_STEP`` (>= 32768, with ``LLM_ROUTER_LOCAL_MODEL`` set), else the table value.

So the window is not a property of the model, it is a property of the profile. ``setup-local`` writes the
profile and the env keys (``env_wanted``), and the preload sends the same window;
``tests/test_local_ollama.py`` pins that the two agree through ``local_models.num_ctx`` itself.
A preload at another window would load a second runner.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path

from llm_router import failopen, local_profile, paths, proxy_default as pd, state_files

PORT = 11435
URL = f"http://127.0.0.1:{PORT}"
# Import-compatibility names, derived from the largest profile. They are NOT the source of truth on a
# Mac: that is ``local_profile.effective()`` / ``local_profile.resolve()``. Elsewhere (Linux) they are
# today's single configuration: the largest profile, needing its minimum RAM.
MODEL = local_profile.PROFILES[0]["model"]
WINDOW = local_profile.PROFILES[0]["window"]
#: Non-Apple platforms keep the single configuration they had before 16.2.0, with its 48 GiB gate (owner decision
#: 2026-11-28); the 45.0 GiB derived from the measured peak applies only to the macOS arm64 profile path.
MIN_RAM_GB = 48
GPU_MEMORY_FRACTION = local_profile.GPU_MEMORY_FRACTION
LABEL = pd.LOCAL_OLLAMA_LABEL
SYSTEMD_UNIT = "llm_router-local-ollama"
PRELOAD_LABEL = pd.LOCAL_PRELOAD_LABEL
_SENTINEL_NAME = "local_ollama.json"

def env_keys(model: str = MODEL, window: int = WINDOW) -> dict[str, str]:
    """What ``setup-local`` persists to the state ``.env`` (explicit-set-wins, recorded, removed on uninstall)."""
    return {
        "LLM_ROUTER_LOCAL_MODEL_URL": URL,
        "LLM_ROUTER_LOCAL_MODEL": model,
        "LLM_ROUTER_WINDOW_STEP": str(window),
        # The proxy's runner repair reads the server pid from this launchd job (proxy/runner_recover.py).
        "LLM_ROUTER_RUNNER_LAUNCHD_LABEL": LABEL,
    }


#: The largest profile's keys, kept for import compatibility.
ENV_KEYS = env_keys()


def env_wanted(home: Path, model: str = MODEL, window: int = WINDOW) -> dict[str, str]:
    """``env_keys`` plus the runner log path, which depends on the home the service plist logs to."""
    return {**env_keys(model, window), "LLM_ROUTER_RUNNER_LOG": f"{home}/.llm-router/logs/local-ollama.err.log"}

Fetch = Callable[[str], "dict | None"]
Post = Callable[[str, dict], "dict | None"]


# ── sentinel ────────────────────────────────────────────────────────────────

def sentinel_path() -> Path:
    return paths.state_path(_SENTINEL_NAME)


def read_sentinel() -> dict | None:
    try:
        data = json.loads(sentinel_path().read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_sentinel(*, system: str, ollama_bin: str, env_written: dict[str, str],
                   preload_label: str | None = None, model: str = MODEL, window: int = WINDOW) -> None:
    """``env_written`` is MERGED over the previous sentinel's: a re-run that finds its keys already set
    writes nothing, and must not make uninstall forget the lines an earlier run added."""
    prior = (read_sentinel() or {}).get("env_written")
    env_written = {**(prior if isinstance(prior, dict) else {}), **env_written}
    p = sentinel_path()
    with state_files.open_private(p, "w") as fh:
        fh.write(json.dumps({
            "enabled": True, "model": model, "port": PORT, "window": window, "label": LABEL,
            "system": system, "ollama_bin": ollama_bin, "preload_label": preload_label,
            "env_written": env_written,  # exactly the lines this command added, nothing else
            "installed_at": time.time(),
        }, indent=2) + "\n")


def remove_sentinel() -> None:
    try:
        sentinel_path().unlink(missing_ok=True)
    except OSError as exc:
        failopen.record("SETUP-LOCAL-SENTINEL-REMOVE", exc)


# ── gates ───────────────────────────────────────────────────────────────────

def apple_hw(hw: dict | None, system: str | None = None) -> dict:
    """``hw`` with ``gpu`` filled for a caller that only probed RAM: on Darwin an unlabelled probe is
    Apple silicon (an Intel Mac's real probe says ``gpu: none`` and stays that way)."""
    out = dict(hw or {})
    if out.get("gpu") is None and system == "Darwin":
        out["gpu"] = "apple_unified"
    return out


def choose(hw: dict | None) -> tuple[dict | None, str | None]:
    """``(profile, refusal)`` for this machine. Apple silicon: the resolver's profile, or "cloud only"
    below the smallest tier. Elsewhere: today's single configuration (the largest profile at its
    minimum RAM). Unknown RAM is a refusal: the favourable answer must not be the default for a probe
    that failed."""
    hw = hw or {}
    total = hw.get("total_gb")
    first, last = local_profile.PROFILES[0], local_profile.smallest()
    if not isinstance(total, (int, float)):
        return None, ("could not read this machine's RAM; local routing needs it to pick a model, "
                      "so nothing was changed")
    if local_profile.gpu_budget_gib(hw) is not None:
        p = local_profile.resolve(hw)
        if p is None:
            return None, (f"cloud only on this machine: {total:.0f} GiB RAM (needs "
                          f"{local_profile.min_ram_gib(last):.1f} GiB for {last['model']} @ {last['window']}). "
                          "Nothing was changed. Claude routing keeps working: `llm-router install --proxy-default`")
        return p, None
    need = float(MIN_RAM_GB)
    if total < need:
        return None, (f"this machine has {total:.0f} GiB of RAM; local routing needs {need:.0f} GiB or more "
                      f"({first['model']} holds {first['peak_gib']} GiB at a {first['window']}-token window). "
                      "Nothing was changed. Claude routing keeps working: `llm-router install --proxy-default`")
    return first, None


def ram_gate(total_gb: float | None, hw: dict | None = None) -> str | None:
    """None when this machine may run a local model, else the refusal (see :func:`choose`).
    Without ``hw`` only the RAM is known, which is the non-Apple rule."""
    return choose({**(hw or {}), "total_gb": total_gb})[1]


def peer_conflict(peer_urls: list[str], fetch: Fetch, total_gb: float | None,
                  *, own_resident: bool = False, model: str = MODEL, peak_gib: float | None = None) -> str | None:
    """Would our runner next to another Ollama's resident models overrun GPU memory? Reads
    ``/api/ps`` of each peer only. Same rule as ``scripts/release/quality_gate.py``
    ``_peer_memory_conflict`` (#992): resident bytes plus ours over 75% of RAM -> refuse.
    ``own_resident``: our model already sits on our server, so loading adds nothing. GiB throughout."""
    if own_resident or not total_gb:
        return None
    if peak_gib is None:
        peak_gib = (local_profile.lookup(model) or local_profile.PROFILES[0])["peak_gib"]
    held: list[str] = []
    peer_gb = 0.0
    for url in peer_urls:
        ps = fetch(f"{url.rstrip('/')}/api/ps") or {}
        for m in ps.get("models", []) or []:
            size = float(m.get("size") or 0) / local_profile._GIB  # noqa: SLF001 - GiB, like every other number here
            peer_gb += size
            held.append(f"{m.get('model') or m.get('name')} on {url} ({size:.1f} GiB)")
    if not peer_gb:
        return None
    need = peer_gb + peak_gib
    if need <= GPU_MEMORY_FRACTION * total_gb:
        return None
    return (f"loading {model} ({peak_gib} GiB at its peak) next to {', '.join(held)} needs {need:.1f} GiB, "
            f"over {GPU_MEMORY_FRACTION:.0%} of {total_gb:.1f} GiB RAM; that overruns GPU memory "
            "(Metal OutOfMemory) and can wedge the other server. Free it first: "
            "`OLLAMA_HOST=<peer> ollama stop <model>`. Nothing was changed.")


def peer_urls() -> list[str]:
    """Other Ollama servers whose resident models share the GPU: the default server plus the
    comma-separated ``QUALITY_GATE_PEER_OLLAMA_URLS`` (same list as scripts/release/quality_gate.py)."""
    import os

    from llm_router.toolkit.adapters.ollama import get_ollama_url

    out: list[str] = []
    for u in [get_ollama_url(), *os.environ.get("QUALITY_GATE_PEER_OLLAMA_URLS", "").split(",")]:
        u = u.strip().rstrip("/")
        if u and u != URL and u not in out:
            out.append(u)
    return out


# ── probes (GET only) and preload ────────────────────────────────────────────

def is_ready(fetch: Fetch, url: str = URL) -> bool:
    return fetch(f"{url}/api/version") is not None


def is_resident(fetch: Fetch, url: str = URL, model: str | None = None) -> bool:
    model = model or active_model()
    ps = fetch(f"{url}/api/ps") or {}
    return any((m.get("model") or m.get("name")) == model for m in ps.get("models", []) or [])


def active_model() -> str:
    """The model this machine runs: the profile's, else the sentinel's, else the largest profile's.
    ``""`` on a cloud-only machine: there is no model, and no default is substituted."""
    eff = local_profile.effective()
    if eff is local_profile.CLOUD_ONLY:
        return ""
    if eff:
        return eff[0]
    return (read_sentinel() or {}).get("model") or MODEL


def active_window() -> int:
    """``0`` on a cloud-only machine."""
    eff = local_profile.effective()
    if eff is local_profile.CLOUD_ONLY:
        return 0
    if eff:
        return eff[1]
    w = (read_sentinel() or {}).get("window")
    return w if isinstance(w, int) else WINDOW


def preload(post: Post, url: str = URL, model: str | None = None, window: int | None = None) -> bool:
    """Load the model at the profile's window and pin it (``keep_alive`` -1). True when Ollama answered."""
    model, window = model or active_model(), window or active_window()
    if not model or not window:       # cloud only: refuse, never load a default
        return False
    body = {"model": model, "prompt": "", "stream": False, "keep_alive": -1,
            "options": {"num_ctx": window}}
    return post(f"{url}/api/generate", body) is not None


def wait_ready(fetch: Fetch, sleep: Callable[[float], None], *, retries: int = 30,
               interval_s: float = 1.0) -> bool:
    for _ in range(max(1, retries)):
        if is_ready(fetch):
            return True
        sleep(interval_s)
    return False


# ── is OUR service running (not merely something answering on the port)? ─────

_PID_RE = re.compile(r"^\s*pid = (\d+)\s*$", re.M)


def job_pid(runner, system: str, label: str = LABEL, unit: str = SYSTEMD_UNIT) -> int | None:
    """Pid of the supervised server, or None when the job is absent or has no running process.
    macOS: ``launchctl print gui/<uid>/<label>`` ("pid = N" is absent while a KeepAlive job is crash-looping
    or throttled). Linux: ``systemctl --user show -p MainPID`` (0 = not running). ``runner`` is injected."""
    cmd = (f"launchctl print gui/$(id -u)/{label}" if system == "Darwin"
           else f"systemctl --user show -p MainPID --value {unit}")
    try:
        res = runner(cmd, shell=True, capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001 - "cannot tell" is "not running"
        return None
    if res.returncode != 0:
        return None
    out = res.stdout or ""
    m = _PID_RE.search(out) if system == "Darwin" else re.match(r"\s*(\d+)\s*$", out)
    pid = int(m.group(1)) if m else 0
    return pid if pid > 1 else None


PROBE_FAILED = "cannot verify who listens on"


def port_listeners(runner, port: int = PORT) -> set[int] | None:
    """Pids LISTENing on the port (``lsof -nP -iTCP:<port> -sTCP:LISTEN -Fp``), an empty set when nothing
    listens, or None when the probe failed (lsof missing, timed out, or a non-zero exit that is not lsof's
    plain "nothing found": exit 1 with empty stdout and stderr). Output of a failed probe is never parsed,
    so a partial "p<pid>" line cannot authorize anything. ``runner`` is injected."""
    try:
        res = runner(f"lsof -nP -iTCP:{port} -sTCP:LISTEN -Fp", shell=True, capture_output=True, text=True,
                     timeout=15)
    except Exception:  # noqa: BLE001 - missing lsof / timeout: unknown, not "nobody"
        return None
    out, err = res.stdout or "", res.stderr or ""
    if res.returncode == 1 and not out.strip() and not err.strip():
        return set()
    if res.returncode != 0:
        return None
    return {int(m) for m in re.findall(r"^p(\d+)$", out, re.M)}


def owner_problem(runner, system: str) -> str | None:
    """None when the supervised job's pid is exactly the one pid listening on our port; else why not.
    A pid in `launchctl print` alone is not enough: a crash-looping KeepAlive job shows a transient pid
    while a foreign server holds the port. A failed listener probe is a problem too (fail closed), and its
    message starts with PROBE_FAILED so callers do not report it as a foreign server."""
    pid = job_pid(runner, system)
    if pid is None:
        return f"the {LABEL} service has no running process"
    listeners = port_listeners(runner)
    if listeners is None:
        return f"{PROBE_FAILED} :{PORT} (`lsof -nP -iTCP:{PORT} -sTCP:LISTEN` failed or is missing)"
    if listeners != {pid}:
        seen = ", ".join(str(p) for p in sorted(listeners)) or "none"
        return f"the {LABEL} service (pid {pid}) is not the listener on :{PORT} (listening pid: {seen})"
    return None


# ── service files ────────────────────────────────────────────────────────────

def render_ollama_plist(ollama_bin: str, home: Path, window: int = WINDOW) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{ollama_bin}</string>
        <string>serve</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>OLLAMA_HOST</key><string>127.0.0.1:{PORT}</string>
        <key>OLLAMA_KEEP_ALIVE</key><string>-1</string>
        <key>OLLAMA_MAX_LOADED_MODELS</key><string>1</string>
        <key>OLLAMA_NUM_PARALLEL</key><string>1</string>
        <key>OLLAMA_CONTEXT_LENGTH</key><string>{window}</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>{home}/.llm-router/logs/local-ollama.out.log</string>
    <key>StandardErrorPath</key><string>{home}/.llm-router/logs/local-ollama.err.log</string>
</dict>
</plist>
"""


def render_systemd_unit(ollama_bin: str, window: int = WINDOW) -> str:
    return f"""[Unit]
Description=LLM Router dedicated Ollama for the local model
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=OLLAMA_HOST=127.0.0.1:{PORT}
Environment=OLLAMA_KEEP_ALIVE=-1
Environment=OLLAMA_MAX_LOADED_MODELS=1
Environment=OLLAMA_NUM_PARALLEL=1
Environment=OLLAMA_CONTEXT_LENGTH={window}
ExecStart={ollama_bin} serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def install_service(ollama_bin: str, *, system: str, home: Path, window: int = WINDOW) -> tuple[Path, str]:
    """Write the service file; never starts it (the caller activates through an injected runner)."""
    dest, activate = pd.service_target(system, home, label=LABEL)
    content = (render_ollama_plist(ollama_bin, home, window) if system == "Darwin"
               else render_systemd_unit(ollama_bin, window))
    with state_files.open_private(dest, "w") as fh:
        fh.write(content)
    return dest, activate


def render_preload_plist(python: str, home: Path) -> str:
    """Runs once at login (RunAtLoad, no KeepAlive, no StartInterval): reload the model after a reboot."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{PRELOAD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python}</string>
        <string>-m</string>
        <string>llm_router.cli</string>
        <string>setup-local</string>
        <string>--preload</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><false/>
    <key>StandardOutPath</key><string>{home}/.llm-router/logs/local-ollama-preload.out.log</string>
    <key>StandardErrorPath</key><string>{home}/.llm-router/logs/local-ollama-preload.err.log</string>
</dict>
</plist>
"""


def render_preload_systemd_unit(python: str) -> str:
    return f"""[Unit]
Description=LLM Router: reload the local model after login
After=llm_router-local-ollama.service
Wants=llm_router-local-ollama.service

[Service]
Type=oneshot
ExecStart={python} -m llm_router.cli setup-local --preload

[Install]
WantedBy=default.target
"""


def install_preload_service(python: str, *, system: str, home: Path) -> Path:
    """Write the preload job's file. It is NOT started here: it runs at the next login (and
    ``setup-local`` itself has just loaded the model)."""
    dest, _ = pd.service_target(system, home, label=PRELOAD_LABEL)
    with state_files.open_private(dest, "w") as fh:
        fh.write(render_preload_plist(python, home) if system == "Darwin" else render_preload_systemd_unit(python))
    return dest


# ── what the proxy plist gets once this is set up ────────────────────────────

def proxy_args(home: Path) -> list[str]:
    """The local-agent arguments of ``com.llm_router.proxy`` (owner's proven shape), or ``[]`` when
    ``setup-local`` has not run (the sentinel is the only switch). ``--tiers conversation`` stays the
    proxy's own ``--tiers``; ``--local-with-tiers`` needs it."""
    sentinel = read_sentinel()
    if sentinel is None or local_profile.effective() is local_profile.CLOUD_ONLY:
        return []
    model = active_model()
    policy = home / ".llm-router" / "claude_tiers.yaml"
    # The owner's live file is a hand-edited override; a fresh machine has none and the proxy then
    # uses its bundled policy, so name the file only when it exists (a missing named file is a start failure).
    pol = ["--tier-policy", str(policy)] if policy.is_file() else []
    return [
        "--serve", "local-agent", "--local-with-tiers", *pol,
        "--model", f"ollama/{model}", "--ollama-url", URL,
        "--trim", "none", "--keep-alive", "-1",
    ]


# ── state .env (explicit-set-wins; records what it wrote) ───────────────────

def _env_keys_present(env_path: Path) -> set[str]:
    present: set[str] = set()
    try:
        text = env_path.read_text()
    except OSError:
        return present
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export"):].lstrip()
        if line and not line.startswith("#") and "=" in line:
            present.add(line.partition("=")[0].strip())
    return present


def write_env(environ: dict[str, str], home: Path | None = None, *, model: str = MODEL,
              window: int = WINDOW) -> tuple[dict[str, str], list[str]]:
    """Append each of ``env_wanted(home)`` to the state ``.env`` unless it is already set in ``environ`` or the
    file (an explicit value, whatever it is, is never overridden). Returns ``(written, kept)``."""
    env_path = paths.state_path(".env")
    present = _env_keys_present(env_path)
    written: dict[str, str] = {}
    kept: list[str] = []
    for key, value in env_wanted(home or Path.home(), model, window).items():
        if key in environ or key in present:
            kept.append(key)
        else:
            written[key] = value
    if written:
        prior = env_path.read_text() if env_path.exists() else ""
        lead = "" if not prior or prior.endswith("\n") else "\n"
        with state_files.open_private(env_path, "a") as fh:
            fh.write(lead + "".join(f"{k}={v}\n" for k, v in written.items()))
    return written, kept


def remove_env(written: dict[str, str]) -> list[str]:
    """Drop exactly the ``KEY=value`` lines ``write_env`` added (a line the user since changed stays)."""
    env_path = paths.state_path(".env")
    try:
        lines = env_path.read_text().splitlines(keepends=True)
    except OSError:
        return []
    drop = {f"{k}={v}" for k, v in written.items()}
    keep = [ln for ln in lines if ln.strip() not in drop]
    removed = [ln.strip() for ln in lines if ln.strip() in drop]
    if removed:
        with state_files.open_private(env_path, "w") as fh:
            fh.write("".join(keep))
    return removed


# ── doctor rows ──────────────────────────────────────────────────────────────

def routing_rows(*, total_gb: float | None, fetch: Fetch, port_up: Callable[[int], bool],
                 settings_base_url: str | None, environ: dict[str, str],
                 ledger_rows: list[dict], now: float, shim_port: int = pd.DEFAULT_PORT,
                 hw: dict | None = None, system: str | None = None) -> list[tuple[str, bool, str]]:
    """``(name, ok, detail)`` rows for ``llm-router doctor``. Pure: every input is passed in."""
    from llm_router.commands.proxy_default import routes_to_local_port
    from llm_router.proxy import cost_accounting

    recent = [r for r in ledger_rows
              if isinstance(r.get("ts"), (int, float)) and now - r["ts"] <= 86400
              and cost_accounting.served_by(r) == cost_accounting.SERVED_BY_LOCAL]
    model = active_model()
    resident = is_resident(fetch, model=model)
    hw = apple_hw({**(hw or {}), "total_gb": total_gb}, system or "Darwin")
    profile, _refusal = choose(hw) if total_gb is not None else (None, None)
    if local_profile.gpu_budget_gib(hw) is None:
        profile_name = ("automatic profile: Apple silicon only" if total_gb is not None
                        else "profile for this machine: RAM unknown")
    elif local_profile.is_cloud_only(hw):
        profile = None
        profile_name = "profile for this machine: cloud only on this machine"
    elif (kept := local_profile._stored()) is not None and local_profile.gpu_budget_gib(hw) is not None:  # noqa: SLF001
        # The RETAINED profile (what is in force), not what the policy table would pick today.
        profile = kept
        profile_name = f"profile for this machine: {kept['model']} @ {kept['window']} ({kept['status']})"
    elif profile is None:
        profile_name = "profile for this machine: cloud only"
    else:
        profile_name = f"profile for this machine: {profile['model']} @ {profile['window']} ({profile['status']})"
    mismatch = local_profile.doctor_problem(hw, environ) if local_profile.gpu_budget_gib(hw) is not None else None
    # A wrapper-script setup leaves settings.json without a base URL while Claude Code still reaches the
    # shim; any proxy ledger row in the last 24 h proves traffic arrives, whichever way it was pointed.
    traffic = [r for r in ledger_rows if isinstance(r.get("ts"), (int, float)) and 0 <= now - r["ts"] <= 86400]
    settings_loopback = routes_to_local_port(settings_base_url, [shim_port])
    if settings_loopback:
        reach_detail = f"settings.json points at {settings_base_url}"
    elif traffic:
        reach_detail = (f"{len(traffic)} proxy ledger row(s) in the last 24 h (evidence of proxy traffic, "
                        f"not proof it is Claude Code); settings.json: {settings_base_url or 'not set'}")
    else:
        reach_detail = f"settings.json: {settings_base_url or 'not set'}; no proxy ledger row in the last 24 h"
    mismatch_row = [("profile and env match this machine", False, mismatch)] if mismatch else []
    return [
        (profile_name, profile is not None, f"{total_gb:.0f} GiB" if total_gb is not None else "unknown"),
        *mismatch_row,

        (f"local Ollama answers on :{PORT}", is_ready(fetch), URL),
        (f"{model} resident", resident, "loaded" if resident else "not loaded"),
        (f"fail-open shim answers on :{shim_port}", bool(port_up(shim_port)), f"127.0.0.1:{shim_port}"),
        ("settings.json ANTHROPIC_BASE_URL is loopback, or the proxy saw traffic in 24 h",
         bool(settings_loopback or traffic), reach_detail),
        ("LLM_ROUTER_LOCAL_MODEL_URL set", bool(environ.get("LLM_ROUTER_LOCAL_MODEL_URL", "").strip()),
         environ.get("LLM_ROUTER_LOCAL_MODEL_URL", "").strip() or "not set"),
        ("a call was served locally in the last 24 h", bool(recent), f"{len(recent)} row(s)"),
    ]
