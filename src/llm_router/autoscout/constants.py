"""Frozen D3 constants (PLAN.md s1, s4). Never tuned on outcome data."""
from __future__ import annotations

T_MIN = 1200            # est tokens (chars/4) of the raw result below which nothing is served (P5)
COMPACT_CAP = 2000      # est tokens
COMPACT_RATIO = 0.5     # compact must be <= 0.5 x raw
OUTLINE_MAX = 60
WINDOW_LINES_MAX = 200
GREP_MAX = 40
LIST_MAX = 300
CONTEXT = 3
DEFAULT_HEAD = 120
SHRINK_STEPS = ((60, 200), (40, 150), (30, 100), (20, 60), (10, 40))   # (outline, window lines), first that fits
MAX_RANGES = 12
MAX_TERMS = 12
QW_RAW_MAX_TOKENS = 60000
HOOK_DEADLINE_S = 90
LOCK_WAIT_S = 30
QW_CALL_TIMEOUT_S = 60
OLLAMA_URL = "http://127.0.0.1:11435"
QW_MODEL = "qwen4:q2kxl"
QW_NUM_CTX = 131072
LOCK_PATH = "/private/tmp/scout-ollama.lock"
HARNESS_TAG = "condense-R5 scout"
HEADER_MARK = "[auto-scout "
STATE_PROMPT_MAX = 20000


def est_tokens(text: str) -> int:
    return -(-len(text) // 4)   # ceil, = scout.validate.est_tokens
