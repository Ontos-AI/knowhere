from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from loguru import logger
from sqlalchemy import ColumnElement, and_, delete, event, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from shared.core.config import app_config, settings
from shared.core.database_sync import get_sync_db_context
from shared.models.database.document import (
    SCOPE_KIND_PAGE_RANGE,
    SCOPE_KIND_SHEET_GROUP,
    Document,
    DocumentChunk,
    DocumentReadPage,
    DocumentReadSheet,
    DocumentScopeEnrichment,
)
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.models.schemas.progressive_ingestion import (
    EnhancementStage,
    ProgressiveIngestionState,
)
from shared.services.jobs.progressive_ingestion import (
    read_progressive_state,
    write_progressive_state,
)
from shared.services.jobs.progressive_levels import (
    REFINED_SCOPE_STATE,
    refresh_progressive_levels,
)
from shared.services.jobs.progressive_stages import (
    WHOLE_FILE_FINAL_PARSE_TRACKS,
    required_stages_before_finalization,
)
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.hydration.row_utils import (
    coerce_page_nums,
    extract_matched_page_nums,
    extract_page_nums,
    is_unrefined_page,
    normalize_chunk_type,
    page_enrichment_state,
)
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.utils.utc_now import utc_now_naive

COARSE_SCOPE_STATE = "coarse"
_QUEUED_STATE = "queued"
_RUNNING_STATE = "running"
_FAILED_STATE = "failed"
_HELD_STATES = (_RUNNING_STATE, REFINED_SCOPE_STATE)
_RESETTABLE_STATES = (COARSE_SCOPE_STATE, _QUEUED_STATE)
MAX_SCOPE_ENRICHMENT_ATTEMPTS = 3
_PRIVATE_STORAGE: CorpusStorage = CorpusStorage("PRIVATE")
_RECOVERY_BATCH_SIZE = 100

ENRICH_SCOPE_TASK_NAME = "app.core.tasks.enrichment_tasks.enrich_page_memory_scope"
BUILD_STRUCTURE_TASK_NAME = (
    "app.core.tasks.enrichment_tasks.build_page_memory_structure"
)
LOCATE_DIRECTORY_TASK_NAME = (
    "app.core.tasks.enrichment_tasks.locate_page_memory_directory"
)
CHUNK_FINAL_TASK_NAME = "app.core.tasks.enrichment_tasks.run_chunk_final_enrichment"
ENRICH_SHEET_GROUP_TASK_NAME = "app.core.tasks.enrichment_tasks.enrich_sheet_group_scope"
_ENRICH_SCOPE_TASK_BY_KIND: dict[str, str] = {
    SCOPE_KIND_PAGE_RANGE: ENRICH_SCOPE_TASK_NAME,
    SCOPE_KIND_SHEET_GROUP: ENRICH_SHEET_GROUP_TASK_NAME,
}
LOW_ENRICHMENT_QUEUE = "document_ingestion_low"
NORMAL_ENRICHMENT_QUEUE = "document_ingestion_medium"
HIGH_ENRICHMENT_QUEUE = "document_ingestion_high"
HIGH_ENRICHMENT_TASK_PRIORITY = 9


def enrich_scope_task_name(scope_kind: str) -> str:
    """Celery task that refines one coarse scope of the given kind."""
    return _ENRICH_SCOPE_TASK_BY_KIND[scope_kind]


def scope_claimable_filter(now: datetime) -> ColumnElement[bool]:
    """Single source of truth for which enrichment rows may be claimed or re-queued.

    A row is claimable when it is still ``coarse``/``queued``, when it failed
    with fewer than ``MAX_SCOPE_ENRICHMENT_ATTEMPTS`` attempts, or when it has
    been stuck in ``running`` past the Celery hard time limit (indicating the
    previous worker was killed by OOM/SIGKILL without releasing the row).
    ``TASK_TIME_LIMIT_SECONDS`` is strictly smaller than the broker redelivery
    window, so a running row older than it cannot still be owned by a live task.
    """
    if _PRIVATE_STORAGE.usesAdditivePublication():
        return and_(
            DocumentScopeEnrichment.state == _QUEUED_STATE,
            DocumentScopeEnrichment.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
        )
    stale_cutoff = now - timedelta(seconds=app_config.TASK_TIME_LIMIT_SECONDS)
    return and_(
        DocumentScopeEnrichment.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
        or_(
            DocumentScopeEnrichment.state.in_(_RESETTABLE_STATES),
            and_(
                DocumentScopeEnrichment.state == _FAILED_STATE,
                DocumentScopeEnrichment.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
            ),
            and_(
                DocumentScopeEnrichment.state == _RUNNING_STATE,
                DocumentScopeEnrichment.updated_at < stale_cutoff,
            ),
        ),
    )


def claim_scope_enrichment(
    db: Session,
    *,
    job_result_id: str,
    scope_id: str,
    claim_generation: str,
    now: datetime,
) -> str | None:
    """Claim one claimable scope row as ``running``; return its document id."""
    return db.execute(
        update(DocumentScopeEnrichment)
        .where(DocumentScopeEnrichment.job_result_id == job_result_id)
        .where(DocumentScopeEnrichment.scope_id == scope_id)
        .where(scope_claimable_filter(now))
        .values(
            state=_RUNNING_STATE,
            claim_generation=claim_generation,
            attempts=DocumentScopeEnrichment.attempts + 1,
            updated_at=now,
        )
        .returning(DocumentScopeEnrichment.document_id)
    ).scalar_one_or_none()


