"""Resolve the exact current baseline and committed refinements in one read snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.models.database.document import Document
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.scope import LexicalScope


@dataclass(frozen=True)
class SelectedGrepBuild:
    documentId: str
    revisionId: str
    buildId: str
    sourceBuildId: str
    attemptId: str | None
    indexUuid: str
    epoch: int
    expectedCount: int
    sourceHash: str

    @classmethod
    async def load(
        cls, session: AsyncSession, *, userId: str, namespace: str, revisions: Mapping[str, str],
    ) -> tuple[SelectedGrepBuild, ...]:
        """The caller owns the repeatable-read snapshot and the authorized revision roster."""
        scope: LexicalScope = LexicalScope(ownerId=userId, namespace=namespace)
        return await session.run_sync(partial(cls.select, scope=scope, revisions=revisions))

    @classmethod
    def select(
        cls, db: Session, *, scope: LexicalScope, revisions: Mapping[str, str],
    ) -> tuple[SelectedGrepBuild, ...]:
        # Keep SQL parameter counts bounded independently of the namespace size.
        documents: list[str] = sorted(revisions)
        batchSize: int = 4096
        selected: list[SelectedGrepBuild] = []
        for start in range(0, len(documents), batchSize):
            window: dict[str, str] = {key: revisions[key] for key in documents[start:start + batchSize]}
            selected.extend(cls._selectWindow(db, scope=scope, revisions=window))
        return tuple(selected)

    @classmethod
    def _selectWindow(
        cls, db: Session, *, scope: LexicalScope, revisions: Mapping[str, str],
    ) -> tuple[SelectedGrepBuild, ...]:
        publication = DocumentEnrichmentPublication
        identities = db.execute(
            select(Document.document_id, Document.current_job_result_id,
                   Document.current_indexing_build_id, publication.id)
            .outerjoin(publication, and_(
                publication.document_id == Document.document_id,
                publication.job_result_id == Document.current_job_result_id,
                publication.user_id == scope.ownerId, publication.namespace == scope.namespace,
                publication.state == "published",
            ))
            .where(Document.document_id.in_(revisions.keys()), Document.status == "active",
                   Document.user_id == scope.ownerId, Document.namespace == scope.namespace)
        )
        expected: set[tuple[str, str, str, str | None]] = set()
        found: set[str] = set()
        for document, revision, baseline, attempt in identities:
            if revision != revisions[document] or not baseline:
                raise LexicalIndexError("Grep revision changed or has no baseline", isRetryable=True)
            found.add(document)
            expected.add((document, revision, baseline, None))
            if attempt is not None:
                expected.add((document, revision, attempt, attempt))
        if found != set(revisions):
            raise LexicalIndexError("Grep document scope changed", isRetryable=True)

        receipt = GrepBuildReceipt
        rows = db.execute(
            select(receipt.documentId, receipt.revisionId, receipt.id, receipt.sourceBuildId,
                   receipt.attemptId, receipt.indexUuid, receipt.epoch, receipt.expectedCount,
                   receipt.sourceHash)
            .join(LexicalNamespaceIndex, and_(
                LexicalNamespaceIndex.id == receipt.namespaceIndexId,
                LexicalNamespaceIndex.indexUuid == receipt.bm25IndexUuid,
            ))
            .where(receipt.namespaceIndexId == scope.fingerprint, receipt.documentId.in_(found),
                   receipt.state == "published", receipt.verifiedAt.is_not(None))
            .order_by(receipt.documentId, receipt.sourceBuildId)
        )
        builds: tuple[SelectedGrepBuild, ...] = tuple(cls(*row) for row in rows)
        bindings = {(b.documentId, b.revisionId, b.sourceBuildId, b.attemptId) for b in builds}
        if bindings != expected or len(bindings) != len(builds):
            raise LexicalIndexError("Committed grep coverage is incomplete", isRetryable=True)
        return builds
