from __future__ import annotations

from shared.core.retrieval_timing import measure_stage
from shared.services.retrieval.corpus_storage import CorpusStorage

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.stats.active_days import ActiveDays, load_active_days
from shared.services.retrieval.stats.importance import compute_importance_score
from shared.services.retrieval.search.path_ranking import importance_key, rank_candidates_by_path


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
        importance_key(document_id, ""): compute_importance_score(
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
        importance_scores[importance_key(str(document_id), str(chunk_id))] = (
            compute_importance_score(
                hit_count, active_days.age_after(last_hit_at), active_days.age_after(created_at)
            )
        )
    return importance_scores


@measure_stage("rank")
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
