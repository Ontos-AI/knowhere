"""Cosine similarity of page vectors with a query vector."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np


def page_similarities(matrix: np.ndarray, vector: Sequence[float]) -> np.ndarray:
    """The cosine similarity of ``vector`` with each row of ``matrix``."""
    query = np.asarray(vector, dtype=np.float32)
    return (matrix @ query) / (np.linalg.norm(matrix, axis=1) * np.linalg.norm(query))
