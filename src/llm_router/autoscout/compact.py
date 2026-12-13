"""Deterministic compactors (PLAN.md s1 "Compact format"). No model code, no I/O except list line counts (os.path only)."""
from __future__ import annotations

import os
import re

try:
    from . import constants as K
except ImportError:  # run as a script from a run dir
    import constants as K  # type: ignore

STOP = frozenset("""a an and are as at be by can code does do file files find for from function functions get how
in into is it its line lines list method methods of on or show that the there this to use used uses usages usage
what when where which who why with without implemented defined called calls bug fix test tests module class
all any each every some other others same such then than these those them they their our your you we us me my
has have had was were will would should could may might must not but also only just more most very please
look locate search searching place places part parts implement implementation logic handled handle handles
happen happens occur occurs inside within about after before between""".split())
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_OUTLINE = re.compile(
    r"^\s*(?:(?:async\s+)?def |class |function |export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const) |"
    r"(?:public|private|protected|static)\s+\w.*\(|interface |struct |enum |impl\b|fn |func |type\s+\w+\s+(?:struct|interface)|"
    r"#{1,6}\s+\S|[A-Za-z_][A-Za-z0-9_]*\s*=\s*(?:lambda|function|\())")
_GREP_LN = re.compile(r"^(.+?):(\d+):(.*)$")


def header(cls: str, path: str, n_lines: int, raw_tok: int) -> str:
    return ("[auto-scout %s %s raw=%d lines/%d tok; served compact. Need exact text? Read this file with "
            "offset/limit (ranged reads are never summarised)]" % (cls, path, n_lines, raw_tok))


def split_lines(text: str):
    ls = text.split("\n")
    if ls and ls[-1] == "":
        ls.pop()
    return ls


def weighted_terms(own: str, tool_inputs, prompts):
    """term(lower) -> weight. Own call text x3, earlier tool_inputs x2, prompts x1; frozen _STOP; <= MAX_TERMS per source."""
    w = {}
    for text, wt in ((own, 3), ("\n".join(tool_inputs or []), 2), ("\n".join(prompts or []), 1)):
        seen = []
        for t in _TOKEN.findall(text or ""):
            tl = t.lower()
            if tl in STOP or tl in seen:
                continue
            seen.append(tl)
            if len(seen) >= K.MAX_TERMS:
                break
        for tl in seen:
            w[tl] = w.get(tl, 0) + wt
    return w


def outline(lines, n: int):
    out = []
    for i, ln in enumerate(lines, 1):
        if _OUTLINE.match(ln):
            out.append((i, ln))
            if len(out) >= n:
                break
    return out


def select_windows(lines, terms: dict, max_lines: int):
    """+-CONTEXT lines around the best-scoring term lines; else the first DEFAULT_HEAD lines. -> sorted merged [(a, b)]."""
    n = len(lines)
    scored = []
    if terms:
        for i, ln in enumerate(lines, 1):
            low = ln.lower()
            s = sum(w for t, w in terms.items() if t in low)
            if s:
                scored.append((-s, i))
    covered = set()
    if scored:
        scored.sort()
        for _, i in scored:
            add = {j for j in range(max(1, i - K.CONTEXT), min(n, i + K.CONTEXT) + 1)} - covered
            if len(covered) + len(add) > max_lines:
                if not covered:
                    covered |= set(sorted(add)[:max_lines])
                break
            covered |= add
    else:
        covered = set(range(1, min(n, K.DEFAULT_HEAD, max_lines) + 1))
    return merge_ranges(sorted(covered))


def merge_ranges(nums_or_ranges):
    """sorted line numbers or [(a,b)] -> merged adjacent/overlapping [(a,b)]."""
    rs = []
    for x in nums_or_ranges:
        a, b = (x, x) if isinstance(x, int) else x
        if rs and a <= rs[-1][1] + 1:
            rs[-1] = (rs[-1][0], max(rs[-1][1], b))
        else:
            rs.append((a, b))
    return rs


