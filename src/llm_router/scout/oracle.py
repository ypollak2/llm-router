"""ORACLE arm (PREREG-v4 R5, v4.1 item 1): a perfect, zero-cost scout that answers ONLY the question asked, from the
current workdir. It has no task metadata: no oracle_hint, no reference-solution content, no future-round content.

* run_tests: the real run (exit code, failing ids, error lines).
* search / list_usages: ripgrep-style fixed-string, case-sensitive matches (<= 40) of the literal pattern/symbol: the
  quoted/backticked spans of the question, else the question itself when it is one token, else the identifier tokens
  (as for locate).
* locate: fixed-string, case-sensitive matches (<= 40) of the identifier tokens of the question (every token matching
  ``[A-Za-z_][A-Za-z0-9_]{2,}``, minus stop words, first occurrence order).
* read_summarize: the requested lines verbatim with numbers (<= 200 lines).

Results go through the same validator as every delegate; a question with no match fails (s is measured, not assumed).
"""

from __future__ import annotations

import re
from pathlib import Path

from llm_router.scout import tools
from llm_router.scout.validate import Parsed, Verdict, error_lines, failed, failing_ids, file_lines, rel, \
    validate_paths, validate_tests

MAX_MATCHES = 40
MAX_READ_LINES = 200
MAX_TERMS = 12
_STOP = frozenset("""a an and are as at be by can code does do file files find for from function functions get how
in into is it its line lines list method methods of on or show that the there this to use used uses usages usage
what when where which who why with without implemented defined called calls bug fix test tests module class
all any each every some other others same such then than these those them they their our your you we us me my
has have had was were will would should could may might must not but also only just more most very please
look locate search searching place places part parts implement implementation logic handled handle handles
happen happens occur occurs inside within about after before between""".split())
_SPAN = re.compile(r"`([^`\n]{2,80})`|\"([^\"\n]{2,80})\"|'([^'\n]{2,80})'")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def identifier_terms(question: str) -> list[str]:
    """v4.1 locate rule: tokens matching [A-Za-z_][A-Za-z0-9_]{2,}, minus stop words (case-insensitive), deduplicated in
    first-occurrence order, at most MAX_TERMS."""
    out = [t for t in _TOKEN.findall(question or "") if t.lower() not in _STOP]
    return list(dict.fromkeys(out))[:MAX_TERMS]


def literal_terms(question: str) -> list[str]:
    """v4.1 search/list_usages rule: the literal pattern(s) of the question."""
    q = (question or "").strip()
    spans = [next(g for g in m.groups() if g) for m in _SPAN.finditer(q)]
    if spans:
        return list(dict.fromkeys(spans))[:5]
    if q and not any(c.isspace() for c in q):
        return [q.removesuffix("()")]
    return identifier_terms(q)


def answer(kind: str, question: str, paths: list[str] | None, root: Path, test_cmd: str | None) -> Verdict:
    root = root.resolve()
    if kind == "run_tests":
        if not test_cmd:
            return Verdict(False, "no test command configured", failed("no test command configured"))
        rc, out, secs = tools.run_tests(test_cmd, root)
        ids = failing_ids(out)
        p = Parsed(answer=f"Visible tests ran in {secs:.1f} s: exit code {rc}, {len(ids)} failing.",
                   exit_code=rc, failing=ids, errors=error_lines(out))
        return validate_tests(p, rc, out)
    if kind == "read_summarize":
        specs = list(paths or [])
        if not specs:
            specs = [m.group(0) for m in re.finditer(r"[\w./\-]+\.[A-Za-z0-9]{1,6}(?::\d+(?:-\d+)?)?", question)
                     if (root / tools.split_range(m.group(0))[0]).is_file()]
        if not specs:
            return Verdict(False, "read_summarize needs paths", failed("read_summarize needs paths"))
        entries, labels = [], []
        for spec in specs:
            path, a, b = tools.split_range(spec)
            resolved, why = tools.resolve_paths([path], root)
            if why or not resolved[0].is_file():
                why = why or f"not a file: {path[:80]}"
                return Verdict(False, why, failed(why))
            lines = file_lines(resolved[0])
            a, b = (a or 1), min(b or len(lines), len(lines))
            r = rel(resolved[0], root)
            room = MAX_READ_LINES - len(entries)
            b = min(b, a + room - 1)
            if room <= 0 or a > b:
                continue
            labels.append(f"{r}:{a}-{b}")
            entries += [(r, i, lines[i - 1]) for i in range(a, b + 1)]
        return validate_paths("Verbatim lines (numbered): " + ", ".join(labels) + ".", entries, root)
    # locate / search / list_usages
    under, why = tools.resolve_paths(paths, root)
    if why:
        return Verdict(False, why, failed(why))
    ts = identifier_terms(question) if kind == "locate" else literal_terms(question)
    if not ts:
        return Verdict(False, "no search terms in the question", failed("no search terms in the question"))
    matches, total = tools.grep(root, ts, under or None, limit=MAX_MATCHES, ignore_case=False)
    shown = f"{len(matches)} shown" + (f" of {total}" if total > len(matches) else "")
    return validate_paths(f"Text matches for {', '.join(repr(t) for t in ts)}: {shown}.", matches, root)
