"""
Document data access for retrieval document lifecycle flows.
"""

from __future__ import annotations

from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility
from shared.services.retrieval.corpus_storage import CorpusStorage
from app.services.demo.revision_reader import resolve_demo_revision

from datetime import datetime, timezone
from typing import Sequence, cast

from sqlalchemy import ColumnElement, SQLColumnExpression, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult

DocumentChunkRow = tuple[DocumentChunk, DocumentSection | None, JobResult]
DocumentJobRevisionRow = tuple[Document, JobResult, Job]


def _allows_job_result_delivery(corpus_storage: CorpusStorage) -> ColumnElement[bool]:
    """Apply the job result delivery policy in the same query as the artifact."""
    if corpus_storage.usesAdditivePublication():
        return Job.status == "done"
    return or_(Job.status != "failed", Job.failure_stage != "indexing", Job.failure_stage.is_(None))


class DocumentRepository:
    async def list_by_user_namespace(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        namespace: str,
        limit: int,
        offset: int,
    ) -> Sequence[Document]:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
        result = await db.execute(
            select(corpusStorage.Document)
            .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
            .where(corpusStorage.Document.namespace == namespace)
            .where(corpusStorage.Document.status != "archived")
            .order_by(corpusStorage.Document.updated_at.desc(), corpusStorage.Document.document_id.asc())
            .limit(limit)
            .offset(offset)
        )
        return result.scalars().all()

    async def count_by_user_namespace(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        namespace: str,
    ) -> int:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
        result = await db.execute(
            select(func.count(corpusStorage.Document.document_id))
            .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
            .where(corpusStorage.Document.namespace == namespace)
            .where(corpusStorage.Document.status != "archived")
        )
        return int(result.scalar_one())

    async def list_namespace_counts_for_user(
        self,
        db: AsyncSession,
        *,
        user_id: str,
    ) -> Sequence[tuple[str, int]]:
        result = await db.execute(
            select(Document.namespace, func.count(Document.document_id))
            .where(Document.user_id == user_id)
            .where(Document.status != "archived")
            .group_by(Document.namespace)
            .order_by(Document.namespace.asc())
        )
        return [(row[0], int(row[1])) for row in result.all()]

    async def get_document(
        self,
        db: AsyncSession,
        *,
        document_id: str,
        user_id: str,
        requires_write_lock: bool = False,
    ) -> Document | None:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
        statement = (
            select(corpusStorage.Document)
            .where(corpusStorage.Document.document_id == document_id)
            .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
            .where(corpusStorage.Document.status != "archived" if corpusStorage.is_demo else true())
        )
        if requires_write_lock:
            statement = statement.with_for_update(of=corpusStorage.Document).execution_options(
                populate_existing=True
            )
        result = await db.execute(statement)
        return result.scalar_one_or_none()

    async def get_current_document_job_revision(
        self,
        db: AsyncSession,
        *,
        document_id: str,
        user_id: str,
        job_result_id: str | None = None,
    ) -> DocumentJobRevisionRow | None:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
        if corpusStorage.is_demo:
            document, result = await resolve_demo_revision(db, document_id=document_id, job_result_id=job_result_id)
            job = (await db.execute(select(Job).where(Job.job_id == result.job_id))).scalar_one()
            return document, result, job
        default_revision: SQLColumnExpression[str | None] = corpusStorage.Document.current_job_result_id
        if not corpusStorage.usesAdditivePublication():
            default_revision = func.coalesce(
                corpusStorage.Document.latest_parsed_job_result_id, default_revision
            )
        stmt = (
            select(corpusStorage.Document, JobResult, Job)
            .select_from(corpusStorage.Document)
            .join(JobResult, JobResult.id == (job_result_id or default_revision))
            .join(Job, Job.job_id == JobResult.job_id)
            .where(corpusStorage.Document.document_id == document_id)
            .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
            .where(JobResult.document_id == corpusStorage.Document.document_id)
            .where(Job.user_id == user_id)
            .where(_allows_job_result_delivery(corpusStorage))
            .where((corpusStorage.Document.status != "archived")
                if job_result_id is None or not corpusStorage.usesAdditivePublication() else true())
            .limit(1)
        )

        result = await db.execute(stmt)
        row = result.first()
        return cast(DocumentJobRevisionRow | None, row)

    async def archive_document(
        self,
        db: AsyncSession,
        *,
        document: Document,
    ) -> Document:
        document.status = "archived"
        document.archived_at = datetime.now(timezone.utc).replace(tzinfo=None)
        return document

    async def count_current_document_chunks(
        self,
        db: AsyncSession,
        *,
        document_id: str,
        job_result_id: str,
        chunk_type: str | None = None,
    ) -> int:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
        stmt = (
            select(func.count(corpusStorage.DocumentChunk.id))
            .where(corpusStorage.DocumentChunk.document_id == document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == job_result_id)
        )
        if corpusStorage.usesAdditivePublication():
            stmt = stmt.where(select(corpusStorage.Document.document_id).where(
                corpusStorage.Document.document_id == corpusStorage.DocumentChunk.document_id,
                corpusStorage.Document.current_job_result_id == corpusStorage.DocumentChunk.job_result_id,
                corpusStorage.Document.status == "active",
            ).correlate(corpusStorage.DocumentChunk).exists(), AdditiveVisibility.allowsChunk())
        elif not corpusStorage.is_demo:
            stmt = stmt.join(JobResult, JobResult.id == corpusStorage.DocumentChunk.job_result_id).join(
                Job, Job.job_id == JobResult.job_id
            ).where(_allows_job_result_delivery(corpusStorage))
        if chunk_type is not None:
            stmt = stmt.where(func.lower(corpusStorage.DocumentChunk.chunk_type) == chunk_type)

        result = await db.execute(stmt)
        return int(result.scalar_one())

    async def list_current_document_chunks(
        self,
        db: AsyncSession,
        *,
        document_id: str,
        job_result_id: str,
        limit: int,
        offset: int,
        chunk_type: str | None = None,
    ) -> Sequence[DocumentChunkRow]:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
        stmt = (
            select(corpusStorage.DocumentChunk, corpusStorage.DocumentSection, JobResult).options(noload(JobResult.chunks), noload(JobResult.job))
            .outerjoin(
                corpusStorage.DocumentSection,
                corpusStorage.DocumentSection.section_id == corpusStorage.DocumentChunk.section_id,
            )
            .join(JobResult, JobResult.id == corpusStorage.DocumentChunk.job_result_id)
            .where(corpusStorage.DocumentChunk.document_id == document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == job_result_id)
            .order_by(
                corpusStorage.DocumentChunk.sort_order.asc(),
                corpusStorage.DocumentChunk.created_at.asc(),
                corpusStorage.DocumentChunk.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
        if corpusStorage.usesAdditivePublication():
            stmt = stmt.where(select(corpusStorage.Document.document_id).where(
                corpusStorage.Document.document_id == corpusStorage.DocumentChunk.document_id,
                corpusStorage.Document.current_job_result_id == corpusStorage.DocumentChunk.job_result_id,
                corpusStorage.Document.status == "active",
            ).correlate(corpusStorage.DocumentChunk).exists(), AdditiveVisibility.allowsChunk())
        elif not corpusStorage.is_demo:
            stmt = stmt.join(Job, Job.job_id == JobResult.job_id).where(_allows_job_result_delivery(corpusStorage))
        if chunk_type is not None:
            stmt = stmt.where(func.lower(corpusStorage.DocumentChunk.chunk_type) == chunk_type)

        result = await db.execute(stmt)
        return cast(Sequence[DocumentChunkRow], result.all())

    async def get_current_document_chunk(
        self,
        db: AsyncSession,
        *,
        document_id: str,
        job_result_id: str,
        document_chunk_id: str,
    ) -> DocumentChunkRow | None:
        corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
        stmt = (
            select(corpusStorage.DocumentChunk, corpusStorage.DocumentSection, JobResult).options(noload(JobResult.chunks), noload(JobResult.job))
            .outerjoin(
                corpusStorage.DocumentSection,
                corpusStorage.DocumentSection.section_id == corpusStorage.DocumentChunk.section_id,
            )
            .join(JobResult, JobResult.id == corpusStorage.DocumentChunk.job_result_id)
            .where(corpusStorage.DocumentChunk.document_id == document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == job_result_id)
            .where(corpusStorage.DocumentChunk.id == document_chunk_id)
            .limit(1)
        )
        if not corpusStorage.is_demo:
            stmt = stmt.join(Job, Job.job_id == JobResult.job_id).where(_allows_job_result_delivery(corpusStorage))

        result = await db.execute(stmt)
        row = result.first()
        return cast(DocumentChunkRow | None, row)
