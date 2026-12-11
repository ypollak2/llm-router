"""Scout result format, parser and finish-or-discard validator (PREREG-v4 R5, deterministic, no model).

Frozen result format (what Claude receives on success)::

    <short answer>

    GROUNDING:
    <path>:<line>: <quoted line>          # locate / search / list_usages / read_summarize
    exit_code: <N>                         # run_tests
    failing: <test id>
    error: <error line>

Validation (every rule must hold, else the call is discarded and Claude gets ``SCOUT FAILED (<reason>). Do this
sub-task yourself.``):

* path entries: the path resolves inside the workdir (``write_policy.contain``) and is a file; the line number exists;
  the quoted line equals the file line after whitespace normalisation; at least one entry.
* run_tests: the reported exit code equals the real one; every reported failing id appears in the real output; every
  failing id of the real output appears in the report (``failing_ids`` plus ``summary_gate.extract``/``missing`` test
  facts); every reported error line appears in the real output.

Every entry the delegate cited is validated; the rendered result is then capped at ``MAX_TOKENS`` estimated tokens
(``ceil(len / 4)``) by dropping trailing path entries (a note says how many) or trailing error lines. A run_tests report
whose exit code and failing ids alone exceed the cap is invalid (a failing id would be lost).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from llm_router.proxy import summary_gate
from llm_router.write_policy import contain

KINDS = ("locate", "search", "list_usages", "run_tests", "read_summarize", "list_files")
DETERMINISTIC_KINDS = ("list_files",)   # PREREG-v5 R7: answered by the server itself in every arm (no delegate)
NONE_VALUES = ("none", "(none)", "-", "n/a", "none.")
MAX_TOKENS = 2000
MAX_CHARS = MAX_TOKENS * 4
MAX_ANSWER_CHARS = 2000
FAILED_TMPL = "SCOUT FAILED ({reason}). Do this sub-task yourself."
SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", ".llm-router-codex-tmp"})

_ENTRY = re.compile(r"^(?P<path>[^\s:`][^:\n]*?):(?P<line>\d+):[ \t]?(?P<quote>.*)$")
_BULLET = re.compile(r"^\s*(?:[-*]\s+|\d+[.)]\s+)")
_HEADER = re.compile(r"^\s*(?:#+\s*)?\**GROUNDING\**\s*:?\s*\**\s*$", re.I)
_ANSWER = re.compile(r"^\s*\**ANSWER\**\s*:\s*", re.I)


def failed(reason: str) -> str:
    return FAILED_TMPL.format(reason=" ".join(str(reason).split())[:160] or "error")


def est_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


def norm(s: str) -> str:
    return " ".join(s.split())


def file_lines(path: Path) -> list[str]:
    """Lines of a text file, numbered from 1 the way ``grep -n`` numbers them (split on ``\\n`` only)."""
    text = path.read_bytes().decode("utf-8", errors="replace")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root.resolve()))
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------- test output facts

_UNITTEST = re.compile(r"^(?:FAIL|ERROR): (\S+ \([^)]*\))", re.M)
_TAP = re.compile(r"^\s*not ok \d+ - (.+)$", re.M)
_PYTEST = re.compile(r"^(?:FAILED|ERROR) (\S+::.+?)(?: - .*)?$", re.M)
_ID_PREFIX = re.compile(r"^(?:FAIL(?:ED)?|ERROR)\s*:?\s+|^not ok(?:\s+\d+)?\s*-?\s*")


def failing_ids(out: str) -> list[str]:
    """Core failing test ids of a unittest / node-TAP / pytest run (same patterns as evidence/r3/bin/dry_check.py,
    without the FAIL/ERROR/not-ok prefix), de-duplicated, first-seen order."""
    ids = [m.group(1) for m in _UNITTEST.finditer(out)]
    ids += [m.group(1).strip() for m in _TAP.finditer(out)]
    ids += [m.group(1) for m in _PYTEST.finditer(out)]
    seen: list[str] = []
    for i in ids:
        if i not in seen:
            seen.append(i)
    return seen


def core_id(entry: str) -> str:
    return norm(_ID_PREFIX.sub("", entry.strip(), count=1))


def error_lines(out: str, limit: int = 12) -> list[str]:
    """Error lines of a test run (``summary_gate.extract`` error facts), at most ``limit``."""
    return list(summary_gate.extract(out)["error"].values())[:limit]


# --------------------------------------------------------------------------- parse / render


@dataclass
class Parsed:
    answer: str = ""
    entries: list[tuple[str, int, str]] = field(default_factory=list)   # (path as cited, line, quote)
    exit_code: int | None = None
    failing: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    has_header: bool = False


def parse(text: str, kind: str) -> Parsed:
    """Parse a delegate's reply. Lenient about bullets, code fences and an ``ANSWER:`` label; strict about entries."""
    p = Parsed()
    lines = (text or "").replace("\r\n", "\n").split("\n")
    idx = next((i for i, ln in enumerate(lines) if _HEADER.match(ln)), None)
    head, body = (lines, []) if idx is None else (lines[:idx], lines[idx + 1:])
    p.has_header = idx is not None
    ans = "\n".join(ln for ln in head if ln.strip() not in ("```", "```text")).strip()
    p.answer = _ANSWER.sub("", ans, count=1).strip()
    for raw in body:
        ln = raw.strip()
        if not ln or ln.startswith("```"):
            continue
        ln = _BULLET.sub("", ln, count=1)
        if kind == "run_tests":
            low = ln.lower()
            if low.startswith("exit_code") or low.startswith("exit code"):
                m = re.search(r"-?\d+", ln.split(":", 1)[-1] if ":" in ln else ln)
                if m:
                    p.exit_code = int(m.group(0))
            elif low.startswith("failing:"):
                v = ln.split(":", 1)[1].strip().strip("`")
                if v and v.lower() not in NONE_VALUES:
                    p.failing.append(v)
            elif low.startswith("error:"):
                v = ln.split(":", 1)[1].strip().strip("`")
                if v and v.lower() not in NONE_VALUES:   # "error: none" = no error lines, not a quote (v5 fix)
                    p.errors.append(v)
            continue
        m = _ENTRY.match(ln)
        if m:
            p.entries.append((m.group("path").strip().strip("`"), int(m.group("line")), m.group("quote")))
    return p


