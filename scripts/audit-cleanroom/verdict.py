#!/usr/bin/env python3
"""TEMPORARY (audit 2026-12-18, brief A1-CI). Fails the job when the probe recorded a hard failure."""
import os
import sys
from pathlib import Path

out = Path(os.environ.get("AUDIT_OUT") or "audit-out")
verdict = out / "verdict.txt"
if not verdict.is_file() or not (out / "result.json").is_file():
    print("FAIL: the probe wrote no result")
    sys.exit(1)
lines = [line for line in verdict.read_text(encoding="utf-8").splitlines() if line.strip()]
for line in lines:
    print("FAIL " + line.encode("ascii", "replace").decode("ascii"))
print(f"hard failures: {len(lines)}")
sys.exit(1 if lines else 0)