def render_view(cls: str, path: str, lines, ranges, outline_n: int, raw_tok: int) -> str:
    out = [header(cls, path, len(lines), raw_tok), "OUTLINE"]
    out += ["%s:%d: %s" % (path, i, ln) for i, ln in outline(lines, outline_n)] or ["(none)"]
    out.append("WINDOWS")
    omitted, prev = [], 0
    for a, b in ranges:
        if a > prev + 1:
            omitted.append("%d-%d" % (prev + 1, a - 1))
        out += ["%s:%d: %s" % (path, i, lines[i - 1]) for i in range(a, b + 1)]
        prev = b
    if prev < len(lines):
        omitted.append("%d-%d" % (prev + 1, len(lines)))
    out.append("OMITTED: lines " + ", ".join(omitted) if omitted else "OMITTED: none")
    return "\n".join(out)


def fits(compact: str, raw_tok: int) -> bool:
    t = K.est_tokens(compact)
    return t <= min(K.COMPACT_CAP, int(K.COMPACT_RATIO * raw_tok))


def compact_view(cls: str, path: str, raw_text: str, terms: dict, ranges_fn=None):
    """-> (compact_text | None, info). ranges_fn(lines, max_lines) -> [(a,b)] overrides the EXT window selector (QW)."""
    lines = split_lines(raw_text)
    raw_tok = K.est_tokens(raw_text)
    for outline_n, win_n in K.SHRINK_STEPS:
        ranges = ranges_fn(lines, win_n) if ranges_fn else select_windows(lines, terms, win_n)
        c = render_view(cls, path, lines, ranges, outline_n, raw_tok)
        if fits(c, raw_tok):
            return c, {"raw_tok": raw_tok, "compact_tok": K.est_tokens(c), "step": (outline_n, win_n)}
    return None, {"raw_tok": raw_tok, "reason": "over_cap"}


def parse_grep(text: str):
    """Grep/rg content rows `path:line:text` -> [(path, line, text)] or None if any row is not that shape (context rows, -c, etc.)."""
    rows = []
    for ln in split_lines(text):
        m = _GREP_LN.match(ln)
        if not m:
            return None
        rows.append((m.group(1), int(m.group(2)), m.group(3)))
    return rows


def compact_grep(path_label: str, raw_text: str):
    rows = parse_grep(raw_text)
    raw_tok = K.est_tokens(raw_text)
    if not rows:
        return None, {"raw_tok": raw_tok, "reason": "grep_unparsed"}
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    counts = {}
    for p, _, _ in rows:
        counts[p] = counts.get(p, 0) + 1
    shown = rows[:K.GREP_MAX]
    out = [header("grep", path_label, len(rows), raw_tok), "COUNTS"]
    out += ["%s: %d" % (p, c) for p, c in sorted(counts.items())]
    out.append("MATCHES")
    out += ["%s:%d: %s" % r for r in shown]
    out.append("OMITTED: %d more matches" % (len(rows) - len(shown)) if len(rows) > len(shown) else "OMITTED: none")
    c = "\n".join(out)
    return (c, {"raw_tok": raw_tok, "compact_tok": K.est_tokens(c)}) if fits(c, raw_tok) else \
        (None, {"raw_tok": raw_tok, "reason": "over_cap"})


def compact_list(path_label: str, rows, raw_text: str, cwd: str = ""):
    """Sorted path rows <= LIST_MAX, each with its line count when it is a readable file under cwd (R7 list_files rule)."""
    raw_tok = K.est_tokens(raw_text)
    rows = sorted(r for r in rows if r.strip())
    if not rows:
        return None, {"raw_tok": raw_tok, "reason": "empty"}
    shown = rows[:K.LIST_MAX]
    out = [header("list", path_label, len(rows), raw_tok), "ROWS"]
    for r in shown:
        p = r if os.path.isabs(r) else os.path.join(cwd or ".", r)
        n = None
        try:
            if os.path.isfile(p) and os.path.getsize(p) <= 2_000_000:
                with open(p, "rb") as f:
                    n = f.read().count(b"\n")
        except OSError:
            n = None
        out.append("%s\t%s" % (r, "%d lines" % n if n is not None else "-"))
    out.append("OMITTED: %d more rows" % (len(rows) - len(shown)) if len(rows) > len(shown) else "OMITTED: none")
    c = "\n".join(out)
    return (c, {"raw_tok": raw_tok, "compact_tok": K.est_tokens(c)}) if fits(c, raw_tok) else \
        (None, {"raw_tok": raw_tok, "reason": "over_cap"})
