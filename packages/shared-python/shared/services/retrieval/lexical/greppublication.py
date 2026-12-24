"""Stage private, immutable grep builds. Only the owning publication may select them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope


_Lease = GrepIndexLease[OpenSearchLexicalIndex | AsyncOpenSearchLexicalIndex]


@dataclass(frozen=True)
class GrepPublication:
    lease: _Lease
    candidates: tuple[GrepCandidate, ...]
    ownerToken: str
    bm25IndexUuid: str
    parentNumber: int

    @staticmethod
    def retire(
        db: Session, *, scope: LexicalScope, documentId: str, sources: set[str] | None = None,
        retiredAt: datetime | None = None,
    ) -> None:
        receipt = GrepBuildReceipt
        statement = update(receipt).where(
            receipt.namespaceIndexId == scope.fingerprint, receipt.documentId == documentId,
            receipt.state == "published",
        )
        if sources is not None:
            statement = statement.where(receipt.sourceBuildId.in_(sources))
        db.execute(statement.values(
            state="retired", cleanupAfter=retiredAt or LexicalCoordination.getDatabaseTime(db),
        ))

    @staticmethod
    def currentNumber(db: Session, scope: LexicalScope, documentId: str) -> int:
        receipt = GrepBuildReceipt
        return db.scalar(select(receipt.publicationNumber).where(
            receipt.namespaceIndexId == scope.fingerprint,
            receipt.documentId == documentId, receipt.state == "published",
        ).order_by(receipt.publicationNumber.desc()).limit(1)) or 0

    def canCommit(self, db: Session, parent: int) -> bool:
        """A competing refinement changed the survivors. Rebuild from its committed state."""
        source: GrepSource = self.candidates[0].source
        if parent == self.parentNumber == self.currentNumber(db, source.scope, source.documentId):
            return True
        receipt = GrepBuildReceipt
        db.execute(update(receipt).where(
            receipt.id.in_([candidate.build.buildId for candidate in self.candidates]),
            receipt.ownerToken == self.ownerToken, receipt.state == "writing",
        ).values(state="retired", cleanupAfter=LexicalCoordination.getDatabaseTime(db)))
        return False

    @classmethod
    def reserve(
        cls, sessions: sessionmaker[Session], *, lease: _Lease,
        candidates: tuple[GrepCandidate, ...], ownerToken: str, bm25IndexUuid: str,
    ) -> GrepPublication:
        source = candidates[0].source
        with sessions.begin() as db:
            GrepLifecycle.requireLease(db, lease)
            now = LexicalCoordination.getDatabaseTime(db)
            parent: int = cls.currentNumber(db, source.scope, source.documentId)
            for candidate in candidates:
                origin = candidate.source
                if (origin.scope.fingerprint != lease.namespaceIndexId
                        or origin.documentId != source.documentId or origin.revisionId != source.revisionId):
                    raise LexicalIndexError("Grep candidate belongs to another publication")
                db.add(GrepBuildReceipt(
                    id=candidate.build.buildId, namespaceIndexId=lease.namespaceIndexId,
                    documentId=origin.documentId, revisionId=origin.revisionId,
                    sourceBuildId=origin.sourceBuildId, attemptId=origin.attemptId, ownerToken=ownerToken,
                    publicationNumber=parent + 1, parentNumber=parent, epoch=lease.epoch,
                    indexUuid=lease.indexUuid, bm25IndexUuid=bm25IndexUuid, sourceHash=candidate.build.sourceHash,
                    bm25Hash=candidate.bm25Hash, expectedCount=len(candidate.build.records),
                    state="writing", createdAt=now, cleanupAfter=now + timedelta(minutes=15),
                ))
        return cls(lease, candidates, ownerToken, bm25IndexUuid, parent)

    def activate(self, db: Session, *, ownerToken: str, replaceDocument: bool) -> None:
        """Called after both verifications, with the document and writer authority locked."""
        source = self.candidates[0].source
        GrepLifecycle.requireLease(db, self.lease)
        registry = db.get(LexicalNamespaceIndex, self.lease.namespaceIndexId)
        if (ownerToken != self.ownerToken or self.currentNumber(db, source.scope, source.documentId) != self.parentNumber
                or registry is None or registry.indexUuid != self.bm25IndexUuid):
            raise LexicalIndexError("Grep publication lost its parent or writer authority", isRetryable=True)
        receipt = GrepBuildReceipt
        locked: dict[str, GrepBuildReceipt] = {row.id: row for row in db.scalars(
            select(receipt).where(receipt.id.in_([entry.build.buildId for entry in self.candidates]))
            .order_by(receipt.id).with_for_update()
        )}
        verified: list[GrepBuildReceipt] = []
        for candidate in self.candidates:
            row: GrepBuildReceipt | None = locked.get(candidate.build.buildId)
            if (row is None or row.state != "writing" or row.ownerToken != ownerToken
                    or row.indexUuid != self.lease.indexUuid or row.epoch != self.lease.epoch
                    or row.namespaceIndexId != self.lease.namespaceIndexId
                    or row.sourceBuildId != candidate.source.sourceBuildId
                    or row.attemptId != candidate.source.attemptId or row.documentId != source.documentId
                    or row.revisionId != source.revisionId or row.parentNumber != self.parentNumber
                    or row.publicationNumber != self.parentNumber + 1 or row.bm25IndexUuid != self.bm25IndexUuid
                    or row.sourceHash != candidate.build.sourceHash or row.bm25Hash != candidate.bm25Hash
                    or row.expectedCount != len(candidate.build.records)):
                raise LexicalIndexError("Grep candidate receipt changed", isRetryable=True)
            verified.append(row)
        GrepSource.requireUnchanged(db, {entry.source: entry.versions for entry in self.candidates})
        # A read selects the builds that were live when its lease was granted.
        # One instant for both sides leaves no moment with neither or both of them.
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        self.retire(db, scope=source.scope, documentId=source.documentId, retiredAt=now,
                    sources=None if replaceDocument else {row.sourceBuildId for row in verified})
        for row in verified:
            row.verifiedAt = now
            row.cleanupAfter = None
            row.state = "published"
        db.flush()