def _cap_answer(answer: str) -> str:
    answer = answer.strip()
    return answer if len(answer) <= MAX_ANSWER_CHARS else answer[:MAX_ANSWER_CHARS].rstrip() + " [...]"


def render_paths(answer: str, entries: list[tuple[str, int, str]]) -> str:
    """Render answer + GROUNDING, dropping trailing entries to stay within ``MAX_CHARS``."""
    head = _cap_answer(answer)
    out = (head + "\n\n" if head else "") + "GROUNDING:\n"
    shown = 0
    for path, line, quote in entries:
        row = f"{path}:{line}: {quote}\n"
        if len(out) + len(row) > MAX_CHARS - 80:
            break
        out += row
        shown += 1
    if shown < len(entries):
        out += f"(+{len(entries) - shown} more entries not shown: {MAX_TOKENS}-token cap)\n"
    return out.rstrip("\n")


def render_tests(answer: str, exit_code: int, failing: list[str], errors: list[str]) -> str:
    """Render a run_tests result. Error lines are dropped from the end to fit ``MAX_CHARS``; ``""`` when the exit code
    and failing ids alone do not fit (the report is then invalid: a failing id would be lost)."""
    head = _cap_answer(answer)
    out = (head + "\n\n" if head else "") + "GROUNDING:\n"
    out += "".join(f"{row}\n" for row in [f"exit_code: {exit_code}"] + [f"failing: {f}" for f in failing])
    if len(out) > MAX_CHARS - 80:
        return ""
    for i, e in enumerate(errors):
        row = f"error: {e}\n"
        if len(out) + len(row) > MAX_CHARS - 80:
            out += f"(+{len(errors) - i} more error lines not shown: {MAX_TOKENS}-token cap)\n"
            break
        out += row
    return out.rstrip("\n")


# --------------------------------------------------------------------------- validate


@dataclass
class Verdict:
    valid: bool
    reason: str = ""
    text: str = ""          # the exact text returned to Claude


def _quote_ok(quote: str, actual: str) -> bool:
    q = norm(quote)
    if q == norm(actual):
        return True
    if len(q) >= 2 and q[0] == q[-1] == "`":
        return norm(q[1:-1]) == norm(actual)
    return False


def check_entries(entries: list[tuple[str, int, str]], root: Path) -> tuple[list[tuple[str, int, str]], str]:
    """Validate path entries; returns (normalised entries with workdir-relative paths and the real line, reason)."""
    out: list[tuple[str, int, str]] = []
    cache: dict[Path, list[str]] = {}
    for path, line, quote in entries:
        resolved, why = contain(path, root)
        if resolved is None:
            return [], f"path not in workdir: {path[:80]} ({why})"
        if not resolved.is_file():
            return [], f"no such file: {path[:80]}"
        if resolved not in cache:
            try:
                cache[resolved] = file_lines(resolved)
            except OSError as exc:
                return [], f"unreadable file: {path[:80]} ({type(exc).__name__})"
        lines = cache[resolved]
        if not 1 <= line <= len(lines):
            return [], f"line {line} does not exist in {path[:80]} ({len(lines)} lines)"
        if not _quote_ok(quote, lines[line - 1]):
            return [], f"quote mismatch at {path[:80]}:{line}"
        out.append((rel(resolved, root), line, lines[line - 1].rstrip()))
    return out, ""


