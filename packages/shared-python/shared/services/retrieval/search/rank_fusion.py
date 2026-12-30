"""Fusion of the lexical and visual channels, usable without a database."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from shared.services.retrieval.hydration.row_utils import coerce_page_nums


def stored_chunk_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (str(row.get("document_id") or ""), str(row.get("source_row_id") or row.get("chunk_id") or ""))


def aggregate_page_hits(page_rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per chunk from rows of a chunk and one matched page, the nearest page first.

    Each incoming row carries the page as ``page_num`` and its cosine
    similarity with the query as ``similarity``.
    """
    primaries: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for page_row in page_rows:
        row = dict(page_row)
        similarity = max(0.0, float(row.pop("similarity", 0.0) or 0.0))
        page_nums = coerce_page_nums([row.pop("page_num", None)])
        key = stored_chunk_key(row)
        existing = groups.get(key)
        if existing is None:
            row["score"] = similarity
            # Rows arrive nearest first, so the first page of a chunk is its best.
            # ``score`` is later rescaled within this call; this keeps the cosine
            # similarity itself so callers can compare it across calls.
            row["page_similarity"] = similarity
            row["matched_page_nums"] = list(page_nums)
            groups[key] = row
            primaries.append(row)
            continue
        for page in page_nums:
            if page not in existing["matched_page_nums"]:
                existing["matched_page_nums"].append(page)
    return primaries


def fuse_by_reciprocal_rank(
    lexical_rows: Sequence[Mapping[str, Any]],
    visual_rows: Sequence[Mapping[str, Any]],
    top_k: int,
) -> list[dict[str, Any]]:
    """The ``top_k`` chunks of both channels by reciprocal rank fusion.

    Each channel adds 1 / rank (rank counted from 1), the lexical and visual
    channels weighted equally. A chunk both channels found keeps its lexical
    row with the visual row's matched pages and page similarity.
    """
    rrf_scores: dict[tuple[str, str], float] = {}
    rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for rank, row in enumerate(lexical_rows):
        key = stored_chunk_key(row)
        rows_by_key[key] = dict(row)
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (rank + 1)

    for rank, row in enumerate(visual_rows):
        key = stored_chunk_key(row)
        if key not in rows_by_key:
            rows_by_key[key] = dict(row)
        else:
            pages = coerce_page_nums(row.get("matched_page_nums"))
            if pages:
                rows_by_key[key]["matched_page_nums"] = pages
            if "page_similarity" in row:
                rows_by_key[key]["page_similarity"] = row["page_similarity"]
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (rank + 1)

    ranked_keys = sorted(
        rrf_scores,
        key=lambda key: rrf_scores[key],
        reverse=True,
    )[:top_k]

    fused_rows: list[dict[str, Any]] = []
    for key in ranked_keys:
        merged = dict(rows_by_key[key])
        merged["score"] = rrf_scores[key]
        fused_rows.append(merged)
    return fused_rows
