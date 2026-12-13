from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.core.response import build_standard_error_response
from shared.core.state_machine.service_sync import SyncStateMachineService
from shared.core.state_machine.transition_payloads import build_failure_transition_metadata
from shared.models.database.job import Job
from shared.services.billing.credits_sync_service import SyncCreditsService
from shared.services.jobs.lifecycle.post_commit_effects import PostCommitEffectPlan
from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox
from shared.utils.error_details import normalize_error_details
from shared.services.jobs.parsing import ParsingOwnership
from shared.services.jobs.parsing_error import ParsingOwnerError


@dataclass(frozen=True)
class JobFailureFinalization:
    succeeded: bool
    post_commit_effects: PostCommitEffectPlan


class SyncJobFailureFinalizer:
    """Finalize failed Jobs inside the lifecycle transaction."""

    def __init__(
        self,
        *,
        state_machine: SyncStateMachineService | None = None,
        webhook_outbox: SyncJobWebhookOutbox | None = None,
        credits_service: SyncCreditsService | None = None,
    ) -> None:
        self._state_machine = state_machine or SyncStateMachineService()
        self._webhook_outbox = webhook_outbox or SyncJobWebhookOutbox()
        self._credits_service = credits_service or SyncCreditsService()

    def finalize(
        self,
        db: Session,
        *,
        job_id: str,
        error_message: str,
        error_code: str,
        error_details: dict[str, Any] | None,
        should_refund: bool,
        parsingOwnerToken: str | None = None,
    ) -> JobFailureFinalization:
        if parsingOwnerToken is not None:
            try:
                owned: Job = ParsingOwnership._lockJob(db, job_id)
            except ParsingOwnerError:
                return JobFailureFinalization(succeeded=False, post_commit_effects=PostCommitEffectPlan.none())
            if owned.parsing_owner_token != parsingOwnerToken:
                return JobFailureFinalization(succeeded=False, post_commit_effects=PostCommitEffectPlan.none())
        job: Job | None = db.scalar(select(Job).where(Job.job_id == job_id).with_for_update())
        if job is not None and parsingOwnerToken is None and job.parsing_owner_token is not None:
            # A duplicate delivery can fail before it ever claims ownership.
            # Its callback must not fail or refund a different parser delivery.
            return JobFailureFinalization(succeeded=False, post_commit_effects=PostCommitEffectPlan.none())
        if job is not None and job.parsing_status == "completed":
            return JobFailureFinalization(succeeded=False, post_commit_effects=PostCommitEffectPlan.none())
        return self._settle(db, job, job_id, error_message, error_code, error_details, should_refund)

    def finalize_expired(
        self, db: Session, *, locked_job: Job, error_message: str, error_code: str
    ) -> JobFailureFinalization:
        """Only the sweeper may retire an owner after locking and rechecking age."""
        locked_job.parsing_owner_token = None
        locked_job.parsing_owner_expires_at = None
        return self._settle(
            db, locked_job, locked_job.job_id, error_message, error_code, None, True,
            expiration={"sweeper": True, "stale_status": locked_job.status},
        )

    def _settle(
        self, db: Session, job: Job | None, job_id: str, error_message: str,
        error_code: str, error_details: dict[str, Any] | None, should_refund: bool,
        *, expiration: dict[str, object] | None = None,
    ) -> JobFailureFinalization:
        transition_outcome = self._state_machine.mark_failed_outcome(
            db,
            job_id,
            error_message,
            error_code=error_code,
            error_details=error_details,
            metadata=expiration,
            publish_cache=False,
        )
        if not transition_outcome.succeeded:
            logger.error(
                f"Job {job_id} mark_failed transition failed: "
                f"reason={transition_outcome.reason}"
            )
            return JobFailureFinalization(
                succeeded=False,
                post_commit_effects=PostCommitEffectPlan.none(),
            )

        if job is not None:
            job.parsing_status = "failed"
            job.indexing_status = "not_started"
            job.failure_stage = "parsing"
        if should_refund and job is not None:
            self._refund_charged_job(db, job)

        normalized_error_details = normalize_error_details(error_details)
        webhook_event = self._webhook_outbox.create_event(
            db,
            job_id=job_id,
            event_type="job.failed",
            extra_payload={
                "error": build_standard_error_response(
                    code=error_code,
                    message=error_message,
                    request_id=job_id,
                    details=normalized_error_details,
                ),
            },
        )
        _, cache_metadata = build_failure_transition_metadata(
            error_message=error_message, error_code=error_code,
            error_details=normalized_error_details, metadata=expiration,
        )
        return JobFailureFinalization(
            succeeded=True,
            post_commit_effects=PostCommitEffectPlan.from_failure(
                job_id=job_id, metadata=cache_metadata,
                webhook_event_id=webhook_event.event_id if webhook_event else None,
            ),
        )

    def _refund_charged_job(self, db: Session, job: Job) -> None:
        amount = job.credits_charged or 0
        if amount <= 0 or job.billing_status != "charged":
            return
        self._credits_service.refund_job_credits(
            session=db, user_id=str(job.user_id), amount=amount, job_id=job.job_id
        )
        job.billing_status = "refunded"