def mark_scope_enrichment_failed(
    *, job_result_id: str, scope_id: str, claim_generation: str | None
) -> None:
    """Fail a running scope only while this claim generation still owns it."""
    now = utc_now_naive()
    with get_sync_db_context() as db:
        failed = db.execute(
            update(DocumentScopeEnrichment)
            .where(DocumentScopeEnrichment.job_result_id == job_result_id)
            .where(DocumentScopeEnrichment.scope_id == scope_id)
            .where(DocumentScopeEnrichment.claim_generation == claim_generation)
            .where(DocumentScopeEnrichment.state == _RUNNING_STATE)
            .values(state=_FAILED_STATE, updated_at=now)
            .returning(DocumentScopeEnrichment.document_id, DocumentScopeEnrichment.attempts)
        ).one_or_none()
        if failed is None or not claim_generation or not _PRIVATE_STORAGE.usesAdditivePublication():
            return
        from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox
        from shared.services.retrieval.lexical.additivepublication import AdditivePublication
        from shared.services.retrieval.publication_scope_content import _invalidate_namespace_after_commit

        document = db.get(Document, failed.document_id)
        result = db.get(JobResult, job_result_id)
        if document is None or result is None:
            return
        scope = DocumentPublicationScope(
            user_id=document.user_id, namespace=document.namespace, document_id=document.document_id,
            job_result_id=job_result_id, source_file_name=document.source_file_name,
        )
        AdditivePublication.fail(db, scope=scope, attemptId=claim_generation)
        outbox = SyncJobWebhookOutbox()
        event = outbox.create_event(
            db, job_id=result.job_id, event_type="job.enrichment.failed",
            attempt_key=claim_generation,
            extra_payload={
                "document_id": document.document_id,
                "unit_id": scope_id,
                "attempt": failed.attempts,
                "can_retry": failed.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
                "error": {"code": "ENRICHMENT_ATTEMPT_FAILED"},
            },
        )
        _invalidate_namespace_after_commit(db, user_id=scope.user_id, namespace=scope.namespace)
    outbox.enqueue_after_commit(event)
    try:
        AdditivePublication.cleanup(scope=scope, attemptId=claim_generation)
    except Exception as error:
        logger.warning("Enrichment index cleanup deferred for {}: {}", claim_generation, type(error).__name__)


def write_page_scopes(
    db: Session,
    *,
    document_id: str,
    job_result_id: str,
    scopes: Mapping[str, tuple[int, int]],
) -> None:
    """Make the page-range Fine units of a revision those of ``scopes``.

    The units follow the chapter tree, so locating a title divides the unit
    it lies in. The caller leaves out the units inside a held one
    (``held_page_scopes``): a unit being refined or already refined stays,
    and so does a named unit that already has a row. Every other row goes. A
    named unit without a row gets one, queued at once when reads have already
    returned enough of its pages.
    """
    existing: dict[str, str] = {
        scope_id: state
        for scope_id, state in db.execute(
            select(DocumentScopeEnrichment.scope_id, DocumentScopeEnrichment.state)
            .where(DocumentScopeEnrichment.job_result_id == job_result_id)
            .where(DocumentScopeEnrichment.scope_kind == SCOPE_KIND_PAGE_RANGE)
            .with_for_update()
        )
    }
    removed: list[str] = [
        scope_id
        for scope_id, state in existing.items()
        if state not in _HELD_STATES and scope_id not in scopes
    ]
    if removed:
        db.execute(
            delete(DocumentScopeEnrichment)
            .where(DocumentScopeEnrichment.job_result_id == job_result_id)
            .where(DocumentScopeEnrichment.scope_id.in_(removed))
        )
    added: dict[str, tuple[int, int]] = {
        scope_id: pages for scope_id, pages in scopes.items() if scope_id not in existing
    }
    if not added:
        return
    # Reads of the page rows count toward the units registered over them.
    read_pages: set[int] = set(
        db.execute(
            select(DocumentReadPage.page).where(
                DocumentReadPage.job_result_id == job_result_id
            )
        ).scalars()
    )
    now = utc_now_naive()
    rows: list[DocumentScopeEnrichment] = []
    for scope_id, (page_start, page_end) in added.items():
        read_enough: bool = _page_read_share(
            page_start=page_start, page_end=page_end, read_pages=read_pages
        ) > settings.FINE_READ_COVERAGE_THRESHOLD
        rows.append(
            DocumentScopeEnrichment(
                id=f"dse_{uuid4().hex[:12]}",
                document_id=document_id,
                job_result_id=job_result_id,
                scope_id=scope_id,
                scope_kind=SCOPE_KIND_PAGE_RANGE,
                page_start=page_start,
                page_end=page_end,
                state=_QUEUED_STATE if read_enough else COARSE_SCOPE_STATE,
                priority="high" if read_enough else None,
                attempts=0,
                last_hit_at=now if read_enough else None,
                updated_at=now,
            )
        )
    db.add_all(rows)
    db.flush()
    _enqueue_scopes_after_commit(
        db,
        job_result_id=job_result_id,
        scopes=[
            (row.scope_id, row.scope_kind) for row in rows if row.state == _QUEUED_STATE
        ],
    )


def held_page_scopes(db: Session, *, job_result_id: str) -> set[str]:
    """The page-range units being refined or already refined, locked until the transaction ends.

    These keep their pages when the chapter tree is cut finer.
    """
    return set(
        db.execute(
            select(DocumentScopeEnrichment.scope_id)
            .where(DocumentScopeEnrichment.job_result_id == job_result_id)
            .where(DocumentScopeEnrichment.scope_kind == SCOPE_KIND_PAGE_RANGE)
            .where(DocumentScopeEnrichment.state.in_(_HELD_STATES))
            .with_for_update()
        ).scalars()
    )


def _page_read_share(*, page_start: int, page_end: int, read_pages: set[int]) -> float:
    """Share of a chapter's page range whose text reads returned."""
    pages = range(page_start, page_end + 1)
    return sum(1 for page in pages if page in read_pages) / len(pages)


def _sheet_read_share(*, sheet_names: list[str], read_sheets: set[str]) -> float:
    """Share of a sheet group's sheets whose tables reads returned."""
    sheets = set(sheet_names)
    return len(sheets & read_sheets) / len(sheets)


