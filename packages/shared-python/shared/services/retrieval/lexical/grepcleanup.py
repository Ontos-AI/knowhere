"""Collect immutable grep builds after publication, failed writes or archive.

Searches take no lease. A replaced build instead keeps its rows for longer than a
search can last, as retired manifests do. An archived document is hidden from every
search, so its builds need no such wait.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy import and_, not_, select
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.models.database.document import Document
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.services.retrieval.lexical.cleanupbatch import CleanupBatch
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.manifest_publication import MANIFEST_RETIREMENT_SECONDS
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope


@dataclass(frozen=True)
class _Claim:
    scope: LexicalScope
    buildId: str
    indexUuid: str
    retryAt: datetime


class GrepCleanup:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def runBatch(self, *, documentId: str | None = None) -> CleanupBatch:
        claimed = self._claimDue(documentId)
        cleaned: list[str] = []
        for claim in claimed:
            try:
                if self._collect(claim):
                    cleaned.append(claim.scope.fingerprint)
            except Exception as error:
                logger.warning("Grep cleanup deferred: build_id={}, error_type={}",
                               claim.buildId, type(error).__name__)
        return CleanupBatch(len(claimed), len(cleaned), frozenset(cleaned))

    def _claimDue(self, documentId: str | None) -> list[_Claim]:
        receipt = GrepBuildReceipt
        registry = GrepNamespaceIndex
        with self._sessions.begin() as db:
            now = LexicalCoordination.getDatabaseTime(db)
            statement = select(receipt, registry.ownerId, registry.namespace).join(
                registry, registry.id == receipt.namespaceIndexId,
            ).where(receipt.state.in_(("writing", "retired", "cleaning")), receipt.cleanupAfter <= now)
            if documentId is not None:
                statement = statement.where(receipt.documentId == documentId)
            # A cleaning build already passed this check before cleanupAfter
            # became the retry deadline.
            statement = statement.where(not_(and_(
                receipt.state == "retired", receipt.verifiedAt.is_not(None),
                receipt.cleanupAfter > now - timedelta(seconds=MANIFEST_RETIREMENT_SECONDS),
                select(Document.document_id).where(
                    Document.document_id == receipt.documentId, Document.status == "active",
                ).exists(),
            )))
            rows = db.execute(statement.order_by(receipt.cleanupAfter, receipt.id)
                              .limit(16).with_for_update(of=receipt, skip_locked=True)).all()
            retryAt = now + timedelta(minutes=5)
            claims: list[_Claim] = []
            for row, owner, namespace in rows:
                # The activation transaction requires state=writing and locks the same row.
                # The initial deadline exceeds both the write lease and native settlement.
                row.state = "cleaning"
                row.cleanupAfter = retryAt
                claims.append(_Claim(LexicalScope(ownerId=owner, namespace=namespace),
                                     row.id, row.indexUuid, retryAt))
            return claims

    @staticmethod
    def _owns(db: Session, claim: _Claim) -> GrepBuildReceipt | None:
        row = db.get(GrepBuildReceipt, claim.buildId, with_for_update=True)
        if (row is None or row.state != "cleaning" or row.cleanupAfter != claim.retryAt
                or row.namespaceIndexId != claim.scope.fingerprint or row.indexUuid != claim.indexUuid):
            return None
        return row

    def _collect(self, claim: _Claim) -> bool:
        native = OpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=claim.scope,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            with GrepLifecycle(self._sessions).acquire(scope=claim.scope, native=native, kind="cleanup") as lease:
                if lease.indexUuid != claim.indexUuid:
                    logger.warning("Grep cleanup skipped a changed index identity: build_id={}", claim.buildId)
                    return False
                with self._sessions.begin() as db:
                    GrepLifecycle.requireLease(db, lease)
                    if self._owns(db, claim) is None:
                        return False
                if not GrepWriter(lease.native, indexUuid=lease.indexUuid).deleteBuild(claim.buildId):
                    return False
                with self._sessions.begin() as db:
                    GrepLifecycle.requireLease(db, lease)
                    record = self._owns(db, claim)
                    if record is None:
                        return False
                    db.delete(record)
                return True
        finally:
            native.close()
