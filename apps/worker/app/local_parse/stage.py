"""What the stages after the baseline share: opening the result, the job's model scope, writing the result.

A stage reads the result folder (``progress.json`` and ``published/``),
works on a copy of it named as the file, as the cloud's final package is
built in a folder named as the file, and swaps the new folder in. The
package is built from the published rows, as the cloud's final package is
(``regenerate_and_upload_full_package``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.connect_builder.summary_builder import (
    _load_doc_nav,
    _save_doc_nav,
    ensure_doc_nav_json,
)
from app.services.document_ingestion.scope_refinement import (
    REFINED_ENRICHMENT_STATE,
    write_full_package_doc_nav,
)
from app.services.document_ingestion.success_finalization import (
    existing_chunk_progressive_artifact_refs,
    existing_sheet_progressive_artifact_refs,
)
from app.services.page_memory.phase_a import existing_phase_b_input_refs

from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.models.schemas.parse_track import ParseTrack
from shared.models.schemas.progressive_ingestion import EnhancementProgress
from shared.services.ai.llm_overrides import cleanup_llm_overrides, init_llm_overrides
from shared.services.ai.local_agent.job_scope import (
    LocalAgentJob,
    cleanup_local_agent_job,
    init_local_agent_job,
)
from shared.services.ai.token_tracking import cleanup_token_tracker, init_token_tracker
from shared.services.jobs.progressive_stages import required_stages_before_finalization
from shared.services.retrieval.search.lexical_text import section_path_from_chunk_path
from shared.services.storage.zip_result_service import ZipResultService

from app.local_parse.errors import LocalParseError
from app.local_parse.progress import LocalProgress
from app.local_parse.published import PublishedDocument, load_published, save_published
from app.local_parse.result_folder import (
    commit_folder,
    copy_result,
    link_copies_of_source,
    open_result,
    relink_source,
    start_work,
    without_page_assets,
    write_package,
    write_progress,
)


@dataclass(frozen=True)
class OpenStage:
    source: Path
    result: Path
    work: Path
    # A copy of the result, named as the file: the package folder of this stage.
    current: Path
    progress: LocalProgress
    document: PublishedDocument


def open_stage(*, source: Path, result: Path) -> OpenStage:
    """The result of an earlier stage, copied into a fresh work folder and linked to ``source``."""
    work = start_work(result)
    progress = open_result(source=source, result=result)
    source = source.resolve()
    document = load_published(result)
    current = work / "current" / document.source_file_name
    current.parent.mkdir()
    copy_result(result, current)
    relink_source(current, source)
    return OpenStage(
        source=source,
        result=result,
        work=work,
        current=current,
        progress=progress,
        document=document,
    )


@contextmanager
def job_models(job_metadata: dict[str, Any], *, agent_required: bool = True) -> Iterator[None]:
    """The model scope a cloud enrichment task opens for its job; fails if the agent was unavailable.

    The parse goes on without an answer it did not get, as the cloud does
    when a call fails. With no agent it would go on without any, and record
    the scope as refined; the stage fails instead and can run again. Only
    calls a later stage makes again do not need the agent
    (``agent_required`` false).
    """
    init_llm_overrides(JobMetadataHelper.get_llm_config(job_metadata))
    init_token_tracker()
    try:
        job = init_local_agent_job(job_metadata)
        try:
            yield
        except Exception:
            if agent_required:
                _check_agent_answered(job)
            raise
        if agent_required:
            _check_agent_answered(job)
    finally:
        cleanup_token_tracker()
        cleanup_llm_overrides()
        cleanup_local_agent_job()


def _check_agent_answered(job: LocalAgentJob | None) -> None:
    if job is not None and job.unavailable is not None:
        raise LocalParseError(
            "agent_unavailable", "Your agent could not answer the parse's requests."
        ) from job.unavailable


def working_refs(parse_track: ParseTrack, add_dir: str, source_file_name: str) -> list[str]:
    """The working files the cloud keeps for this track's later stages."""
    if parse_track == "page_memory":
        return existing_phase_b_input_refs(add_dir)
    if parse_track == "sheet":
        return existing_sheet_progressive_artifact_refs(add_dir)
    return existing_chunk_progressive_artifact_refs(
        add_dir,
        source_file_name=os.path.basename(source_file_name),
    )