def _enqueue_scopes_after_commit(
    db: Session, *, job_result_id: str, scopes: list[tuple[str, str]]
) -> None:
    """Send the queued scopes once their rows commit; unsent ones go back to coarse."""
    if not scopes:
        return
    is_active: list[bool] = [True]

    def send(session: Session) -> None:
        del session
        if not is_active[0]:
            return
        is_active[0] = False
        sent: list[str] = []
        try:
            from shared.core.celery_app import get_celery_app

            celery_app = get_celery_app()
            for scope_id, scope_kind in scopes:
                celery_app.send_task(
                    enrich_scope_task_name(scope_kind),
                    args=[job_result_id, scope_id],
                    queue=HIGH_ENRICHMENT_QUEUE,
                    priority=HIGH_ENRICHMENT_TASK_PRIORITY,
                )
                sent.append(scope_id)
        except Exception as exc:
            logger.warning(
                f"Failed to send scopes read before their rows existed for {job_result_id}: {exc}"
            )
            _revert_queued_scopes_to_coarse(
                job_result_id=job_result_id,
                scope_ids=[scope_id for scope_id, _ in scopes if scope_id not in sent],
            )

    def cancel(session: Session) -> None:
        del session
        is_active[0] = False

    event.listen(db, "after_commit", send, once=True)
    event.listen(db, "after_rollback", cancel, once=True)


def sheet_group_scopes(table_metadatas: Iterable[object]) -> dict[str, list[str]]:
    """The sheet names of each sheet-group scope, in the order its table chunks come."""
    groups: dict[str, list[str]] = {}
    for metadata in table_metadatas:
        if not isinstance(metadata, dict):
            continue
        if metadata.get("scope_kind") != SCOPE_KIND_SHEET_GROUP:
            continue
        groups.setdefault(str(metadata["scope_id"]), list(metadata["sheet_names"]))
    return groups


def write_coarse_sheet_group_scopes(
    db: Session,
    *,
    document_id: str,
    job_result_id: str,
) -> bool:
    """Create one ``coarse`` row per sheet group of a published spreadsheet baseline."""
    published = (
        db.execute(
            select(DocumentChunk.chunk_metadata)
            .where(DocumentChunk.document_id == document_id)
            .where(DocumentChunk.job_result_id == job_result_id)
            .where(DocumentChunk.chunk_type == "table")
            .order_by(DocumentChunk.sort_order, DocumentChunk.id)
        )
        .scalars()
        .all()
    )
    groups: dict[str, list[str]] = sheet_group_scopes(published)
    if not groups:
        return False

    db.execute(
        delete(DocumentScopeEnrichment).where(
            DocumentScopeEnrichment.job_result_id == job_result_id
        )
    )
    now = utc_now_naive()
    db.add_all(
        [
            DocumentScopeEnrichment(
                id=f"dse_{uuid4().hex[:12]}",
                document_id=document_id,
                job_result_id=job_result_id,
                scope_id=scope_id,
                scope_kind=SCOPE_KIND_SHEET_GROUP,
                sheet_names=sheet_names,
                state=COARSE_SCOPE_STATE,
                attempts=0,
                updated_at=now,
            )
            for scope_id, sheet_names in groups.items()
        ]
    )
    db.flush()
    return True


def enqueue_page_memory_structure_after_commit(
    job_result_id: str, *, countdown_seconds: int | None = None
) -> bool:
    """Enqueue the background task that finds a text baseline's chapter tree, at normal priority.

    ``countdown_seconds`` delays the task; without it the task may start at once.
    """
    if not job_result_id:
        return False
    try:
        from shared.core.celery_app import get_celery_app

        get_celery_app().send_task(
            BUILD_STRUCTURE_TASK_NAME,
            args=[job_result_id],
            queue=NORMAL_ENRICHMENT_QUEUE,
            countdown=countdown_seconds,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to send build_page_memory_structure task after commit "
            f"(ignored): job_result_id={job_result_id}, error={exc}"
        )
        return False


def enqueue_directory_locate(
    job_result_id: str, section_ids: list[str] | None, claim_generation: str
) -> None:
    """Send the task that finds the pages of the named titles; of every title when None.

    Someone is waiting for the pages, so the task takes the queue of chapters
    refined on read, under the claim the request took. A failed send raises:
    the caller asked for this work.
    """
    from shared.core.celery_app import get_celery_app

    get_celery_app().send_task(
        LOCATE_DIRECTORY_TASK_NAME,
        args=[job_result_id, section_ids, claim_generation],
        queue=HIGH_ENRICHMENT_QUEUE,
        priority=HIGH_ENRICHMENT_TASK_PRIORITY,
    )


def enqueue_chunk_final_after_commit(job_result_id: str) -> bool:
    """Enqueue the chunk-track progressive final parse at normal priority."""
    if not job_result_id:
        return False
    try:
        from shared.core.celery_app import get_celery_app

        get_celery_app().send_task(
            CHUNK_FINAL_TASK_NAME,
            args=[job_result_id],
            queue=NORMAL_ENRICHMENT_QUEUE,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to send run_chunk_final_enrichment task after commit "
            f"(ignored): job_result_id={job_result_id}, error={exc}"
        )
        return False


def _revert_queued_scopes_to_coarse(
    *,
    job_result_id: str,
    scope_ids: list[str],
) -> None:
    now = utc_now_naive()
    try:
        with get_sync_db_context() as db:
            db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == job_result_id)
                .where(DocumentScopeEnrichment.scope_id.in_(scope_ids))
                .where(DocumentScopeEnrichment.state == _QUEUED_STATE)
                .values(state=COARSE_SCOPE_STATE, priority=None, updated_at=now)
            )
    except Exception as exc:
        logger.warning(
            f"Failed to revert unsent scopes to coarse for {job_result_id}: {exc}"
        )


def _row_returned_revision_content(row: dict[str, Any]) -> bool:
    if not str(row.get("job_result_id") or "").strip():
        return False
    if str(row.get("content") or "").strip():
        return True
    composed = row.get("composed")
    return isinstance(composed, list) and any(composed)


