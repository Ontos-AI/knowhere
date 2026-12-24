from __future__ import annotations

import os
import logfire
from collections.abc import Callable
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any

from app.services.connect_builder.summary_builder import (
    build_section_summary_lookup,
    enrich_doc_nav_summaries,
    ensure_doc_nav_json,
    load_nav_top_summary,
)
from app.services.document_ingestion.parse_result_package import (
    GeneratedResultPackage,
    ParseArtifact,
    ParseResultPackage,
    generate_package,
)
from app.services.document_ingestion.artifact_refs import (
    collect_referenced_artifact_refs,
)
from app.services.document_ingestion.processing_context import (
    ParseJobContext,
    persist_job_metadata_updates,
)
from loguru import logger

from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.models.schemas.progressive_ingestion import PageVectorPlan
from shared.services.ai.token_tracking import get_current_token_tracker
from app.services.document_parser.support.stage_profiler import (
    get_current_stage_tracker,
    stage_timer,
)
from app.services.page_memory.phase_a import (
    PHASE_B_BLACKBOARD_REL,
    PHASE_B_MANIFEST_REL,
    existing_phase_b_input_refs,
)
from shared.services.storage.result_storage import stage_result_uploads, ResultStorage, get_result_storage
from shared.services.jobs.parse_checkpoint import check_parse_ownership
from shared.services.jobs.lifecycle.scope_enrichments import (
    WHOLE_FILE_FINAL_PARSE_TRACKS,
)
from shared.services.jobs.parsing import ParsingOwnership

ResultStorageFactory = Callable[[], ResultStorage]


def finalize_parse_success(
    *,
    result_package: ParseResultPackage,
    job_context: ParseJobContext,
    job_id: str,
    lifecycle_service: Any,
    processing_started_at: datetime,
    task_workspace_dir: str,
    result_storage_factory: ResultStorageFactory = get_result_storage,
) -> dict[str, object]:
    """Package, upload, and publish a successful parser result."""
    if job_context.parsingOwnerToken is not None:
        ParsingOwnership().assertOwned(job_id, job_context.parsingOwnerToken)
    source_file_name = _resolve_source_file_name(job_context)
    document_top_summary, section_summaries = _enrich_document_navigation(
        artifact=result_package.artifact,
        chunks=result_package.chunks,
        job_context=job_context,
        source_file_name=source_file_name,
    )
    lifecycle_service.update_progress(
        job_id,
        progress=80,
        message="Generating ZIP package...",
    )
    _record_processing_completion(
        job_id=job_id,
        job_context=job_context,
        processing_started_at=processing_started_at,
    )
    owner = job_context.parsingOwnerToken
    check_parse_ownership()
    if owner is not None:
        ParsingOwnership().assertOwned(job_id, owner)
    snapshot_id = _baseline_snapshot_id(job_context)
    with stage_result_uploads(result_storage_factory(), job_id) as attempt:
        generated_package = generate_package(
            storage=attempt.storage, storage_id=f"{job_id}/parsing/{owner}" if owner else job_id,
            snapshot_id=snapshot_id, job_id=job_id, chunks=result_package.chunks,
            add_dir=str(result_package.artifact.add_dir or ""), source_file_name=source_file_name,
            data_id=JobMetadataHelper.get_data_id(job_context.job_metadata),
            job_metadata=job_context.job_metadata, temp_dir=task_workspace_dir,
        )

        lifecycle_service.update_progress(
            job_id,
            progress=90,
            message="Uploading results to S3...",
        )
        result_s3_key = _upload_result_package(
            result_package=result_package,
            generated_package=generated_package,
            job_id=job_id,
            result_storage_factory=lambda: attempt.storage,
            snapshot_id=snapshot_id,
            job_context=job_context,
        )
        check_parse_ownership()
        stored_count = 0

        finalization_response = lifecycle_service.finalize_job_success(
            job_id=job_id,
            chunks=result_package.chunks,
            result_s3_key=result_s3_key,
            checksum=generated_package.checksum_value,
            zip_size=generated_package.zip_size,
            stored_count=stored_count,
            delivery_mode="url",
            section_summaries=section_summaries,
            document_top_summary=document_top_summary,
            parsingOwnerToken=job_context.parsingOwnerToken,
            on_commit_start=attempt.keep,
        )
    if finalization_response.get("status") != "success":
        logger.error(
            f"Worker processing finalization failed: job_id={job_id}, "
            f"response={finalization_response}"
        )
        return dict(finalization_response)

    lifecycle_service.update_progress(job_id, progress=100, message="Task complete!")
    logger.info(
        f"Worker processing complete: job_id={job_id}, result_s3_key={result_s3_key}"
    )

    return {
        "status": "success",
        "job_id": job_id,
        "add_dir": None,
        "vectors_count": 0,
        "contents_count": result_package.artifact.contents_count,
        "stored_count": stored_count,
        "delivery_mode": "url",
        "result_s3_key": result_s3_key,
    }


