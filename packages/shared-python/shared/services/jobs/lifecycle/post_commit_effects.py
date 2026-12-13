from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from shared.core.state_machine.service_sync import SyncStateMachineService
from shared.core.state_machine.states import JobStatus
from shared.services.jobs.lifecycle.publication import (
    RetrievalCacheInvalidation,
    SyncJobPublicationFinalizer,
)
from shared.services.jobs.lifecycle.scope_enrichments import (
    enqueue_chunk_final_after_commit,
    enqueue_page_memory_structure_after_commit,
)
from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox


@dataclass(frozen=True)
class PostCommitEffectPlan:
    indexing_job_ids: tuple[str, ...] = field(default_factory=tuple)
    retrieval_cache_invalidations: tuple[RetrievalCacheInvalidation, ...] = field(
        default_factory=tuple
    )
    webhook_event_ids: tuple[str, ...] = field(default_factory=tuple)
    structure_job_result_ids: tuple[str, ...] = field(default_factory=tuple)
    chunk_final_job_result_ids: tuple[str, ...] = field(default_factory=tuple)
    failed_job: tuple[str, dict[str, Any]] | None = None

    @classmethod
    def none(cls) -> PostCommitEffectPlan:
        return cls()

    @classmethod
    def from_success(
        cls,
        *,
        cache_invalidation: RetrievalCacheInvalidation | None,
        webhook_event_id: str | None,
        structure_job_result_id: str | None = None,
        chunk_final_job_result_id: str | None = None,
    ) -> PostCommitEffectPlan:
        return cls(
            retrieval_cache_invalidations=(
                (cache_invalidation,) if cache_invalidation else ()
            ),
            webhook_event_ids=((webhook_event_id,) if webhook_event_id else ()),
            structure_job_result_ids=(
                (structure_job_result_id,)
                if structure_job_result_id
                else ()
            ),
            chunk_final_job_result_ids=(
                (chunk_final_job_result_id,)
                if chunk_final_job_result_id
                else ()
            ),
        )

    @classmethod
    def from_failure(
        cls,
        *,
        job_id: str,
        metadata: dict[str, Any],
        webhook_event_id: str | None,
    ) -> PostCommitEffectPlan:
        return cls(
            failed_job=(job_id, metadata),
            webhook_event_ids=((webhook_event_id,) if webhook_event_id else ()),
        )


class SyncJobPostCommitEffectRunner:
    def __init__(
        self,
        *,
        publication_finalizer: SyncJobPublicationFinalizer | None = None,
        webhook_outbox: SyncJobWebhookOutbox | None = None,
    ) -> None:
        self._publication_finalizer = (
            publication_finalizer or SyncJobPublicationFinalizer()
        )
        self._webhook_outbox = webhook_outbox or SyncJobWebhookOutbox()

    def run(self, plan: PostCommitEffectPlan) -> None:
        if plan.failed_job is not None:
            job_id, metadata = plan.failed_job
            SyncStateMachineService().publish_status_cache(job_id, JobStatus.FAILED.value, metadata)
        for webhook_event_id in plan.webhook_event_ids:
            self._webhook_outbox.enqueue_event_id_after_commit(webhook_event_id)
        for cache_invalidation in plan.retrieval_cache_invalidations:
            self._publication_finalizer.invalidate_cache_after_commit(
                cache_invalidation
            )
        for job_id in plan.indexing_job_ids:
            from shared.services.retrieval.lexical.worker import IndexingWorker
            if IndexingWorker().run(job_id, initialOnly=True) != "completed":
                # The enrichment sweeper only recovers revisions once they are published.
                return
        for job_result_id in plan.structure_job_result_ids:
            enqueue_page_memory_structure_after_commit(job_result_id)
        for job_result_id in plan.chunk_final_job_result_ids:
            enqueue_chunk_final_after_commit(job_result_id)