def _revision_enrichment_status(doc_meta: object, job_meta: object) -> str:
    raw_status = None
    if isinstance(doc_meta, dict):
        raw_status = doc_meta.get("enrichment_status")
    if not raw_status and isinstance(job_meta, dict):
        raw_status = job_meta.get("enrichment_status")
    return str(raw_status or "").strip().lower()


def _on_demand_retryable_scope_filter(now: datetime) -> ColumnElement[bool]:
    stale_cutoff = now - timedelta(seconds=app_config.TASK_TIME_LIMIT_SECONDS)
    if _PRIVATE_STORAGE.usesAdditivePublication():
        return or_(
            and_(
                DocumentScopeEnrichment.state == COARSE_SCOPE_STATE,
                DocumentScopeEnrichment.last_hit_at.is_not(None),
            ),
            and_(
                DocumentScopeEnrichment.state.in_((_QUEUED_STATE, _RUNNING_STATE)),
                DocumentScopeEnrichment.updated_at <= stale_cutoff,
            ),
        )
    return or_(
        and_(
            DocumentScopeEnrichment.state == COARSE_SCOPE_STATE,
            DocumentScopeEnrichment.last_hit_at.is_not(None),
        ),
        and_(
            DocumentScopeEnrichment.state == _QUEUED_STATE,
            DocumentScopeEnrichment.updated_at <= stale_cutoff,
        ),
        and_(
            DocumentScopeEnrichment.state == _FAILED_STATE,
            DocumentScopeEnrichment.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
            DocumentScopeEnrichment.last_hit_at.is_not(None),
        ),
        and_(
            DocumentScopeEnrichment.state == _RUNNING_STATE,
            DocumentScopeEnrichment.updated_at < stale_cutoff,
        ),
    )


def _get_pending_chunk_final_state(
    document_metadata: dict[str, Any] | None,
    job_metadata: dict[str, Any] | None,
) -> ProgressiveIngestionState | None:
    metadata = job_metadata if isinstance(job_metadata, dict) else {}
    if JobMetadataHelper.get_parse_track(metadata) not in WHOLE_FILE_FINAL_PARSE_TRACKS:
        return None
    if _revision_enrichment_status(document_metadata, metadata) != "text":
        return None
    state = read_progressive_state(document_metadata)
    if state is None or state.enhancement.status in {"complete", "failed"}:
        return None
    stage = state.stages.get("finalization", {})
    stage_status = str(stage.get("status") or "pending").strip().lower()
    if stage_status == "failed" and _PRIVATE_STORAGE.usesAdditivePublication():
        return state if int(stage.get("attempts", 0)) < MAX_SCOPE_ENRICHMENT_ATTEMPTS else None
    if stage_status != "pending":
        return None
    return state


def mark_chunk_final_queued(state: ProgressiveIngestionState) -> None:
    """Mark chunk-track Final as sent, so reads and the sweeper do not send it again."""
    stages: dict[str, EnhancementStage] = dict(state.stages)
    stage: EnhancementStage = {**stages.get("finalization", {})}
    if _PRIVATE_STORAGE.usesAdditivePublication():
        stage["claim_generation"] = None
        stage["claimed_at"] = None
    stages["finalization"] = {**stage, "status": "running"}
    state.stages = stages


async def _enqueue_chunk_final_on_returned_rows(
    db: Any,
    rows: list[dict[str, Any]],
    *,
    skip_locked: bool,
) -> list[str]:
    """Queue chunk-track Final once for revisions whose rows this read actually returned."""
    revision_ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not _row_returned_revision_content(row):
            continue
        job_result_id = str(row.get("job_result_id") or "").strip()
        if not job_result_id or job_result_id in seen:
            continue
        seen.add(job_result_id)
        revision_ids.append(job_result_id)
    if not revision_ids:
        return []

    claimed: list[str] = []
    try:
        # Keep optional claim failures from aborting the classic read transaction.
        transaction = db.begin_nested() if skip_locked else nullcontext()
        async with transaction:
            snapshots = await db.execute(
                select(JobResult.id, JobResult.document_metadata, Job.job_metadata)
                .join(Job, Job.job_id == JobResult.job_id)
                .where(JobResult.id.in_(revision_ids))
            )
            eligible_ids: list[str] = [
                revision_id
                for revision_id, document_metadata, job_metadata in snapshots
                if _get_pending_chunk_final_state(document_metadata, job_metadata)
                is not None
            ]
            if not eligible_ids:
                return []

            loaded = (
                await db.execute(
                    select(JobResult, Job)
                    .join(Job, Job.job_id == JobResult.job_id)
                    .where(JobResult.id.in_(eligible_ids))
                    .order_by(JobResult.id)
                    .with_for_update(of=JobResult, skip_locked=skip_locked)
                    .execution_options(populate_existing=True)
                )
            ).all()
            for job_result, job in loaded:
                # A concurrent reader may have claimed Final after the unlocked read.
                state = _get_pending_chunk_final_state(
                    job_result.document_metadata, job.job_metadata
                )
                if state is None:
                    continue
                mark_chunk_final_queued(state)
                job_result.document_metadata = write_progressive_state(
                    job_result.document_metadata, state
                )
                claimed.append(str(job_result.id))
        if claimed:
            await db.commit()
    except Exception as exc:
        logger.warning(f"Failed to claim chunk-final enqueue on read (ignored): {exc}")
        return []

    if not claimed:
        return []

    sent: list[str] = []
    try:
        for job_result_id in claimed:
            if enqueue_chunk_final_after_commit(job_result_id):
                sent.append(job_result_id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue chunk-final on read (reverting unsent to pending): {exc}"
        )
    unsent = [job_result_id for job_result_id in claimed if job_result_id not in sent]
    if not unsent:
        return sent
    try:
        for job_result_id in unsent:
            result = await db.execute(
                select(JobResult)
                .where(JobResult.id == job_result_id)
                .with_for_update(of=JobResult)
            )
            job_result = result.scalar_one_or_none()
            if job_result is None:
                continue
            state = read_progressive_state(job_result.document_metadata)
            if state is None:
                continue
            stages: dict[str, EnhancementStage] = dict(state.stages)
            stage: EnhancementStage = {**stages.get("finalization", {})}
            if stage.get("status") != "running" or stage.get("claimed_at"):
                continue
            stages["finalization"] = {**stage, "status": "pending"}
            state.stages = stages
            job_result.document_metadata = write_progressive_state(
                job_result.document_metadata, state
            )
        await db.commit()
    except Exception as revert_exc:
        logger.warning(
            f"Failed to revert unsent chunk-final enqueue to pending: {revert_exc}"
        )
    return sent


