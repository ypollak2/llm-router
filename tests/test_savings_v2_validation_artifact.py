"""``savings_v2.VALIDATION`` is tied to the validation artifact, never set by hand.

``docs/measurements/savings-v2-validation-20261208.json`` carries the pre-registered verdict
(``PASS`` or ``FAIL``) of the D-OFF1 validation. The artifact must exist, the constant must be one of
the two verdicts, and it must equal the artifact's verdict: a stale constant, a stale file or a deleted
file fails here. The constant can become ``"PASS"`` only through a new artifact that says so.
"""
from __future__ import annotations

import json
from pathlib import Path

from llm_router.proxy import savings_v2

ARTIFACT = Path(__file__).resolve().parents[1] / "docs" / "measurements" / "savings-v2-validation-20261208.json"


def test_validation_constant_follows_the_artifact():
    assert ARTIFACT.is_file(), f"validation artifact missing: {ARTIFACT}"
    verdict = json.loads(ARTIFACT.read_text(encoding="utf-8"))["verdict"]
    assert verdict in {"PASS", "FAIL"}
    assert savings_v2.VALIDATION in {"PASS", "FAIL"}
    assert savings_v2.VALIDATION == verdict


def test_validation_source_constants_equal_the_artifact_fields():
    """The upper-bound label (``measure`` line, footer) prints ``VALIDATION_SOURCE``; each of its numbers
    must be the artifact's own field, so a re-run artifact that moves one fails here instead of the label
    quietly keeping the old number (D-SV2-1)."""
    art = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    src = savings_v2.VALIDATION_SOURCE
    assert src["ratio_pred_over_measured"] == round(art["check1_aggregate"]["ratio_pred_over_measured"], 2)
    assert src["n_pairs"] == art["ground_truth"]["n_pairs"]
    assert art["ground_truth"]["window"].startswith(src["window"])      # the day; the artifact adds the hours
    assert (ARTIFACT.parents[2] / src["artifact"]) == ARTIFACT and ARTIFACT.is_file()
