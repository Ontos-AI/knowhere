from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.demo_authorization import authorize_demo_caller
from sqlalchemy.ext.asyncio import AsyncSession

# A document's importance for ranking: usage heat from its recorded uses plus
# freshness from its upload, both halving every 30 active days of its namespace
# (days a caller searched it), so documents nobody searches do not age. A use
# counts at most once per UTC day, and n / (n + 2) caps the count so a document
# returned often cannot outweigh relevance.
_HALF_LIFE_DAYS = 30.0
_USAGE_WEIGHT = 0.7
_FRESHNESS_WEIGHT = 0.3
# Ranking multiplies relevance by a factor of this fixed range, from each
# candidate's own importance, matching Memento's memory decay factor.
_MULTIPLIER_LOW = 0.7
_MULTIPLIER_HIGH = 1.5


def _half_life_decay(age_days: int) -> float:
    return math.exp(-math.log(2) * age_days / _HALF_LIFE_DAYS)


def compute_importance_score(
    hit_count: int, usage_age_days: int | None, upload_age_days: int
) -> float:
    """Importance in [0, 1]: 0.7 x capped usage heat + 0.3 x upload freshness.

    Ages are the namespace's active days since the last use and since upload.
    """
    usage_heat = 0.0
    if hit_count > 0 and usage_age_days is not None:
        usage_heat = hit_count / (hit_count + 2) * _half_life_decay(usage_age_days)
    freshness = _half_life_decay(upload_age_days)
    return round(_USAGE_WEIGHT * usage_heat + _FRESHNESS_WEIGHT * freshness, 4)


def compute_importance_multiplier(importance: float) -> float:
    """Map importance in [0, 1] to the fixed ranking factor range."""
    bounded = min(1.0, max(0.0, importance))
    return round(_MULTIPLIER_LOW + bounded * (_MULTIPLIER_HIGH - _MULTIPLIER_LOW), 4)


# Rows are written in key order. Searches that return the same documents at the
# same time then lock them in the same order and cannot deadlock.
_UPSERT_DOCUMENT_HITS_SQL = """
    INSERT INTO retrieval_hit_stats (
        id, user_id, namespace, hit_kind, document_id, chunk_id,
        hit_count, last_hit_at, created_at, updated_at
    )
    SELECT hit.id, CAST(:user_id AS text), CAST(:namespace AS text), 'document',
        hit.document_id, NULL, 1,
        CAST(:now AS timestamp), CAST(:now AS timestamp), CAST(:now AS timestamp)
    FROM unnest(CAST(:ids AS text[]), CAST(:document_ids AS text[]))
        AS hit(id, document_id)
    ORDER BY hit.document_id
    ON CONFLICT (user_id, namespace, hit_kind, document_id)
    WHERE chunk_id IS NULL
    DO UPDATE SET
        hit_count = CASE
            WHEN retrieval_hit_stats.last_hit_at >= date_trunc('day', EXCLUDED.last_hit_at)
            THEN retrieval_hit_stats.hit_count
            ELSE retrieval_hit_stats.hit_count + 1
        END,
        last_hit_at = EXCLUDED.last_hit_at,
        updated_at = EXCLUDED.updated_at
"""

_UPSERT_CHUNK_HITS_SQL = """
    INSERT INTO retrieval_hit_stats (
        id, user_id, namespace, hit_kind, document_id, chunk_id,
        hit_count, last_hit_at, created_at, updated_at
    )
    SELECT hit.id, CAST(:user_id AS text), CAST(:namespace AS text), 'chunk',
        hit.document_id, hit.chunk_id, 1,
        CAST(:now AS timestamp), CAST(:now AS timestamp), CAST(:now AS timestamp)
    FROM unnest(
        CAST(:ids AS text[]), CAST(:document_ids AS text[]), CAST(:chunk_ids AS text[])
    ) AS hit(id, document_id, chunk_id)
    ORDER BY hit.document_id, hit.chunk_id
    ON CONFLICT (user_id, namespace, hit_kind, document_id, chunk_id)
    WHERE chunk_id IS NOT NULL
    DO UPDATE SET
        hit_count = CASE
            WHEN retrieval_hit_stats.last_hit_at >= date_trunc('day', EXCLUDED.last_hit_at)
            THEN retrieval_hit_stats.hit_count
            ELSE retrieval_hit_stats.hit_count + 1
        END,
        last_hit_at = EXCLUDED.last_hit_at,
        updated_at = EXCLUDED.updated_at
"""


def _create_hit_ids(count: int) -> list[str]:
    return [f"rhs_{uuid4().hex[:12]}" for _ in range(count)]


async def record_retrieval_hits(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    results: list[dict[str, Any]],
) -> None:
    """Record one use of each returned document and chunk, in two statements."""
    # A statement may touch a row only once, so each key appears once.
    document_ids = list(
        dict.fromkeys(row["document_id"] for row in results if row.get("document_id"))
    )
    if not document_ids:
        return
    chunk_keys = list(
        dict.fromkeys(
            (row["document_id"], row["chunk_id"])
            for row in results
            if row.get("document_id") and row.get("chunk_id")
        )
    )
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    if corpusStorage.is_demo:
        await db.run_sync(lambda session: authorize_demo_caller(session, user_id=user_id))
    scope = {
        "user_id": user_id,
        "namespace": namespace,
        "now": datetime.now(timezone.utc).replace(tzinfo=None),
    }
    await db.execute(
        text(corpusStorage.compile_sql(_UPSERT_DOCUMENT_HITS_SQL)),
        {**scope, "ids": _create_hit_ids(len(document_ids)), "document_ids": document_ids},
    )
    if chunk_keys:
        await db.execute(
            text(corpusStorage.compile_sql(_UPSERT_CHUNK_HITS_SQL)),
            {
                **scope,
                "ids": _create_hit_ids(len(chunk_keys)),
                "document_ids": [document_id for document_id, _chunk_id in chunk_keys],
                "chunk_ids": [chunk_id for _document_id, chunk_id in chunk_keys],
            },
        )


async def record_document_usage(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    items: list[dict[str, Any]],
) -> int:
    """Record that the caller used these documents, and chunks where given.

    Only active documents the caller owns in this namespace count; any other
    item is ignored. Returns how many items were recorded.
    """
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    if corpusStorage.is_demo:
        await db.run_sync(lambda session: authorize_demo_caller(session, user_id=user_id))
    document_ids = sorted(
        {str(item.get("document_id") or "").strip() for item in items} - {""}
    )
    if not document_ids:
        return 0
    owned = await db.execute(
        select(corpusStorage.Document.document_id)
        .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
        .where(corpusStorage.Document.namespace == namespace)
        .where(corpusStorage.Document.status == "active")
        .where(corpusStorage.Document.document_id.in_(document_ids))
    )
    owned_document_ids = {str(document_id) for document_id in owned.scalars().all()}
    named = [
        (str(item.get("document_id") or "").strip(), str(item.get("chunk_id") or "").strip())
        for item in items
    ]
    results = [
        {"document_id": document_id, "chunk_id": chunk_id or None}
        for document_id, chunk_id in named
        if document_id in owned_document_ids
    ]
    if results:
        await record_retrieval_hits(db, user_id=user_id, namespace=namespace, results=results)
    return len(results)