def validate_paths(answer: str, entries: list[tuple[str, int, str]], root: Path) -> Verdict:
    """Validate and render a locate/search/list_usages/read_summarize result (entries after the cap)."""
    if not entries:
        return Verdict(False, "no grounding entries", failed("no grounding entries"))
    checked, why = check_entries(entries, root)
    if why:
        return Verdict(False, why, failed(why))
    return Verdict(True, "", render_paths(answer, checked))


def render_listing(answer: str, rows: list[tuple[str, int]]) -> str:
    """Render a list_files result: answer + ``FILES:`` block of ``<path> (<n> lines)``, capped at ``MAX_CHARS``."""
    out = _cap_answer(answer) + "\n\nFILES:\n"
    shown = 0
    for path, n in rows:
        row = f"{path} ({n} lines)\n"
        if len(out) + len(row) > MAX_CHARS - 80:
            break
        out += row
        shown += 1
    if shown < len(rows):
        out += f"(+{len(rows) - shown} more files not shown: {MAX_TOKENS}-token cap)\n"
    return out.rstrip("\n")


def validate_listing(answer: str, rows: list[tuple[str, int]], root: Path) -> Verdict:
    """list_files: every listed path is a contained file with exactly the stated line count; at least one row."""
    if not rows:
        return Verdict(False, "no files found", failed("no files found"))
    for path, n in rows:
        resolved, why = contain(path, root)
        if resolved is None or not resolved.is_file():
            why = f"no such file: {path[:80]}"
            return Verdict(False, why, failed(why))
        try:
            real = len(file_lines(resolved))
        except OSError as exc:
            why = f"unreadable file: {path[:80]} ({type(exc).__name__})"
            return Verdict(False, why, failed(why))
        if real != n:
            why = f"line count mismatch for {path[:80]}"
            return Verdict(False, why, failed(why))
    return Verdict(True, "", render_listing(answer, rows))


def validate_tests(p: Parsed, real_rc: int, real_out: str) -> Verdict:
    """Validate a run_tests report against the real run."""
    if p.exit_code is None:
        return Verdict(False, "no exit_code reported", failed("no exit_code reported"))
    if p.exit_code != real_rc:
        why = f"wrong exit code: reported {p.exit_code}, real {real_rc}"
        return Verdict(False, why, failed(why))
    out_n = norm(real_out)
    for f in p.failing:
        c = core_id(f)
        if not c or c not in out_n:
            why = f"reported test id not in real output: {f[:80]}"
            return Verdict(False, why, failed(why))
    for e in p.errors:
        if norm(e) not in out_n:
            why = f"reported error line not in real output: {e[:80]}"
            return Verdict(False, why, failed(why))
    reported = norm(" \n ".join(p.failing))
    for rid in failing_ids(real_out):
        if norm(rid) not in reported:
            why = f"failing test missing from report: {rid[:80]}"
            return Verdict(False, why, failed(why))
    facts = summary_gate.extract(real_out)
    # test facts only; pytest node ids are dropped (summary_gate takes them from PASSED lines too), and so is a fact the
    # gate cannot find in its own source (``test_parse`` from ``(test_parse.ParseTests)``: extracted at a word
    # boundary, but ``missing`` refuses a match followed by ``.word``), since no report could ever satisfy it.
    facts = {k: ({kk: vv for kk, vv in facts[k].items() if "::" not in kk} if k == "test" else {})
             for k in summary_gate.KINDS}
    unmatchable = set(summary_gate.missing(facts, real_out)["test"])
    facts["test"] = {kk: vv for kk, vv in facts["test"].items() if kk not in unmatchable}
    miss = summary_gate.missing(facts, " \n ".join(p.failing))["test"]
    if miss:
        why = f"failing test missing from report: {miss[0][:80]}"
        return Verdict(False, why, failed(why))
    text = render_tests(p.answer, real_rc, p.failing, p.errors)
    if not text:
        return Verdict(False, "report exceeds the token cap", failed("report exceeds the token cap"))
    return Verdict(True, "", text)
