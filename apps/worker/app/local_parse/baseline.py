"""The ``baseline`` stage: the cloud's progressive baseline of one local file.

It runs what the cloud's parse task runs for a progressive upload
(``processing_run._run_parse_job``): admission, ``execute_document_parse``,
``build_parse_result_package`` and the document navigation of
``finalize_parse_success``, then the cloud's package entries and progressive
state. The download, billing, upload and publication around them are
replaced by a link to the source and the result folder.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from app.services.document_ingestion.file_size_policy import (
    build_file_size_limit_message,
    max_source_file_bytes,
)
from app.services.document_ingestion.media_duration_policy import (
    build_local_embedded_media_rejection,
)
from app.services.document_ingestion.office_compat_normalizer import (
    normalize_office_source,
)
from app.services.document_ingestion.page_estimator import PageEstimator
from app.services.document_ingestion.page_limit_policy import (
    build_page_memory_page_limit_rejection,
)
from app.services.document_ingestion.parse_execution import execute_document_parse
from app.services.document_ingestion.parse_result_package import (
    build_parse_result_package,
)
from app.services.document_ingestion.processing_context import ParseJobContext
from app.services.document_ingestion.source_preparation import PreparedSourceFile
from app.services.document_ingestion.success_finalization import (
    _collect_missing_page_embeddings,
    _enrich_document_navigation,
    _page_vector_plan,
)
from app.services.document_parser.orchestration.format_router import (
    MEDIA_SOURCE_EXTENSIONS,
)
from app.services.document_parser.support.internal_parse_name import (
    normalize_internal_parse_name,
)
from app.services.document_parser.support.stage_profiler import (
    cleanup_stage_tracker,
    init_stage_tracker,
)

from shared.models.database.document import SCOPE_KIND_SHEET_GROUP
from shared.models.schemas.job import JobCreateV2
from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.models.schemas.parse_track import (
    ParseTrack,
    allows_progressive_ingestion,
    resolve_parse_track,
)
from shared.models.schemas.progressive_ingestion import ProgressiveIngestionState
from shared.services.jobs.lifecycle.scope_enrichments import (
    COARSE_SCOPE_STATE,
    mark_chunk_final_queued,
    sheet_group_scopes,
)
from shared.services.jobs.progressive_ingestion import (
    initialize_baseline_state,
    initialize_sheet_baseline_state,
)
from shared.services.storage.zip_result_service import ZipResultService

from app.local_parse.errors import LocalParseError
from app.local_parse.progress import LocalProgress, LocalScope
from app.local_parse.published import publish_revision, save_published
from app.local_parse.result_folder import (
    commit_folder,
    link_copies_of_source,
    source_digest,
    start_work,
    without_page_assets,
    write_package,
    write_progress,
)
from app.local_parse.stage import job_models, working_refs


def run_baseline(*, source: Path, result: Path, name: str | None) -> None:
    """Parse ``source`` to its baseline in ``result``; the folder is replaced only on success."""
    if not source.is_file():
        raise LocalParseError("file_missing", f"The file {source} does not exist.")
    source = source.resolve()
    source_file_name = name or source.name
    file_extension = source.suffix.lower()
    parse_track = _admitted_track(source, file_extension)
    source_sha256 = source_digest(source)

    work = start_work(result)
    job_id = result.name
    input_dir = work / "input"
    output_dir = work / "output"
    new_result = work / "result"
    for folder in (input_dir, output_dir, new_result):
        folder.mkdir()

    internal_parse_name = normalize_internal_parse_name(
        source_file_name, fallback_ext=file_extension, prefer_fallback_ext=True
    )
    linked_source = input_dir / internal_parse_name
    linked_source.symlink_to(source)
    local_file_path = normalize_office_source(str(linked_source)).file_path

    job_metadata: dict[str, Any] = JobMetadataHelper.create_from_request(
        JobCreateV2.model_validate(
            {
                "source_type": "file",
                "file_name": source_file_name,
                "ingestion_mode": "progressive",
            }
        ),
        api_version="v2",
        parse_track=parse_track,
        ingestion_mode="progressive",
        model_executor="local_agent",
    )
    JobMetadataHelper.set_file_source(job_metadata, source_file_name=source_file_name)
    _check_admission(
        job_metadata=job_metadata,
        file_extension=file_extension,
        local_file_path=local_file_path,
    )
    # The cloud's parse functions read only the job metadata of their context.
    job_context = ParseJobContext(
        job_metadata=job_metadata,
        job_user_id=None,
        metadata_service=cast(Any, None),
        redis_service=None,
        s3_key="",
    )
    prepared_source = PreparedSourceFile(
        source_file_name=source_file_name,
        internal_parse_name=internal_parse_name,
        local_file_path=local_file_path,
        file_extension=file_extension,
    )

    init_stage_tracker()
    try:
        with job_models(job_metadata):
            parse_output = execute_document_parse(
                job_id=job_id,
                job_context=job_context,
                prepared_source=prepared_source,
                output_dir=str(output_dir),
            )
            package = build_parse_result_package(
                job_id=job_id,
                filename=source_file_name,
                parse_output=parse_output,
            )
        # The text can be read without its top summary, which the final package writes again.
        with job_models(job_metadata, agent_required=False):
            top_summary, section_summaries = _enrich_document_navigation(
                artifact=package.artifact,
                chunks=package.chunks,
                job_context=job_context,
                source_file_name=source_file_name,
            )
    finally:
        cleanup_stage_tracker()

    add_dir = str(package.artifact.add_dir)
    progress = _baseline_progress(parse_track, package.chunks, source_sha256=source_sha256)
    document = publish_revision(
        source_file_name=source_file_name,
        job_metadata=job_metadata,
        chunks=package.chunks,
        section_summaries=section_summaries,
        top_summary=top_summary,
    )
    request, _statistics = ZipResultService().prepare(
        job_id=job_id,
        chunks=without_page_assets(package.chunks),
        add_dir=add_dir,
        source_file_name=source_file_name,
        data_id=None,
        job_metadata=job_metadata,
        temp_dir=str(work / "tmp"),
    )
    write_package(
        request,
        new_result,
        working_refs=working_refs(parse_track, add_dir, source_file_name),
    )
    save_published(new_result, document)
    link_copies_of_source(new_result, source)
    write_progress(new_result, progress)
    commit_folder(new_result, result)


def _admitted_track(source: Path, file_extension: str) -> ParseTrack:
    """The file's parse track, or the refusal the cloud would give and the local limits."""
    if file_extension in MEDIA_SOURCE_EXTENSIONS:
        raise LocalParseError(
            "refused",
            "Audio and video cannot be parsed on this computer yet.",
        )
    parse_track = resolve_parse_track(file_extension=file_extension)
    if not allows_progressive_ingestion(parse_track=parse_track, file_extension=file_extension):
        raise LocalParseError(
            "refused",
            f"Files of type {file_extension or 'without an extension'} cannot be parsed on this computer yet.",
        )
    size_limit = max_source_file_bytes(file_extension=file_extension)
    if source.stat().st_size > size_limit:
        raise LocalParseError(
            "too_large",
            build_file_size_limit_message(
                limit_mb=size_limit // (1024 * 1024),
                file_extension=file_extension,
            ),
        )
    return parse_track


