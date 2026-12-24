"""Read-only classifier for a Bash command string (flag ``LLM_ROUTER_BASH_READONLY``, default OFF).

``reject_rule(cmd, extended)`` returns ``None`` when ``cmd`` is read-only, else the name of the rule that denied
it (a :data:`RULES` value, never command text: the ledger logs it). Pure apart from the flag read in
:func:`mode`; it does no I/O and never raises.

The accepted string is run by Claude Code in the user's shell, so it has to be harmless in BOTH bash and zsh.
When in doubt it denies: a denial costs one Claude call, a wrong accept can destroy files. It is a gate on
writes, not a sandbox: it does not stop a command from reading a file the user can read, and ``git`` still runs
whatever the repository's own config names (``core.fsmonitor``, ``diff.external``, textconv drivers).

``python -c`` / ``python3 -c`` are DENIED (rule ``python``): "writes nothing" cannot be proven for arbitrary
Python (a module in the working directory can shadow any import).
"""

from __future__ import annotations

import os
import re
import shlex

from llm_router.proxy.easy_route import _BRANCH_SAFE, long_option_matches

FLAG_OFF, FLAG_ON, FLAG_EXTENDED = "off", "on", "extended"
MAX_LEN = 2000

#: Fixed vocabulary of :func:`reject_rule` results.
RULES = frozenset({
    "parse", "newline", "control_char", "backtick", "backslash", "dollar", "redirect", "chain", "background",
    "pipe", "paren", "brace", "comment", "bang", "equals", "caret", "glob", "secret_path", "first_word",
    "python", "git_sub", "git_flag", "find_flag", "sed_flag", "awk_flag", "awk_program", "tail_follow",
    "rg_flag", "sort_flag", "uniq_flag", "cd_arg", "arg_flag",
})

