"""The page rows a title of the chapter tree stands for until its chapter is refined.

A document located on request keeps one row per page, and its chapter tree
as section records without rows of their own (``directory_titles``). A
title is read and searched through the page rows of its Fine unit: the
pages from the title to its first subsection, or to the next title when it
has none. A title with a page and no unit yet stands for that page alone.
Once the unit is refined its rows lie under the title and the page rows are
gone, so the title stands for no page row.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import DocumentScopeEnrichment
from shared.services.jobs.lifecycle.directory_titles import (
    DIRECTORY_TITLE_KEY,
    is_directory_title_section,
)
from shared.services.jobs.page_units import text_page_rows_of
from shared.services.jobs.progressive_levels import REFINED_SCOPE_STATE
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility


@dataclass(frozen=True)
class TitlePages:
    """What the titles at a section path stand for."""

    # The path names titles of the tree only, and none of them has a page yet.
    is_unlocated: bool
    # The section paths of their page rows, in page order.
    page_paths: tuple[str, ...]


async def load_title_pages(
    db: AsyncSession,
    *,
    namespace: str,
    document_id: str,
    job_result_id: str,
    section_path: str,
    with_descendants: bool,
) -> TitlePages:
    """The page rows of the title at ``section_path``, and of the titles below it when asked."""
    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    section = storage.DocumentSection
    named = section.section_path == section_path
    records = (
        await db.execute(
            select(section.section_metadata[DIRECTORY_TITLE_KEY]).where(
                section.document_id == document_id,
                section.job_result_id == job_result_id,
                or_(named, section.section_path.like(f"{section_path} / %"))
                if with_descendants
                else named,
                is_directory_title_section(section),
            )
        )
    ).scalars().all()
    if not records:
        return TitlePages(is_unlocated=False, page_paths=())

    unit_ids: set[str] = set()
    pages: set[int] = set()
    for record in records:
        unit_id, start = record.get("scope_id"), record.get("page_start")
        if isinstance(unit_id, str):
            unit_ids.add(unit_id)
        elif isinstance(start, int):
            pages.add(start)
    if unit_ids:
        units = await db.execute(
            select(DocumentScopeEnrichment.page_start, DocumentScopeEnrichment.page_end).where(
                DocumentScopeEnrichment.job_result_id == job_result_id,
                DocumentScopeEnrichment.scope_id.in_(sorted(unit_ids)),
                DocumentScopeEnrichment.state != REFINED_SCOPE_STATE,
            )
        )
        for page_start, page_end in units.all():
            pages.update(range(page_start, page_end + 1))
    if not pages:
        return TitlePages(is_unlocated=not unit_ids, page_paths=())

    chunk = storage.DocumentChunk
    rows = await db.execute(
        select(section.section_path)
        .join(chunk, chunk.section_id == section.section_id)
        .where(
            chunk.document_id == document_id,
            chunk.job_result_id == job_result_id,
            text_page_rows_of(frozenset(pages), chunk),
            AdditiveVisibility.allowsFreshChunk(namespace),
        )
        .order_by(chunk.chunk_metadata["page_nums"][0].as_integer())
    )
    return TitlePages(is_unlocated=False, page_paths=tuple(dict.fromkeys(rows.scalars().all())))


def format_unlocated_title_error(document_id: str, section_path: str) -> str:
    return (
        f"{section_path} in {document_id} is a chapter whose pages are not located "
        "yet, so it holds no content: search the document for its title with "
        "corpus.grep or corpus.recall."
    )

