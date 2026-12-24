"""The page rows a title of the chapter tree stands for until its chapter is refined.

A document located on request keeps one row per page, and its chapter tree
as section records without rows of their own (``directory_titles``). A
title is read and searched through the page rows of its Fine unit: the
pages from the title to its first subsection, or to the next title when it
has none. A title whose first subsection starts on its own page is read as
that subsection, before and after the subsection is refined. A title whose end page is not located stands for the pages
known to be its own, its first page when it has no unit, and says so; read
with the titles below it, it stands for their units too, and for the first
page of each one that has none. A title without a page says it is not
located, unless it is read with the titles below it and some of them have
pages: it then stands for theirs, and says so. Once a unit is refined its
rows lie under its title and the page rows are gone, so the title stands
for no page row.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import and_, or_, select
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
class TitleAddress:
    document_id: str
    job_result_id: str
    section_path: str


@dataclass(frozen=True)
class TitlePages:
    """What the titles at a section path stand for."""

    # The section paths read for them: their page rows, and the subsection a title is read as.
    page_paths: frozenset[str] = frozenset()
    # Set when the path names a title without a page: why it holds no content.
    unlocated: str | None = None
    # Set when the pages are short of the title's range: its first or end page is not located.
    note: str | None = None


@dataclass
class _Plan:
    """What one address reads: units and pages to resolve into page rows, and paths read as they are."""

    unit_ids: set[str] = field(default_factory=set)
    pages: set[int] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    unlocated: str | None = None
    note: str | None = None


async def load_title_pages(
    db: AsyncSession,
    *,
    namespace: str,
    addresses: Sequence[TitleAddress],
    with_descendants: bool,
) -> dict[TitleAddress, TitlePages]:
    """What each address stands for: its title, with the titles below it when asked.

    The number of queries does not grow with the addresses.
    """
    if not addresses:
        return {}
    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    section, chunk = storage.DocumentSection, storage.DocumentChunk
    records = (
        await db.execute(
            select(
                section.document_id,
                section.job_result_id,
                section.section_path,
                section.section_metadata[DIRECTORY_TITLE_KEY],
            )
            .where(
                or_(
                    *(
                        and_(
                            section.document_id == address.document_id,
                            section.job_result_id == address.job_result_id,
                            or_(
                                section.section_path == address.section_path,
                                section.section_path.like(f"{address.section_path} / %"),
                            ),
                        )
                        for address in set(addresses)
                    )
                ),
                is_directory_title_section(section),
            )
            .order_by(section.sort_order)
        )
    ).all()
    plans: dict[TitleAddress, _Plan] = {
        address: _plan(
            address,
            [
                (path, record)
                for document_id, job_result_id, path, record in records
                if (document_id, job_result_id) == (address.document_id, address.job_result_id)
                and (path == address.section_path or path.startswith(f"{address.section_path} / "))
            ],
            with_descendants=with_descendants,
        )
        for address in set(addresses)
    }

    unit_keys = {
        (address.job_result_id, unit_id) for address, plan in plans.items() for unit_id in plan.unit_ids
    }
    if unit_keys:
        units = (
            await db.execute(
                select(
                    DocumentScopeEnrichment.job_result_id,
                    DocumentScopeEnrichment.scope_id,
                    DocumentScopeEnrichment.page_start,
                    DocumentScopeEnrichment.page_end,
                ).where(
                    DocumentScopeEnrichment.job_result_id.in_(sorted({key[0] for key in unit_keys})),
                    DocumentScopeEnrichment.scope_id.in_(sorted({key[1] for key in unit_keys})),
                    DocumentScopeEnrichment.state != REFINED_SCOPE_STATE,
                )
            )
        ).all()
        for address, plan in plans.items():
            for job_result_id, unit_id, page_start, page_end in units:
                if job_result_id == address.job_result_id and unit_id in plan.unit_ids:
                    plan.pages.update(range(page_start, page_end + 1))

    pages_of: dict[tuple[str, str], set[int]] = {}
    for address, plan in plans.items():
        if plan.pages:
            pages_of.setdefault((address.document_id, address.job_result_id), set()).update(plan.pages)
    if pages_of:
        page = chunk.chunk_metadata["page_nums"][0].as_integer()
        rows = (
            await db.execute(
                select(chunk.document_id, chunk.job_result_id, page, section.section_path)
                .join(section, section.section_id == chunk.section_id)
                .where(
                    or_(
                        *(
                            and_(
                                chunk.document_id == document_id,
                                chunk.job_result_id == job_result_id,
                                text_page_rows_of(frozenset(pages), chunk),
                            )
                            for (document_id, job_result_id), pages in pages_of.items()
                        )
                    ),
                    AdditiveVisibility.allowsFreshChunk(namespace),
                )
            )
        ).all()
        for address, plan in plans.items():
            page_rows = {
                path
                for document_id, job_result_id, page_num, path in rows
                if (document_id, job_result_id) == (address.document_id, address.job_result_id)
                and page_num in plan.pages
            }
            if page_rows:
                plan.paths |= page_rows
            else:
                plan.note = None
    return {
        address: TitlePages(
            page_paths=frozenset(plan.paths), unlocated=plan.unlocated, note=plan.note
        )
        for address, plan in plans.items()
    }


def _plan(
    address: TitleAddress,
    records: list[tuple[str, dict[str, object]]],
    *,
    with_descendants: bool,
) -> _Plan:
    section_path = address.section_path
    title = next((record for path, record in records if path == section_path), None)
    unlocated = (
        f"{section_path} in {address.document_id} is a chapter whose pages are not located "
        "yet, so it holds no content: search the document for its title with "
        "corpus.grep or corpus.recall."
    )
    every_unit = {unit_id for _path, record in records if (unit_id := _unit_of(record)) is not None}
    if title is None:
        if not records or not with_descendants:
            return _Plan()
        return _Plan(unit_ids=every_unit) if every_unit else _Plan(unlocated=unlocated)
    start, end = title.get("page_start"), title.get("page_end")
    first_pages = {
        page
        for _path, record in records
        if _unit_of(record) is None and isinstance(page := record.get("page_start"), int)
    }
    if not isinstance(start, int):
        if not with_descendants or not (every_unit or first_pages):
            return _Plan(unlocated=unlocated)
        return _Plan(
            unit_ids=every_unit,
            pages=first_pages,
            note=(
                f"the pages of {section_path} itself are not located yet: this "
                "covers only the pages located so far of the chapters below it"
            ),
        )
    if with_descendants and isinstance(end, int):
        return _Plan(unit_ids=every_unit)
    plan = _Plan()
    own_path, own = _own_record(section_path, title, records)
    own_unit = _unit_of(own)
    if own_path != section_path:
        plan.paths.add(own_path)
    if own_unit is not None:
        plan.unit_ids.add(own_unit)
    if not isinstance(end, int):
        if own_unit is None:
            plan.pages.add(start)
        if with_descendants:
            plan.unit_ids |= every_unit
            plan.pages |= first_pages
        if own_unit is None or with_descendants:
            plan.note = (
                f"the end page of {section_path} is not located yet: this "
                f"covers only the pages located so far, from page {start}"
            )
    return plan


def _unit_of(record: dict[str, object]) -> str | None:
    unit_id = record.get("scope_id")
    return unit_id if isinstance(unit_id, str) else None


def _own_record(
    section_path: str, title: dict[str, object], records: list[tuple[str, dict[str, object]]]
) -> tuple[str, dict[str, object]]:
    """The title that holds the named title's own pages, as its section path and record.

    A title without a unit whose first located subsection starts on its
    page has no pages before that subsection: it is read as the subsection.
    """
    while _unit_of(title) is None:
        first = next(
            (
                (path, record)
                for path, record in records
                if path.startswith(f"{section_path} / ")
                and isinstance(record.get("page_start"), int)
            ),
            None,
        )
        if first is None or first[1]["page_start"] != title["page_start"]:
            break
        section_path, title = first
    return section_path, title
