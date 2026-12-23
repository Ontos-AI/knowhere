from __future__ import annotations

from collections.abc import Callable

from datetime import datetime, timezone
from dataclasses import replace
from uuid import uuid4
from typing import Any

from app.services.document_ingestion.job_state_gate import mark_job_running
from app.services.document_ingestion.media_duration_policy import (
    build_embedded_media_admission_rejection,
    build_media_admission_rejection,
)
from app.services.document_ingestion.page_estimator import PageEstimator
from app.services.document_ingestion.page_limit_policy import (
    build_page_memory_page_limit_rejection,
)
from app.services.document_ingestion.parse_result_package import (
    build_parse_result_package,
)
from app.services.document_ingestion.parse_execution import execute_document_parse
from app.services.document_ingestion.processing_billing import (
    charge_parse_job_pages,
    record_skipped_parse_job_billing,
    record_processing_start,
)
from app.services.document_ingestion.processing_context import (
    ParseJobContext,
    load_parse_job_context,
    persist_job_metadata_updates,
)
from app.services.document_ingestion.source_preparation import prepare_source_file
from app.services.document_ingestion.success_finalization import finalize_parse_success
from app.services.document_ingestion.workspace import (
    TemporaryParseWorkspace,
)
from loguru import logger

from app.services.document_parser.support.stage_profiler import (
    cleanup_stage_tracker,
    init_stage_tracker,
)
from pydantic import ValidationError

from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    UnavailableException,
)
from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.models.schemas.llm_config import LLMConfig
from shared.services.ai.byok_validation import validate_byok_config
from shared.services.ai.llm_overrides import cleanup_llm_overrides, init_llm_overrides
from shared.services.ai.local_agent.job_scope import (
    cleanup_local_agent_job,
    init_local_agent_job,
)
from shared.services.ai.token_tracking import cleanup_token_tracker, init_token_tracker
from shared.services.jobs.lifecycle.service import get_sync_job_lifecycle_service
from shared.services.jobs.parsing import ParsingOwnership
from shared.services.jobs.parse_checkpoint import check_parse_ownership, lost_parse_ownership
from shared.services.jobs.parsing_error import ParsingOwnerError
from shared.services.redis.distributed_lock import RedisJobLock
from shared.services.redis.redis_sync_service import (
    SyncRedisServiceFactory,
)
from shared.services.storage.result_storage import get_result_storage


class DocumentProcessingRun:
    """Run worker-side Document Ingestion for an uploaded file Job."""

    def execute(self, job_id: str, user_id: str | None, *, onParsingClaim: Callable[[str], None] | None = None) -> dict[str, object]:
        logger.info(f"Parse started: job_id={job_id}, user_id={user_id}")
        lifecycle_service = get_sync_job_lifecycle_service()
        ownership: ParsingOwnership = ParsingOwnership()
        disposition = ownership.getDisposition(job_id)
        if disposition != "parse":
            if disposition == "parsed":
                from shared.services.retrieval.lexical.worker import IndexingWorker
                IndexingWorker().run(job_id, initialOnly=True)
            return {"status": "skipped", "job_id": job_id,
                "reason": "parsing_already_completed" if disposition == "parsed" else "job_already_terminal"}

        redis_service = SyncRedisServiceFactory.get_service()
        job_context = load_parse_job_context(job_id, user_id, redis_service)

        should_process = mark_job_running(job_id, job_context.redis_service)
        if not should_process:
            logger.warning(f"Skipping parse_task for inactive job: job_id={job_id}")
            return {
                "status": "skipped",
                "job_id": job_id,
                "reason": "job_already_terminal",
            }

        try:
            ownerToken: str = uuid4().hex
            with RedisJobLock(job_context.redis_service, job_id, ownerToken=ownerToken,
                             onRenew=lambda: ownership.renew(job_id, ownerToken)) as lock:
                if not ownership.claim(job_id, ownerToken):
                    return {"status": "skipped", "job_id": job_id,
                        "reason": "parsing_already_completed" if ownership.getDisposition(job_id) != "parse" else "job_already_processing"}
                job_context = replace(job_context, parsingOwnerToken=ownerToken)
                if onParsingClaim is not None:
                    onParsingClaim(ownerToken)
                token = lost_parse_ownership.set(getattr(lock, "ownership_lost", None))
                task_workspace: TemporaryParseWorkspace | None = None
                try:
                    task_workspace = TemporaryParseWorkspace.create(job_id)
                    result = _run_parse_job(
                        job_id=job_id,
                        job_context=job_context,
                        lifecycle_service=lifecycle_service,
                        task_workspace=task_workspace,
                    )
                finally:
                    lost_parse_ownership.reset(token)
                    if task_workspace is not None:
                        task_workspace.cleanup()
                    try:
                        ownership.release(job_id, ownerToken)
                    except Exception as releaseError:
                        logger.warning("Parsing ownership expires normally after release failure: job_id={}, error_type={}", job_id, type(releaseError).__name__)
        except ParsingOwnerError:
            logger.info("Skipping stale parsing owner: job_id={}", job_id)
            return {"status": "skipped", "job_id": job_id, "reason": "parsing_ownership_lost"}
        except UnavailableException as exc:
            if not _is_processing_lock_contention(exc):
                raise
            logger.info(
                "Skipping duplicate parse delivery while another worker owns "
                f"the processing lock: job_id={job_id}"
            )
            return {
                "status": "skipped",
                "job_id": job_id,
                "reason": "job_already_processing",
            }

        return result


