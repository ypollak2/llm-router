"""Edit-intent protection P1-P5 on the per-session state file (PLAN.md s1). The transcript is never read."""
from __future__ import annotations

import json
import os

try:
    from . import calls as CA, constants as K
except ImportError:
    import calls as CA  # type: ignore
    import constants as K  # type: ignore

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


class StateCorrupt(Exception):
    pass


def new_state():
    return {"v": 1, "has_prompt": False, "prompts": [], "edited": [], "written": [], "viewed": [], "inputs": [], "n": 0}


def state_path(state_dir: str, session_id: str) -> str:
    safe = "".join(c for c in (session_id or "nosid") if c.isalnum() or c in "-_") or "nosid"
    return os.path.join(state_dir, safe + ".json")


def load(path: str):
    """-> state dict, or None if the file is missing. Raises StateCorrupt."""
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            st = json.load(f)
        if not isinstance(st, dict) or st.get("v") != 1 or not all(
                isinstance(st.get(k), list) for k in ("prompts", "edited", "written", "viewed", "inputs")):
            raise ValueError("bad shape")
        return st
    except (OSError, ValueError) as e:
        raise StateCorrupt(str(e))


def save(path: str, st: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def add_prompt(st: dict, prompt: str) -> None:
    st["has_prompt"] = True
    st["prompts"].append(str(prompt or "")[:K.STATE_PROMPT_MAX])
    st["n"] += 1


def record_tool(st: dict, tool: str, tin: dict, cwd: str, viewed_path: str = "") -> None:
    """State update for ANY PostToolUse event (including Edit/Write and raw-served calls)."""
    tin = tin if isinstance(tin, dict) else {}
    st["n"] += 1
    if tool in EDIT_TOOLS:
        p = CA.norm(str(tin.get("file_path") or tin.get("notebook_path") or ""), cwd)
        if p and p not in st["edited"]:
            st["edited"].append(p)
    elif tool == "Bash":
        for p in CA.bash_write_paths(str(tin.get("command") or ""), cwd):
            if p not in st["written"]:
                st["written"].append(p)
    if viewed_path and viewed_path not in st["viewed"]:
        st["viewed"].append(viewed_path)
    own = " ".join(str(v) for v in tin.values() if isinstance(v, str))[:300]
    if own:
        st["inputs"] = (st["inputs"] + [own])[-50:]


def decide(st, path: str, raw_tok: int, ranged: bool, is_path: bool = True):
    """-> (ok, reason). st None => RAW (no state). is_path False for non-file views (git show etc.): P1-P3 keyed on the string."""
    if st is None:
        return False, "no_state"
    if not st.get("has_prompt"):
        return False, "no_prompt_state"
    if ranged:
        return False, "P4_ranged"
    if raw_tok < K.T_MIN:
        return False, "P5_small"
    if is_path and path:
        base = os.path.basename(path)
        for pr in st["prompts"]:
            if path in pr or (base and base in pr):
                return False, "P1_prompt_names_path"
        if path in st["edited"] or path in st["written"]:
            return False, "P2_edit_target"
    if path and path in st["viewed"]:
        return False, "P3_repeat_view"
    return True, "ok"
