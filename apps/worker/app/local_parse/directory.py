"""The ``directory`` and ``locate`` stages: a PDF or presentation's chapter tree and its pages.

Both run the cloud's computation on the working files
(``build_document_directory``, ``locate_directory_pages``) and leave the page
rows as they are: they record the tree, the Fine units whose range is
settled and, for ``directory``, the vector repair stage. The page images the
cloud reads from storage are rendered from the source instead (L4).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from app.services.document_ingestion.scope_refinement import REFINED_ENRICHMENT_STATE
from app.services.page_memory.directory_tree import units_left_to_refine
from app.services.page_memory.page_vector_query import (
    VisualPageQuery,
    in_memory_visual_page_query,
    on_demand_visual_page_query,
)
from app.services.page_memory.phase_a import PHASE_B_SOURCE_PDF_REL, PHASE_B_TITLE_VECTORS_REL
from app.services.page_memory.scope_enrichment_service import (
    DocumentDirectoryBuild,
    _ClaimedScopeTarget,
    build_document_directory,
    locate_directory_pages,
)

from shared.models.database.document import SCOPE_KIND_PAGE_RANGE
from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.services.jobs.lifecycle.scope_enrichments import COARSE_SCOPE_STATE
from shared.services.retrieval.page_embedding_index import (
    page_assets_by_page,
    page_vectors_available,
)

from app.local_parse.errors import LocalParseError
from app.local_parse.page_vectors import (
    embed_pages_without_vectors,
    render_pages,
    with_vector_repair_settled,
)
from app.local_parse.progress import LocalDirectorySection, LocalProgress, LocalScope
from app.local_parse.published import PublishedDocument
from app.local_parse.result_folder import copy_files
from app.local_parse.stage import (
    OpenStage,
    commit_stage,
    job_models,
    open_stage,
    working_refs,
)

_Compute = Callable[[str, _ClaimedScopeTarget, VisualPageQuery | None], DocumentDirectoryBuild]


def run_directory(*, source: Path, result: Path) -> None:
    stage = open_stage(source=source, result=result)
    if stage.progress.track != "page_memory":
        raise LocalParseError("not_allowed", "Only PDFs and presentations have a chapter tree.")
    if _directory_found(stage.progress):
        raise LocalParseError("not_allowed", "The chapter tree of this file is already found.")

    build, document = _compute_on_working_files(
        stage,
        lambda add_dir, target, visual_page_query: build_document_directory(
            add_dir=add_dir, target=target, visual_page_query=visual_page_query
        ),
        embed_missing_pages=True,
    )
    progress = _with_directory(stage.progress, build)
    if progress.progressive.page_vectors == "every_page":
        progress = with_vector_repair_settled(progress, document)
    commit_stage(stage, document=document, progress=progress)


def run_locate(*, source: Path, result: Path, section_paths: list[str]) -> None:
    """Find the pages of the named sections; of every section when none is named."""
    stage = open_stage(source=source, result=result)
    progress = stage.progress
    if progress.track != "page_memory":
        raise LocalParseError("not_allowed", "Only PDFs and presentations have a chapter tree.")
    if not _directory_found(progress):
        raise LocalParseError("not_allowed", "The chapter tree of this file is not found yet.")
    known = {section.path for section in progress.directory}
    for path in section_paths:
        if path not in known:
            raise LocalParseError("not_allowed", f"This file has no chapter {path}.")
    if all(section.page_start is not None for section in progress.directory):
        raise LocalParseError("not_allowed", "Every chapter of this file already has its page.")

    build, document = _compute_on_working_files(
        stage,
        lambda add_dir, target, visual_page_query: locate_directory_pages(
            add_dir=add_dir,
            target=target,
            visual_page_query=visual_page_query,
            section_paths=section_paths or None,
        ),
        embed_missing_pages=False,
    )
    commit_stage(stage, document=document, progress=_with_directory(progress, build))


def scope_target(stage: OpenStage, document: PublishedDocument) -> _ClaimedScopeTarget:
    """The cloud's directory and chapter target, holding what its computations read."""
    return _ClaimedScopeTarget(
        document_id=stage.result.name,
        job_id=stage.result.name,
        user_id="",
        namespace="",
        source_file_name=document.source_file_name,
        raw_prefix=None,
        job_metadata=document.job_metadata,
        page_memory_config=JobMetadataHelper.get_page_memory_config(document.job_metadata),
        page_vectors=stage.progress.progressive.page_vectors,
    )