async def promote_scopes_on_read(
    db: Any,
    rows: list[dict[str, Any]],
    *,
    skip_locked_chunk_final: bool = False,
) -> list[tuple[str, str]]:
    """Record what a read returned, then queue Fine for scopes read enough.

    Chunk-track Final starts on the first read of its revision. A coarse scope
    starts Fine once reads have returned more than the configured share of
    its pages or sheets; after that, a read of its rows retries a failure.
    """
    await _enqueue_chunk_final_on_returned_rows(
        db, rows, skip_locked=skip_locked_chunk_final
    )
    read_pages: set[tuple[str, int]] = set()
    read_sheets: set[tuple[str, str]] = set()
    returned_sheet_groups: set[tuple[str, str]] = set()
    for row in rows:
        if not _row_returned_revision_content(row):
            continue
        job_result_id = str(row.get("job_result_id") or "").strip()
        metadata = row.get("chunk_metadata") or row.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        if metadata.get("scope_kind") == SCOPE_KIND_SHEET_GROUP:
            if page_enrichment_state(row) == COARSE_SCOPE_STATE:
                if metadata.get("sheet_name"):
                    read_sheets.add((job_result_id, str(metadata["sheet_name"])))
                scope_id = str(metadata.get("scope_id") or "").strip()
                if scope_id:
                    returned_sheet_groups.add((job_result_id, scope_id))
        elif normalize_chunk_type(row.get("chunk_type")) == "page" and is_unrefined_page(row):
            pages = extract_matched_page_nums(row) or coerce_page_nums(extract_page_nums(row))
            read_pages.update((job_result_id, page) for page in pages)
    revisions: set[str] = (
        {revision for revision, _ in read_pages}
        | {revision for revision, _ in read_sheets}
        | {revision for revision, _ in returned_sheet_groups}
    )
    if not revisions:
        return []

    promoted: list[tuple[str, str]] = []
    task_names: dict[tuple[str, str], str] = {}
    now = utc_now_naive()
    try:
        if read_pages:
            await db.execute(
                insert(DocumentReadPage)
                .values(
                    [
                        {"job_result_id": revision, "page": page}
                        for revision, page in sorted(read_pages)
                    ]
                )
                .on_conflict_do_nothing()
            )
        if read_sheets:
            await db.execute(
                insert(DocumentReadSheet)
                .values(
                    [
                        {"job_result_id": revision, "sheet_name": sheet_name}
                        for revision, sheet_name in sorted(read_sheets)
                    ]
                )
                .on_conflict_do_nothing()
            )
        pages_by_revision: dict[str, set[int]] = {}
        for revision, page in await db.execute(
            select(DocumentReadPage.job_result_id, DocumentReadPage.page).where(
                DocumentReadPage.job_result_id.in_(revisions)
            )
        ):
            pages_by_revision.setdefault(revision, set()).add(page)
        sheets_by_revision: dict[str, set[str]] = {}
        for revision, sheet_name in await db.execute(
            select(DocumentReadSheet.job_result_id, DocumentReadSheet.sheet_name).where(
                DocumentReadSheet.job_result_id.in_(revisions)
            )
        ):
            sheets_by_revision.setdefault(revision, set()).add(sheet_name)

        claimable = DocumentScopeEnrichment.state == COARSE_SCOPE_STATE
        if _PRIVATE_STORAGE.usesAdditivePublication():
            claimable = and_(
                DocumentScopeEnrichment.state.in_((COARSE_SCOPE_STATE, _FAILED_STATE)),
                DocumentScopeEnrichment.attempts < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
            )
        targets: list[tuple[str, str]] = []
        for (
            job_result_id,
            scope_id,
            scope_kind,
            page_start,
            page_end,
            sheet_names,
            last_hit_at,
        ) in await db.execute(
            select(
                DocumentScopeEnrichment.job_result_id,
                DocumentScopeEnrichment.scope_id,
                DocumentScopeEnrichment.scope_kind,
                DocumentScopeEnrichment.page_start,
                DocumentScopeEnrichment.page_end,
                DocumentScopeEnrichment.sheet_names,
                DocumentScopeEnrichment.last_hit_at,
            )
            .where(DocumentScopeEnrichment.job_result_id.in_(revisions), claimable)
            .order_by(DocumentScopeEnrichment.job_result_id, DocumentScopeEnrichment.scope_id)
        ):
            if last_hit_at is not None:
                # The scope crossed the threshold before; a read of its rows retries it.
                # A page-range unit has no rows of its own before it is refined:
                # its rows are the unrefined pages of its range.
                returned: bool = (
                    (job_result_id, scope_id) in returned_sheet_groups
                    if scope_kind == SCOPE_KIND_SHEET_GROUP
                    else any(
                        (job_result_id, page) in read_pages
                        for page in range(page_start, page_end + 1)
                    )
                )
                if returned:
                    targets.append((job_result_id, scope_id))
                continue
            share: float = (
                _sheet_read_share(
                    sheet_names=list(sheet_names),
                    read_sheets=sheets_by_revision.get(job_result_id, set()),
                )
                if scope_kind == SCOPE_KIND_SHEET_GROUP
                else _page_read_share(
                    page_start=page_start,
                    page_end=page_end,
                    read_pages=pages_by_revision.get(job_result_id, set()),
                )
            )
            if share > settings.FINE_READ_COVERAGE_THRESHOLD:
                targets.append((job_result_id, scope_id))

        for job_result_id, scope_id in targets:
            scope_rows = select(DocumentScopeEnrichment.id).where(
                DocumentScopeEnrichment.job_result_id == job_result_id,
                DocumentScopeEnrichment.scope_id == scope_id,
                claimable,
            )
            if _PRIVATE_STORAGE.usesAdditivePublication():
                scope_rows = scope_rows.with_for_update(skip_locked=True)
            result = await db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.id == scope_rows.scalar_subquery())
                .values(
                    state=_QUEUED_STATE,
                    priority="high",
                    last_hit_at=now,
                    updated_at=now,
                )
                .returning(DocumentScopeEnrichment.scope_kind)
            )
            scope_kind = result.scalar_one_or_none()
            if scope_kind is not None:
                promoted.append((job_result_id, scope_id))
                task_names[(job_result_id, scope_id)] = enrich_scope_task_name(
                    scope_kind
                )
        await db.commit()
    except Exception as exc:
        logger.warning(f"Failed to promote scope enrichment on read (ignored): {exc}")
        return []

    if not promoted:
        return []

    sent: list[tuple[str, str]] = []
    try:
        from shared.core.celery_app import get_celery_app

        celery_app = get_celery_app()
        for job_result_id, scope_id in promoted:
            celery_app.send_task(
                task_names[(job_result_id, scope_id)],
                args=[job_result_id, scope_id],
                queue=HIGH_ENRICHMENT_QUEUE,
                priority=HIGH_ENRICHMENT_TASK_PRIORITY,
            )
            sent.append((job_result_id, scope_id))
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue promoted scope enrichment on read (reverting unsent to coarse): {exc}"
        )
        now_revert = utc_now_naive()
        unsent_pairs = [item for item in promoted if item not in sent]
        try:
            for job_result_id, scope_id in unsent_pairs:
                await db.execute(
                    update(DocumentScopeEnrichment)
                    .where(DocumentScopeEnrichment.job_result_id == job_result_id)
                    .where(DocumentScopeEnrichment.scope_id == scope_id)
                    .where(DocumentScopeEnrichment.state == _QUEUED_STATE)
                    .values(state=COARSE_SCOPE_STATE, priority=None, updated_at=now_revert)
                )
            if unsent_pairs:
                await db.commit()
        except Exception as revert_exc:
            logger.warning(
                f"Failed to revert unsent promoted scopes to coarse: {revert_exc}"
            )
        return sent
    return sent


