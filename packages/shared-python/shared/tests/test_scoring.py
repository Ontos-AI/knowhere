"""Regression tests for shared retrieval score coercion and normalization."""

from __future__ import annotations

import math

import pytest

from shared.services.retrieval.search.scoring import (
    coerce_finite_score,
    normalize_row_scores,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 0.0),
        (True, 0.0),
        (False, 0.0),
        ("not-a-number", 0.0),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (float("-inf"), 0.0),
        ("1.25", 1.25),
        (2, 2.0),
    ],
)
def test_coerce_finite_score_handles_nonfinite_and_invalid_inputs(
    raw: object, expected: float
) -> None:
    assert coerce_finite_score(raw) == expected


def test_normalize_row_scores_ignores_nonfinite_scores() -> None:
    rows: list[dict[str, object]] = [
        {"id": "nan", "score": float("nan")},
        {"id": "inf", "score": float("inf")},
        {"id": "low", "score": 1.0},
        {"id": "high", "score": 2.0},
    ]

    normalize_row_scores(
        rows,
        source_field="score",
        target_field="normalized",
        default=0.5,
    )

    normalized = [row["normalized"] for row in rows]
    assert all(isinstance(v, float) and math.isfinite(v) for v in normalized)
    assert normalized == [0.0, 0.0, 0.5, 1.0]
