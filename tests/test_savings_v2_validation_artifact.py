"""``savings_v2.VALIDATION`` is tied to the validation artifact, never set by hand.

The coordinator adds ``docs/measurements/savings-v2-validation-20261208.json`` (with a ``verdict`` field)
in the commit that may move the constant to ``"PASS"``. Until the file exists the constant must say
UNVALIDATED; once it exists they must agree, so a stale constant or a stale file fails here.
"""
from __future__ import annotations

import json
from pathlib import Path

from llm_router.proxy import savings_v2

ARTIFACT = Path(__file__).resolve().parents[1] / "docs" / "measurements" / "savings-v2-validation-20261208.json"


def test_validation_constant_follows_the_artifact():
    if ARTIFACT.exists():
        verdict = json.loads(ARTIFACT.read_text(encoding="utf-8"))["verdict"]
        assert savings_v2.VALIDATION == verdict
    else:
        assert savings_v2.VALIDATION == "UNVALIDATED"
