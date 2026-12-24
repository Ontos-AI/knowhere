"""Settle an additive whole-document publication under its finalization claim."""

from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import noload

from shared.core.config import settings
from shared.core.database_sync import get_sync_db_context
from shared.models.database.document import Document
from shared.models.database.job_result import JobResult
from shared.models.schemas.progressive_ingestion import EnhancementProgress, EnhancementStage, ProgressiveIngestionState
from shared.services.jobs.lifecycle.scope_enrichments import MAX_SCOPE_ENRICHMENT_ATTEMPTS
from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox, WebhookOutboxEvent
from shared.services.jobs.progressive_ingestion import read_progressive_state, write_progressive_state
from shared.services.jobs.progressive_levels import refresh_progressive_levels
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement, Retirement
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.publication_models import WHOLE_DOCUMENT_SCOPE_ID, DocumentPublicationScope
from shared.services.retrieval.publication_scope_content import _invalidate_namespace_after_commit
from shared.utils.utc_now import utc_now_naive


class WholeFileEnrichment:
    @staticmethod
    def recoverInterrupted(scope: DocumentPublicationScope) -> bool:
        with get_sync_db_context() as db:
            result: JobResult | None = db.get(JobResult, scope.job_result_id)
            state: ProgressiveIngestionState | None = read_progressive_state(result.document_metadata) if result is not None else None
            stage: EnhancementStage = state.stages.get("finalization", {}) if state else {}
            token: str | None = stage.get("claim_generation")
            claimedAt: str | None = stage.get("claimed_at")
            if stage.get("status") != "running" or not token or not claimedAt:
                return False
            age: timedelta = utc_now_naive() - datetime.fromisoformat(claimedAt).replace(tzinfo=None)
            if age < timedelta(seconds=settings.TASK_TIME_LIMIT_SECONDS):
                return False
        if AdditivePublication.hasCompleteIndex(scope=scope, attemptId=token):
            try:
                return WholeFileEnrichment.settle(scope, token, succeeded=True)
            except BuildMismatch:
                logger.warning("Whole-file recovery failed paired verification for {}", token)
        return WholeFileEnrichment.settle(scope, token, succeeded=False)

    @staticmethod
    def settle(
        scope: DocumentPublicationScope, claimToken: str, *, succeeded: bool,
    ) -> bool:
        outbox: SyncJobWebhookOutbox = SyncJobWebhookOutbox()
        event: WebhookOutboxEvent | None = None
        retiring: AbstractContextManager[Retirement | None] = (
            AdditiveRetirement.retiring(scope=scope, attemptId=claimToken, scopeId=WHOLE_DOCUMENT_SCOPE_ID)
            if succeeded else nullcontext(None)
        )
        with retiring as retirement, get_sync_db_context() as db:
            document: Document | None = db.scalar(select(Document).where(
                Document.document_id == scope.document_id,
            ).with_for_update())
            result: JobResult | None = db.scalar(select(JobResult).options(noload("*")).where(
                JobResult.id == scope.job_result_id,
            ).with_for_update(of=JobResult))
            state: ProgressiveIngestionState | None = read_progressive_state(result.document_metadata) if result is not None else None
            if result is None or state is None:
                return False
            stage: EnhancementStage = state.stages.get("finalization", {})
            if stage.get("status") != "running" or stage.get("claim_generation") != claimToken:
                return False
            refinedTrack: str | None = None
            if succeeded:
                if (retirement is None or document is None or document.status != "active"
                    or document.current_job_result_id != scope.job_result_id
                    or not AdditiveRetirement.complete(
                        db, scope=scope, attemptId=claimToken, retirement=retirement,
                    )):
                    return False
                refinedTrack = document.parse_track
            else:
                AdditivePublication.fail(db, scope=scope, attemptId=claimToken)
                attempt: int = stage.get("attempts", 0)
                event = outbox.create_event(
                    db, job_id=result.job_id, event_type="job.enrichment.failed",
                    attempt_key=claimToken,
                    extra_payload={
                        "document_id": scope.document_id,
                        "unit_id": WHOLE_DOCUMENT_SCOPE_ID,
                        "attempt": attempt,
                        "can_retry": attempt < MAX_SCOPE_ENRICHMENT_ATTEMPTS,
                        "error": {"code": "ENRICHMENT_ATTEMPT_FAILED"},
                    },
                )
            stage["status"] = "complete" if succeeded else "failed"
            state.stages["finalization"] = stage
            state.enhancement = EnhancementProgress(
                status="complete" if succeeded else "pending",
                attempt=state.enhancement.attempt,
            )
            metadata: dict[str, object] = write_progressive_state(result.document_metadata, state)
            if succeeded:
                # Directory readers use the revision status, even on a recovered publication.
                metadata["enrichment_status"] = "complete"
            result.document_metadata = metadata
            if refinedTrack is not None:
                refresh_progressive_levels(db, job_result=result, parse_track=refinedTrack)
            _invalidate_namespace_after_commit(db, user_id=scope.user_id, namespace=scope.namespace)
        outbox.enqueue_after_commit(event)
        if not succeeded:
            try:
                AdditivePublication.cleanup(scope=scope, attemptId=claimToken)
            except Exception as error:
                logger.warning("Whole-document cleanup deferred: {}", type(error).__name__)
        return True
