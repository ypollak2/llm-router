"""Write-only append ledger (never raises)."""
from __future__ import annotations

import json
import os
import time


def append(path: str, row: dict) -> bool:
    try:
        row = dict(row)
        row.setdefault("t", round(time.time(), 3))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except Exception:  # noqa: BLE001
        return False