def _resolve_source_file_name(job_context: ParseJobContext) -> str:
    source_file_name = JobMetadataHelper.get_source_file_name(
        job_context.job_metadata,
    ) or JobMetadataHelper.get_source_url(job_context.job_metadata)
    if not source_file_name:
        source_file_name = os.path.basename(job_context.s3_key)
    if isinstance(source_file_name, str) and "/" in source_file_name:
        source_file_name = os.path.basename(source_file_name)
    return str(source_file_name)


def _enrich_document_navigation(
    *,
    artifact: ParseArtifact,
    chunks: list[dict[str, Any]],
    job_context: ParseJobContext,
    source_file_name: str,
) -> tuple[str, dict[str, str]]:
    document_top_summary = ""
    section_summaries: dict[str, str] = {}
    enrich_results: dict[str, str] = {}
    add_dir = artifact.add_dir
    parsed_contents_df = artifact.dataframe
    if add_dir and source_file_name:
        if "path" in parsed_contents_df.columns:
            ensure_doc_nav_json(
                str(add_dir),
                chunks,
                source_file_name=source_file_name,
            )
        try:
            document_root_for_enrich = os.path.dirname(str(add_dir))
            summary_use_llm = JobMetadataHelper.get_parsing_param(
                job_context.job_metadata,
                "summary_use_llm",
                False,
            )
            top_summary_use_llm = JobMetadataHelper.get_parsing_param(
                job_context.job_metadata,
                "top_summary_use_llm",
                True,
            )
            enrich_results = enrich_doc_nav_summaries(
                document_root_for_enrich,
                source_file=source_file_name,
                use_llm=summary_use_llm,
                top_summary_use_llm=top_summary_use_llm,
                chunks=chunks,
            )
            section_summaries = build_section_summary_lookup(str(add_dir))
        except Exception as exc:
            logger.warning(f"doc_nav enrichment failed (non-fatal): {exc}")
            enrich_results = {}
        document_top_summary = str(enrich_results.get(source_file_name) or "").strip()
        if not document_top_summary:
            document_top_summary = load_nav_top_summary(str(add_dir), source_file_name)
    return document_top_summary, section_summaries


def _refresh_processing_stages(job_context: ParseJobContext) -> None:
    token_usage = get_current_token_tracker()
    timing_ms = get_current_stage_tracker()
    if token_usage is None and timing_ms is None:
        return

    current_stages = job_context.job_metadata.get("stages")
    stages = dict(current_stages) if isinstance(current_stages, dict) else {}
    if token_usage is not None:
        stages["token_usage"] = dict(token_usage)
    if timing_ms is not None:
        stages["timing_ms"] = dict(timing_ms)
    job_context.job_metadata["stages"] = stages


def _record_processing_completion(
    *,
    job_id: str,
    job_context: ParseJobContext,
    processing_started_at: datetime,
) -> None:
    processing_completed_at = datetime.now(timezone.utc)
    processing_timing_updates: dict[str, object] = {
        "processing_completed_at": processing_completed_at.isoformat(),
        "processing_duration_ms": max(
            0,
            int(
                (processing_completed_at - processing_started_at).total_seconds() * 1000
            ),
        ),
    }
    _refresh_processing_stages(job_context)
    if "stages" in job_context.job_metadata:
        processing_timing_updates["stages"] = job_context.job_metadata["stages"]
    persist_job_metadata_updates(
        job_id=job_id,
        job_context=job_context,
        metadata_updates=processing_timing_updates,
    )


def _baseline_snapshot_id(job_context: ParseJobContext) -> str | None:
    if (
        JobMetadataHelper.get_ingestion_mode(job_context.job_metadata) == "progressive"
        and JobMetadataHelper.get_parse_track(job_context.job_metadata) in {"page_memory", "chunk", "media", "sheet"}
    ):
        return f"snapshot_{uuid4().hex}"
    return None