def _check_admission(
    *,
    job_metadata: dict[str, Any],
    file_extension: str,
    local_file_path: str,
) -> None:
    workload_estimate = PageEstimator.estimate_workload(local_file_path)
    rejection = build_local_embedded_media_rejection(
        file_extension=file_extension,
        local_file_path=local_file_path,
    ) or build_page_memory_page_limit_rejection(
        job_metadata=job_metadata,
        workload_estimate=workload_estimate,
    )
    if rejection is not None:
        raise LocalParseError("refused", rejection.user_message)


def _baseline_progress(
    parse_track: ParseTrack, chunks: list[dict[str, Any]], *, source_sha256: str
) -> LocalProgress:
    """The stages and scopes the cloud records when it publishes this baseline."""
    state: ProgressiveIngestionState
    scopes: list[LocalScope] = []
    if parse_track == "sheet":
        state = initialize_sheet_baseline_state(snapshot=None)
        table_metadatas = [
            chunk.get("metadata") for chunk in chunks if chunk.get("type") == "table"
        ]
        scopes = [
            LocalScope(
                scope_id=scope_id,
                scope_kind=SCOPE_KIND_SHEET_GROUP,
                state=COARSE_SCOPE_STATE,
                sheet_names=sheet_names,
            )
            for scope_id, sheet_names in sheet_group_scopes(table_metadatas).items()
        ]
    else:
        state = initialize_baseline_state(
            snapshot=None,
            missing_pages=(
                _collect_missing_page_embeddings(chunks) if parse_track == "page_memory" else []
            ),
            page_vectors=_page_vector_plan(chunks) if parse_track == "page_memory" else "every_page",
        )
        if parse_track == "chunk" and not any(
            str(chunk.get("content") or "").strip() for chunk in chunks
        ):
            mark_chunk_final_queued(state)
    return LocalProgress(
        track=parse_track,
        source_sha256=source_sha256,
        progressive=state,
        scopes=scopes,
    ).with_levels()
