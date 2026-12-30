from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.demo_authorization import authorize_demo_caller
from sqlalchemy.ext.asyncio import AsyncSession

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