def _upload_result_package(
    *,
    result_package: ParseResultPackage,
    generated_package: GeneratedResultPackage,
    job_id: str,
    result_storage_factory: ResultStorageFactory,
    job_context: ParseJobContext | None = None,
    snapshot_id: str | None = None,
) -> str:
    parsing_owner_token: str | None = getattr(job_context, "parsingOwnerToken", None)
    storage_identity: str = job_id
    if parsing_owner_token is not None:
        ParsingOwnership().assertOwned(job_id, parsing_owner_token)
        storage_identity = f"{job_id}/parsing/{parsing_owner_token}"
    artifact_refs = collect_referenced_artifact_refs(result_package.chunks)
    add_dir = (
        str(result_package.artifact.add_dir) if result_package.artifact.add_dir else ""
    )
    if add_dir and os.path.isfile(os.path.join(add_dir, "source.pdf")):
        artifact_refs.add("source.pdf")
    parse_track = (
        JobMetadataHelper.get_parse_track(job_context.job_metadata)
        if job_context is not None
        else ""
    )
    ingestion_mode = (
        JobMetadataHelper.get_ingestion_mode(job_context.job_metadata)
        if job_context is not None
        else "full"
    )
    phase_b_refs = existing_phase_b_input_refs(add_dir) if add_dir else []
    source_file_name = (
        JobMetadataHelper.get_source_file_name(job_context.job_metadata)
        if job_context is not None
        else ""
    )
    chunk_progressive_refs = (
        _whole_file_progressive_refs(
            add_dir,
            parse_track=parse_track,
            source_file_name=str(source_file_name or ""),
        )
        if add_dir
        and parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS
        and ingestion_mode == "progressive"
        else []
    )
    sheet_progressive_refs = (
        existing_sheet_progressive_artifact_refs(add_dir)
        if add_dir
        and parse_track == "sheet"
        and ingestion_mode == "progressive"
        else []
    )
    if parse_track == "page_memory" and ingestion_mode == "progressive":
        artifact_refs.update(phase_b_refs)
    metadata_updates: dict[str, object] = {}
    if job_context is not None and snapshot_id is None:
        snapshot_id = _baseline_snapshot_id(job_context)
    if snapshot_id:
        metadata_updates["progressive_baseline_snapshot_id"] = snapshot_id
        metadata_updates["progressive_missing_embedding_pages"] = (
            _collect_missing_page_embeddings(result_package.chunks)
            if parse_track == "page_memory"
            else []
        )
        if parse_track == "page_memory":
            metadata_updates["progressive_page_vectors"] = _page_vector_plan(
                result_package.chunks
            )
    if parsing_owner_token is not None:
        metadata_updates["parsing_execution_id"] = parsing_owner_token
    # Snapshot IDs isolate immutable archives under the public job path.
    snapshot_storage_identity: str = job_id if snapshot_id else storage_identity
    result_storage: ResultStorage = result_storage_factory()
    with (
        logfire.span("Upload result assets for {job_id}", job_id=job_id),
        stage_timer("worker.result.assets_upload", job_id=job_id),
    ):
        check_parse_ownership()
        result_bundle = generated_package.upload(
            result_storage,
            job_id=snapshot_storage_identity,
            result_dir=add_dir,
            artifact_refs=artifact_refs,
            snapshot_id=snapshot_id,
        )
    working_raw_prefix: str = result_bundle.raw_prefix
    if snapshot_id:
        working_raw_prefix = f"results/{storage_identity}/"
        working_refs: list[str] = {
            "page_memory": phase_b_refs,
            "chunk": chunk_progressive_refs,
            "media": chunk_progressive_refs,
            "sheet": sheet_progressive_refs,
        }[parse_track]
        with (
            logfire.span("Upload progressive working inputs for {job_id}", job_id=job_id) as working_span,
            stage_timer("worker.result.working_inputs_upload", job_id=job_id),
        ):
            for relative_path in working_refs:
                check_parse_ownership()
                result_storage.upload_raw_file(
                    job_id=job_id,
                    relative_path=relative_path,
                    local_file_path=os.path.join(add_dir, relative_path),
                    raw_prefix=working_raw_prefix,
                )
            working_span.set_attribute("object_count", len(working_refs))
            working_span.set_attribute("bytes", sum(
                os.path.getsize(os.path.join(add_dir, reference)) for reference in working_refs
            ))
            working_span.set_attribute(
                "duplicate_page_image_put_count",
                sum(reference.startswith("page_citation_assets/") for reference in working_refs),
            )
    if job_context is not None:
        metadata_updates["result_raw_prefix"] = working_raw_prefix
    if job_context is not None and parse_track == "page_memory":
        metadata_updates["is_scanned"] = job_context.job_metadata["is_scanned"]
        if snapshot_id:
            # Worker inputs and published assets retain separate origins.
            metadata_updates["result_serving_raw_prefix"] = result_bundle.raw_prefix
            metadata_updates["page_memory_working_raw_prefix"] = working_raw_prefix
            metadata_updates["page_memory_baseline_artifact_refs"] = sorted(
                artifact_refs.difference(phase_b_refs) | {"source.pdf"}
            )
        if (
            ingestion_mode == "progressive"
            and (PHASE_B_MANIFEST_REL in phase_b_refs or PHASE_B_BLACKBOARD_REL in phase_b_refs)
        ):
            metadata_updates["page_memory_phase_b"] = phase_b_refs
            metadata_updates["enrichment_status"] = (
                "coarse" if PHASE_B_MANIFEST_REL in phase_b_refs else "text"
            )
    if (
        job_context is not None
        and parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS
        and ingestion_mode == "progressive"
    ):
        if snapshot_id:
            metadata_updates["result_serving_raw_prefix"] = result_bundle.raw_prefix
        metadata_updates["chunk_progressive_artifact_refs"] = list(chunk_progressive_refs)
        metadata_updates["enrichment_status"] = "text"
    if (
        job_context is not None
        and parse_track == "sheet"
        and ingestion_mode == "progressive"
    ):
        if snapshot_id:
            metadata_updates["result_serving_raw_prefix"] = result_bundle.raw_prefix
        metadata_updates["sheet_progressive_artifact_refs"] = list(sheet_progressive_refs)
        metadata_updates["enrichment_status"] = "coarse"
    if (
        job_context is not None
        and job_context.job_metadata.get("corpus_target") == "DEMO"
    ):
        metadata_updates["demo_asset_manifest"] = sorted(result_bundle.raw_files)
    check_parse_ownership()
    if job_context is not None:
        _refresh_processing_stages(job_context)
        if "stages" in job_context.job_metadata:
            metadata_updates["stages"] = job_context.job_metadata["stages"]
    if job_context is not None and metadata_updates:
        persist_job_metadata_updates(
            job_id=job_id,
            job_context=job_context,
            metadata_updates=metadata_updates,
        )
    return result_bundle.zip_key


