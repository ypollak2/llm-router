"""ORACLE arm (PREREG-v4 R5): a perfect, zero-cost scout.

* run_tests: the real run (exit code, failing ids, error lines).
* locate / search / list_usages: the task's ``oracle_hint`` (reference-fix file:line ranges with their CURRENT lines)
  plus deterministic fixed-string matches (<= 40) of the terms named in the question.
* read_summarize: the requested lines verbatim with numbers (<= 200 lines).

Results go through the same validator as every delegate, so they validate by construction.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from llm_router.scout import tools
from llm_router.write_policy import contain
from llm_router.scout.validate import (Parsed, Verdict, error_lines, failed, failing_ids, file_lines, rel,
                                       validate_paths, validate_tests)

MAX_MATCHES = 40
MAX_READ_LINES = 200
_STOP = frozenset("""a an and are as at be by can code does do file files find for from function functions get how
in into is it its line lines list method methods of on or show that the there this to use used uses usages usage
what when where which who why with without implemented defined called calls bug fix test tests module class""".split())
_SPAN = re.compile(r"`([^`\n]{2,80})`|\"([^\"\n]{2,80})\"|'([^'\n]{2,80})'")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?")


def terms(question: str) -> list[str]:
    """Search terms named in a question: quoted/backticked spans, else code-like identifiers, else content words."""
    spans = [next(g for g in m.groups() if g) for m in _SPAN.finditer(question)]
    if spans:
        return list(dict.fromkeys(spans))[:5]
    idents = []
    for m in _IDENT.finditer(question):
        t = m.group(0).removesuffix("()")
        if len(t) >= 3 and ("_" in t or "." in t or re.search(r"[a-z][A-Z]", t) or m.group(0).endswith("()")):
            idents.append(t)
    if idents:
        return list(dict.fromkeys(idents))[:5]
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]*", question) if len(w) >= 4 and w.lower() not in _STOP]
    return list(dict.fromkeys(words))[:5]


def load_hint(tasks_json: str | None, task_id: str | None) -> dict:
    if not tasks_json or not task_id:
        return {}
    try:
        data = json.loads(Path(tasks_json).read_text())
    except (OSError, ValueError):
        return {}
    tasks = data.get("tasks", data) if isinstance(data, dict) else data
    for t in tasks if isinstance(tasks, list) else []:
        if isinstance(t, dict) and t.get("id") == task_id:
            return t.get("oracle_hint") or {}
    return {}


def hint_entries(hint: dict, root: Path) -> tuple[list[tuple[str, int, str]], list[str]]:
    """Current lines of the reference-fix ranges that exist in the workdir (new-file ``0-0`` ranges are skipped)."""
    entries, labels = [], []
    for path, ranges in sorted((hint.get("solution_hunks_orig_lines") or {}).items()):
        f, _why = contain(path, root)
        if f is None or not f.is_file():
            continue
        lines = file_lines(f)
        for r in ranges:
            try:
                a, b = (int(x) for x in str(r).split("-", 1))
            except ValueError:
                continue
            a, b = max(a, 1), min(b, len(lines))
            if a > b:
                continue
            labels.append(f"{path}:{a}-{b}")
            entries += [(path, i, lines[i - 1]) for i in range(a, b + 1)]
    return entries, labels


def answer(kind: str, question: str, paths: list[str] | None, root: Path, hint: dict,
           test_cmd: str | None) -> Verdict:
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
    ts = terms(question)
    matches, total = tools.grep(root, ts, under or None, limit=MAX_MATCHES)
    h_entries, h_labels = hint_entries(hint, root)
    parts = []
    if h_labels:
        parts.append("Reference-fix locations (current lines): " + ", ".join(h_labels) + ".")
    shown = f"{len(matches)} shown" + (f" of {total}" if total > len(matches) else "")
    parts.append(f"Text matches for {', '.join(repr(t) for t in ts) or '(no terms)'}: {shown}.")
    seen = set()
    entries = []
    for e in h_entries + matches:
        if (e[0], e[1]) not in seen:
            seen.add((e[0], e[1]))
            entries.append(e)
    return validate_paths(" ".join(parts), entries, root)
