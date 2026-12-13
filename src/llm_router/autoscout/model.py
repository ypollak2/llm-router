"""AUTO-QW range selector: qwen4 returns line ranges only; the hook prints raw lines (PLAN.md s1 "QW is extractive")."""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
import urllib.error
import urllib.request

try:
    from . import compact as CP, constants as K
    from .validate_raw import ModelError
except ImportError:
    import compact as CP  # type: ignore
    import constants as K  # type: ignore
    from validate_raw import ModelError  # type: ignore


def build_messages(lines, intent: str):
    numbered = "\n".join("%d: %s" % (i, ln) for i, ln in enumerate(lines, 1))
    system = "harness: %s\nYou select line ranges from a file. Output JSON only." % K.HARNESS_TAG
    user = ("INTENT (what the engineer is working on):\n%s\n\nFILE (%d lines, each prefixed with its line number):\n%s\n\n"
            "Return JSON {\"ranges\": [[start, end], ...]}: at most %d inclusive line ranges, 1-based, that contain what the "
            "intent most needs (definitions, call sites, config). No prose." % (intent[:4000], len(lines), numbered, K.MAX_RANGES))
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_ranges(content: str, total: int):
    """Strict validation: JSON object with `ranges` = <= MAX_RANGES pairs of ints, 1 <= a <= b <= total. -> merged [(a,b)]."""
    obj = None
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", content or "", re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except ValueError:
                obj = None
    if not isinstance(obj, dict) or not isinstance(obj.get("ranges"), list):
        raise ModelError("bad_json")
    rs = obj["ranges"]
    if not rs:
        raise ModelError("empty_ranges")
    if len(rs) > K.MAX_RANGES:
        raise ModelError("too_many_ranges")
    out = []
    for r in rs:
        if not (isinstance(r, (list, tuple)) and len(r) == 2 and all(isinstance(x, int) and not isinstance(x, bool) for x in r)):
            raise ModelError("bad_range_type")
        a, b = r
        if not (1 <= a <= b <= total):
            raise ModelError("range_out_of_bounds")
        out.append((a, b))
    return CP.merge_ranges(sorted(out))


def cap_ranges(ranges, max_lines: int):
    """Keep ranges in file order until max_lines is reached (the last range is cut)."""
    out, used = [], 0
    for a, b in ranges:
        n = b - a + 1
        if used + n > max_lines:
            if max_lines - used > 0:
                out.append((a, a + (max_lines - used) - 1))
            break
        out.append((a, b))
        used += n
    return out


class Selector:
    """One lock-held model call per hook invocation (lazily); `ranges(lines, max_lines)` is the compact_view ranges_fn."""

    def __init__(self, intent, base_url=K.OLLAMA_URL, lock_path=K.LOCK_PATH, deadline=None, call_timeout=K.QW_CALL_TIMEOUT_S,
                 lock_wait=K.LOCK_WAIT_S, model=K.QW_MODEL, num_ctx=K.QW_NUM_CTX):
        self.intent, self.base_url, self.lock_path = intent, base_url.rstrip("/"), lock_path
        self.deadline = deadline or (time.monotonic() + K.HOOK_DEADLINE_S)
        self.call_timeout, self.lock_wait, self.model, self.num_ctx = call_timeout, lock_wait, model, num_ctx
        self._ranges, self.latency_s = None, None

    def _call(self, lines):
        if K.est_tokens("\n".join(lines)) > K.QW_RAW_MAX_TOKENS:
            raise ModelError("too_big")
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            wait_until = min(time.monotonic() + self.lock_wait, self.deadline)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= wait_until:
                        raise ModelError("lock_busy")
                    time.sleep(0.2)
            timeout = min(self.call_timeout, self.deadline - time.monotonic())
            if timeout < 0.5:
                raise ModelError("deadline")
            body = {"model": self.model, "messages": build_messages(lines, self.intent), "stream": False, "think": False,
                    "options": {"num_ctx": self.num_ctx, "temperature": 0, "seed": 1}, "keep_alive": -1}
            req = urllib.request.Request(self.base_url + "/api/chat", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Harness": K.HARNESS_TAG})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            t0 = time.monotonic()
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError:
                raise ModelError("http_error")
            except (TimeoutError, urllib.error.URLError, OSError, ValueError) as e:
                raise ModelError("timeout" if "timed out" in str(e) else "call_failed")
            self.latency_s = round(time.monotonic() - t0, 3)
            return str(((data or {}).get("message") or {}).get("content") or "")
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def ranges(self, lines, max_lines):
        if self._ranges is None:
            self._ranges = parse_ranges(self._call(lines), len(lines))
        return cap_ranges(self._ranges, max_lines)
