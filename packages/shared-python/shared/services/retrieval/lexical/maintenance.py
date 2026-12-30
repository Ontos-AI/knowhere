"""Lexical maintenance: per-item tasks dispatched on commit, plus an hourly safety sweep.

Work is normally dispatched when it is committed (see ``maintenance_signals``): one
task per retired or failed build, archived document, or failed enrichment attempt,
and one per index whose open/close outcome became unknown (see ``resolution``).
Each cleanup task claims its row with the same ``FOR UPDATE SKIP LOCKED`` lease as
the sweep, so a task and a sweep never process one row at the same time.

``maintainLexical`` runs hourly in the shared periodic database slot. It releases
uncertain leases that can no longer cover a request, resolves unsettled indexes,
collects whatever a lost or failed dispatch left pending, closes the indexes that
work emptied, runs index turnover as a safety net, and checks that open grep indexes
still hold their committed rows (see ``grepcoverage``). Between sweeps nothing here
queries the database unless work was committed.

Low-priority rollback-copy and retired-build work never gates completion.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Final

from loguru import logger
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from shared.core.celery_app import celery_app
from shared.core.config import settings
from shared.core.database_sync import get_sync_session_factory
from shared.models.database.document import Document
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicallease import LexicalLease
from shared.services.redis.periodic_task_lock import periodic_task_lock
from shared.services.retrieval.lexical.additivecleanup import AdditiveCleanup
from shared.services.retrieval.lexical.grepcleanup import GrepCleanup
from shared.services.retrieval.lexical.grepcoverage import GrepCoverage
from shared.services.retrieval.lexical.cleanup import LexicalCleanup
from shared.services.retrieval.lexical.cleanupbatch import CleanupBatch
from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.maintenance_signals import (
    CLEAN_ARCHIVED_DOCUMENT_TASK, CLEAN_BUILD_TASK, CLEAN_FAILED_ATTEMPT_TASK, RESOLVE_INDEX_TASK,
    LexicalMaintenanceSignals,
)
from shared.services.retrieval.lexical.manifest_maintenance import collectPublishedManifests
from shared.services.retrieval.lexical.resolution import LexicalIndexResolution
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.turnover import turnOverIndexes

MAINTAIN_TASK: Final[str] = "shared.services.retrieval.lexical.maintenance.maintainLexical"
# Matches the hourly beat_schedule slot in celery_app.py.
_SWEEP_PERIOD_SECONDS: Final[int] = 3600
# The sweep drains due work in bounded passes and stops well before the next slot.
_SWEEP_BUDGET_SECONDS: Final[float] = 300
_COVERAGE_BUDGET_SECONDS: Final[float] = 60
_CLAIM_LEASE: Final[timedelta] = timedelta(minutes=5)
# A task reschedules itself only for work due within the hour; the sweep owns the rest.
_RESCHEDULE_HORIZON: Final[timedelta] = timedelta(hours=1)
# Bounds reschedules for work that keeps declining (late writers, closed registries).
_MAXIMUM_HOPS: Final[int] = 3
# Writers check their lease before every batch, so once an uncertain lease expires at most one native
# request is still in flight, and it ends within the 30-second request timeout. The grace is a wide margin.
_UNCERTAIN_LEASE_GRACE: Final[timedelta] = timedelta(minutes=15)

_Outcome = str


@dataclass(frozen=True)
class _ClaimedBuild:
    identity: str
    namespaceIndexId: str
    copyState: str
    cleanupState: str


@celery_app.task(name=MAINTAIN_TASK)
def maintainLexical() -> int:
    """Hourly safety sweep; a duplicate Beat firing in the same window is skipped."""
    with periodic_task_lock(MAINTAIN_TASK, period_seconds=_SWEEP_PERIOD_SECONDS) as acquired:
        if not acquired:
            return 0
        return sweepLexical()


def sweepLexical() -> int:
    """Drain every due maintenance row within the sweep budget."""
    started: float = time.monotonic()
    deadline: float = started + _SWEEP_BUDGET_SECONDS
    isNativeServing: bool = settings.KNOWHERE_LEXICAL_BACKEND == "opensearch"
    sessions: sessionmaker[Session] = get_sync_session_factory()
    if isNativeServing:
        # Reserve the first minute of the sweep even when cleanup is backlogged or cannot claim work.
        _runSafely("Grep coverage", lambda: GrepCoverage(sessions).checkIndexes(started + _COVERAGE_BUDGET_SECONDS))
    # Settle uncertain leases before collecting the builds they protected.
    completed: int = _runSafely("Uncertain lease", lambda: _releaseSettledLeases(sessions))
    cleanedNamespaceIds: frozenset[str] = frozenset()
    while time.monotonic() < deadline:
        claimed: tuple[_ClaimedBuild, ...] | None = _claimPendingBuilds(sessions, isNativeServing)
        if claimed is None:
            return completed
        if not claimed:
            break
        builds: CleanupBatch = _processBuilds(sessions, claimed, isNativeServing)
        completed += builds.succeeded
        cleanedNamespaceIds |= builds.cleanedNamespaceIds
    if isNativeServing:
        # First, so a resolved index frees its slot before turnover counts capacity.
        completed += _runSafely("Index resolution",
            lambda: LexicalIndexResolution(sessionFactory=sessions).resolveDue(deadline))
        additive: CleanupBatch = _drain("Additive index", lambda: AdditiveCleanup(sessions).runBatch(), deadline)
        completed += additive.succeeded
        grep = _drain("Grep index", GrepCleanup(sessions).runBatch, deadline)
        completed += grep.succeeded
        cleanedNamespaceIds |= grep.cleanedNamespaceIds
        # The scan below checks 20 namespaces an hour, so one emptied here could stay open for a day.
        completed += _closeCleanedNamespaces(sessions, cleanedNamespaceIds | additive.cleanedNamespaceIds, deadline)
        completed += _runSafely("Empty namespace", lambda: LexicalCleanup(sessionFactory=sessions).closeEmptyNamespaces())
        completed += _runSafely("Index turnover", turnOverIndexes)
    completed += _runSafely("Manifest", lambda: collectPublishedManifests(sessions))
    return completed


@celery_app.task(name=CLEAN_BUILD_TASK)
def cleanBuild(buildId: str, hop: int = 0) -> _Outcome:
    """Collect one retired or failed build once it is due."""
    sessions: sessionmaker[Session] = get_sync_session_factory()
    with sessions.begin() as db:
        build: LexicalBuild | None = db.scalar(select(LexicalBuild).where(
            LexicalBuild.id == buildId, LexicalBuild.cleanupState == "pending").with_for_update(skip_locked=True))
        if build is None:
            return "skipped"
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        if build.nextMaintenanceAt is not None and build.nextMaintenanceAt > now:
            return _reschedule(CLEAN_BUILD_TASK, buildId, build.nextMaintenanceAt - now, hop)
        build.nextMaintenanceAt = now + _CLAIM_LEASE
        namespaceIndexId: str = build.namespaceIndexId
        documentId: str = build.documentId
    cleanup: LexicalCleanup = LexicalCleanup(sessionFactory=sessions)
    try:
        isComplete: bool = cleanup.collect(buildId)
    except Exception as error:
        logger.error("Lexical build cleanup deferred: build_id={}, error_type={}", buildId, type(error).__name__)
        isComplete = False
    if not isComplete:
        return _rescheduleWhenDue(sessions, buildId, hop)
    if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch":
        _runSafely("Grep index", lambda: GrepCleanup(sessions).runBatch(documentId=documentId).succeeded)
    _runSafely("Empty namespace", lambda: int(cleanup.closeEmptyNamespace(namespaceIndexId)))
    return "completed"


@celery_app.task(name=CLEAN_ARCHIVED_DOCUMENT_TASK)
def cleanArchivedDocument(documentId: str, hop: int = 0) -> _Outcome:
    """Remove one archived document from its index; the last pending cleanup closes an empty namespace."""
    sessions: sessionmaker[Session] = get_sync_session_factory()
    with sessions.begin() as db:
        document: Document | None = db.get(Document, documentId)
        if document is None or document.status != "archived" or document.index_cleanup_after is None:
            return "skipped"
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        if document.index_cleanup_after > now:
            return _reschedule(CLEAN_ARCHIVED_DOCUMENT_TASK, documentId, document.index_cleanup_after - now, hop)
        namespaceIndexId: str = LexicalScope(ownerId=document.user_id, namespace=document.namespace).fingerprint
    if not AdditiveCleanup(sessions).collectDocument(documentId):
        return _reschedule(CLEAN_ARCHIVED_DOCUMENT_TASK, documentId, _CLAIM_LEASE, hop)
    _runSafely("Grep index", lambda: GrepCleanup(sessions).runBatch(documentId=documentId).succeeded)
    _runSafely("Empty namespace", lambda: int(
        LexicalCleanup(sessionFactory=sessions).closeEmptyNamespace(namespaceIndexId)))
    return "completed"


@celery_app.task(name=CLEAN_FAILED_ATTEMPT_TASK)
def cleanFailedAttempt(attemptId: str, hop: int = 0) -> _Outcome:
    """Settle one enrichment attempt's native cleanup once it is due.

    A failed attempt loses its records; a published one has the builds whose
    rows it retired rewritten when its inline rewrite did not finish. The last
    pending cleanup closes an empty namespace.
    """
    sessions: sessionmaker[Session] = get_sync_session_factory()
    with sessions.begin() as db:
        attempt: DocumentEnrichmentPublication | None = db.get(DocumentEnrichmentPublication, attemptId)
        if attempt is None or attempt.state not in ("failed", "published") or attempt.cleanup_after is None:
            return "skipped"
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        if attempt.cleanup_after > now:
            return _reschedule(CLEAN_FAILED_ATTEMPT_TASK, attemptId, attempt.cleanup_after - now, hop)
        namespaceIndexId: str = LexicalScope(ownerId=attempt.user_id, namespace=attempt.namespace).fingerprint
    if not AdditiveCleanup(sessions).collectAttempt(attemptId):
        return _reschedule(CLEAN_FAILED_ATTEMPT_TASK, attemptId, _CLAIM_LEASE, hop)
    _runSafely("Empty namespace", lambda: int(
        LexicalCleanup(sessionFactory=sessions).closeEmptyNamespace(namespaceIndexId)))
    return "completed"


@celery_app.task(name=RESOLVE_INDEX_TASK)
def resolveIndex(registryId: str, hop: int = 0) -> _Outcome:
    """Resolve one index whose last open/close outcome is unknown; alerts after the last attempt."""
    if settings.KNOWHERE_LEXICAL_BACKEND != "opensearch":
        return "skipped"
    return LexicalIndexResolution().resolveDispatched(registryId, hop)


def _releaseSettledLeases(sessions: sessionmaker[Session]) -> int:
    """Release uncertain index-use leases once no request they covered can still reach the node.

    A lease turns uncertain when its holder lost track of an in-flight native request. Nothing else
    resolves it, and until it is released its build stays pending, its namespace index cannot close
    as empty and its revision's indexing input is retained.
    """
    with sessions.begin() as db:
        cutoff: datetime = LexicalCoordination.getDatabaseTime(db) - _UNCERTAIN_LEASE_GRACE
        leases: list[LexicalLease] = list(db.scalars(select(LexicalLease).where(
            LexicalLease.state == "uncertain", LexicalLease.expiresAt <= cutoff,
        ).with_for_update(skip_locked=True)))
        for lease in leases:
            lease.state = "released"
    if leases:
        logger.info("Released settled uncertain lexical leases: count={}", len(leases))
    return len(leases)


def _claimPendingBuilds(sessions: sessionmaker[Session],
                        isNativeServing: bool) -> tuple[_ClaimedBuild, ...] | None:
    """Claim one batch of due builds; None when the backend is not serving."""
    with sessions.begin() as db:
        control: LexicalBackendControl | None = db.get(
            LexicalBackendControl, 1, with_for_update={"read": True},
        )
        if control is None or control.backend != settings.KNOWHERE_LEXICAL_BACKEND or control.mode != "serving":
            return None
        if not isNativeServing and control.clusterUuid is None:
            return None
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        pending = (or_(LexicalBuild.legacyCopyState == "pending", LexicalBuild.cleanupState == "pending")
            if isNativeServing else (
                (LexicalBuild.state == "retired") & (LexicalBuild.cleanupState == "pending")
                & LexicalBuild.retainForManifestReads.is_(True)
            ))
        rows: list[LexicalBuild] = list(db.scalars(select(LexicalBuild)
                .where(pending)
                .where(or_(LexicalBuild.nextMaintenanceAt.is_(None), LexicalBuild.nextMaintenanceAt <= now))
                .order_by(LexicalBuild.nextMaintenanceAt.asc().nullsfirst(), LexicalBuild.createdAt, LexicalBuild.id)
                .limit(20).with_for_update(skip_locked=True)))
        for row in rows:
            row.nextMaintenanceAt = now + _CLAIM_LEASE
        return tuple(_ClaimedBuild(identity=row.id, namespaceIndexId=row.namespaceIndexId,
            copyState=row.legacyCopyState, cleanupState=row.cleanupState) for row in rows)


def _processBuilds(sessions: sessionmaker[Session], claimed: tuple[_ClaimedBuild, ...],
                   isNativeServing: bool) -> CleanupBatch:
    completed: int = 0
    cleanedNamespaceIds: set[str] = set()
    for build in claimed:
        if isNativeServing and build.copyState == "pending":
            try:
                completed += int(LegacyCopyDispatch.submit(build.identity))
            except Exception as error:
                logger.error("PG copy maintenance deferred: build_id={}, error_type={}",
                    build.identity, type(error).__name__)
        if build.cleanupState == "pending":
            try:
                if LexicalCleanup(sessionFactory=sessions).collect(build.identity):
                    completed += 1
                    cleanedNamespaceIds.add(build.namespaceIndexId)
            except Exception as error:
                logger.error("Lexical build cleanup deferred: build_id={}, error_type={}",
                    build.identity, type(error).__name__)
    return CleanupBatch(claimed=len(claimed), succeeded=completed, cleanedNamespaceIds=frozenset(cleanedNamespaceIds))


def _closeCleanedNamespaces(sessions: sessionmaker[Session], namespaceIndexIds: frozenset[str], deadline: float) -> int:
    """Close the namespaces this sweep emptied; past the budget the regular scan finds them."""
    cleanup: LexicalCleanup = LexicalCleanup(sessionFactory=sessions)
    completed: int = 0
    for namespaceIndexId in sorted(namespaceIndexIds):
        if time.monotonic() >= deadline:
            break
        completed += _runSafely("Empty namespace", partial(cleanup.closeEmptyNamespace, namespaceIndexId))
    return completed


def _drain(label: str, runBatch: Callable[[], CleanupBatch], deadline: float) -> CleanupBatch:
    """Repeat a bounded pass while it still claims due rows and the budget lasts."""
    total: CleanupBatch = CleanupBatch(claimed=0, succeeded=0)
    while time.monotonic() < deadline:
        try:
            batch: CleanupBatch = runBatch()
        except Exception as error:
            logger.error("{} maintenance deferred: error_type={}", label, type(error).__name__)
            break
        total += batch
        if batch.claimed == 0:
            break
    return total


def _runSafely(label: str, operation: Callable[[], int]) -> int:
    try:
        return operation()
    except Exception as error:
        logger.error("{} maintenance deferred: error_type={}", label, type(error).__name__)
        return 0


def _reschedule(taskName: str, identity: str, delay: timedelta, hop: int) -> _Outcome:
    """Send the task again when its row is due; far or repeated work waits for the sweep."""
    if hop >= _MAXIMUM_HOPS or delay > _RESCHEDULE_HORIZON:
        return "deferred"
    LexicalMaintenanceSignals.dispatch(taskName, identity, countdown=max(1.0, delay.total_seconds()), hop=hop + 1)
    return "deferred"


def _rescheduleWhenDue(sessions: sessionmaker[Session], buildId: str, hop: int) -> _Outcome:
    with sessions.begin() as db:
        build: LexicalBuild | None = db.get(LexicalBuild, buildId)
        if build is None or build.cleanupState != "pending":
            return "completed"
        now: datetime = LexicalCoordination.getDatabaseTime(db)
        dueAt: datetime = build.nextMaintenanceAt or now + _CLAIM_LEASE
    return _reschedule(CLEAN_BUILD_TASK, buildId, max(dueAt - now, timedelta(seconds=1)), hop)
