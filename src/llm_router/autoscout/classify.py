"""R5-T delegable-call classifier (PREREG-v4 v4.1 items 15/21/24). Shared by p0_r5t.py (real traffic) and
delegable_share.py (R5 bench stream-json). Pure functions, no I/O.

DELEGABLE (primary):
  - Grep, Glob tool calls.
  - Read of a file that is NOT Edited/Written (Edit, Write, MultiEdit, NotebookEdit on the same file_path) later in
    the same thread (item 21; judged with hindsight).
  - Bash whose every non-neutral segment is a read-only search/list/view command, first segment in SEARCH
    (grep egrep fgrep rg ag ack find fd ls tree cat head tail sed(no -i) wc nl; git grep/log/show/ls-files/blame)
    and later segments in SEARCH or FILTER (sort uniq cut tr awk jq column ...), no write (redirect to a file other
    than /dev/null, sed -i, tee, find -delete/-exec).
  - Bash containing a test-runner segment (pytest, unittest, npm test, node --test, jest, vitest, mocha, go test,
    cargo test, make test, tox, run_tests*, test_*.py ...) whose other segments are all neutral/search/filter/test.
  Neutral segments (cd, export, source, set, echo, printf, true, pwd, sleep-less shell plumbing) are ignored.
  Anything else (python scripts/heredocs, for loops, git diff/status, curl, edits, Agent, MCP, Web...) = not delegable.
LENIENT variant (sensitivity, P0's "classed by its first command" convention): a Bash call is delegable if its first
  non-neutral segment is a (non-writing) search/list/view/git-read command or any segment is a test runner, whatever
  the other segments do.
STRICT variant (sensitivity): additionally, a Bash *view* (cat/head/tail/sed/nl) whose path argument matches a file
  Edited/Written later in the thread is not delegable (the same rule item 21 applies to Read).
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SEARCH_GREP = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
SEARCH_LIST = {"find", "fd", "ls", "tree"}
SEARCH_VIEW = {"cat", "head", "tail", "sed", "nl", "wc"}
SEARCH = SEARCH_GREP | SEARCH_LIST | SEARCH_VIEW
GIT_READ = {"grep", "log", "show", "ls-files", "blame"}
FILTER = SEARCH | {"sort", "uniq", "cut", "tr", "awk", "jq", "column", "fold", "xargs", "basename", "dirname",
                   "realpath", "less", "more", "fmt", "rev", "paste", "comm"}
NEUTRAL = {"cd", "pushd", "popd", "export", "source", ".", "set", "unset", "true", ":", "echo", "printf", "pwd",
           "trap", "shopt", "local", "readonly", "declare", "exit", "return"}
WRAPPERS = {"time", "nice", "env", "command", "builtin", "nohup", "stdbuf"}
SEP = {";", "&&", "||", "|", "&", "|&", "(", ")", ";;", "{", "}"}
TEST_SCRIPT_RE = re.compile(r"(^|/)(test_[^/]*\.py|[^/]*_test\.py|tests?\.py|run_tests[^/]*|lint_ci\.py|lint_conf\.py"
                            r"|[^/]*\.test\.[jt]sx?|run-tests[^/]*)$")
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredocs(cmd: str) -> str:
    """Drop heredoc bodies (data, not commands); newlines outside them become ' ; '."""
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        ln = lines[i]
        out.append(ln)
        delims = [m.group(2) for m in _HEREDOC.finditer(ln)]
        i += 1
        for d in delims:
            while i < len(lines) and lines[i].strip() != d:
                i += 1
            i += 1
    return " ; ".join(out)


def segments(cmd: str):
    """-> list of segments, each {'toks': [...], 'redir_write': bool}; None if the command cannot be tokenized."""
    try:
        lex = shlex.shlex(_strip_heredocs(cmd or ""), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    segs, cur, wr = [], [], False
    k = 0
    while k < len(toks):
        t = toks[k]
        if t in SEP:
            if cur or wr:
                segs.append({"toks": cur, "redir_write": wr})
            cur, wr = [], False
        elif t in (">", ">>", "&>", "&>>", ">|"):
            tgt = toks[k + 1] if k + 1 < len(toks) else ""
            if tgt not in ("/dev/null", "/dev/stderr", "/dev/stdout"):
                wr = True
            k += 1
        elif t in ("<", "<<", "<<<", ">&", "<&", "<<-"):
            k += 1  # skip the operand (file / heredoc delimiter / fd)
        else:
            cur.append(t)
        k += 1
    if cur or wr:
        segs.append({"toks": cur, "redir_write": wr})
    return segs


def _prog(toks):
    """(prog, args) after env assignments and wrappers (timeout N, time, env ...)."""
    toks = [t for t in toks]
    while toks and _ENV.match(toks[0]):
        toks = toks[1:]
    while toks:
        p = os.path.basename(toks[0])
        if p == "timeout":
            toks = toks[1:]
            while toks and (toks[0].startswith("-") or re.match(r"^\d+[smhd]?$", toks[0])):
                toks = toks[1:]
        elif p in WRAPPERS:
            toks = toks[1:]
            while toks and (toks[0].startswith("-") or _ENV.match(toks[0])):
                toks = toks[1:]
        else:
            break
    if not toks:
        return "", []
    return os.path.basename(toks[0]), toks[1:]


def _git_sub(args):
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-C", "-c", "--git-dir", "--work-tree"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a
    return ""


def _is_test(prog, args):
    a = [x for x in args]
    if prog in ("pytest", "py.test", "tox", "nox", "jest", "vitest", "mocha", "ava", "bats", "ctest", "phpunit",
                "rspec"):
        return True
    if prog.startswith("python") or prog in ("uv", "poetry", "pipenv", "hatch", "pdm"):
        if prog in ("uv", "poetry", "pipenv", "hatch", "pdm"):
            # uv run [opts] pytest ... / poetry run pytest
            if a and a[0] == "run":
                rest = [x for x in a[1:] if not x.startswith("-")]
                if rest:
                    return _is_test(os.path.basename(rest[0]), rest[1:])
            return False
        for j, x in enumerate(a):
            if x == "-m" and j + 1 < len(a):
                return a[j + 1] in ("pytest", "unittest", "nose2", "nose", "tox")
            if x == "-c":
                return False
            if not x.startswith("-"):
                return bool(TEST_SCRIPT_RE.search(x))
        return False
    if prog in ("npm", "yarn", "pnpm", "bun"):
        sub = [x for x in a if not x.startswith("-")]
        if sub and sub[0] in ("test", "t"):
            return True
        if len(sub) > 1 and sub[0] == "run" and sub[1].startswith("test"):
            return True
        return False
    if prog == "npx":
        sub = [x for x in a if not x.startswith("-")]
        return bool(sub) and (sub[0] in ("jest", "vitest", "mocha", "ava") or
                              (sub[0] == "playwright" and len(sub) > 1 and sub[1] == "test"))
    if prog == "node":
        return "--test" in a or any(TEST_SCRIPT_RE.search(x) for x in a if not x.startswith("-"))
    if prog in ("go", "cargo", "deno", "mvn", "gradle", "dotnet", "swift", "mix"):
        sub = [x for x in a if not x.startswith("-")]
        return bool(sub) and sub[0] == "test"
    if prog == "make":
        sub = [x for x in a if not x.startswith("-") and "=" not in x]
        return bool(sub) and sub[0] in ("test", "tests", "check")
    if prog in ("bash", "sh", "zsh"):
        sub = [x for x in a if not x.startswith("-")]
        return bool(sub) and bool(TEST_SCRIPT_RE.search(sub[0]))
    return bool(TEST_SCRIPT_RE.search(prog))  # ./run_tests.sh, ./test_x.py


def _view_paths(prog, args, cwd):
    if prog not in SEARCH_VIEW:
        return []
    out, skip_script = [], prog == "sed" and not any(x in ("-e", "-f") or x.startswith("--expression") for x in args)
    i = 0
    while i < len(args):
        x = args[i]
        if x in ("-n", "-c") and prog in ("head", "tail") and i + 1 < len(args):
            i += 2
            continue
        if x.startswith("-") or re.match(r"^\+?\d+$", x):
            i += 1
            continue
        if skip_script:
            skip_script = False
            i += 1
            continue
        out.append(x if x.startswith("/") or not cwd else os.path.normpath(os.path.join(cwd, x)))
        i += 1
    return out


def bash_class(cmd: str):
    """-> (dclass, delegable, view_paths). dclass: bash:test | bash:grep | bash:list | bash:view | bash:git |
    bash:other | bash:unparsed | bash:empty."""
    segs = segments(cmd)
    if segs is None:
        return "bash:unparsed", False, []
    cwd, core, kinds = None, [], []
    views = []
    for s in segs:
        prog, args = _prog(s["toks"])
        if not prog and not s["redir_write"]:
            continue
        if prog in NEUTRAL or prog.startswith("#"):
            if s["redir_write"]:
                return "bash:other", False, []
            if prog == "cd" and args and args[0].startswith("/"):
                cwd = args[0]
            continue
        if s["redir_write"] or prog == "tee":
            return "bash:other", False, []
        if prog == "sed" and any(a.startswith("-i") or a.startswith("--in-place") or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in args):
            return "bash:other", False, []
        if prog == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls") for a in args):
            return "bash:other", False, []
        if prog == "xargs":
            sub = [a for a in args if not a.startswith("-")]
            if not sub or os.path.basename(sub[0]) not in SEARCH:
                return "bash:other", False, []
        if _is_test(prog, args):
            kinds.append("test")
        elif prog == "git":
            kinds.append("git" if _git_sub(args) in GIT_READ else "x")
        elif prog in SEARCH_GREP:
            kinds.append("grep")
        elif prog in SEARCH_LIST:
            kinds.append("list")
        elif prog in SEARCH_VIEW:
            kinds.append("view")
            views.extend(_view_paths(prog, args, cwd))
        elif prog in FILTER:
            kinds.append("filter")
        else:
            kinds.append("x")
        core.append(prog)
    if not kinds:
        return "bash:empty", False, []
    if "x" in kinds:
        return "bash:other", False, []
    if "test" in kinds:
        return "bash:test", True, []
    if kinds[0] == "filter":   # awk/jq/sort as the first program: not in the search list
        return "bash:other", False, []
    return "bash:" + kinds[0], True, views


def bash_lenient(cmd: str) -> bool:
    segs = segments(cmd)
    if not segs:
        return False
    first = True
    for s in segs:
        prog, args = _prog(s["toks"])
        if not prog or prog in NEUTRAL or prog.startswith("#"):
            continue
        if _is_test(prog, args):
            return True
        if first:
            first = False
            wr = s["redir_write"] or (prog == "sed" and any(a.startswith("-i") or a.startswith("--in-place") for a in args)) \
                or (prog == "find" and any(a in ("-delete", "-exec", "-execdir") for a in args))
            ok_first = (prog in SEARCH or (prog == "git" and _git_sub(args) in GIT_READ)) and not wr
            if not ok_first:
                # keep scanning only for a test runner later in the chain
                ok_first = None
            else:
                return True
    return False


def _matches_edited(view_paths, edited_later):
    if not view_paths or not edited_later:
        return False
    for vp in view_paths:
        for ep in edited_later:
            if vp == ep or fnmatch.fnmatch(ep, vp) or ep.endswith("/" + vp.lstrip("./")) or \
                    fnmatch.fnmatch(ep, "*/" + vp.lstrip("./")):
                return True
    return False


def classify_call(name: str, inp, edited_later) -> tuple[str, bool, bool]:
    """name/inp: the tool_use. edited_later: set of file paths Edited/Written AFTER this call in the same thread.
    -> (dclass, delegable_primary, delegable_strict, delegable_lenient)."""
    inp = inp if isinstance(inp, dict) else {}
    if name in ("Grep", "Glob"):
        return name.lower(), True, True, True
    if name == "Read":
        fp = inp.get("file_path") or ""
        if fp and fp in edited_later:
            return "read:edited_later", False, False, False
        return "read", True, True, True
    if name == "Bash":
        dc, ok, views = bash_class(str(inp.get("command") or ""))
        strict = ok and not _matches_edited(views, edited_later)
        return dc, ok, strict, ok or bash_lenient(str(inp.get("command") or ""))
    if name.startswith("mcp__scout__"):
        return "scout", False, False, False
    if name in EDIT_TOOLS:
        return "edit", False, False, False
    return "other:" + (name.split("__")[1] if name.startswith("mcp__") and name.count("__") >= 2 else name), False, False, False
