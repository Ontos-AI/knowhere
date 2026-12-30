"""The page rows a title of the chapter tree stands for until its chapter is refined.

A document located on request keeps one row per page, and its chapter tree
as section records without rows of their own (``directory_titles``). A
title is read and searched through the page rows of its Fine unit: the
pages from the title to its first subsection, or to the next title when it
has none. Naming a title gives what is its own, never a later subsection in
its place:

- With both ends located, a title read with the titles below it is all of
  their pages.
- Without an end page it is the pages known to be its own, its first page
  when it has no unit, and says so, also when read with the titles below it.
- A title whose first subsection starts on its own page is read as that
  subsection, before and after the subsection is refined.
- Without a first page it is not located, whatever is located below it.

Once a unit is refined its rows lie under its title and the page rows are
gone, so the title stands for no page row. A page that was refined under
another title, such as the page a chapter shares with the one before it, is
read as that page of the other title's rows, never as their text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import ColumnElement, Integer, Select, String, func, literal, not_, or_, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import DocumentScopeEnrichment
from shared.services.jobs.lifecycle.directory_titles import (
    DIRECTORY_TITLE_KEY,
    is_directory_title_section,
)
from shared.services.jobs.page_units import is_text_page_row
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

    # The section read: the one named, or the first subsection it is read as.
    section_path: str
    # Whether everything under ``section_path`` is read with it.
    with_descendants: bool
    # The section paths read besides it: page rows, and the refined rows of another
    # title that hold its pages.
    page_paths: frozenset[str] = frozenset()
    # Of those, the refined rows of another title: the pages of each that are this title's.
    shared_pages: Mapping[str, frozenset[int]] = field(default_factory=dict)
    # Set when the path names a title without a page: why it holds no content.
    unlocated: str | None = None
    # Set when the pages are short of the title's range: its end page is not located.
    note: str | None = None


@dataclass
class _Plan:
    """What one address reads: a section, and the units and pages to resolve into page rows."""

    section_path: str
    with_descendants: bool
    unit_ids: set[str] = field(default_factory=set)
    pages: set[int] = field(default_factory=set)
    page_paths: set[str] = field(default_factory=set)
    shared_pages: dict[str, set[int]] = field(default_factory=dict)
    unlocated: str | None = None
    note: str | None = None


def _select_pairs(keys: set[tuple[str, str]]) -> Select[tuple[str, str]]:
    """Zip the keys in PostgreSQL so every roster uses two binds and preserves pairing."""
    return select(
        func.unnest(literal([key[0] for key in keys], ARRAY(String)), type_=String),
        func.unnest(literal([key[1] for key in keys], ARRAY(String)), type_=String),
    )


async def load_title_pages(
    db: AsyncSession,
    *,
    namespace: str,
    addresses: Sequence[TitleAddress],
    with_descendants: bool,
    visible_chunks: ColumnElement[bool] | None = None,
) -> dict[TitleAddress, TitlePages]:
    """What each address stands for: its title, with the titles below it when asked.

    ``visible_chunks`` limits the rows that hold pages to the ones the caller
    can read. By default these are all fresh rows. The number of queries does not grow with the addresses.
    """
    if not addresses:
        return {}
    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    section, chunk = storage.DocumentSection, storage.DocumentChunk
    requested: set[TitleAddress] = set(addresses)
    records = (
        await db.execute(
            select(
                section.document_id,
                section.job_result_id,
                section.section_path,
                section.section_metadata[DIRECTORY_TITLE_KEY],
            )
            .where(
                tuple_(section.document_id, section.job_result_id).in_(_select_pairs({
                    (address.document_id, address.job_result_id) for address in requested
                })),
                is_directory_title_section(section),
            )
            .order_by(section.sort_order)
        )
    ).all()
    # Preserve chapter order and literal path boundaries without scanning all
    # titles for each address. A parent may have no title record of its own.
    grouped: dict[TitleAddress, list[tuple[str, dict[str, object]]]] = {}
    for document_id, job_result_id, path, record in records:
        ancestor: str = path
        while ancestor:
            address = TitleAddress(document_id, job_result_id, ancestor)
            if address in requested:
                grouped.setdefault(address, []).append((path, record))
            ancestor = ancestor.rpartition(" / ")[0]
    plans: dict[TitleAddress, _Plan] = {
        address: _plan(address, grouped.get(address, []), with_descendants=with_descendants)
        for address in requested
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
                    tuple_(DocumentScopeEnrichment.job_result_id, DocumentScopeEnrichment.scope_id).in_(
                        _select_pairs(unit_keys)
                    ),
                    DocumentScopeEnrichment.state != REFINED_SCOPE_STATE,
                )
            )
        ).all()
        ranges = {(revision, unit): range(start, end + 1) for revision, unit, start, end in units}
        for address, plan in plans.items():
            for unit_id in plan.unit_ids:
                plan.pages.update(ranges.get((address.job_result_id, unit_id), ()))

    pages_of: dict[tuple[str, str], set[int]] = {}
    for address, plan in plans.items():
        if plan.pages:
            pages_of.setdefault((address.document_id, address.job_result_id), set()).update(plan.pages)
    if pages_of:
        wanted_pages = [(doc, revision, page) for (doc, revision), pages in pages_of.items() for page in pages]
        page_keys = select(
            func.unnest(literal([key[0] for key in wanted_pages], ARRAY(String)), type_=String),
            func.unnest(literal([key[1] for key in wanted_pages], ARRAY(String)), type_=String),
            func.unnest(literal([key[2] for key in wanted_pages], ARRAY(Integer)), type_=Integer),
        )
        rows = (
            await db.execute(
                select(
                    chunk.document_id,
                    chunk.job_result_id,
                    chunk.chunk_metadata["page_nums"],
                    section.section_path,
                    is_text_page_row(chunk),
                )
                .join(section, section.section_id == chunk.section_id)
                .where(
                    chunk.chunk_type.in_(("text", "page")),
                    tuple_(chunk.document_id, chunk.job_result_id).in_(_select_pairs(set(pages_of))),
                    or_(
                        not_(is_text_page_row(chunk)),
                        tuple_(chunk.document_id, chunk.job_result_id,
                               chunk.chunk_metadata["page_nums"][0].as_integer()).in_(page_keys),
                    ),
                    AdditiveVisibility.allowsFreshChunk(namespace) if visible_chunks is None else visible_chunks,
                )
            )
        ).all()
        page_rows: dict[tuple[str, str, int], str] = {}
        refined_rows: dict[tuple[str, str, int], set[str]] = {}
        for document_id, job_result_id, page_nums, path, is_page_row in rows:
            for page in page_nums or ():
                if is_page_row:
                    page_rows[document_id, job_result_id, page] = path
                else:
                    refined_rows.setdefault((document_id, job_result_id, page), set()).add(path)
        for address, plan in plans.items():
            is_held = False
            for page in plan.pages:
                key = (address.document_id, address.job_result_id, page)
                holders = refined_rows.get(key, set())
                is_held = is_held or key in page_rows or bool(holders)
                if any(
                    path == plan.section_path
                    or (plan.with_descendants and path.startswith(f"{plan.section_path} / "))
                    for path in holders
                ):
                    continue
                if key in page_rows:
                    plan.page_paths.add(page_rows[key])
                    continue
                plan.page_paths |= holders
                for path in holders:
                    plan.shared_pages.setdefault(path, set()).add(page)
            if plan.pages and not is_held:
                plan.note = None
    return {
        address: TitlePages(
            section_path=plan.section_path,
            with_descendants=plan.with_descendants,
            page_paths=frozenset(plan.page_paths),
            shared_pages={path: frozenset(pages) for path, pages in plan.shared_pages.items()},
            unlocated=plan.unlocated,
            note=plan.note,
        )
        for address, plan in plans.items()
    }


def _plan(
    address: TitleAddress,
    records: list[tuple[str, dict[str, object]]],
    *,
    with_descendants: bool,
) -> _Plan:
    path = address.section_path
    title = next((record for at, record in records if at == path), None)
    unlocated = (
        f"{path} in {address.document_id} is a chapter whose pages are not located "
        "yet, so it holds no content: search the document for its title with "
        "corpus.grep or corpus.recall."
    )
    if title is None:
        plan = _Plan(section_path=path, with_descendants=with_descendants)
        if records and with_descendants:
            plan.unit_ids = _units_within(path, records)
            plan.unlocated = None if plan.unit_ids else unlocated
        return plan
    start = title.get("page_start")
    if not isinstance(start, int):
        return _Plan(section_path=path, with_descendants=False, unlocated=unlocated)
    has_end = isinstance(title.get("page_end"), int)
    note = (
        f"the end page of {path} is not located yet: this covers only the pages "
        f"known to be its own, from page {start}"
    )
    # A title without pages before its first subsection is read as that subsection.
    while True:
        if with_descendants and isinstance(title.get("page_end"), int):
            return _Plan(
                section_path=path,
                with_descendants=True,
                unit_ids=_units_within(path, records),
                note=None if has_end else note,
            )
        unit_id = _unit_of(title)
        first = next((item for item in records if item[0].startswith(f"{path} / ")), None)
        if unit_id is not None or first is None or first[1].get("page_start") != start:
            break
        path, title = first
    return _Plan(
        section_path=path,
        with_descendants=False,
        unit_ids=set() if unit_id is None else {unit_id},
        pages={start},
        note=note if not has_end and (unit_id is None or with_descendants) else None,
    )


def _unit_of(record: dict[str, object]) -> str | None:
    unit_id = record.get("scope_id")
    return unit_id if isinstance(unit_id, str) else None


def _units_within(path: str, records: list[tuple[str, dict[str, object]]]) -> set[str]:
    """The units of the title at ``path`` and of the titles below it."""
    return {
        unit_id
        for at, record in records
        if (at == path or at.startswith(f"{path} / ")) and (unit_id := _unit_of(record)) is not None
    }