def ready_to_finalize(progress: LocalProgress) -> bool:
    """Every scope refined and the stages finalization waits for complete (``finalize_all_scopes_refined``).

    While a title of the chapter tree has no page, the chapters around it
    are not scopes yet, so the scopes there are do not cover the document.
    """
    if progress.progressive.stages.get("structure", {}).get("unlocated_titles"):
        return False
    if any(scope.state != REFINED_ENRICHMENT_STATE for scope in progress.scopes):
        return False
    stages = progress.progressive.stages
    return all(
        stages.get(stage_name, {}).get("status") == "complete"
        for stage_name in required_stages_before_finalization(progress.track)
    )


def finalized(progress: LocalProgress) -> LocalProgress:
    """The progress once the final package is written (``commit_final_completion``)."""
    state = progress.progressive.model_copy(deep=True)
    state.stages = {
        **state.stages,
        "finalization": {**state.stages.get("finalization", {}), "status": "complete"},
    }
    state.enhancement = EnhancementProgress(status="complete", attempt=state.enhancement.attempt)
    return progress.model_copy(update={"progressive": state})


def finish_if_refined(
    stage: OpenStage, document: PublishedDocument, progress: LocalProgress
) -> LocalProgress:
    """Write ``doc_nav.json``: the final package's once nothing is left to do, else the served one."""
    if not ready_to_finalize(progress):
        write_served_doc_nav(stage, document)
        return progress
    with job_models(document.job_metadata):
        write_full_package_doc_nav(
            package_dir=str(stage.current),
            chunks=document.rows,
            source_file_name=document.source_file_name,
            job_metadata=document.job_metadata,
        )
    return finalized(progress)


def write_served_doc_nav(stage: OpenStage, document: PublishedDocument) -> None:
    """``doc_nav.json`` as the cloud serves the document between stages: from its rows and section rows."""
    ensure_doc_nav_json(
        str(stage.current),
        document.rows,
        source_file_name=document.source_file_name,
        overwrite=True,
    )
    doc_nav = _load_doc_nav(str(stage.current))
    if doc_nav is None:
        return

    def apply(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            section_path = section_path_from_chunk_path(
                node.get("path"), source_file_name=document.source_file_name
            )
            if section_path in document.sections:
                node["summary"] = document.sections[section_path]
            apply(list(node.get("children") or []))

    apply(list(doc_nav.get("sections") or []))
    doc_nav["top_summary"] = document.top_summary
    _save_doc_nav(str(stage.current), doc_nav)


def commit_stage(
    stage: OpenStage,
    *,
    document: PublishedDocument,
    progress: LocalProgress,
    package_dir: Path | None = None,
    package_chunks: list[dict[str, Any]] | None = None,
) -> None:
    """Write the package and ``document``, and swap the new result in.

    The package is built from the published rows in ``stage.current``, as the
    cloud's final package; the whole-file final builds it from its parse
    output instead, as the cloud does.
    """
    add_dir = package_dir or stage.current
    new_result = stage.work / "result"
    new_result.mkdir()
    request, _statistics = ZipResultService().prepare(
        job_id=stage.result.name,
        chunks=without_page_assets(document.rows if package_chunks is None else package_chunks),
        add_dir=str(add_dir),
        source_file_name=document.source_file_name,
        data_id=None,
        job_metadata=document.job_metadata,
        temp_dir=str(stage.work / "tmp"),
    )
    write_package(
        request,
        new_result,
        working_refs=working_refs(progress.track, str(add_dir), document.source_file_name),
    )
    save_published(new_result, document)
    link_copies_of_source(new_result, stage.source)
    write_progress(new_result, progress.with_levels())
    commit_folder(new_result, stage.result)
