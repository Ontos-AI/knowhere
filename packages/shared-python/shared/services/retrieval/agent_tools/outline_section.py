"""Section visibility and row projection shared by both outline modes."""

from typing import Any

from sqlalchemy import ColumnElement, not_, or_, select, tuple_

from shared.models.database.demo_corpus import DemoDocumentSection
from shared.models.database.document import DocumentSection
from shared.services.chunks.time_ranges import section_time_ranges
from shared.services.jobs.lifecycle.directory_titles import (
    DIRECTORY_TITLE_KEY,
    directory_title_pages_label,
)
from shared.services.jobs.page_units import is_text_page_row
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.snippet import build_row
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

OutlineSection = DocumentSection | DemoDocumentSection


def isDirectoryTitle(storage: CorpusStorage) -> ColumnElement[bool]:
    """A section that is a title of the chapter tree, listed without rows of its own."""
    return (
        storage.DocumentSection.section_metadata[DIRECTORY_TITLE_KEY]["path"]
        .as_string()
        .is_not(None)
    )


def holdsTextPageRow(
    storage: CorpusStorage, revisions: set[tuple[str, str]],
) -> ColumnElement[bool]:
    """A section one page row of the text baseline makes: a page, not a chapter."""
    section = storage.DocumentSection
    chunk = storage.DocumentChunk
    # Keep this independent of the outer row so PostgreSQL can hash the
    # eligible keys once per batch, including under a generic query plan.
    return tuple_(section.document_id, section.job_result_id, section.section_id).in_(
        select(chunk.document_id, chunk.job_result_id, chunk.section_id).where(
            tuple_(chunk.document_id, chunk.job_result_id).in_(revisions),
            chunk.section_id.is_not(None),
            is_text_page_row(chunk),
        )
    )


def listsSection(
    ctx: ToolContext, storage: CorpusStorage, revisions: set[tuple[str, str]],
) -> ColumnElement[bool]:
    """Whether a section is one the outline lists, before its ancestors are added.

    A title of the chapter tree is listed; a page section is not. Any other
    section is listed for a visible chunk on additive publication, and
    always otherwise.
    """
    if not storage.usesAdditivePublication():
        return not_(holdsTextPageRow(storage, revisions))
    section = storage.DocumentSection
    chunk = storage.DocumentChunk
    return or_(
        isDirectoryTitle(storage),
        tuple_(section.document_id, section.job_result_id, section.section_id).in_(
            select(chunk.document_id, chunk.job_result_id, chunk.section_id).where(
                tuple_(chunk.document_id, chunk.job_result_id).in_(revisions),
                chunk.section_id.is_not(None),
                not_(is_text_page_row(chunk)),
                AdditiveVisibility.allowsFreshChunk(ctx.namespace),
            )
        ),
    )


def buildOutlineRow(section: OutlineSection, baseLevel: int) -> dict[str, Any]:
    return build_row(
        kind="section",
        document_id=section.document_id,
        section_path=section.section_path,
        title=section.section_title,
        summary=section.summary or "",
        depth=section.section_level - baseLevel,
        time_ranges=section_time_ranges(section.section_metadata),
        pages=directory_title_pages_label(section.section_metadata),
    )
