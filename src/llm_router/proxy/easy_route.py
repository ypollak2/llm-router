"""Easy-class local route (flag ``LLM_ROUTER_EASY_ROUTE``, default ON; ``off``/``0``/``false``/``no`` disables).

What it does. Under ``--serve local-agent`` a sub-agent call is normally exempt from local serving
(``EXEMPT_SUBAGENT`` / ``EXEMPT_HEADLESS``). A sub-agent call that :func:`classify` rates *easy* has that one
exemption waived (``local_mode.exempt_reason``), so every other rule of ``decide_local`` (kill switch, pins,
prompt cap, health, breaker, claude marker, media) still applies. The local reply is then judged by
:func:`check` AFTER generation and BEFORE delivery; a reject takes the ordinary local-failure fallback to
Claude (proxy/server.py, the same path as the R1 gate), so the user sees a Claude answer and nothing else.

Evidence for the class (audit folder heavy-route-2026-12-23, ``evidence/step1_split.md``, CLEAN window
2026-12-12 .. 2026-12-23T18:00Z, row C'): read-only sub-agent calls with an estimated prompt <= 25,000 tokens were
158 billed Claude calls = $7.09 = 1.20% of Claude dollars, of which only $2.60 = 0.44% is first-call. (Row D of
that file, 262 calls = 1.93%, also holds side calls and no-tools calls; those are NOT built.) The ceiling on any
saving is therefore small. No quality measurement exists on this exact class with these checks. Prior audits
(local-noncrit-2026-12-22/REPORT.md): sub-agent door n=3 at -25 (not passed, n<20); Q&A door n=40 at -28.0
[-37.2, -19.3] fail-closed (27/40 are synthetic harness prompts; n=13 real prompts -33.2), served-only -40 pts.
The checks do not predict quality. Every reply is gated and fails closed to Claude.

:func:`classify` is a pure function of the request body (and an optional token estimate): it never reads the
output, a cost, a history of results or the clock, does no I/O and never raises (an error means "not easy").
Heavy is the default whenever anything is in doubt.

:func:`check` limits (v1): it enforces E1 non-empty, E2 no parser-error text or degenerate repetition, E3 tool
calls name an offered, read-only tool with its required input keys, E4 Bash commands pass an allowlist, E5 a
text answer shares a content word with the task brief and invents no ``path:LINE`` reference. It does NOT
enforce section headings the brief may ask for (lines like ``## Foo`` or ``sections: a, b``); a reply that
ignores them passes. Side calls (no tools) are not part of this class.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass

RULE_RO_SUBAGENT = "ro_subagent"

#: Tools a read-only sub-agent may hold. Any other tool name (Edit, Write, Agent, Task, Skill, mcp__*, unknown)
#: makes the request heavy, and a local reply that calls any other tool is rejected.
READONLY_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "Bash", "WebFetch", "WebSearch", "NotebookRead"})

#: Measured median ``est_prompt_tokens / request bytes`` (step1_split.md); used only when no estimate is given.
_EST_PER_BYTE = 0.2705


def enabled() -> bool:
    # literal name below: env_registry's scan needs it
    return os.environ.get("LLM_ROUTER_EASY_ROUTE", "").strip().lower() not in ("0", "off", "false", "no")


def max_tokens() -> int:
    """``LLM_ROUTER_EASY_PROMPT_CAP``: largest estimated prompt in the easy class. Default (unset, not an integer,
    or below 1) is the measured 25,000-token class; ``local_mode.prompt_cap_tokens`` still bounds it."""
    from llm_router.proxy.local_mode import PROMPT_CAP_TOKENS
    try:
        n = int(os.environ.get("LLM_ROUTER_EASY_PROMPT_CAP", ""))
    except ValueError:
        return PROMPT_CAP_TOKENS
    return n if n >= 1 else PROMPT_CAP_TOKENS


@dataclass(frozen=True)
class EasyVerdict:
    easy: bool
    rule: str
    reason: str


_HEAVY_ERROR = EasyVerdict(False, "none", "error")


def classify(body: dict, est_tokens: int | None = None) -> EasyVerdict:
    """Is this request in the easy class? Pure; never raises."""
    try:
        from llm_router.proxy import local_mode
        from llm_router.proxy.steps import is_subagent_request

        if not isinstance(body, dict):
            return EasyVerdict(False, "none", "not_a_request")
        if is_subagent_request(body) is not True:
            return EasyVerdict(False, "none", "no_subagent_evidence")
        tools = body.get("tools")
        if not isinstance(tools, list) or not tools:
            return EasyVerdict(False, "none", "no_tools")
        for t in tools:
            name = t.get("name") if isinstance(t, dict) else None
            if not isinstance(name, str) or name not in READONLY_TOOLS:
                return EasyVerdict(False, "none", "tool_not_readonly")
        est = est_tokens if (isinstance(est_tokens, int) and not isinstance(est_tokens, bool)) \
            else round(len(json.dumps(body)) * _EST_PER_BYTE)  # serialised once
        # the easy class's own ceiling, lower when the cap in force is lower
        if est > min(local_mode.prompt_cap_tokens(), max_tokens()):
            return EasyVerdict(False, "none", "over_cap")
        if local_mode.has_media(body):
            return EasyVerdict(False, "none", "media")
        if local_mode.has_claude_marker(body):
            return EasyVerdict(False, "none", "claude_marker")
        return EasyVerdict(True, RULE_RO_SUBAGENT, "readonly_subagent")
    except Exception:  # noqa: BLE001 - heavy is the default
        return _HEAVY_ERROR


# ── structural checks on the local reply ─────────────────────────────────────

E_EMPTY = "easy_empty"
E_PARSE_ERROR = "easy_parse_error"
E_REPEAT = "easy_repetition"
E_UNKNOWN_TOOL = "easy_unknown_tool"
E_NOT_READONLY = "easy_tool_not_readonly"
E_INVALID_INPUT = "easy_invalid_input"
E_BASH = "easy_bash_not_readonly"
E_WEBFETCH = "easy_webfetch_host"
E_OFF_TOPIC = "easy_off_topic"
E_BAD_REF = "easy_invented_ref"
E_CHECK_ERROR = "easy_check_error"

_STOP = frozenset("""about above after again against also another because before being below between both could does doing
done during each either every first from further have having here into just like make made many might more most much must
need never only onto other ought over same shall should since some such than that their them then there these they this those
through under until upon very were what when where which while whom whose will with within without would your please using
used want find look check tell give show list file files code repo repository task report answer return write read search
""".split())

_WORD_RE = re.compile(r"[a-z0-9_]{4,}")
_URL_RE = re.compile(r"https?://\S+")
_REF_RE = re.compile(r"(?<![\w/.~-])((?:~|\.{1,2})?/?(?:[\w.\-]+/)*[\w.\-]*\w\.[A-Za-z][A-Za-z0-9]{0,7}):(\d+)(?![\w])")
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# An ALLOWLIST: ``find`` may be another program (Claude Code's shell runs bfs, where ``-rm`` deletes).
_FIND_OK = frozenset("""-a -amin -and -atime -cmin -ctime -d -daystart -depth -empty -executable -false -follow -group
-H -ilname -iname -inum -ipath -iregex -L -links -lname -ls -maxdepth -mindepth -mmin -mount -mtime -name -newer -not
-o -or -P -path -perm -print -print0 -printf -prune -quit -readable -regex -regextype -samefile -size -true -type
-user -wholename -writable -x -xdev -E -s""".split())
_FIND_NUMBER = re.compile(r"-\d+[A-Za-z]?")
# ``grep`` may be ugrep, which has options that run a program or write a file
_GREP_BAD_LONG = ("--filter", "--pager", "--view", "--save-config", "--config", "--decompress", "--format-open")

_FORBIDDEN_WORD = re.compile(r"\b(rm|mv|cp|chmod|chown|curl|wget|ssh|sudo|kill|tee|dd|mkfs|launchctl)\b")
_BASH_FIRST = frozenset("ls cat head tail wc grep rg find file stat pwd echo which sort uniq diff tree du date".split())
_PIPE_TARGETS = frozenset({"head", "tail", "wc", "sort", "uniq", "grep"})
_GIT_SUB = frozenset({"log", "status", "diff", "show", "branch", "rev-parse", "ls-files", "blame", "grep", "shortlog",
                      "describe"})
_GIT_BAD_TOKENS = frozenset({"-C", "-c", "config", "checkout", "reset", "clean", "push", "commit"})
# --ext-grep, --show-signature (gpg) and --help (man and its pager) start an external program
_GIT_BAD_LONG = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "--exec-path", "--config",
                 "--ext-grep", "--show-signature", "--help")
_SECRET_PATH = re.compile(r"\.env|\.ssh|\.aws|credentials|id_rsa|\.netrc|\.npmrc|keychain|\.gnupg", re.I)
_BRANCH_SAFE = frozenset({"-a", "-r", "-v", "-vv", "--list", "-l", "--show-current", "--contains", "--merged",
                          "--no-merged", "--all", "--remotes"})
_SED_SCRIPT = re.compile(r"^(\$|\d+)(,(\$|\d+))?p$")


#: Fixed vocabulary of ``bash_reject_rule`` results (ledger ``rule_detail``; never the command text).
BASH_RULES = frozenset({"dollar", "backtick", "backslash", "redirect", "pipe", "chain", "glob", "secret_path",
                        "first_word", "git_sub", "git_flag", "find_flag", "sed_flag", "sort_flag", "banned_word",
                        "newline", "paren", "parse", "brace", "comment"})
_STDERR_NULL = ("2>/dev/null", "2> /dev/null")  # the only redirect allowed: stderr to /dev/null


def _scan(cmd: str) -> tuple[list[str] | None, str | None]:
    """``(segments, None)`` or ``(None, rule)``. Splits ``cmd`` at unquoted ``|``. Rejects an unquoted
    ``; & < > * ? [ { } ( ) \\``, a ``#`` that starts a word, a newline anywhere (quoted too), and a ``$`` or
    backtick outside single quotes; a backslash is allowed only inside quotes.
    The exact tokens ``2>/dev/null`` / ``2> /dev/null`` (whitespace-bounded, unquoted) are stripped first."""
    segs, cur, quote = [], [], None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote == "'":
            if c in "\n\r\0":
                return None, "newline"  # ``ls # '<newline>cmd``: the shell ends the comment at the newline
            cur.append(c)
            if c == "'":
                quote = None
        elif c in "\n\r\0":
            return None, "newline"
        elif c == "`":
            return None, "backtick"
        elif c == "$":
            return None, "dollar"
        elif quote == '"':
            cur.append(c)
            if c == "\\":
                if i + 1 >= n or cmd[i + 1] in "\n\r\0":
                    return None, "newline"
                if cmd[i + 1] in "$`":
                    return None, "dollar" if cmd[i + 1] == "$" else "backtick"
                i += 1
                cur.append(cmd[i])
            elif c == '"':
                quote = None
        elif c in ("'", '"'):
            quote = c
            cur.append(c)
        elif c == "2" and (i == 0 or cmd[i - 1].isspace()) and any(
                cmd.startswith(t, i) and (i + len(t) == n or cmd[i + len(t)] in " \t|") for t in _STDERR_NULL):
            i += len(next(t for t in _STDERR_NULL if cmd.startswith(t, i))) - 1
        elif c == "\\":
            return None, "backslash"
        elif c in "<>":
            return None, "redirect"
        elif c == "&":
            return None, "redirect" if cmd[i + 1:i + 2] == ">" else "chain"
        elif c == ";":
            return None, "chain"
        elif c in "*?[":
            return None, "glob"
        elif c in "()":
            return None, "paren"  # zsh: =(cmd) process substitution, x(e:cmd:) glob qualifier
        elif c in "{}":
            return None, "brace"  # ``find d {-delete,-print}`` expands to two arguments
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t|"):
            return None, "comment"  # a quote inside a comment does not open a string
        elif c == "^" and (i == 0 or cmd[i - 1] in " \t|"):
            return None, "glob"  # zsh extendedglob: ``^x`` can expand to a file named like an option
        elif c == "|":
            segs.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    if quote is not None:
        return None, "parse"
    segs.append("".join(cur))
    return segs, None


def long_option_matches(arg: str, bad: tuple) -> bool:
    """``arg`` is one of ``bad``, an abbreviation of one, or starts with one (getopt accepts abbreviations)."""
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) > 2 and any(b.startswith(name) or name.startswith(b) for b in bad)


def find_arg_ok(arg: str) -> bool:
    return not arg.startswith("-") or arg in _FIND_OK or _FIND_NUMBER.fullmatch(arg) is not None


def grep_arg_ok(arg: str) -> bool:
    short = arg[1:] if arg.startswith("-") and not arg.startswith("--") else ""
    return not (arg.startswith("---") or "@" in short or "Q" in short or long_option_matches(arg, _GREP_BAD_LONG))


def tail_follows(arg: str) -> bool:
    if arg.startswith("--"):
        return long_option_matches(arg, ("--follow",))
    return arg[:1] in ("-", "+") and ("f" in arg or "F" in arg)


def _segment_rule(seg: str, first_allowed) -> str | None:
    toks = shlex.split(seg)
    if not toks:
        return "pipe"
    first, rest = toks[0], toks[1:]
    if any(_SECRET_PATH.search(t) for t in toks):  # quoting cannot split a secret name
        return "secret_path"
    if first == "git":
        if not rest or rest[0] not in _GIT_SUB or "git" not in first_allowed:
            return "git_sub"
        if any(t in _GIT_BAD_TOKENS or long_option_matches(t, _GIT_BAD_LONG)
               or (t.startswith("-") and not t.startswith("--") and "O" in t) or "%G" in t for t in rest):
            return "git_flag"
        if rest[0] == "branch":
            opts = [t for t in rest[1:]]
            if any(t.startswith("-") and t not in _BRANCH_SAFE for t in opts):
                return "git_flag"
            listing = any(t in ("--list", "-l", "--contains", "--merged", "--no-merged") for t in opts)
            if any(not t.startswith("-") for t in opts) and not listing:
                return "git_flag"
        return None
    if first == "sed":
        if "sed" not in first_allowed or len(rest) < 2 or rest[0] != "-n" or not _SED_SCRIPT.match(rest[1]):
            return "sed_flag"
        return None if all(not t.startswith("-") for t in rest[2:]) else "sed_flag"
    if first not in first_allowed or first not in _BASH_FIRST:
        return "first_word"
    flags = {t for t in rest if t.startswith("-") and t != "-"}
    if first == "find" and not all(map(find_arg_ok, rest)):
        return "find_flag"
    if first == "grep" and not all(map(grep_arg_ok, rest)):
        return "first_word"
    if first in ("sort", "uniq", "tree") and any(
            long_option_matches(f, ("--output", "--compress-program")) or (not f.startswith("--") and "o" in f)
            for f in flags if f != "-"):
        return "sort_flag"
    if first == "tree" and any(f == "-R" or (not f.startswith("--") and ("H" in f or "R" in f)) for f in flags):
        return "sort_flag"
    if first == "uniq":
        # the second positional is an output file, and BSD uniq reads ``-c`` after the first one as that file
        pos = [i for i, t in enumerate(rest) if not t.startswith("-") or t == "-"]
        if "--" in rest or (pos and pos != [len(rest) - 1]) or any(c in t for t in rest for c in "^#"):  # ``uniq -- -x out`` writes ``out``
            return "sort_flag"
    if first == "date" and any(t != "-u" and not t.startswith("+") for t in rest):  # ``date 0101`` sets the clock
        return "first_word"
    if first == "file" and any(long_option_matches(f, ("--compile",)) or (not f.startswith("--") and "C" in f)
                               for f in flags):
        return "first_word"
    if first == "rg" and any(long_option_matches(f, ("--search-zip", "--pre", "--hostname-bin"))
                             or (not f.startswith("--") and "z" in f) for f in flags):
        return "first_word"
    if first == "tail" and any(map(tail_follows, rest)):
        return "first_word"
    return None


def bash_reject_rule(cmd) -> str | None:
    """None when ``cmd`` is read-only; else the name of the rule that rejected it. Never raises.

    The strict gate below (a plain command, or a pipeline whose later stages are head/tail/wc/sort/uniq/grep;
    ``BASH_RULES``) runs first. When it rejects and ``LLM_ROUTER_BASH_READONLY`` is ``on``/``extended``,
    ``bash_readonly`` decides instead (``bash_readonly.RULES``)."""
    rule = _strict_reject_rule(cmd)
    if rule is None:
        return None
    try:
        from llm_router.proxy import bash_readonly  # here: bash_readonly imports this module
        flag = bash_readonly.mode()
        if flag == bash_readonly.FLAG_OFF:
            return rule
        return bash_readonly.reject_rule(cmd, extended=flag == bash_readonly.FLAG_EXTENDED)
    except Exception:  # noqa: BLE001 - keep the rejection
        return rule


def _strict_reject_rule(cmd) -> str | None:
    try:
        if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 2000:
            return "parse"
        if "$" in cmd:
            return "dollar"
        if _FORBIDDEN_WORD.search(cmd):
            return "banned_word"
        if _SECRET_PATH.search(cmd):
            return "secret_path"
        segs, rule = _scan(cmd)
        if rule:
            return rule
        if not segs:
            return "parse"
        first_ok = _BASH_FIRST | {"git", "sed"}
        for n, seg in enumerate(segs):
            if not seg.strip():
                return "pipe"  # `||` or a dangling pipe
            r = _segment_rule(seg, first_ok if n == 0 else _PIPE_TARGETS)
            if r:
                return r
        return None
    except Exception:  # noqa: BLE001
        return "parse"


def bash_is_readonly(cmd) -> bool:
    return bash_reject_rule(cmd) is None


def bash_detail(message) -> str | None:
    """Rule that rejected the first non-read-only Bash call in a reply (ledger ``rule_detail``). Never raises."""
    try:
        for b in (message or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash":
                inp = b.get("input")
                inp = json.loads(inp) if isinstance(inp, str) else inp
                r = bash_reject_rule(inp.get("command"))
                if r:
                    return r
    except Exception:  # noqa: BLE001
        pass
    return None


def _strings(obj, out: list, depth: int = 0) -> None:
    if depth > 12:
        return
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _strings(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _strings(v, out, depth + 1)


def _request_text(body: dict) -> str:
    out: list = []
    _strings(body.get("messages"), out)
    return "\n".join(out)


def _brief(body: dict) -> str:
    """Text of the first user message (the task brief), system reminders removed."""
    for m in body.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            parts: list = []
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, list):
                parts += [b.get("text") for b in c if isinstance(b, dict) and b.get("type") == "text"
                          and isinstance(b.get("text"), str)]
            return _REMINDER_RE.sub(" ", "\n".join(parts))
    return ""


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if w not in _STOP and not w.isdigit()}


def _repetitive(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 3]
    counts: dict[str, int] = {}
    for ln in lines:
        counts[ln] = counts.get(ln, 0) + 1
    if counts and max(counts.values()) > 8:
        return True
    words = text.split()
    run = 1
    for a, b in zip(words, words[1:]):
        run = run + 1 if a == b else 1
        if run > 8:
            return True
    if len(words) >= 40 and len({w.lower() for w in words}) / len(words) < 0.2:
        return True
    return False


def _ref_ok(path: str, line: str, request_text: str) -> bool:
    if f"{path}:{line}" in request_text:
        return True
    if os.path.isabs(path) and os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                return 1 <= int(line) <= sum(1 for _ in f)
        except OSError:
            return False
    return False


def _host_in_request(url, body: dict) -> bool:
    """WebFetch only to a host the request text already names (blocks sending read data to an arbitrary host)."""
    from urllib.parse import urlparse
    if not isinstance(url, str):
        return False
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and host in _request_text(body).lower()


def check(message: dict, body: dict) -> tuple[bool, str]:
    """``(serve, reason)`` for a local reply to an easy-class request; ``reason`` is ``"pass"`` when served,
    else an ``easy_*`` code. Run after generation, before delivery. Pure apart from reading the file system for
    an absolute ``path:LINE`` reference. Never raises."""
    try:
        blocks = [b for b in (message or {}).get("content") or [] if isinstance(b, dict)]
        texts = [str(b.get("text") or "") for b in blocks if b.get("type") == "text"]
        calls = [b for b in blocks if b.get("type") == "tool_use"]
        text = "\n".join(texts)
        # E1
        if not calls and not text.strip():
            return False, E_EMPTY
        # E2
        from llm_router.proxy.r1_gate import _PARSE_ERROR_RE
        if _PARSE_ERROR_RE.search(text):
            return False, E_PARSE_ERROR
        if _repetitive(text):
            return False, E_REPEAT
        # E3 + E4
        if calls:
            from llm_router.proxy.r1_gate import _input_ok, _offered
            offered = _offered(body)
            for c in calls:
                name = c.get("name")
                if name not in offered:
                    return False, E_UNKNOWN_TOOL
                if name not in READONLY_TOOLS:
                    return False, E_NOT_READONLY
                if not _input_ok(c.get("input"), offered[name]):
                    return False, E_INVALID_INPUT
                inp = c.get("input")
                if isinstance(inp, str):
                    inp = json.loads(inp)
                if name == "Bash" and not bash_is_readonly(inp.get("command")):
                    return False, E_BASH
                if name == "WebFetch" and not _host_in_request(inp.get("url"), body):
                    return False, E_WEBFETCH
            return True, "pass"
        # E5: a final text answer
        brief_words = _content_words(_brief(body))
        if not brief_words or not (brief_words & _content_words(text)):
            return False, E_OFF_TOPIC
        req_text = _request_text(body)
        for path, line in _REF_RE.findall(_URL_RE.sub(" ", text)):
            if not _ref_ok(path, line, req_text):
                return False, E_BAD_REF
        return True, "pass"
    except Exception:  # noqa: BLE001 - a check error must not serve unchecked output
        return False, E_CHECK_ERROR
