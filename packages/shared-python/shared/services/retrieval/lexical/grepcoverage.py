"""Hourly proof that every grep index in use holds the rows of its published documents.

Publication and restore verify each build once. Public reads check only the
builds that match, so they cannot notice a build whose rows are gone. Each sweep
checks the live analyzers and row counts, then tests one known literal if any
selected row has nonempty text. Two failed attempts raise an alert and make
grep in the affected namespace report an explicit error instead of
incomplete results until a later check or the operator's ``verify`` run passes.
An index created beside documents that were already published starts that way.

Closed indexes are left closed and checked after their next use. The exception is
an index marked incomplete: reads no longer open it, so only this check can.
"""

from datetime import datetime
import time
from typing import Final, NamedTuple

from loguru import logger
from sqlalchemy import String, and_, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.core.logging import LogEvent
from shared.models.database.document import Document, DocumentChunk
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.groups import GrepGroups
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.predicates import GrepPredicates
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope

_ALL_ROWS: Final[str] = "all"
_PROBE: Final[str] = "probe"
# A publication can commit between the roster and the count. Only a repeated gap is real.
_ATTEMPTS: Final[int] = 2


class _Probe(NamedTuple):
    buildId: str
    identity: str
    literal: str


class GrepCoverage:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions: sessionmaker[Session] = sessions

    def checkIndexes(self, deadline: float) -> int:
        """Check open and incomplete indexes, longest unchecked first; returns the number of complete ones."""
        with self._sessions.begin() as db:
            now: datetime = LexicalCoordination.getDatabaseTime(db)
            scopes: list[tuple[LexicalScope, datetime | None]] = [
                (LexicalScope(ownerId=owner, namespace=namespace), checked) for owner, namespace, checked in db.execute(
                    select(GrepNamespaceIndex.ownerId, GrepNamespaceIndex.namespace, GrepNamespaceIndex.checkedAt)
                    .where(GrepNamespaceIndex.indexUuid.is_not(None), or_(
                        GrepNamespaceIndex.state == "open",
                        and_(GrepNamespaceIndex.state == "closed", GrepNamespaceIndex.incompleteSince.is_not(None)),
                    ))
                    .order_by(GrepNamespaceIndex.checkedAt.asc().nullsfirst(), GrepNamespaceIndex.id)
                )
            ]
        completed: int = 0
        skipped: list[datetime | None] = []
        for i, (scope, checkedAt) in enumerate(scopes):
            if time.monotonic() >= deadline:
                skipped.extend(previous for _, previous in scopes[i:])
                break
            try:
                completed += int(self.checkNamespace(scope))
            except Exception as error:
                # The state of the index is unknown, which is not evidence of lost rows.
                skipped.append(checkedAt)
                logger.warning("Grep coverage check deferred: registry_id={}, error_type={}",
                               scope.fingerprint, type(error).__name__)
        if skipped:
            oldest: datetime | None = min((previous for previous in skipped if previous is not None), default=None)
            age: int | None = int((now - oldest).total_seconds()) if oldest is not None else None
            logger.bind(skipped=len(skipped), never_checked=skipped.count(None), oldest_age_seconds=age).warning(
                "Grep coverage deferred: skipped={}, never_checked={}, oldest_age_seconds={}",
                len(skipped), skipped.count(None), age)
        return completed

    def checkNamespace(self, scope: LexicalScope) -> bool:
        """Record whether the index holds every committed row."""
        isComplete: bool = any(self._holdsCommittedRows(scope) for _ in range(_ATTEMPTS))
        with self._sessions.begin() as db:
            now: datetime = LexicalCoordination.getDatabaseTime(db)
            row: GrepNamespaceIndex | None = db.get(GrepNamespaceIndex, scope.fingerprint, with_for_update=True)
            if row is None:
                return False
            wasIncomplete: bool = row.incompleteSince is not None
            row.checkedAt = now
            row.incompleteSince = None if isComplete else row.incompleteSince or now
        if not isComplete:
            logger.bind(event=LogEvent.LEXICAL_GREP_INCOMPLETE.value, registry_id=scope.fingerprint).error(
                "Grep index failed analyzer, coverage or search verification")
        elif wasIncomplete:
            logger.bind(event=LogEvent.LEXICAL_GREP_RESTORED.value, registry_id=scope.fingerprint).info(
                "Grep index passed analyzer, coverage and search verification again")
        return isComplete

    def _holdsCommittedRows(self, scope: LexicalScope) -> bool:
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=scope,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            with GrepLifecycle(self._sessions).acquire(scope=scope, native=native, kind="verify") as lease:
                name = lease.native.indexName
                # Transport errors defer the sweep. A verified mismatch counts against coverage.
                configuration = lease.native._request("GET", GrepIdentity.getAnalysisPath(name))
                try:
                    if GrepIdentity.getVerifiedUuid(name, configuration) != lease.indexUuid:
                        return False
                    builds, probe = self._selectBuilds(scope)
                except LexicalIndexError:
                    return False
                counts = self._countRows(lease, probe)
                # A retired sample explains a miss but cannot prove that live text is searchable.
                if probe and counts[_PROBE].get(probe.buildId) != 1:
                    return False
                rows = counts[_ALL_ROWS]
                short: list[str] = [
                    build.buildId for build in builds
                    if build.indexUuid != lease.indexUuid or build.epoch != lease.epoch
                    or rows.get(build.buildId, 0) != build.expectedCount
                ]
                return not short or not self._hasPublished(short)
        finally:
            native.close()

    def _hasPublished(self, buildIds: list[str]) -> bool:
        """Cleanup removes the rows of replaced and archived builds, never those of a published one."""
        with self._sessions.begin() as db:
            return bool(db.scalar(select(select(GrepBuildReceipt.id).where(
                GrepBuildReceipt.id.in_(buildIds), GrepBuildReceipt.state == "published",
            ).exists())))

    def _selectBuilds(self, scope: LexicalScope) -> tuple[tuple[SelectedGrepBuild, ...], _Probe | None]:
        with self._sessions.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            revisions: dict[str, str] = {
                identity: revision for identity, revision in db.execute(
                    select(Document.document_id, Document.current_job_result_id).where(
                        Document.user_id == scope.ownerId, Document.namespace == scope.namespace,
                        Document.status == "active", Document.current_job_result_id.is_not(None),
                    )) if revision is not None
            }
            builds = SelectedGrepBuild.select(db, scope=scope, revisions=revisions)
            return builds, self._getProbe(db, scope, builds)

    @staticmethod
    def _getProbe(db: Session, scope: LexicalScope, builds: tuple[SelectedGrepBuild, ...]) -> _Probe | None:
        # Empty strings count as indexed rows. Find one searchable prefix across the whole selection.
        buildIds: list[str] = [build.buildId for build in builds if build.expectedCount]
        if not buildIds:
            return None
        receipt = GrepBuildReceipt
        chunk = DocumentChunk
        row = db.execute(
            select(receipt.id, chunk.id, func.left(chunk.term_search_text, GrepMapping.TRIGRAM_SIZE + 1))
            .join_from(receipt, chunk, and_(
                chunk.document_id == receipt.documentId, chunk.job_result_id == receipt.revisionId,
                chunk.enrichment_attempt_id.is_not_distinct_from(receipt.attemptId),
            ))
            .where(
                receipt.id.in_(select(func.unnest(literal(buildIds, ARRAY(String)), type_=String))),
                chunk.user_id == scope.ownerId, chunk.namespace == scope.namespace,
                func.octet_length(chunk.term_search_text) > 0,
            ).limit(1)
        ).first()
        if row is None:
            return None
        return _Probe(row[0], GrepRecord.getIdentity(row[0], row[1]), row[2])

    @staticmethod
    def _countRows(
        lease: GrepIndexLease[OpenSearchLexicalIndex], probe: _Probe | None,
    ) -> dict[str, dict[str, int]]:
        queries: dict[str, dict[str, object]] = {_ALL_ROWS: {"match_all": {}}}
        if probe:
            window = next(GrepPredicates.getWindows((probe.literal,), wholeWord=False))
            match, = window.getQueries(named=False).values()
            queries[_PROBE] = {"bool": {"filter": [
                {"ids": {"values": [probe.identity]}}, match,
            ]}}
        groups = GrepGroups(GrepMapping.buildFilters(lease.namespaceIndexId), queries)
        for request in groups.getRequests():
            groups.accept(SearchResponse.decode(lease.native._request(
                "POST", f"/{lease.native.indexName}/_search?allow_partial_search_results=false",
                payload={"size": 0, "track_total_hits": True, **request},
            )))
        return groups.getCounts()