def _should_skip_chunk_final_recovery(*, doc_meta: object, now: datetime) -> bool:
    doc_dict = doc_meta if isinstance(doc_meta, dict) else {}
    state = read_progressive_state(doc_dict)
    if state is None:
        return True
    if state.enhancement.status in {"failed", "complete"}:
        return True
    finalization = state.stages.get("finalization", {})
    if _PRIVATE_STORAGE.usesAdditivePublication() and finalization.get("status") != "running":
        return True
    if str(finalization.get("status") or "pending").strip().lower() == "pending":
        return True
    return not _can_recover_stage(finalization, now=now)


def _should_skip_structure_recovery(
    *,
    doc_meta: object,
    job_meta: object,
    now: datetime,
) -> bool:
    doc_dict = doc_meta if isinstance(doc_meta, dict) else {}
    job_dict = job_meta if isinstance(job_meta, dict) else {}
    state = read_progressive_state(doc_dict)
    if state is not None and (
        state.stages.get("structure", {}).get("status") == "complete"
        or state.enhancement.status in {"failed", "complete"}
    ):
        return True
    if state is not None and not _can_recover_stage(
        state.stages.get("structure", {}), now=now
    ):
        return True
    raw_claimed_at = doc_dict.get("structure_claimed_at") or job_dict.get(
        "structure_claimed_at"
    )
    if not raw_claimed_at:
        return False
    try:
        claimed_at = datetime.fromisoformat(
            str(raw_claimed_at).replace("Z", "+00:00")
        ).replace(tzinfo=None)
        return (now - claimed_at) < timedelta(
            seconds=app_config.TASK_TIME_LIMIT_SECONDS
        )
    except Exception:
        return False


def _can_recover_stage(stage: EnhancementStage, *, now: datetime) -> bool:
    """Claims retain their task window; exhausted stages still need terminal failure."""
    if stage.get("status") == "complete":
        return False
    claimed_at: str | None = stage.get("claimed_at")
    if stage.get("status") != "running" or not claimed_at:
        return True
    try:
        claimed: datetime = datetime.fromisoformat(
            claimed_at.replace("Z", "+00:00")
        ).replace(tzinfo=None)
    except ValueError:
        return True
    return now - claimed >= timedelta(seconds=app_config.TASK_TIME_LIMIT_SECONDS)


def _needs_progressive_recovery(
    metadata: Mapping[str, object] | None,
    *,
    parse_track: str,
    now: datetime,
    has_unrefined_scopes: bool,
    has_exhausted_scopes: bool,
) -> bool:
    state: ProgressiveIngestionState | None = read_progressive_state(metadata)
    if _PRIVATE_STORAGE.usesAdditivePublication():
        stages: dict[str, EnhancementStage] = state.stages if state is not None else {}
        repair: EnhancementStage = stages.get("vector_repair", {})
        # The structure stage embeds every page first; repair only what it left.
        return (
            parse_track == "page_memory"
            and stages.get("structure", {}).get("status") == "complete"
            and bool(repair.get("pending_pages"))
            and int(repair.get("attempts", 0)) < MAX_SCOPE_ENRICHMENT_ATTEMPTS
            and _can_recover_stage(repair, now=now)
        )
    if state is None or state.enhancement.status in ("complete", "failed"):
        return False
    if has_exhausted_scopes:
        return True
    required_stages: list[EnhancementStage] = [
        state.stages.get(name, {})
        for name in required_stages_before_finalization(parse_track)
    ]
    if any(_can_recover_stage(stage, now=now) for stage in required_stages):
        return True
    if has_unrefined_scopes or any(
        stage.get("status") != "complete" for stage in required_stages
    ):
        return False
    return _can_recover_stage(state.stages.get("finalization", {}), now=now)


