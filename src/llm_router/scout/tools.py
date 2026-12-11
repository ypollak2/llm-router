"""Read-only workdir tools shared by the scout delegates and the oracle: list_dir, grep (ripgrep-like, pure Python),
read_file with line numbers, the visible-test runner and the workdir content hash. Every path goes through
``write_policy.contain`` against the workdir; nothing here writes inside it."""

from __future__ import annotations

import hashlib
import os
import pwd
import signal
import subprocess
import time
from pathlib import Path

from llm_router.scout.validate import SKIP_DIRS, file_lines, rel
from llm_router.write_policy import contain

MAX_FILE_BYTES = 1 << 20
TEST_TIMEOUT_S = 120
NODE_BIN = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/node/current/bin")


def _is_text(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\x00" not in fh.read(8192)
    except OSError:
        return False


def iter_files(root: Path, under: list[Path] | None = None) -> list[Path]:
    """Text files under ``root`` (or under the given contained paths), sorted by relative path; hidden and vendored
    directories skipped, like ripgrep's defaults."""
    root = root.resolve()
    starts = under or [root]
    found: set[Path] = set()
    for start in starts:
        if start.is_file():
            found.add(start)
            continue
        for dp, dns, fns in os.walk(start):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
            for fn in fns:
                if fn.startswith("."):
                    continue
                p = Path(dp) / fn
                if p.is_symlink() and contain(str(p), root)[0] is None:
                    continue
                found.add(p)
    out = []
    for p in sorted(found, key=lambda x: rel(x, root)):
        try:
            if p.is_file() and p.stat().st_size <= MAX_FILE_BYTES and _is_text(p):
                out.append(p)
        except OSError:
            continue
    return out


def resolve_paths(paths: list[str] | None, root: Path) -> tuple[list[Path], str]:
    """Contained, existing paths (a ``path:start-end`` suffix is ignored here); reason when one is not."""
    out = []
    for raw in paths or []:
        base = split_range(raw)[0]
        p, why = contain(base, root)
        if p is None:
            return [], f"path not in workdir: {base[:80]} ({why})"
        if not p.exists():
            return [], f"no such path: {base[:80]}"
        out.append(p)
    return out, ""


def split_range(spec: str) -> tuple[str, int | None, int | None]:
    """``path``, ``path:12`` or ``path:12-40`` -> (path, start, end)."""
    s = spec.strip()
    head, sep, tail = s.rpartition(":")
    if sep and tail:
        a, dash, b = tail.partition("-")
        if a.isdigit() and (not dash or b.isdigit()):
            return head, int(a), int(b) if dash else int(a)
    return s, None, None


def grep(root: Path, patterns: list[str], under: list[Path] | None = None, limit: int = 40,
         ignore_case: bool | None = None) -> tuple[list[tuple[str, int, str]], int]:
    """Fixed-string matches of any pattern, ``(relpath, line, text)`` sorted by path then line, at most ``limit``;
    also returns the total match count. Smart case (like ``rg -S``) unless ``ignore_case`` is given."""
    pats = [p for p in patterns if p]
    if not pats:
        return [], 0
    rows: list[tuple[str, int, str]] = []
    total = 0
    for f in iter_files(root, under):
        try:
            lines = file_lines(f)
        except OSError:
            continue
        r = rel(f, root.resolve())
        for i, ln in enumerate(lines, 1):
            hit = False
            for p in pats:
                ic = (p == p.lower()) if ignore_case is None else ignore_case
                if (p.lower() in ln.lower()) if ic else (p in ln):
                    hit = True
                    break
            if hit:
                total += 1
                if len(rows) < limit:
                    rows.append((r, i, ln))
    return rows, total


def list_dir(root: Path, path: str = ".", limit: int = 300) -> str:
    p, why = contain(path or ".", root)
    if p is None:
        return f"error: {why}"
    if not p.is_dir():
        return f"error: not a directory: {path}"
    rows = []
    for dp, dns, fns in os.walk(p):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if not fn.startswith("."):
                rows.append(rel(Path(dp) / fn, root.resolve()))
        if len(rows) >= limit:
            break
    return "\n".join(rows[:limit]) or "(empty)"


def read_file(root: Path, path: str, start: int = 1, end: int | None = None, limit: int = 300) -> str:
    """``<n>: <line>`` rows of a contained file (at most ``limit``)."""
    p, why = contain(path, root)
    if p is None:
        return f"error: {why}"
    if not p.is_file():
        return f"error: no such file: {path}"
    lines = file_lines(p)
    start = max(1, int(start or 1))
    end = min(len(lines), int(end) if end else start + limit - 1, start + limit - 1)
    if start > len(lines):
        return f"error: {path} has {len(lines)} lines"
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))


def tool_grep(root: Path, pattern: str, path: str | None = None, limit: int = 60) -> str:
    under = None
    if path and path not in (".", "./"):
        under, why = resolve_paths([path], root)
        if why:
            return f"error: {why}"
    rows, total = grep(root, [pattern], under, limit=limit)
    if not rows:
        return "(no matches)"
    more = f"\n(+{total - len(rows)} more matches not shown)" if total > len(rows) else ""
    return "\n".join(f"{r}:{i}: {ln}" for r, i, ln in rows) + more


LIST_FILES_MAX = 300


def list_files(root: Path, paths: list[str] | None = None, limit: int = LIST_FILES_MAX
               ) -> tuple[list[tuple[str, int]], int, str]:
    """PREREG-v5 R7 ``list_files``: ``(relpath, line count)`` of the text files under the given contained paths (files,
    dirs; default the whole workdir), sorted by path, hidden and vendored dirs skipped (``iter_files``). Returns
    (rows <= limit, total, reason) -- reason is non-empty when a path is not usable."""
    root = root.resolve()
    under, why = resolve_paths([split_range(x)[0] for x in paths or []], root)
    if why:
        return [], 0, why
    files = iter_files(root, under or None)
    rows = []
    for f in files[:limit]:
        try:
            rows.append((rel(f, root), len(file_lines(f))))
        except OSError:
            continue
    return rows, len(files), ""


def content_hash(root: Path) -> str:
    """sha256 over (relative path, bytes) of every file in the workdir (vendored/cache dirs skipped)."""
    h = hashlib.sha256()
    root = root.resolve()
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in sorted(fns):
            p = Path(dp) / fn
            h.update(rel(p, root).encode() + b"\0")
            try:
                h.update(os.readlink(p).encode() if p.is_symlink() else p.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
            h.update(b"\0")
    return h.hexdigest()


def run_tests(cmd: str, root: Path, timeout: int = TEST_TIMEOUT_S) -> tuple[int, str, float]:
    """Run the task's visible test command in the workdir: (exit code, combined output, seconds). 124 on timeout."""
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:" + NODE_BIN, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1",
           "HOME": str(root)}
    t0 = time.monotonic()
    proc = subprocess.Popen(["/bin/bash", "-c", cmd], cwd=str(root), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace"), round(time.monotonic() - t0, 2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the process group this call started, nothing else
        except OSError:
            pass
        out, _ = proc.communicate()
        return 124, (out or b"").decode("utf-8", "replace"), round(time.monotonic() - t0, 2)