_CORE = frozenset({"ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "sed", "awk", "git"})
_EXTENDED = frozenset({"cd", "echo", "pwd", "true", "cut", "sort", "uniq", "tr", "basename", "dirname", "date",
                       "stat", "file", "which", "du", "diff"})

# same list as easy_route._SECRET_PATH, except that ``os.environ`` / ``.environ`` is not ``.env``
_SECRET_PATH = re.compile(r"\.env(?!iron(?![A-Za-z0-9_]))|\.ssh|\.aws|credentials|id_rsa|\.netrc|\.npmrc|keychain|\.gnupg",
                          re.I)
#: The only redirects allowed. ``2>&1``, or stdout/stderr/both to /dev/null.
_REDIRECT = re.compile(r"2>&1|(?:[12]>|>&|&>|>) ?/dev/null")
_GLOB_FIRST = re.compile(r"[A-Za-z0-9_./~]")
_GLOB_OPTS = ("--include=", "--exclude=", "--exclude-dir=")

_GIT_CORE = frozenset({"status", "log", "diff", "show", "rev-parse", "branch"})
_GIT_EXTENDED = frozenset({"ls-files", "blame", "grep", "describe", "shortlog"})
# --ext-grep, --show-signature (gpg) and --help (man and its pager) start an external program
_GIT_BAD_LONG = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "--exec-path", "--config",
                 "--ext-grep", "--show-signature", "--help")
_GIT_LISTING = frozenset({"--list", "-l", "--contains", "--merged", "--no-merged"})
# An ALLOWLIST: ``find`` may be another program (Claude Code's shell runs bfs, where ``-rm`` deletes).
_FIND_OK = frozenset("""-a -amin -and -atime -cmin -ctime -d -daystart -depth -empty -executable -false -follow -group
-H -ilname -iname -inum -ipath -iregex -L -links -lname -ls -maxdepth -mindepth -mmin -mount -mtime -name -newer -not
-o -or -P -path -perm -print -print0 -printf -prune -quit -readable -regex -regextype -samefile -size -true -type
-user -wholename -writable -x -xdev -E -s""".split())
_FIND_NUMBER = re.compile(r"-\d+[A-Za-z]?")
# ``grep`` may be ugrep, which has options that run a program or write a file
_GREP_BAD_LONG = ("--filter", "--pager", "--view", "--save-config", "--config", "--decompress", "--format-open")

# no ``[`` and no backslash in a regex address: either can move where sed thinks the regex ends
_SED_ADDR = r"(?:\d+|\$|/[^/\\\[\n]+/)"
_SED_CMD = rf"{_SED_ADDR}(?:,{_SED_ADDR})?p"
_SED_SCRIPT = re.compile(rf"{_SED_CMD}(?:;{_SED_CMD})*")

#: command -> (short flags, short options that take a value, exact long options, long options taking ``=value``)
_OPTS: dict[str, tuple[str, str, frozenset, frozenset]] = {
    "sort": ("nrufbdMhV", "tk", frozenset({"--unique", "--reverse", "--numeric-sort"}), frozenset()),
    "uniq": ("cdui", "", frozenset(), frozenset()),
    "cut": ("snz", "dfcb", frozenset({"--complement", "--only-delimited"}),
            frozenset({"--delimiter", "--fields", "--characters", "--bytes"})),
    "tr": ("cCds", "", frozenset(), frozenset()),
    "basename": ("az", "s", frozenset(), frozenset()),
    "dirname": ("z", "", frozenset(), frozenset()),
    "stat": ("Lxtn", "fc", frozenset(), frozenset({"--format"})),
    "file": ("biILhN", "", frozenset({"--brief", "--mime", "--mime-type", "--mime-encoding", "--dereference"}),
             frozenset()),
    "which": ("as", "", frozenset(), frozenset()),
    "du": ("shkmgaclLxH", "d", frozenset({"--summarize", "--human-readable", "--total", "--all"}),
           frozenset({"--max-depth", "--exclude"})),
    "diff": ("uqrNwbiBacys", "U", frozenset({"--brief", "--recursive", "--unified", "--new-file",
                                             "--ignore-all-space"}), frozenset({"--unified", "--exclude"})),
}


def mode() -> str:
    """``"off"`` (default, and for any unknown value), ``"on"`` (core list) or ``"extended"``."""
    # literal name below: env_registry's scan needs it
    raw = os.environ.get("LLM_ROUTER_BASH_READONLY", "").strip().lower()
    return raw if raw in (FLAG_ON, FLAG_EXTENDED) else FLAG_OFF


class _Deny(Exception):
    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


def _scan(cmd: str) -> list[tuple[str, list[tuple[str, bool]]]]:
    """Split ``cmd`` at unquoted ``&& || ; |`` into ``(segment_text, [(raw_word, has_unquoted_glob)])``.
    Allowed redirects are dropped from both. Raises :class:`_Deny`."""
    segs: list = []
    text: list[str] = []
    words: list[tuple[str, bool]] = []
    raw: list[str] = []
    glob = False
    quote = None
    i, n = 0, len(cmd)

    def end_word():
        nonlocal glob
        if raw:
            words.append(("".join(raw), glob))
            raw.clear()
        glob = False

    def end_segment():
        end_word()
        if not words:
            raise _Deny("pipe")
        segs.append(("".join(text), list(words)))
        text.clear()
        words.clear()

    while i < n:
        c = cmd[i]
        if c in "\n\r\0":
            raise _Deny("newline")
        if (c < " " and c != "\t") or c == "\x7f":
            raise _Deny("control_char")
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "`":
            raise _Deny("backtick")
        elif c == "$":
            raise _Deny("dollar")
        elif quote == '"':
            if c == "\\":
                nxt = cmd[i + 1:i + 2]
                if not nxt or nxt in "$`\n\r\0" or nxt < " ":
                    raise _Deny("backslash")
                raw.append(c)
                text.append(c)
                i += 1
                c = nxt
            elif c == '"':
                quote = None
        else:
            word_start = not raw
            m = _REDIRECT.match(cmd, i) if word_start and c in "12&>" else None
            if m:
                j = m.end()
                if not (j == n or cmd[j] in " \t;|" or cmd.startswith("&&", j)):
                    raise _Deny("redirect")
                if not words:
                    raise _Deny("redirect")  # nothing may come before the command word
                text.append(" ")
                i = j
                continue
            if c in " \t":
                end_word()
                text.append(c)
                i += 1
                continue
            two = cmd[i:i + 2]
            if two in ("&&", "||"):
                end_segment()
                i += 2
                continue
            if two in ("|&", ";;"):
                raise _Deny("chain")
            if c in ";|":
                end_segment()
                i += 1
                if c == ";" and not cmd[i:].strip(" \t"):
                    return segs  # one trailing ``;``
                continue
            if c == "&":
                raise _Deny("background")
            if c in "<>":
                raise _Deny("redirect")
            if c == "\\":
                raise _Deny("backslash")
            if c in "()":
                raise _Deny("paren")
            if c in "{}":
                raise _Deny("brace")
            if word_start and c == "#":
                raise _Deny("comment")
            if word_start and c == "=":
                raise _Deny("equals")  # zsh: =cmd
            if word_start and c == "^":
                raise _Deny("caret")
            if word_start and c == "!" and (i + 1 == n or cmd[i + 1] in " \t;|&"):
                raise _Deny("bang")
            if c in "*?[":
                if c == "[" and raw == ["~"]:
                    raise _Deny("glob")  # zsh: ~[...] calls a shell function
                glob = True
            elif c in ("'", '"'):
                quote = c
        raw.append(c)
        text.append(c)
        i += 1
    if quote is not None:
        raise _Deny("parse")
    end_segment()
    return segs


def _short(arg: str) -> str:
    return arg[1:] if len(arg) > 1 and arg[0] == "-" and arg[1] != "-" else ""


def _opts(cmd: str, args: list[str], globs: list[bool], rule: str) -> list[int]:
    """Check ``args`` against the allowlist of ``cmd``; returns the indexes of the positional arguments."""
    flags, valued, long_ok, long_val = _OPTS[cmd]
    positional: list[int] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if not (a in long_ok or (eq and name in long_val)):
                raise _Deny(rule)
        elif a.startswith("-") and a != "-":
            for k, ch in enumerate(a[1:], 1):
                if ch in valued:
                    if k == len(a) - 1:  # value is the next word
                        i += 1
                        if i >= len(args) or globs[i] or (args[i].startswith("-") and args[i] != "-"):
                            raise _Deny(rule)
                    break
                if ch not in flags:
                    raise _Deny(rule)
        else:
            positional.append(i)
        i += 1
    return positional


def _git(args: list[str], globs: list[bool], extended: bool) -> None:
    subs = _GIT_CORE
    if extended:
        subs = subs | _GIT_EXTENDED
        if args[:1] == ["-C"]:
            if len(args) < 3 or globs[1] or not args[1] or args[1].startswith("-"):
                raise _Deny("git_flag")
            args = args[2:]
    if not args or args[0] not in subs:
        raise _Deny("git_sub")
    sub, rest = args[0], args[1:]
    for a in rest:
        if a == "--":
            continue
        if long_option_matches(a, _GIT_BAD_LONG) or "O" in _short(a) or "%G" in a:  # %G?: runs gpg
            raise _Deny("git_flag")
    if sub == "branch":
        if any(a.startswith("-") and a not in _BRANCH_SAFE for a in rest):
            raise _Deny("git_flag")
        if any(not a.startswith("-") for a in rest) and not any(a in _GIT_LISTING for a in rest):
            raise _Deny("git_flag")


def _awk(args: list[str], globs: list[bool]) -> None:
    program = None
    i = 0
    while i < len(args):
        a = args[i]
        if program is None and a in ("-F", "-v"):
            i += 1
            if i >= len(args) or globs[i] or args[i].startswith("-"):
                raise _Deny("awk_flag")
        elif program is None and a[:2] in ("-F", "-v"):
            if globs[i]:
                raise _Deny("awk_flag")
        elif a.startswith("-"):
            raise _Deny("awk_flag")
        elif program is None:
            if globs[i]:
                raise _Deny("awk_program")
            program = a
        i += 1
    if program is None:
        raise _Deny("awk_program")
    if any(t in program for t in ("system", "getline", ">", "@")) or "|" in program.replace("||", ""):
        raise _Deny("awk_program")


def _command(name: str, args: list[str], globs: list[bool], extended: bool) -> None:
    if name in ("ls", "cat", "head", "wc", "echo"):
        return
    if name == "grep":
        for a in args:
            if a.startswith("---") or "@" in _short(a) or "Q" in _short(a) or long_option_matches(a, _GREP_BAD_LONG):
                raise _Deny("arg_flag")
    elif name == "tail":
        for a in args:
            follows = a[:1] in ("-", "+") and not a.startswith("--") and ("f" in a or "F" in a)
            if follows or long_option_matches(a, ("--follow",)):
                raise _Deny("tail_follow")
    elif name == "rg":
        for a in args:
            if "z" in _short(a) or long_option_matches(a, ("--search-zip", "--pre", "--hostname-bin")):
                raise _Deny("rg_flag")
    elif name == "find":
        if any(a.startswith("-") and a not in _FIND_OK and not _FIND_NUMBER.fullmatch(a) for a in args):
            raise _Deny("find_flag")
    elif name == "sed":
        if len(args) < 2 or args[0] != "-n" or globs[1] or not _SED_SCRIPT.fullmatch(args[1]) \
                or any(a.startswith("-") and a != "-" for a in args[2:]):
            raise _Deny("sed_flag")
    elif name == "awk":
        _awk(args, globs)
    elif name == "git":
        _git(args, globs, extended)
    elif name == "cd":
        if len(args) != 1 or globs[0] or not args[0] or args[0][0] in "-+":
            raise _Deny("cd_arg")
    elif name == "pwd":
        if any(a not in ("-L", "-P") for a in args):
            raise _Deny("arg_flag")
    elif name == "true":
        if args:
            raise _Deny("arg_flag")
    elif name == "date":
        if any(globs) or any(a != "-u" and not a.startswith("+") for a in args) \
                or sum(a.startswith("+") for a in args) > 1:
            raise _Deny("arg_flag")
    elif name == "sort":
        _opts(name, args, globs, "sort_flag")
    elif name == "uniq":
        # the second positional is an OUTPUT file, a glob can expand to two names, and BSD uniq reads anything
        # after the first positional (``-c`` too) as that output file
        pos = _opts(name, args, globs, "uniq_flag")
        if any(globs) or (pos and pos != [len(args) - 1]):
            raise _Deny("uniq_flag")
    else:
        _opts(name, args, globs, "arg_flag")


def _check(cmd: str, extended: bool) -> None:
    if _SECRET_PATH.search(cmd):
        raise _Deny("secret_path")
    allowed = _CORE | _EXTENDED if extended else _CORE
    for text, raw_words in _scan(cmd):
        words = shlex.split(text, comments=False)
        if len(words) != len(raw_words):
            raise _Deny("parse")
        name = words[0]
        if name in ("python", "python3"):
            raise _Deny("python")
        if raw_words[0][0] != name or name not in allowed:  # bare literal: no quotes, path or assignment
            raise _Deny("first_word")
        for (raw, is_glob), word in zip(raw_words, words):
            if _SECRET_PATH.search(word):  # quoting cannot split a secret name
                raise _Deny("secret_path")
            if not is_glob:
                continue
            if not (_GLOB_FIRST.match(raw) or raw.startswith(_GLOB_OPTS)):
                raise _Deny("glob")  # a file name could become an option
            # ``.e?v`` / ``~/.s?h``: a glob in a hidden name can reach a secret file
            if any(p.startswith(".") and p not in (".", "..") and any(g in p for g in "*?[")
                   for p in word.split("/")):
                raise _Deny("glob")
        _command(name, words[1:], [g for _, g in raw_words[1:]], extended)


def reject_rule(cmd, extended: bool = False) -> str | None:
    """None when ``cmd`` is read-only, else the :data:`RULES` value that denied it. Never raises."""
    try:
        if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > MAX_LEN:
            return "parse"
        _check(cmd, extended is True)
        return None
    except _Deny as d:
        return d.rule
    except Exception:  # noqa: BLE001 - deny is the default
        return "parse"


def is_readonly(cmd, extended: bool = False) -> bool:
    return reject_rule(cmd, extended) is None
