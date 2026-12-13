"""Call analysis shared by the hook and B0: which built-in calls may be served, as which class, and whether they are ranged.

Pure functions of (tool name, tool_input, cwd). Uses the sha-pinned R5-T classifier (classify.py)."""
from __future__ import annotations

import os
import re

try:
    from . import classify as C
except ImportError:
    import classify as C  # type: ignore

_NUM = re.compile(r"^-?\+?\d+$")
_WRITE_PATTERNS = (
    re.compile(r"(?:^|[\s;&|])\d?>>?\s*([^\s;&|<>]+)"),
    re.compile(r"\btee\s+(?:-a\s+)?([^\s;&|<>]+)"),
    re.compile(r"\bsed\s+-[A-Za-z]*i[A-Za-z]*(?:\s+-e)?\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+([^\s;&|<>]+)"),
)


def norm(path: str, cwd: str = "") -> str:
    if not path:
        return ""
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def bash_write_paths(cmd: str, cwd: str = ""):
    """Paths a Bash command writes (redirect, tee, sed -i); regex-level, a stated residual for python/heredoc writers."""
    out = []
    for rx in _WRITE_PATTERNS:
        for m in rx.finditer(cmd or ""):
            p = m.group(1).strip("'\"")
            if p and p not in ("/dev/null", "/dev/stderr", "/dev/stdout") and not p.startswith("&"):
                out.append(norm(p, cwd))
    return sorted(set(out))


def _single_segment(cmd):
    segs = C.segments(cmd)
    if not segs:
        return None
    core = []
    for s in segs:
        prog, args = C._prog(s["toks"])
        if not prog and not s["redir_write"]:
            continue
        if prog in C.NEUTRAL or (prog or "").startswith("#"):
            if s["redir_write"]:
                return None
            continue
        core.append((prog, args, s))
    return core[0] if len(core) == 1 else None


def _head_tail_n(args):
    """-> N lines requested by head/tail, or None (default 10 when absent)."""
    for i, a in enumerate(args):
        if a in ("-n", "--lines") and i + 1 < len(args) and _NUM.match(args[i + 1]):
            return abs(int(args[i + 1]))
        if a.startswith("-n") and _NUM.match(a[2:] or "x"):
            return abs(int(a[2:]))
        if _NUM.match(a) and a.startswith("-"):
            return abs(int(a))
    return None


def analyze(tool: str, tin: dict, cwd: str = "") -> dict:
    """-> {"cls": view|grep|list|None, "path": str, "ranged": bool, "reason": str, "own": str}.
    own = text from the call itself (pattern / command) used as the heaviest window terms."""
    tin = tin if isinstance(tin, dict) else {}
    out = {"cls": None, "path": "", "ranged": False, "reason": "", "own": ""}
    if tool == "Read":
        fp = norm(str(tin.get("file_path") or ""), cwd)
        out.update(path=fp, own=os.path.basename(fp))
        if tin.get("offset") or tin.get("limit"):
            out.update(ranged=True, reason="ranged_view")
        else:
            out["cls"] = "view"
        return out
    if tool == "Grep":
        out["own"] = str(tin.get("pattern") or "")
        out["path"] = str(tin.get("path") or "")
        if str(tin.get("output_mode") or "files_with_matches") != "content":
            out["reason"] = "grep_not_content"
        else:
            out["cls"] = "grep"
        return out
    if tool == "Glob":
        out.update(cls="list", own=str(tin.get("pattern") or ""), path=str(tin.get("path") or ""))
        return out
    if tool != "Bash":
        out["reason"] = "not_served_tool"
        return out
    cmd = str(tin.get("command") or "")
    out["own"] = cmd
    dc, ok, views = C.bash_class(cmd)
    if not ok:
        out["reason"] = "bash_not_delegable"
        return out
    if dc in ("bash:test", "bash:other", "bash:unparsed", "bash:empty"):
        out["reason"] = "bash_" + dc.split(":")[1]
        return out
    seg = _single_segment(cmd)
    if seg is None:
        out["reason"] = "bash_multi_segment"
        return out
    prog, args, s = seg
    if s["redir_write"]:
        out["reason"] = "bash_write"
        return out
    if prog == "git":
        sub = C._git_sub(args)
        if sub == "show":
            out.update(cls="view", path=cmd)
        elif sub == "grep":
            out.update(cls="grep", path=cmd)
        else:
            out["reason"] = "git_" + sub
        return out
    if prog in C.SEARCH_GREP:
        out.update(cls="grep", path=cmd)
        return out
    if prog in ("find", "fd") or (prog == "ls" and not any(a.startswith("-") and not a.startswith("--") and
                                                           ("l" in a or "R" in a) for a in args)):
        out.update(cls="list", path=cmd)
        return out
    if prog in ("cat", "nl", "head", "tail", "sed"):
        vp = [norm(p, cwd) for p in views]
        if len(vp) != 1:
            out["reason"] = "view_paths_%d" % len(vp)
            return out
        out["path"] = vp[0]
        if prog == "sed" and any(a == "-n" or (a.startswith("-") and not a.startswith("--") and "n" in a[1:]) for a in args):
            out.update(ranged=True, reason="ranged_view")
        elif prog in ("head", "tail"):
            n = _head_tail_n(args)
            if n is None or n <= 200:
                out.update(ranged=True, reason="ranged_view")
            else:
                out["cls"] = "view"
        else:
            out["cls"] = "view"
        return out
    out["reason"] = "bash_" + prog
    return out
