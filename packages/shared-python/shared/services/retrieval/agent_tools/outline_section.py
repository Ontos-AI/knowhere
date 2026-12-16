"""Section visibility and row projection shared by both outline modes."""

from typing import Any

from sqlalchemy import ColumnElement, select, true, tuple_

from shared.models.database.demo_corpus import DemoDocumentSection
from shared.models.database.document import DocumentSection
from shared.services.chunks.time_ranges import section_time_ranges
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.snippet import build_row
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

OutlineSection = DocumentSection | DemoDocumentSection


def hasVisibleChunk(
    ctx: ToolContext, storage: CorpusStorage, revisions: set[tuple[str, str]],
) -> ColumnElement[bool]:
    if not storage.usesAdditivePublication():
        return true()
    section = storage.DocumentSection
    chunk = storage.DocumentChunk
    # Keep this independent of the outer row so PostgreSQL can hash the
    # eligible keys once per batch, including under a generic query plan.
    return tuple_(section.document_id, section.job_result_id, section.section_id).in_(
        select(chunk.document_id, chunk.job_result_id, chunk.section_id).where(
            tuple_(chunk.document_id, chunk.job_result_id).in_(revisions),
            chunk.section_id.is_not(None),
            AdditiveVisibility.allowsFreshChunk(ctx.namespace),
        )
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
    )
