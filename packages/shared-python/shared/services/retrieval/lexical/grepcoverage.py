"""Hourly proof that every grep index in use holds the rows of its published documents.

Publication and restore verify each build once. Public reads check only the
builds that match, so they cannot notice a build whose rows are gone. This check
compares the committed roster with the rows in the index. A namespace that fails
twice in a row raises an alert, and its grep reports an explicit error instead of
incomplete results until a later check or the operator's ``verify`` run passes.
An index created beside documents that were already published starts that way.

Closed indexes are left closed and checked after their next use. The exception is
an index marked incomplete: reads no longer open it, so only this check can.
"""

from datetime import datetime
import time
from typing import Final

from loguru import logger
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.core.logging import LogEvent
from shared.models.database.document import Document
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.groups import GrepGroups
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope

_ALL_ROWS: Final[str] = "all"
# A publication can commit between the roster and the count. Only a repeated gap is real.
_ATTEMPTS: Final[int] = 2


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
                "Grep index is missing committed rows")
        elif wasIncomplete:
            logger.bind(event=LogEvent.LEXICAL_GREP_RESTORED.value, registry_id=scope.fingerprint).info(
                "Grep index holds every committed row again")
        return isComplete

    def _holdsCommittedRows(self, scope: LexicalScope) -> bool:
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=scope,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            with GrepLifecycle(self._sessions).acquire(scope=scope, native=native, kind="verify") as lease:
                try:
                    builds: tuple[SelectedGrepBuild, ...] = self._selectBuilds(scope)
                except LexicalIndexError:
                    # A committed document or refinement has no verified grep build.
                    return False
                rows: dict[str, int] = self._countRows(lease)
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

    def _selectBuilds(self, scope: LexicalScope) -> tuple[SelectedGrepBuild, ...]:
        with self._sessions.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            revisions: dict[str, str] = {
                identity: revision for identity, revision in db.execute(
                    select(Document.document_id, Document.current_job_result_id).where(
                        Document.user_id == scope.ownerId, Document.namespace == scope.namespace,
                        Document.status == "active", Document.current_job_result_id.is_not(None),
                    )) if revision is not None
            }
            return SelectedGrepBuild.select(db, scope=scope, revisions=revisions)

    @staticmethod
    def _countRows(lease: GrepIndexLease[OpenSearchLexicalIndex]) -> dict[str, int]:
        groups: GrepGroups = GrepGroups(
            GrepMapping.buildFilters(lease.namespaceIndexId), {_ALL_ROWS: {"match_all": {}}},
        )
        for request in groups.getRequests():
            groups.accept(SearchResponse.decode(lease.native._request(
                "POST", f"/{lease.native.indexName}/_search?allow_partial_search_results=false",
                payload={"size": 0, "track_total_hits": True, **request},
            )))
        return groups.getCounts()[_ALL_ROWS]