def _collect_missing_page_embeddings(chunks: list[dict[str, Any]]) -> list[int]:
    pending_pages: set[int] = set()
    embedded_pages: set[int] = set()
    for chunk in chunks:
        metadata: dict[str, Any] = chunk.get("metadata") or {}
        if metadata.get("embedding_status") in {"missing", "pending"}:
            pending_pages.update(int(page) for page in metadata.get("page_nums", []))
        grouped_embeddings: object = metadata.get("_page_embeddings")
        if isinstance(grouped_embeddings, dict):
            embedded_pages.update(
                int(page) for page in grouped_embeddings if str(page).isdecimal()
            )
    return sorted(pending_pages - embedded_pages)


def _page_vector_plan(chunks: list[dict[str, Any]]) -> PageVectorPlan:
    """``on_demand`` when M0 marked the document's pages for on-demand vectors."""
    on_demand: bool = any(
        (chunk.get("metadata") or {}).get("embedding_status") == "on_demand"
        for chunk in chunks
    )
    return "on_demand" if on_demand else "every_page"


def existing_sheet_progressive_artifact_refs(add_dir: str) -> list[str]:
    from app.services.document_parser.formats.excel.baseline import WORKBOOK_REL

    return [WORKBOOK_REL] if os.path.isfile(os.path.join(add_dir, WORKBOOK_REL)) else []


def _whole_file_progressive_refs(
    add_dir: str,
    *,
    parse_track: str,
    source_file_name: str,
) -> list[str]:
    if parse_track == "media":
        return existing_media_progressive_artifact_refs(add_dir)
    return existing_chunk_progressive_artifact_refs(
        add_dir,
        source_file_name=source_file_name,
    )


def existing_media_progressive_artifact_refs(add_dir: str) -> list[str]:
    from app.services.document_parser.formats.media.parser import MEDIA_TRANSCRIPT_REL

    return (
        [MEDIA_TRANSCRIPT_REL]
        if os.path.isfile(os.path.join(add_dir, MEDIA_TRANSCRIPT_REL))
        else []
    )


def existing_chunk_progressive_artifact_refs(
    add_dir: str,
    *,
    source_file_name: str,
) -> list[str]:
    from app.services.document_parser.formats.docx.baseline import (
        PAGE_TEXT_CACHE_REL,
        RENDERED_PDF_REL,
    )

    candidates = [RENDERED_PDF_REL, PAGE_TEXT_CACHE_REL]
    source_name = os.path.basename(source_file_name)
    if source_name:
        candidates.append(source_name)
    seen: set[str] = set()
    refs: list[str] = []
    for relative_path in candidates:
        if relative_path in seen:
            continue
        seen.add(relative_path)
        if os.path.isfile(os.path.join(add_dir, relative_path)):
            refs.append(relative_path)
    return refs

