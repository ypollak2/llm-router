"""Analysis-side shape check (PLAN.md s1, review N4): a `served` ledger row whose bytes are absent from the stream's
tool_result of the same tool_use_id = shape_rejected (infra defect). Not used inside the hook."""
from __future__ import annotations

import hashlib
import re

_PREFIX = re.compile(r"^\s*\d+\t")


def strip_read_prefix(text: str) -> str:
    return "\n".join(_PREFIX.sub("", ln, count=1) for ln in text.split("\n"))


def sha16(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def visible_matches(tool: str, visible: str, served_sha16: str) -> bool:
    """Model-visible bytes == served bytes (Read: after removing the `N\\t` prefixes the CLI adds to every line)."""
    cands = [visible]
    if tool == "Read":
        cands = [strip_read_prefix(visible)]
    cands += [c.rstrip("\n") for c in cands]
    return any(sha16(c) == served_sha16 for c in cands)


def check_served(rows, tool_results):
    """rows: ledger rows; tool_results: {tool_use_id: model-visible text}. -> {"served": n, "rejected": [ids], "missing": [ids]}."""
    served = [r for r in rows if r.get("decision") == "served"]
    rejected, missing = [], []
    for r in served:
        tid = r.get("tool_use_id")
        if tid not in tool_results:
            missing.append(tid)
        elif not visible_matches(r.get("tool"), tool_results[tid], r.get("served_sha16")):
            rejected.append(tid)
    return {"served": len(served), "rejected": rejected, "missing": missing}
