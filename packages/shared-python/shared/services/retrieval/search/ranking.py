from __future__ import annotations

from shared.services.retrieval.corpus_storage import CorpusStorage

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.stats.active_days import ActiveDays, load_active_days
from shared.services.retrieval.stats.service import (
    compute_importance_multiplier,
    compute_importance_score,
)
from shared.services.retrieval.search.scoring import coerce_finite_score, get_row_path


def get_candidate_key(row: dict[str, Any]) -> tuple[str, str] | None:
    document_id = str(row.get("document_id") or "").strip()
    if row.get("uses_additive_visibility") and row.get("source_row_id"):
        return document_id, f"row:{row['source_row_id']}"
    path = get_row_path(row)
    if path:
        return document_id, f"path:{path}"
    chunk_id = str(row.get("chunk_id") or "").strip()
    return (document_id, f"chunk:{chunk_id}") if chunk_id else None


def _importance_key(document_id: str, chunk_id: str) -> str:
    return f"{document_id}:{chunk_id}"


async def load_importance_scores(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    rows: list[dict[str, Any]],
    revision_pins: Mapping[str, str] | None = None,
) -> dict[str, float]:
    """Importance of each candidate, keyed by document and chunk.

    Freshness comes from the document's upload; usage heat from the chunk's
    recorded uses; both age by the namespace's active days. A key with an
    empty chunk holds the document's importance for candidates without a
    chunk, or chunks never used.
    """
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    if corpusStorage.is_demo:
        from shared.services.retrieval.demo_authorization import authorize_demo_caller
        await db.run_sync(lambda session: authorize_demo_caller(session, user_id=user_id))
    document_ids = sorted(
        {str(row.get("document_id") or "").strip() for row in rows if row.get("document_id")}
    )
    if not document_ids:
        return {}
    uploads = await db.execute(
        select(corpusStorage.Document.document_id, corpusStorage.Document.created_at)
        .where(corpusStorage.Document.namespace == namespace)
        .where(corpusStorage.Document.document_id.in_(document_ids))
    )
    uploaded_at: dict[str, datetime] = {
        str(document_id): created_at for document_id, created_at in uploads.all()
    }
    active_days: ActiveDays = await load_active_days(db, user_id=user_id, namespace=namespace)
    importance_scores: dict[str, float] = {
        _importance_key(document_id, ""): compute_importance_score(
            0, None, active_days.age_after(created_at)
        )
        for document_id, created_at in uploaded_at.items()
    }
    chunk_ids = sorted(
        {str(row.get("chunk_id") or "").strip() for row in rows if row.get("chunk_id")}
    )
    if not chunk_ids:
        return importance_scores
    stmt = (
        select(
            corpusStorage.RetrievalHitStat.document_id,
            corpusStorage.RetrievalHitStat.chunk_id,
            corpusStorage.RetrievalHitStat.hit_count,
            corpusStorage.RetrievalHitStat.last_hit_at,
        )
        .where(corpusStorage.RetrievalHitStat.user_id == user_id)
        .where(corpusStorage.RetrievalHitStat.namespace == namespace)
        .where(corpusStorage.RetrievalHitStat.hit_kind == "chunk")
        .where(corpusStorage.RetrievalHitStat.chunk_id.in_(chunk_ids))
    )
    if revision_pins is not None:
        pinned_document_ids = {str(document_id) for document_id in revision_pins}
        stmt = stmt.where(corpusStorage.RetrievalHitStat.document_id.in_(pinned_document_ids))
    result = await db.execute(stmt)
    for document_id, chunk_id, hit_count, last_hit_at in result.all():
        created_at = uploaded_at.get(str(document_id))
        if not chunk_id or created_at is None:
            continue
        importance_scores[_importance_key(str(document_id), str(chunk_id))] = (
            compute_importance_score(
                hit_count, active_days.age_after(last_hit_at), active_days.age_after(created_at)
            )
        )
    return importance_scores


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
            _importance_key(document_id, chunk_id),
            scores.get(_importance_key(document_id, "")),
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


async def rank_retrieval_candidates(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    discovery_rows: list[dict[str, Any]],
    routed_rows: list[dict[str, Any]],
    top_k: int,
    revision_pins: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    try:
        importance_scores = await load_importance_scores(
            db,
            user_id=user_id,
            namespace=namespace,
            rows=[*discovery_rows, *routed_rows],
            revision_pins=revision_pins,
        )
    except Exception as exc:
        logger.warning(
            f"Failed to load importance scores, continuing without importance: {exc}"
        )
        importance_scores = {}
    return rank_candidates_by_path(
        discovery_rows,
        routed_rows,
        top_k,
        importance_scores=importance_scores,
    )
