# SPDX-License-Identifier: MIT
"""One answer to "which local model, at which window, on THIS machine?".

Before 16.2.0 the model and the window were constants (``local_ollama.MODEL`` / ``WINDOW``) and two env
keys, and ``setup-local`` refused below 48 GB. A copied ``~/.llm-router`` therefore kept another
machine's model and window for good (``local_ollama.write_env`` never overrides a key already set).

This module holds:

* ``PROFILES``: the offered (model, window) pairs, largest first, with the measured peak. The numbers
  come from ``docs/measurements/local_profiles_20261202.md`` (one 48 GiB Mac; see its limits).
* ``gpu_budget_gib`` / ``resolve``: the fit rule ``peak * 1.15 <= 0.75 * RAM``, macOS arm64 only.
* the profile file ``~/.llm-router/local_profile.json`` and :func:`effective`, the one accessor every
  choke point reads (``local_models``, the shared-runner options, the proxy, ``setup-local``).

Rules of :func:`effective` (R2 of the plan, in order):

a. The stored fingerprint matches this machine: keep the profile. A change to ``PROFILES`` never
   replaces a profile on the same machine.
b. No profile file: adopt what runs today (``LLM_ROUTER_LOCAL_MODEL`` + ``LLM_ROUTER_WINDOW_STEP``, when
   both are set) as ``decided_by=adopted``. No replacement.
c. The fingerprint differs (copied home, new machine, RAM change): re-resolve, write, print one notice.
d. The hardware probe fails: keep what is there.

Env ``LLM_ROUTER_LOCAL_MODEL`` / ``LLM_ROUTER_WINDOW_STEP`` that disagree with the profile are ignored
(one notice) unless ``decided_by=user`` (``LLM_ROUTER_LOCAL_PROFILE=user`` makes the env the user's choice).
Outside macOS arm64 :func:`effective` is ``None`` and every caller keeps today's env-only behaviour.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from typing import Any

from llm_router import failopen, paths, state_files

_GIB = 1024**3
#: Metal's usual working-set cap (scripts/release/quality_gate.py GPU_MEMORY_FRACTION, #992).
GPU_MEMORY_FRACTION = 0.75
#: Headroom over the measured peak (R5: peak x 1.15 must fit the budget).
FIT_MARGIN = 1.15
MIN_WINDOW = 32768

_SRC = "docs/measurements/local_profiles_20261202.md"

#: Largest first. peak_gib is the measured peak with the prompt filled to about 69% of the window (2 requests);
#: download_gib is the model's size on disk. Source for every number: docs/measurements/local_profiles_20261202.md.
PROFILES: list[dict[str, Any]] = [
    {"model": "qwen3.6:35b-a3b-coding", "window": 131072, "peak_gib": 29.32, "download_gib": 21.98,
     "backend": "mlx", "status": "measured", "source": _SRC},
    {"model": "qwen3.5:latest", "window": 131072, "peak_gib": 5.94, "download_gib": 6.15,
     "backend": "llamacpp", "status": "estimated", "source": _SRC},
]

PROFILE_FILE = "local_profile.json"
ENV_MODEL = "LLM_ROUTER_LOCAL_MODEL"
ENV_WINDOW = "LLM_ROUTER_WINDOW_STEP"
ENV_PROFILE = "LLM_ROUTER_LOCAL_PROFILE"  # read below as a literal so tests/test_env_registry.py sees it


# ── hardware ────────────────────────────────────────────────────────────────

_HW_CACHE: dict[str, Any] | None = None


def _sysctl(name: str) -> str | None:
    try:
        out = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=2, check=True)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001 - a probe answers or does not
        return None


def gib_from_bytes(n: int) -> float:
    """Bytes to GiB, two decimals (51539607552 -> 48.0, equal to ``sysctl hw.memsize`` on that Mac)."""
    return round(n / _GIB, 2)


def _chip() -> str | None:
    return _sysctl("machdep.cpu.brand_string")


def probe_hw() -> dict[str, Any]:
    """``{total_gb, gpu, arch, os, chip, errors}`` of this machine. Never raises and starts NO process on the
    common path (``os.sysconf``, ``platform``): this runs in every hook, and ``sysctl`` costs a process each.
    ``chip`` is left None here; it is read (one ``sysctl``) only when a profile is written. Only a successful
    macOS probe is cached for the process. GiB, as in ``hardware.probe``."""
    global _HW_CACHE
    if _HW_CACHE is not None:
        return dict(_HW_CACHE)
    hw: dict[str, Any] = {"total_gb": None, "gpu": None, "arch": None, "os": None, "chip": None, "errors": []}
    try:
        hw["os"], hw["arch"] = platform.system(), platform.machine()
        if hw["os"] != "Darwin":
            hw["errors"].append("not macOS")
            return hw
        hw["total_gb"] = gib_from_bytes(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
        # An x86_64 Python on Apple silicon (Rosetta) says x86_64: only then ask the kernel.
        arm = hw["arch"] == "arm64" or (hw["arch"] == "x86_64" and _sysctl("hw.optional.arm64") == "1")
        hw["gpu"] = "apple_unified" if arm else "none"
    except Exception as exc:  # noqa: BLE001
        hw["errors"].append(f"{type(exc).__name__}: {exc}")
    if hw["os"] == "Darwin" and not hw["errors"]:
        _HW_CACHE = dict(hw)
    return hw


def gpu_budget_gib(hw: dict[str, Any] | None) -> float | None:
    """GiB the local model may use: 0.75 x RAM on macOS arm64 (unified memory), else None (no automatic
    profile on any other platform in 16.2.0)."""
    if not hw or hw.get("gpu") != "apple_unified":
        return None
    total = hw.get("total_gb")
    if not isinstance(total, (int, float)) or total <= 0:
        return None
    return GPU_MEMORY_FRACTION * float(total)


def fits(profile: dict[str, Any], budget_gib: float) -> bool:
    return profile["peak_gib"] * FIT_MARGIN <= budget_gib


def min_ram_gib(profile: dict[str, Any]) -> float:
    """RAM at which ``profile`` fits: 45.0 for the largest, 9.1 for the smallest."""
    return profile["peak_gib"] * FIT_MARGIN / GPU_MEMORY_FRACTION


def smallest() -> dict[str, Any]:
    return PROFILES[-1]


def resolve(hw: dict[str, Any] | None) -> dict[str, Any] | None:
    """The first profile (largest first) that fits this machine, or None ("cloud only on this machine")."""
    budget = gpu_budget_gib(hw)
    if budget is None:
        return None
    for p in PROFILES:
        if fits(p, budget):
            return p
    return None


def fingerprint(hw: dict[str, Any] | None) -> dict[str, Any]:
    hw = hw or {}
    total = hw.get("total_gb")
    return {"ram_gib": round(total) if isinstance(total, (int, float)) else None,
            "chip": hw.get("chip"), "os": hw.get("os"), "arch": hw.get("arch")}


def _same_machine(a: dict[str, Any] | None, b: dict[str, Any]) -> bool:
    if not isinstance(a, dict):
        return False
    if a.get("ram_gib") != b.get("ram_gib"):
        return False
    # os / arch / chip count only when both sides know them (a RAM-only probe names none).
    return all(not (a.get(k) and b.get(k) and a[k] != b[k]) for k in ("os", "arch", "chip"))


def lookup(model: str | None, window: int | None = None) -> dict[str, Any] | None:
    """The table row for ``model`` (and ``window`` when given), or None."""
    for p in PROFILES:
        if p["model"] == model and (window is None or p["window"] == window):
            return p
    return None


# ── the profile file ────────────────────────────────────────────────────────

def profile_path():
    return paths.state_path(PROFILE_FILE)


def read_profile() -> dict[str, Any] | None:
    try:
        data = json.loads(profile_path().read_text())
    except (OSError, ValueError):
        return None
    if (isinstance(data, dict) and isinstance(data.get("model"), str) and data["model"]
            and isinstance(data.get("window"), int) and isinstance(data.get("fingerprint"), dict)):
        return data
    return None


def remove_profile() -> None:
    try:
        profile_path().unlink(missing_ok=True)
    except OSError as exc:
        failopen.record("LOCAL-PROFILE-REMOVE", exc)


class _Lock:
    """Interprocess lock: ``flock`` on a sibling ``local_profile.json.lock``. Best effort: where it cannot be taken
    (no fcntl, unwritable dir) the block still runs, and the atomic replace keeps readers safe."""

    #: Seconds to wait for another process's lock before deciding in memory only (never an unbounded wait).
    TIMEOUT_S = 2.0

    def __enter__(self):
        self.fh = None
        self.held = True       # False only when the lock exists but could not be taken in time: then no write
        try:
            import fcntl

            lp = profile_path().with_name(PROFILE_FILE + ".lock")
            self.fh = state_files.open_private(lp, "a")
            deadline = time.monotonic() + self.TIMEOUT_S
            while True:
                try:
                    fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.held = False
                        failopen.record("LOCAL-PROFILE-LOCK", TimeoutError("profile lock busy"), detail="timeout")
                        break
                    time.sleep(0.02)
        except Exception as exc:  # noqa: BLE001 - never raise into a caller
            failopen.record("LOCAL-PROFILE-LOCK", exc)
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                self.fh.close()      # closing releases the flock
            except OSError as exc:
                failopen.record("LOCAL-PROFILE-LOCK", exc)


#: The last record this process decided but could not persist (a write failure must not break callers).
_MEM: dict[str, Any] | None = None


def _stored() -> dict[str, Any] | None:
    disk = read_profile()
    if _MEM is not None:
        at = disk.get("decided_at") if disk is not None else None
        if not isinstance(at, (int, float)) or at < _MEM["decided_at"]:   # absent: older than anything we decided
            return _MEM
    return disk


def _persist(rec: dict[str, Any]) -> None:
    """Atomic publish (temp file + ``os.replace``). On failure: failopen record, keep ``rec`` in memory."""
    global _MEM
    p = profile_path()
    tmp = p.with_name(f"{PROFILE_FILE}.{os.getpid()}.tmp")
    try:
        with state_files.open_private(tmp, "w") as fh:
            fh.write(json.dumps(rec, indent=2) + "\n")
        os.replace(tmp, p)
        _MEM = None
    except Exception as exc:  # noqa: BLE001
        _MEM = rec
        failopen.record("LOCAL-PROFILE-WRITE", exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc2:
            failopen.record("LOCAL-PROFILE-WRITE", exc2)


def write_profile(model: str, window: int, status: str, source: str, fp: dict[str, Any],
                  decided_by: str) -> dict[str, Any]:
    rec = {"model": model, "window": window, "status": status, "source": source, "fingerprint": fp,
           "decided_by": decided_by, "decided_at": time.time()}
    global _MEM
    with _Lock() as lk:
        if lk.held:
            _persist(rec)
        else:
            _MEM = rec          # lock busy: decide in memory, do not write over the holder's record
    return rec


def _with_chip(fp: dict[str, Any]) -> dict[str, Any]:
    return fp if fp.get("chip") else {**fp, "chip": _chip()}


def _publish(rec_args: tuple, still_needed) -> dict[str, Any]:
    """Under the lock, re-read the file: when another process already decided (``still_needed(stored)`` False),
    take its record; otherwise write ours. read, decide and write are serialized."""
    model, window, status, source, fp, decided_by = rec_args
    fp = _with_chip(fp)
    global _MEM
    with _Lock() as lk:
        cur = _stored()
        if cur is not None and not still_needed(cur):
            return cur
        rec = {"model": model, "window": window, "status": status, "source": source, "fingerprint": fp,
               "decided_by": decided_by, "decided_at": time.time()}
        if lk.held:
            _persist(rec)
        else:
            _MEM = rec
        return rec


def write_resolved(hw: dict[str, Any], profile: dict[str, Any], decided_by: str = "resolver") -> dict[str, Any]:
    return write_profile(profile["model"], profile["window"], profile["status"], profile["source"],
                         fingerprint(hw), decided_by)


# ── effective() ─────────────────────────────────────────────────────────────

_NOTICED: set[str] = set()


def _notice(key: str, text: str) -> None:
    """One stderr line per distinct ``key`` per process."""
    if key in _NOTICED:
        return
    _NOTICED.add(key)
    try:
        sys.stderr.write(f"llm-router: {text}\n")
    except Exception:  # noqa: BLE001 - a closed stderr must not break routing
        pass


def _env_pair(environ) -> tuple[str, int | None]:
    model = (environ.get(ENV_MODEL) or "").strip()
    raw = (environ.get(ENV_WINDOW) or "").strip()
    try:
        window = int(raw) if raw else None
    except ValueError:
        window = None
    if window is not None and window < MIN_WINDOW:
        window = None
    return model, window


def _status_for(model: str, window: int) -> tuple[str, str]:
    row = lookup(model, window)
    return (row["status"], row["source"]) if row else ("adopted", "environment")


class _CloudOnly:
    """Authoritative result of :func:`effective`: this machine fits no local profile. Consumers must NOT fall
    back to the env values (that restored an oversized model on a copied home); there is no local model."""

    def __repr__(self) -> str:
        return "CLOUD_ONLY"

    def __bool__(self) -> bool:
        return False


CLOUD_ONLY = _CloudOnly()


def effective(hw: dict[str, Any] | None = None, environ=None):
    """``(model, window, profile)`` for this machine; ``None`` when no automatic profile applies (not macOS
    arm64, hardware unreadable with no stored profile, or nothing configured: callers keep today's env-only
    behaviour); or :data:`CLOUD_ONLY` (falsy) when the profile says this machine has no local model. ``hw`` and
    ``environ`` are injectable for tests. Writes the profile file (atomically, under a lock) only to adopt (b)
    or re-resolve (c); a failed write never raises and the decision is kept in memory."""
    environ = os.environ if environ is None else environ
    hw = probe_hw() if hw is None else hw
    stored = _stored()
    budget = gpu_budget_gib(hw)
    if budget is None:
        # (d) unreadable hardware on a Mac with a stored profile keeps it; any other platform: today's behaviour.
        if stored is not None and hw.get("os") in (None, "Darwin") and not isinstance(hw.get("total_gb"), (int, float)):
            return stored["model"], stored["window"], stored
        return None
    fp = fingerprint(hw)
    env_model, env_window = _env_pair(environ)
    env_ok = bool(env_model) and env_window is not None
    user_env = (environ.get("LLM_ROUTER_LOCAL_PROFILE") or "").strip().lower() == "user"

    if user_env and env_ok:
        if not (stored and stored.get("decided_by") == "user" and stored["model"] == env_model
                and stored["window"] == env_window and _same_machine(stored.get("fingerprint"), fp)):
            st, src = _status_for(env_model, env_window)
            stored = _publish((env_model, env_window, st, src, fp, "user"),
                              lambda c: not (c.get("decided_by") == "user" and c["model"] == env_model
                                             and c["window"] == env_window))
        return stored["model"], stored["window"], stored

    if stored is None:
        if not env_ok:
            return None
        st, src = _status_for(env_model, env_window)
        stored = _publish((env_model, env_window, st, src, fp, "adopted"), lambda c: False)
        return stored["model"], stored["window"], stored

    if not _same_machine(stored.get("fingerprint"), fp) and stored.get("decided_by") != "user":
        new = resolve(hw)
        old = f"{stored['model']} @ {stored['window']}"
        if new is None:
            _notice(f"cloud:{fp['ram_gib']}", f"this machine ({fp['ram_gib']} GiB) is different from the one the local "
                    f"profile was made for ({old}); no local profile fits: cloud only")
            return CLOUD_ONLY
        stored = _publish((new["model"], new["window"], new["status"], new["source"], fp, "resolver"),
                          lambda c: not _same_machine(c.get("fingerprint"), fp))
        _notice(f"re:{old}->{new['model']}", f"local profile re-resolved for this machine ({fp['ram_gib']} GiB): "
                f"{old} -> {new['model']} @ {new['window']} ({new['status']}); run `llm-router setup-local --yes` "
                "if the local Ollama service still runs the old window; to keep your own model and window set "
                f"{ENV_PROFILE}=user")

    if stored.get("decided_by") == "user" and env_ok:
        return env_model, env_window, stored
    if env_ok and (env_model != stored["model"] or env_window != stored["window"]):
        _notice(f"env:{env_model}@{env_window}", f"{ENV_MODEL}={env_model} / {ENV_WINDOW}={env_window} disagree "
                f"with this machine's profile ({stored['model']} @ {stored['window']}) and are ignored; set "
                f"{ENV_PROFILE}=user to use them")
    return stored["model"], stored["window"], stored


def local_model_name(environ=None) -> str | None:
    """The one local model this machine may use: the profile's (profile wins over env unless ``decided_by=user``),
    None for cloud only, else the env value (platforms with no profile)."""
    e = effective(environ=environ)
    if e is CLOUD_ONLY:
        return None
    if e is not None:
        return e[0]
    environ = os.environ if environ is None else environ
    return (environ.get("LLM_ROUTER_LOCAL_MODEL") or "").strip() or None


def reconcile_model(model: str) -> str:
    """``model`` (bare tag) replaced by the profile's only when it came from the MANAGED copy: the value of
    ``LLM_ROUTER_LOCAL_MODEL`` or the model ``setup-local`` recorded in its sentinel (what ``proxy_args()`` writes
    into the plist). A model the user typed (any other name, even one in the table) is kept; when the source
    cannot be told, the model is kept and preflight / the memory guard decide."""
    e = effective()
    if not e or model == e[0] or e[2].get("decided_by") == "user":
        return model
    managed = {(os.environ.get("LLM_ROUTER_LOCAL_MODEL") or "").strip()}
    try:
        managed.add(str((json.loads(paths.state_path("local_ollama.json").read_text()) or {}).get("model") or ""))
    except (OSError, ValueError, AttributeError):
        pass
    managed.discard("")
    return e[0] if model in managed else model

def is_cloud_only(hw: dict[str, Any] | None = None) -> bool:
    """Read-only: this machine fits no profile and the user has not chosen one (what doctor shows)."""
    hw = probe_hw() if hw is None else hw
    stored = _stored()
    return (gpu_budget_gib(hw) is not None and resolve(hw) is None
            and not (stored and stored.get("decided_by") == "user"))


def effective_model(**kw) -> str | None:
    e = effective(**kw)
    return e[0] if e else None


def effective_window(**kw) -> int | None:
    e = effective(**kw)
    return e[1] if e else None


def doctor_problem(hw: dict[str, Any] | None = None, environ=None) -> str | None:
    """Why the profile file or the env disagrees with this machine (doctor's red row), or None."""
    environ = os.environ if environ is None else environ
    hw = probe_hw() if hw is None else hw
    stored = _stored()
    if stored is None or gpu_budget_gib(hw) is None:
        return None
    if not _same_machine(stored.get("fingerprint"), fingerprint(hw)):
        return (f"profile {stored['model']} @ {stored['window']} was made for another machine "
                f"({stored['fingerprint'].get('ram_gib')} GiB, this one {fingerprint(hw)['ram_gib']} GiB): "
                "run `llm-router setup-local --yes`")
    em, ew = _env_pair(environ)
    if stored.get("decided_by") != "user" and em and ew is not None and (em != stored["model"] or ew != stored["window"]):
        return (f"env says {em} @ {ew} but the profile says {stored['model']} @ {stored['window']} "
                f"(the env is ignored; run `llm-router setup-local --yes` or set {ENV_PROFILE}=user)")
    return None


def describe(hw: dict[str, Any] | None) -> str:
    """The doctor / install wording for this machine."""
    if gpu_budget_gib(hw) is None:
        return "automatic profile: Apple silicon only"
    p = resolve(hw)
    if p is None:
        return "cloud only"
    return f"{p['model']} @ {p['window']} ({p['status']})"
