"""Where a page-by-page row lies in its document, for display.

A page row is stored under its page's own address (``p12``) until its chapter
is refined. Its chapter is the deepest title of the document's chapter tree
whose known pages hold the page. The address stays what a read is asked with.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.chunks.section_names import page_of_node
from shared.services.jobs.lifecycle.directory_titles import (
    DIRECTORY_TITLE_KEY,
    directory_title_pages,
)
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.corpus_storage import CorpusStorage

# (document_id, section_path)
SectionAddress = tuple[str, str]


@dataclass(frozen=True)
class PageLocation:
    page: int
    # Empty when no chapter is known to hold the page.
    chapter: str

    @property
    def label(self) -> str:
        page = f"page {self.page}"
        return f"{self.chapter} · {page}" if self.chapter else page


async def load_page_locations(
    db: AsyncSession, addresses: Iterable[tuple[object, object]]
) -> dict[SectionAddress, PageLocation]:
    """The location of every page address among ``addresses``; other addresses are left out."""
    pages: dict[SectionAddress, int] = {}
    for document_id, section_path in addresses:
        page = page_of_node(str(section_path or ""))
        if page is not None:
            pages[(str(document_id), str(section_path))] = page

    documents_by_storage: dict[CorpusStorage, set[str]] = {}
    for document_id, _section_path in pages:
        storage = CorpusStorage.resolve_document(document_id)
        documents_by_storage.setdefault(storage, set()).add(document_id)

    chapters: dict[tuple[str, int], str] = {}
    for storage, document_ids in documents_by_storage.items():
        section = storage.DocumentSection
        titles = await db.execute(
            select(section.document_id, section.section_path, section.section_metadata)
            .join(storage.Document, storage.Document.document_id == section.document_id)
            .where(
                section.document_id.in_(sorted(document_ids)),
                section.job_result_id
                == CorpusRevisionContext.build_revision_column(storage.Document),
                section.section_metadata[DIRECTORY_TITLE_KEY]["path"].as_string().is_not(None),
            )
            # The deepest title first; a page two chapters share is the earlier one's.
            .order_by(section.section_level.desc(), section.sort_order)
        )
        for document_id, section_path, section_metadata in titles.all():
            for page in directory_title_pages(section_metadata):
                chapters.setdefault((str(document_id), page), str(section_path))
    return {
        address: PageLocation(page=page, chapter=chapters.get((address[0], page), ""))
        for address, page in pages.items()
    }
