"""The ``refine`` stage: the fine parse of one scope.

- A chapter of a PDF or presentation runs the cloud's
  ``refine_scope_from_phase_b`` (``execute_scope_enrichment``).
- A sheet group runs ``refine_sheet_group_workbook``
  (``execute_sheet_group_enrichment``).
- ``*`` of a Markdown, text or Word file runs the whole-file final parse
  (``execute_chunk_final_enrichment``).

A chapter or sheet group gets unique asset names (``freeze_scope_artifacts``)
and replaces its scope with the cloud's publication rule; a chapter replaces
the page rows of the pages it owns. Once every scope is refined, the final
package is built as ``finalize_all_scopes_refined`` builds
it. The whole-file final replaces the revision and is the final package.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from app.services.connect_builder.summary_builder import load_nav_top_summary
from app.services.document_ingestion.chunk_enrichment_service import (
    _build_section_summaries,
    _ChunkFinalTarget,
    _run_full_chunk_parse,
)
from app.services.document_ingestion.scope_refinement import (
    REFINED_ENRICHMENT_STATE,
    ScopeRefinementOutput,
    freeze_scope_artifacts,
)
from app.services.document_ingestion.sheet_enrichment_service import (
    refine_sheet_group_workbook,
)
from app.services.document_parser.formats.excel.baseline import WORKBOOK_REL
from app.services.document_parser.orchestration.parse_session import _resolve_output_paths
from app.services.page_memory.scope_enrichment_service import refine_scope_from_phase_b

from shared.services.chunks.dataframe_chunk_converter import dataframe_to_chunks

from app.local_parse.directory import scope_target
from app.local_parse.errors import LocalParseError
from app.local_parse.progress import LocalProgress, LocalScope
from app.local_parse.published import publish_revision, publish_scope
from app.local_parse.result_folder import copy_files
from app.local_parse.stage import (
    OpenStage,
    commit_stage,
    finalized,
    finish_if_refined,
    job_models,
    open_stage,
    working_refs,
)

WHOLE_FILE_SCOPE = "*"


def run_refine(*, source: Path, result: Path, scope_id: str) -> None:
    stage = open_stage(source=source, result=result)
    if stage.progress.track == "chunk":
        if scope_id != WHOLE_FILE_SCOPE:
            raise LocalParseError("not_allowed", f"This file has only the scope {WHOLE_FILE_SCOPE}.")
        if stage.progress.progressive.stages.get("finalization", {}).get("status") == "complete":
            raise LocalParseError("not_allowed", "This file is already fully parsed.")
        _refine_whole_file(stage)
        return
    scope = next((item for item in stage.progress.scopes if item.scope_id == scope_id), None)
    if scope is None:
        raise LocalParseError("not_allowed", f"This file has no scope {scope_id}.")
    if scope.state == REFINED_ENRICHMENT_STATE:
        raise LocalParseError("not_allowed", f"The scope {scope_id} is already refined.")
    _refine_scope(stage, scope)


def _refine_scope(stage: OpenStage, scope: LocalScope) -> None:
    document = stage.document
    refine_dir = stage.work / "refine"
    with job_models(document.job_metadata):
        if stage.progress.track == "page_memory":
            add_dir = refine_dir / (Path(document.source_file_name).stem or "document")
            copy_files(
                stage.current,
                add_dir,
                working_refs(stage.progress.track, str(stage.current), document.source_file_name),
            )
            output = refine_scope_from_phase_b(
                add_dir=str(add_dir),
                target=scope_target(stage, document),
                scope_id=scope.scope_id,
            )
        else:
            relative_root, sheet_dir = _resolve_output_paths(
                filename=document.source_file_name,
                internal_output_filename=document.source_file_name,
                output_dir=str(refine_dir),
            )
            add_dir = Path(sheet_dir)
            copy_files(stage.current, add_dir, [WORKBOOK_REL])
            output = refine_sheet_group_workbook(
                workbook_path=str(add_dir / WORKBOOK_REL),
                add_dir=str(add_dir),
                relative_root=relative_root,
                source_file_name=document.source_file_name,
                job_metadata=document.job_metadata,
                scope_id=scope.scope_id,
                sheet_names=tuple(scope.sheet_names or ()),
            )
    output = freeze_scope_artifacts(
        output=output,
        workspace_dir=str(refine_dir),
        claim_generation=str(uuid4()),
        add_dir=str(add_dir),
    )
    _move_assets(output, add_dir=add_dir, current=stage.current)

    document = publish_scope(
        document,
        scope_id=scope.scope_id,
        chunks=output.chunks,
        section_summaries=output.section_summaries,
        replaced_text_pages=output.replaced_text_pages,
    )
    progress = _with_scope_refined(stage.progress, scope.scope_id)
    commit_stage(
        stage, document=document, progress=finish_if_refined(stage, document, progress)
    )


def _refine_whole_file(stage: OpenStage) -> None:
    """The cloud's whole-file final parse, with the working files and the linked source as its inputs."""
    document = stage.document
    source_file_name = document.source_file_name
    target = _ChunkFinalTarget(
        document_id=stage.result.name,
        job_id=stage.result.name,
        user_id="",
        namespace="",
        source_file_name=source_file_name,
        s3_key="",
        raw_prefix=None,
        job_metadata=document.job_metadata,
    )
    input_dir = stage.work / "refine" / "input"
    output_root = stage.work / "refine" / "output"
    input_dir.mkdir(parents=True)
    output_root.mkdir(parents=True)
    _relative_root, resume_dir = _resolve_output_paths(
        filename=source_file_name,
        internal_output_filename=source_file_name,
        output_dir=str(output_root),
    )
    # ``_download_resume_artifacts``: the working files; ``_download_original_source``
    # takes the source from the same folder, here a link to it.
    copy_files(
        stage.current,
        Path(resume_dir),
        working_refs(stage.progress.track, str(stage.current), source_file_name),
    )
    linked_source = Path(resume_dir) / os.path.basename(source_file_name)
    if not linked_source.is_symlink() and not linked_source.exists():
        linked_source.symlink_to(stage.source)

    with job_models(document.job_metadata):
        parsed_df, add_dir = _run_full_chunk_parse(
            target=target,
            input_dir=str(input_dir),
            output_root=str(output_root),
            add_dir=resume_dir,
        )
        chunks = cast(list[dict[str, Any]], dataframe_to_chunks(parsed_df))
        if not chunks:
            raise ValueError("Final chunk parse produced no chunks")
        section_summaries = _build_section_summaries(
            add_dir=add_dir,
            chunks=chunks,
            source_file_name=source_file_name,
            job_metadata=document.job_metadata,
        )
    document = publish_revision(
        source_file_name=source_file_name,
        job_metadata=document.job_metadata,
        chunks=chunks,
        section_summaries=section_summaries,
        top_summary=load_nav_top_summary(add_dir, source_file_name),
    )
    commit_stage(
        stage,
        document=document,
        progress=finalized(stage.progress),
        package_dir=Path(add_dir),
        package_chunks=chunks,
    )


def _move_assets(output: ScopeRefinementOutput, *, add_dir: Path, current: Path) -> None:
    """Put the scope's frozen assets beside the result's others."""
    for reference in output.artifact_refs:
        target = current / reference
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(add_dir / reference, target)


def _with_scope_refined(progress: LocalProgress, scope_id: str) -> LocalProgress:
    return progress.model_copy(
        update={
            "scopes": [
                scope.model_copy(update={"state": REFINED_ENRICHMENT_STATE})
                if scope.scope_id == scope_id
                else scope
                for scope in progress.scopes
            ]
        }
    )