def _is_processing_lock_contention(error: UnavailableException) -> bool:
    """Identify lock contention without swallowing unrelated 503 failures."""
    return error.internal_message.startswith("Could not acquire processing lock")


def _run_parse_job(
    *,
    job_id: str,
    job_context: ParseJobContext,
    lifecycle_service: Any,
    task_workspace: TemporaryParseWorkspace,
) -> dict[str, object]:
    if job_context.parsingOwnerToken is not None:
        ParsingOwnership().assertOwned(job_id, job_context.parsingOwnerToken)
    try:
        llm_config: LLMConfig | None = JobMetadataHelper.get_llm_config(job_context.job_metadata)
    except ValidationError:
        raise InvalidByokConfigException("The job has an invalid BYOK configuration.") from None
    if llm_config is not None:
        validate_byok_config(llm_config)
    lifecycle_service.update_progress(job_id, progress=10, message="Parsing document...")
    token_usage = init_token_tracker()
    stage_timing = init_stage_tracker()
    init_llm_overrides(llm_config)

    try:
        init_local_agent_job(job_context.job_metadata)
        prepared_source = prepare_source_file(
            job_id=job_id,
            job_context=job_context,
            input_dir=task_workspace.input_dir,
        )

        check_parse_ownership()
        workload_estimate = PageEstimator.estimate_workload(prepared_source.local_file_path)
        page_count = workload_estimate.page_count
        logger.info(
            "Workload estimation: "
            f"job_id={job_id}, page_count={page_count}, "
            f"method={workload_estimate.method}, "
            f"fallback_reason={workload_estimate.fallback_reason}"
        )

        processing_started_at = datetime.now(timezone.utc)
        if job_context.parsingOwnerToken is not None:
            ParsingOwnership().assertOwned(job_id, job_context.parsingOwnerToken)
        admission_rejection = build_media_admission_rejection(
            file_extension=prepared_source.file_extension,
            local_file_path=prepared_source.local_file_path,
            job_user_id=job_context.job_user_id,
        ) or build_embedded_media_admission_rejection(
            embedded_media_durations_ms=workload_estimate.embedded_media_durations_ms,
            job_user_id=job_context.job_user_id,
        ) or build_page_memory_page_limit_rejection(
            job_metadata=job_context.job_metadata,
            workload_estimate=workload_estimate,
        )
        if admission_rejection is not None:
            billing_snapshot = record_skipped_parse_job_billing(
                job_id=job_id,
                workload_estimate=workload_estimate,
                parsingOwnerToken=job_context.parsingOwnerToken,
            )
            record_processing_start(
                job_id=job_id,
                job_context=job_context,
                billing_snapshot=billing_snapshot,
                processing_started_at=processing_started_at,
                workload_estimate=workload_estimate,
                extra_metadata={"error_details": admission_rejection.details},
            )
            raise admission_rejection

        billing_snapshot = charge_parse_job_pages(
            job_id=job_id,
            filename=prepared_source.source_file_name,
            job_user_id=job_context.job_user_id,
            workload_estimate=workload_estimate,
            parsingOwnerToken=job_context.parsingOwnerToken,
        )
        record_processing_start(
            job_id=job_id,
            job_context=job_context,
            billing_snapshot=billing_snapshot,
            processing_started_at=processing_started_at,
            workload_estimate=workload_estimate,
        )

        if job_context.parsingOwnerToken is not None:
            ParsingOwnership().assertOwned(job_id, job_context.parsingOwnerToken)
        parse_output = execute_document_parse(
            job_id=job_id,
            job_context=job_context,
            prepared_source=prepared_source,
            output_dir=task_workspace.output_dir,
        )

        lifecycle_service.update_progress(
            job_id,
            progress=30,
            message="Parse completed, preparing chunks...",
        )
        check_parse_ownership()
        result_package = build_parse_result_package(
            job_id=job_id,
            filename=prepared_source.source_file_name,
            parse_output=parse_output,
        )

        lifecycle_service.update_progress(
            job_id,
            progress=70,
            message="Chunks ready, generating zip...",
        )
        logger.info(
            f"Chunks prepared: job_id={job_id}, count={len(result_package.chunks)}"
        )

        check_parse_ownership()
        return finalize_parse_success(
            result_package=result_package,
            job_context=job_context,
            job_id=job_id,
            lifecycle_service=lifecycle_service,
            processing_started_at=processing_started_at,
            task_workspace_dir=task_workspace.root_dir,
            result_storage_factory=get_result_storage,
        )
    except ParsingOwnerError:
        raise
    except Exception:
        # A failed parse may never reach packaging. Keep its diagnostics, but
        # never replace the original failure with a telemetry or lease error.
        try:
            check_parse_ownership()
            previous_stages = job_context.job_metadata.get("stages")
            persist_job_metadata_updates(
                job_id=job_id,
                job_context=job_context,
                metadata_updates={"stages": {
                    **(previous_stages if isinstance(previous_stages, dict) else {}),
                    "timing_ms": dict(stage_timing),
                    "token_usage": dict(token_usage),
                }},
            )
        except ParsingOwnerError:
            pass
        except Exception as error:
            logger.warning("Failed to record parse diagnostics for {} ({})", job_id, type(error).__name__)
        raise
    finally:
        cleanup_llm_overrides()
        cleanup_local_agent_job()
        cleanup_token_tracker()
        cleanup_stage_tracker()
