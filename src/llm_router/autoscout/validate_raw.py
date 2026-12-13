"""V3 size, V4 injection guard, V5 deadline for the extractive output (PLAN.md s8 item 6). Lines are verbatim from raw."""
from __future__ import annotations

import time

try:
    from . import constants as K
except ImportError:
    import constants as K  # type: ignore


class ModelError(Exception):
    """Raised by the QW selector; lives here so EXT never imports the model module (urllib)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def check(compact, raw_text: str, raw_tok: int, deadline: float = None):
    """-> (ok, reason). deadline is a time.monotonic() value."""
    if not compact:
        return False, "V3_empty"
    ct = K.est_tokens(compact)
    if ct > min(K.COMPACT_CAP, int(K.COMPACT_RATIO * raw_tok)):
        return False, "V3_oversize"
    # V4: raw content must not be able to forge our own marker, and the header must be the first line
    if K.HEADER_MARK in raw_text:
        return False, "V4_marker_in_raw"
    if not compact.startswith(K.HEADER_MARK):
        return False, "V4_no_header"
    if deadline is not None and time.monotonic() > deadline:
        return False, "V5_deadline"
    return True, "ok"