def _directory_found(progress: LocalProgress) -> bool:
    return progress.progressive.stages.get("structure", {}).get("status") == "complete"


def _compute_on_working_files(
    stage: OpenStage, compute: _Compute, *, embed_missing_pages: bool
) -> tuple[DocumentDirectoryBuild, PublishedDocument]:
    """Run a directory computation on a copy of the working files and keep the phase B inputs it wrote.

    ``embed_missing_pages`` first embeds the pages still without a vector, as
    the cloud does before it finds the tree (``_embed_pages_without_vectors``).
    """
    document = stage.document
    add_dir = stage.work / "directory" / (Path(document.source_file_name).stem or "document")
    copy_files(
        stage.current,
        add_dir,
        working_refs(stage.progress.track, str(stage.current), document.source_file_name),
    )
    target = scope_target(stage, document)
    pdf_path = str(add_dir / PHASE_B_SOURCE_PDF_REL)
    render_dir = str(stage.work / "pages")
    with job_models(document.job_metadata):
        if embed_missing_pages and target.page_vectors == "every_page":
            document = embed_pages_without_vectors(
                document, pdf_path=pdf_path, render_dir=render_dir
            )
        build = compute(
            str(add_dir),
            target,
            _visual_page_query(
                document, target=target, add_dir=add_dir, pdf_path=pdf_path, render_dir=render_dir
            ),
        )
    copy_files(add_dir, stage.current, build.phase_b_refs)
    return build, document


def _visual_page_query(
    document: PublishedDocument,
    *,
    target: _ClaimedScopeTarget,
    add_dir: Path,
    pdf_path: str,
    render_dir: str,
) -> VisualPageQuery | None:
    """The page-image search of ``_structure_visual_page_query``, over the published state.

    A document that keeps a vector per page searches the stored vectors; an
    electronic PDF embeds pages on demand and keeps them with the working
    files in ``add_dir``. Without page vectors there is no page-image search.
    """
    if not page_vectors_available():
        return None
    if target.page_vectors == "on_demand":
        image_pages = sorted(
            page
            for page, asset in page_assets_by_page(
                [row["metadata"] for row in document.rows if row["type"] == "page"]
            ).items()
            if (asset or {}).get("artifact_ref")
        )
        return on_demand_visual_page_query(
            image_pages=image_pages,
            load_image=lambda page: render_pages(
                [page], pdf_path=pdf_path, render_dir=render_dir
            )[page],
            filename=document.source_file_name,
            vectors_path=add_dir / PHASE_B_TITLE_VECTORS_REL,
        )
    return in_memory_visual_page_query(document.page_vectors)


def _with_directory(progress: LocalProgress, build: DocumentDirectoryBuild) -> LocalProgress:
    """The tree as it stands, the Fine units it gives and the ``structure`` stage.

    The units follow the tree: locating a title inside one divides it. A
    refined unit stays, with the sections it held (``units_left_to_refine``).
    The stage counts the titles still waiting for a page, which the levels
    and the final package wait for.
    """
    refined = [scope for scope in progress.scopes if scope.state == REFINED_ENRICHMENT_STATE]
    refined_ids = {scope.scope_id for scope in refined}
    units, section_scopes = units_left_to_refine(
        scopes=build.scopes,
        section_scopes=build.section_scopes,
        refined_sections={
            section.path: section.scope_id
            for section in progress.directory
            if section.scope_id in refined_ids
        },
    )
    scopes = [
        *refined,
        *(
            LocalScope(
                scope_id=scope_id,
                scope_kind=SCOPE_KIND_PAGE_RANGE,
                state=COARSE_SCOPE_STATE,
                page_start=page_start,
                page_end=page_end,
            )
            for scope_id, (page_start, page_end) in units.items()
            if scope_id not in refined_ids
        ),
    ]
    directory = [
        LocalDirectorySection(
            path=section.path,
            title=section.title,
            level=section.level,
            page_start=section.page_start,
            page_end=section.page_end,
            searched_out=section.searched_out,
            scope_id=section_scopes.get(section.path),
        )
        for section in build.sections
    ]
    state = progress.progressive.model_copy(deep=True)
    state.stages = {
        **state.stages,
        "structure": {
            **state.stages.get("structure", {}),
            "status": "complete",
            "unlocated_titles": build.unlocated_titles,
        },
    }
    return progress.model_copy(
        update={"progressive": state, "directory": directory, "scopes": scopes}
    )
