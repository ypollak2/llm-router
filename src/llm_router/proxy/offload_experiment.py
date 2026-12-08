"""Per-task offload experiment switch (a pre-registered measurement; docs/proxy.md "Offload experiment switch").

``<state dir>/offload_experiment.json`` holds ``{"id","seed","off_permille","start_ts","end_ts"}``. It is read per
request through an mtime+size cache (the pattern of ``session_kind.overrides``), so an edit needs no restart.
FAIL-OPEN, unlike the overrides file: a missing, unreadable or invalid file, ``off_permille`` outside 0..600, a span
over 60 days, or a clock outside ``[start_ts, end_ts)`` means NO experiment: every request takes the production path.

Unit = task = (session_id, task_id). ``bucket = int(sha256(f"{seed}|{session_id}|{task_id}")[:8], 16) % 10000``;
the arm is ``off`` iff ``bucket < off_permille * 10``. A sub-agent conversation keeps the arm of its first request
(in-process map, bounded); a request whose conversation is not in the map is hashed from its current task and
flagged ``exp_arm_src = "rehash"``. Only a sub-agent request of an ``off`` task is routed (to Claude, reason
``exp_off``, via the veto path: no pin). Main-thread requests are labelled, never re-routed.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from llm_router import paths

FILENAME = "offload_experiment.json"
MAX_OFF_PERMILLE = 600
MAX_SPAN_S = 60 * 86400
MAX_CONVS = 10_000
ARM_ON, ARM_OFF = "on", "off"
SRC_FIRST, SRC_REHASH = "first", "rehash"
FIELDS = ("exp_id", "exp_arm", "exp_bucket", "exp_sha", "exp_arm_src")


@dataclass(frozen=True)
class Experiment:
    id: str
    seed: str
    off_permille: int
    start_ts: float
    end_ts: float
    sha: str  # first 12 hex of the sha256 of the file bytes


_CACHE: dict[str, tuple[tuple[int, int], Experiment | None]] = {}
_CONVS: OrderedDict[str, tuple[str, int, str]] = OrderedDict()
_LOCK = threading.Lock()


def path():
    return paths.state_path(FILENAME)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _parse(raw: bytes) -> Experiment | None:
    try:
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict):
            return None
        eid, seed, pm, s, e = d["id"], d["seed"], d["off_permille"], d["start_ts"], d["end_ts"]
    except Exception:  # noqa: BLE001 - fail open: a broken file is "no experiment"
        return None
    if not (isinstance(eid, str) and eid and isinstance(seed, str) and seed):
        return None
    if not (isinstance(pm, int) and not isinstance(pm, bool) and 0 <= pm <= MAX_OFF_PERMILLE):
        return None
    if not (_num(s) and _num(e)) or not 0 < e - s <= MAX_SPAN_S:
        return None
    return Experiment(eid, seed, pm, float(s), float(e), hashlib.sha256(raw).hexdigest()[:12])


def load() -> Experiment | None:
    """The parsed file (window not checked), or None. One ``stat`` per call; re-read only when mtime/size change."""
    p = path()
    key = str(p)
    try:
        st = p.stat()
    except OSError:
        _CACHE.pop(key, None)
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        exp = _parse(p.read_bytes())
    except OSError:
        exp = None
    _CACHE[key] = (stamp, exp)
    return exp


def active(now: float | None = None) -> Experiment | None:
    exp = load()
    t = time.time() if now is None else now
    return exp if exp is not None and exp.start_ts <= t < exp.end_ts else None


def bucket_of(seed: str, session_id: str, task_id: str) -> int:
    return int(hashlib.sha256(f"{seed}|{session_id}|{task_id}".encode()).hexdigest()[:8], 16) % 10000


def arm_of(bucket: int, off_permille: int) -> str:
    return ARM_OFF if bucket < off_permille * 10 else ARM_ON


def is_sub(row: dict, body: dict) -> bool:
    """Sub-agent request: the row's thread evidence says not-main, or the body carries sub-agent markers."""
    if row.get("is_main_thread") is False:
        return True
    try:
        from llm_router.proxy.steps import is_subagent_request
        return bool(is_subagent_request(body))
    except Exception:  # noqa: BLE001
        return False


def _eligible(row: dict) -> bool:
    from llm_router import session_kind
    sid, tid = row.get("session_id"), row.get("task_id")
    if not (isinstance(sid, str) and sid and isinstance(tid, str) and tid):
        return False
    if row.get("session_kind") != session_kind.KIND_ORGANIC:
        return False
    try:
        if session_kind.overrides_problem() == "unreadable" or sid in session_kind.overrides():
            return False  # listed in the overrides file under any kind, or the file cannot say
    except Exception:  # noqa: BLE001
        return False
    return True


def stamp(row: dict, body: dict, now: float | None = None) -> None:
    """Add the five ``exp_*`` fields to ``row`` when it belongs to an eligible organic session in-window. Never raises."""
    try:
        exp = active(now)
        if exp is None or not _eligible(row):
            return
        sid, tid = row["session_id"], row["task_id"]
        bucket, src = bucket_of(exp.seed, sid, tid), SRC_FIRST
        arm = arm_of(bucket, exp.off_permille)
        if is_sub(row, body):
            from llm_router.proxy.cache_cost import conversation_key
            from llm_router.proxy.steps import is_first_call
            ck = conversation_key(body, sid)
            with _LOCK:
                hit = _CONVS.get(ck)
                if hit is not None and hit[2] == exp.id:
                    arm, bucket, _ = hit
                    _CONVS.move_to_end(ck)
                else:
                    if not is_first_call(body):
                        src = SRC_REHASH
                    _CONVS[ck] = (arm, bucket, exp.id)
                    while len(_CONVS) > MAX_CONVS:
                        _CONVS.popitem(last=False)
        row.update(exp_id=exp.id, exp_arm=arm, exp_bucket=bucket, exp_sha=exp.sha, exp_arm_src=src)
    except Exception:  # noqa: BLE001 - measurement switch: never costs a request
        for k in FIELDS:
            row.pop(k, None)


def routes_off(row: dict, body: dict) -> bool:
    """True when this request is a sub-agent request of an ``off`` task (forward to Claude, no pin)."""
    return row.get("exp_arm") == ARM_OFF and is_sub(row, body)


def reset_for_tests() -> None:
    _CACHE.clear()
    with _LOCK:
        _CONVS.clear()