def sweep_progressive_enrichments_sync(
    *,
    structure_timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Re-enqueue revisions stuck at ``text`` and retry previously-read Fine scopes.

    A page-memory revision leaves ``text`` once its chapter tree is found, so
    only those still without one are inspected.
    """
    now = utc_now_naive()
    structure_cutoff = now - timedelta(seconds=structure_timeout_seconds)
    retried_scopes: list[tuple[str, str]] = []
    retried_task_names: dict[tuple[str, str], str] = {}
    interrupted_scopes: list[tuple[str, str, str]] = []

    with get_sync_db_context() as db:
        structure_rows = db.execute(
            select(
                JobResult.id,
                JobResult.document_metadata,
                Job.job_metadata,
            )
            .select_from(JobResult)
            .join(
                Document,
                and_(
                    Document.current_job_result_id == JobResult.id,
                    Document.status == "active",
                ),
            )
            .join(Job, Job.job_id == JobResult.job_id)
            .where(Job.updated_at < structure_cutoff)
            .where(
                func.coalesce(
                    JobResult.document_metadata["enrichment_status"].as_string(),
                    Job.job_metadata["enrichment_status"].as_string(),
                )
                == "text"
            )
            .order_by(JobResult.updated_at, JobResult.id)
            .limit(_RECOVERY_BATCH_SIZE)
        ).all()
        reenqueued_structures: list[str] = []
        reenqueued_chunk_finals: list[str] = []
        for revision_id, doc_meta, job_meta in structure_rows:
            parse_track = JobMetadataHelper.get_parse_track(
                job_meta if isinstance(job_meta, dict) else {}
            )
            if parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS:
                if not _should_skip_chunk_final_recovery(doc_meta=doc_meta, now=now):
                    reenqueued_chunk_finals.append(str(revision_id))
                continue
            if not _should_skip_structure_recovery(doc_meta=doc_meta, job_meta=job_meta, now=now):
                reenqueued_structures.append(str(revision_id))

        if structure_rows:
            # Rotate inspected rows, including live claims, so they cannot starve
            # later work. Finish these revision locks before acquiring scope locks.
            db.execute(
                update(JobResult)
                .where(JobResult.id.in_([row[0] for row in structure_rows]))
                .values(updated_at=now)
            )

    with get_sync_db_context() as db:
        scope_candidates = db.execute(
            select(
                DocumentScopeEnrichment.job_result_id,
                DocumentScopeEnrichment.scope_id,
                DocumentScopeEnrichment.attempts,
                DocumentScopeEnrichment.state,
                DocumentScopeEnrichment.claim_generation,
            )
            .select_from(DocumentScopeEnrichment)
            .join(
                Document,
                and_(
                    Document.document_id == DocumentScopeEnrichment.document_id,
                    Document.current_job_result_id
                    == DocumentScopeEnrichment.job_result_id,
                    Document.status == "active",
                ),
            )
            .where(_on_demand_retryable_scope_filter(now))
            .order_by(DocumentScopeEnrichment.updated_at, DocumentScopeEnrichment.id)
            .limit(_RECOVERY_BATCH_SIZE)
            .with_for_update(of=DocumentScopeEnrichment, skip_locked=True)
        ).all()
        for rev_id, scope_id, attempts, scope_state, claim_generation in scope_candidates:
            if _PRIVATE_STORAGE.usesAdditivePublication() and scope_state == _RUNNING_STATE:
                if claim_generation:
                    interrupted_scopes.append((rev_id, scope_id, claim_generation))
                continue
            if attempts >= MAX_SCOPE_ENRICHMENT_ATTEMPTS:
                db.execute(
                    update(DocumentScopeEnrichment)
                    .where(DocumentScopeEnrichment.job_result_id == str(rev_id))
                    .where(DocumentScopeEnrichment.scope_id == str(scope_id))
                    .values(state=_FAILED_STATE, claim_generation=None, updated_at=now)
                )
                continue
            claimed = db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == str(rev_id))
                .where(DocumentScopeEnrichment.scope_id == str(scope_id))
                .where(_on_demand_retryable_scope_filter(now))
                .values(
                    state=_QUEUED_STATE,
                    priority="high",
                    claim_generation=None,
                    updated_at=now,
                )
                .returning(DocumentScopeEnrichment.scope_kind)
            ).scalar_one_or_none()
            if claimed is not None:
                key = (str(rev_id), str(scope_id))
                retried_scopes.append(key)
                retried_task_names[key] = enrich_scope_task_name(claimed)

    for rev_id, scope_id, claim_generation in interrupted_scopes:
        try:
            _recover_interrupted_scope(rev_id, scope_id, claim_generation)
        except Exception as error:
            logger.warning("Enrichment recovery deferred for {}: {}", claim_generation, type(error).__name__)

    with get_sync_db_context() as db:
        unfinished_scope = (
            select(DocumentScopeEnrichment.id)
            .where(DocumentScopeEnrichment.job_result_id == JobResult.id)
            .where(DocumentScopeEnrichment.state != REFINED_SCOPE_STATE)
            .correlate(JobResult)
            .exists()
        )
        exhausted_scope = (
            select(DocumentScopeEnrichment.id)
            .where(DocumentScopeEnrichment.job_result_id == JobResult.id)
            .where(DocumentScopeEnrichment.state == _FAILED_STATE)
            .where(DocumentScopeEnrichment.attempts >= MAX_SCOPE_ENRICHMENT_ATTEMPTS)
            .correlate(JobResult)
            .exists()
        )
        recovery_rows = db.execute(
            select(
                JobResult.id,
                JobResult.document_metadata,
                Document.parse_track,
                unfinished_scope,
                exhausted_scope,
            )
            .join(Document, Document.current_job_result_id == JobResult.id)
            .where(Document.status == "active")
            .where(Document.parse_track.not_in(sorted(WHOLE_FILE_FINAL_PARSE_TRACKS)))
            .where(
                JobResult.document_metadata["progressive"]["stages"]["vector_repair"]["status"]
                .as_string().in_(("pending", "running", "failed"))
                if _PRIVATE_STORAGE.usesAdditivePublication() else
                JobResult.document_metadata["progressive"]["enhancement"]["status"]
                .as_string().in_(("pending", "running"))
            )
            .where(JobResult.id.not_in(reenqueued_structures))
            .order_by(JobResult.updated_at, JobResult.id)
            .limit(_RECOVERY_BATCH_SIZE)
        ).all()
        recovery_revisions = [
            revision_id
            for (
                revision_id,
                metadata,
                parse_track,
                has_unrefined,
                has_exhausted,
            ) in recovery_rows
            if _needs_progressive_recovery(
                metadata,
                parse_track=str(parse_track),
                now=now,
                has_unrefined_scopes=has_unrefined,
                has_exhausted_scopes=has_exhausted,
            )
        ]
        if recovery_rows:
            db.execute(
                update(JobResult)
                .where(JobResult.id.in_([row[0] for row in recovery_rows]))
                .values(updated_at=now)
            )
    for revision in recovery_revisions:
        enqueue_progressive_recovery_after_commit(str(revision))

    sent_structures: list[str] = []
    for rev_id in reenqueued_structures:
        if enqueue_page_memory_structure_after_commit(rev_id):
            sent_structures.append(rev_id)

    sent_chunk_finals: list[str] = []
    for rev_id in reenqueued_chunk_finals:
        if enqueue_chunk_final_after_commit(rev_id):
            sent_chunk_finals.append(rev_id)

    sent_scopes: list[tuple[str, str]] = []
    if retried_scopes:
        try:
            from shared.core.celery_app import get_celery_app

            celery_app = get_celery_app()
            for rev_id, scope_id in retried_scopes:
                celery_app.send_task(
                    retried_task_names[(rev_id, scope_id)],
                    args=[rev_id, scope_id],
                    queue=HIGH_ENRICHMENT_QUEUE,
                    priority=HIGH_ENRICHMENT_TASK_PRIORITY,
                )
                sent_scopes.append((rev_id, scope_id))
        except Exception as exc:
            logger.warning(f"Sweeper failed to send scope enrichment tasks: {exc}")
            by_rev: dict[str, list[str]] = {}
            for rev_id, scope_id in retried_scopes:
                if (rev_id, scope_id) not in sent_scopes:
                    by_rev.setdefault(rev_id, []).append(scope_id)
            for rev_id, unsent in by_rev.items():
                _revert_queued_scopes_to_coarse(job_result_id=rev_id, scope_ids=unsent)

    return {
        "status": "success",
        "reenqueued_structures": sent_structures,
        "reenqueued_chunk_finals": sent_chunk_finals,
        "retried_scopes": sent_scopes,
    }


def _recover_interrupted_scope(job_result_id: str, scope_id: str, claim_generation: str) -> None:
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch

    with get_sync_db_context() as db:
        document = db.scalar(select(Document).where(
            Document.current_job_result_id == job_result_id, Document.status == "active",
        ))
        if document is None:
            return
        scope = DocumentPublicationScope(
            user_id=document.user_id, namespace=document.namespace, document_id=document.document_id,
            job_result_id=job_result_id, source_file_name=document.source_file_name,
        )
    if AdditivePublication.hasCompleteIndex(scope=scope, attemptId=claim_generation):
        try:
            _publish_recovered_scope(scope, scope_id, claim_generation)
            return
        except BuildMismatch:
            logger.warning("Scope recovery failed paired verification for {}", claim_generation)
    mark_scope_enrichment_failed(
        job_result_id=job_result_id, scope_id=scope_id, claim_generation=claim_generation,
    )


def _publish_recovered_scope(
    scope: DocumentPublicationScope, scope_id: str, claim_generation: str,
) -> None:
    from shared.services.jobs.lifecycle.directory_ready import refresh_published_directory
    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement
    from shared.services.retrieval.publication_scope_content import _invalidate_namespace_after_commit

    job_result_id: str = scope.job_result_id
    with (
        AdditiveRetirement.retiring(scope=scope, attemptId=claim_generation, scopeId=scope_id) as retirement,
        get_sync_db_context() as db,
    ):
        document = db.scalar(select(Document).where(
            Document.document_id == scope.document_id, Document.status == "active",
            Document.current_job_result_id == job_result_id,
        ).with_for_update())
        result: JobResult | None = db.scalar(
            select(JobResult).where(JobResult.id == job_result_id).with_for_update(of=JobResult)
        )
        claimed = db.scalar(select(DocumentScopeEnrichment).where(
            DocumentScopeEnrichment.job_result_id == job_result_id,
            DocumentScopeEnrichment.scope_id == scope_id,
            DocumentScopeEnrichment.state == _RUNNING_STATE,
            DocumentScopeEnrichment.claim_generation == claim_generation,
        ).with_for_update())
        if document is None or result is None or claimed is None:
            return
        if AdditiveRetirement.complete(db, scope=scope, attemptId=claim_generation, retirement=retirement):
            claimed.state = REFINED_SCOPE_STATE
            claimed.refined_at = claimed.updated_at = utc_now_naive()
            refresh_progressive_levels(db, job_result=result, parse_track=document.parse_track)
            refresh_published_directory(db, scope=scope, result=result)
            _invalidate_namespace_after_commit(db, user_id=scope.user_id, namespace=scope.namespace)


def enqueue_progressive_recovery_after_commit(job_result_id: str) -> bool:
    """Admit recovery dispatch; persisted unfinished stages survive a lost broker send."""
    try:
        from shared.core.celery_app import get_celery_app

        get_celery_app().send_task(
            "app.core.tasks.enrichment_tasks.recover_progressive_revision",
            args=[job_result_id],
            queue=LOW_ENRICHMENT_QUEUE,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to dispatch progressive recovery for {}: {}", job_result_id, exc
        )
        return False
