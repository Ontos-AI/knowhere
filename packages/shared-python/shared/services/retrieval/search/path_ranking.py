"""Ranking of candidates by path, usable without a database."""

from __future__ import annotations

from typing import Any

from shared.services.retrieval.search.scoring import coerce_finite_score, get_row_path
from shared.services.retrieval.stats.importance import compute_importance_multiplier


def get_candidate_key(row: dict[str, Any]) -> tuple[str, str] | None:
    document_id = str(row.get("document_id") or "").strip()
    if row.get("uses_additive_visibility") and row.get("source_row_id"):
        return document_id, f"row:{row['source_row_id']}"
    path = get_row_path(row)
    if path:
        return document_id, f"path:{path}"
    chunk_id = str(row.get("chunk_id") or "").strip()
    return (document_id, f"chunk:{chunk_id}") if chunk_id else None


def importance_key(document_id: str, chunk_id: str) -> str:
    return f"{document_id}:{chunk_id}"


def rank_candidates_by_path(
    discovery_rows: list[dict[str, Any]],
    routed_rows: list[dict[str, Any]],
    top_k: int,
    *,
    importance_scores: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    insertion_order: dict[tuple[str, str], int] = {}
    counter = 0

    for row in discovery_rows:
        key = get_candidate_key(row)
        if key is None:
            continue
        candidate = dict(row)
        candidate["discovery_score"] = coerce_finite_score(row.get("discovery_score", 0.0))
        candidate["agent_score"] = 0.0
        candidate.setdefault("hydrate_mode", "chunks")
        merged[key] = candidate
        insertion_order[key] = counter
        counter += 1

    for row in routed_rows:
        key = get_candidate_key(row)
        if key is None:
            continue
        routed_agent_score = coerce_finite_score(row.get("agent_score", 0.0))
        if key not in merged:
            candidate = dict(row)
            candidate["discovery_score"] = coerce_finite_score(row.get("discovery_score", 0.0))
            candidate["agent_score"] = routed_agent_score
            merged[key] = candidate
            insertion_order[key] = counter
            counter += 1
            continue
        candidate = merged[key]
        candidate["agent_score"] = max(
            coerce_finite_score(candidate.get("agent_score", 0.0)), routed_agent_score
        )
        if not candidate.get("source_chunk_path") and row.get("source_chunk_path"):
            candidate["source_chunk_path"] = row.get("source_chunk_path")
        if not candidate.get("section_path") and row.get("section_path"):
            candidate["section_path"] = row.get("section_path")

    scores: dict[str, float] = importance_scores or {}
    for row in merged.values():
        document_id = str(row.get("document_id") or "")
        chunk_id = str(row.get("chunk_id") or "")
        importance = scores.get(
            importance_key(document_id, chunk_id),
            scores.get(importance_key(document_id, "")),
        )
        # Without a known importance (scores unavailable), ranking stays on relevance.
        multiplier = 1.0
        if importance is not None:
            multiplier = compute_importance_multiplier(importance)
            row["importance"] = importance
        row["importance_multiplier"] = multiplier
        row["agent_score"] = round(coerce_finite_score(row.get("agent_score", 0.0)) * multiplier, 6)
        row["discovery_score"] = round(
            coerce_finite_score(row.get("discovery_score", 0.0)) * multiplier, 6
        )

    has_agent_results = len(routed_rows) > 0
    primary_rows: list[dict[str, Any]] = []
    fallback_rows: list[dict[str, Any]] = []

    for key, row in merged.items():
        agent_score = coerce_finite_score(row.get("agent_score", 0.0))
        discovery_score = coerce_finite_score(row.get("discovery_score", 0.0))
        row["evidence_score"] = round(
            agent_score if has_agent_results else max(discovery_score, agent_score), 6
        )
        row["score"] = row["evidence_score"]
        row["_candidate_order"] = insertion_order[key]

        if has_agent_results and agent_score <= 0.0:
            fallback_rows.append(row)
        else:
            primary_rows.append(row)

    def get_sort_key(row: dict[str, Any]) -> tuple[float, float, int]:
        return (
            coerce_finite_score(row.get("agent_score", 0.0)),
            coerce_finite_score(row.get("discovery_score", 0.0)),
            -int(row.get("_candidate_order", 0) or 0),
        )

    primary_rows.sort(key=get_sort_key, reverse=True)
    ranked_rows = primary_rows[:top_k]

    if len(ranked_rows) < top_k and fallback_rows:
        fallback_rows.sort(key=get_sort_key, reverse=True)
        ranked_rows.extend(fallback_rows[: top_k - len(ranked_rows)])

    for row in ranked_rows:
        row.pop("_candidate_order", None)
    return ranked_rows
