"""Follow picked chunks to the rows that replaced them during the episode.

Reading a progressive document starts refining it, and publishing the refined
rows deletes the rows they replace. An episode runs for many seconds, so a chunk
it picked can be gone by the time the final results load. The pick still names a
place in the document; this module points it at the rows published there now.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.agent_explore.evidence_pool import Candidate, ChunkPlace
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.hydration.row_utils import is_unrefined_page
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

_ChunkKey = tuple[str, str]


@dataclass(frozen=True)
class _PublishedChunk:
    document_id: str
    chunk_id: str
    place: ChunkPlace
    is_unrefined: bool


async def follow_replaced_chunks(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    entries: list[Candidate],
    resolved_rows: Sequence[dict[str, Any]],
) -> list[Candidate]:
    """Point every picked chunk missing from ``resolved_rows`` at its replacement.

    Returns ``entries`` itself when nothing is missing, so the usual search pays
    no extra query. A chunk with nothing published at its place is dropped with
    a warning: the caller would otherwise return an empty result silently.
    """
    live: frozenset[_ChunkKey] = frozenset(
        (str(row.get("document_id") or ""), str(row.get("chunk_id") or ""))
        for row in resolved_rows
    )
    missing: set[_ChunkKey] = {
        (entry.document_id, chunk_id)
        for entry in entries
        for chunk_id in entry.chunk_ids
        if (entry.document_id, chunk_id) not in live
    }
    if not missing:
        return entries

    published = await _load_published_chunks(
        db,
        user_id=user_id,
        namespace=namespace,
        document_ids=sorted({document_id for document_id, _ in missing}),
    )
    follower = _PickFollower(entries=entries, live=live, published=published)
    followed = follower.follow()
    lost = follower.lost
    logger.info(
        "retrieval agent_explore followed replaced chunks: missing={} followed={}",
        len(missing),
        len(missing) - len(lost),
    )
    if lost:
        logger.warning(
            "retrieval agent_explore lost picked chunks: lost={} picked={} documents={}",
            len(lost),
            sum(len(entry.chunk_ids) for entry in entries),
            sorted({document_id for document_id, _ in lost}),
        )
    return followed


class _PickFollower:
    """Rebuild the picked entries so each published row is shown exactly once."""

    def __init__(
        self,
        *,
        entries: list[Candidate],
        live: frozenset[_ChunkKey],
        published: Mapping[str, list[_PublishedChunk]],
    ) -> None:
        self.lost: set[_ChunkKey] = set()
        self._entries = entries
        self._live = live
        self._published = published
        self._shown: set[_ChunkKey] = set(live)
        # Pages an unrefined row is narrowed to; a shown row without an entry
        # here is shown whole.
        self._lit_pages: dict[_ChunkKey, tuple[int, ...]] = {
            (entry.document_id, chunk_id): pages
            for entry in entries
            for chunk_id, pages in entry.lit_pages_by_chunk.items()
            if (entry.document_id, chunk_id) in live
        }

    def follow(self) -> list[Candidate]:
        moved = [self._follow_entry(entry) for entry in self._entries]
        # A later pick can light more pages of a row an earlier entry shows.
        return [
            replace(
                entry,
                lit_pages_by_chunk={
                    chunk_id: self._lit_pages[(entry.document_id, chunk_id)]
                    for chunk_id in entry.chunk_ids
                    if (entry.document_id, chunk_id) in self._lit_pages
                },
            )
            for entry in moved
        ]

    def _follow_entry(self, entry: Candidate) -> Candidate:
        places: dict[str, ChunkPlace] = {}
        chunk_ids: list[str] = []
        section_path = entry.section_path
        for chunk_id in entry.chunk_ids:
            key = (entry.document_id, chunk_id)
            place = entry.places.get(chunk_id)
            if key in self._live:
                chunk_ids.append(chunk_id)
                if place is not None:
                    places[chunk_id] = place
                continue
            replacements = (
                _select_replacements(place, self._published.get(entry.document_id, []))
                if place is not None
                else []
            )
            if place is None or not replacements:
                self.lost.add(key)
                continue
            for chunk in replacements:
                if not self._show(chunk, place):
                    continue
                if not chunk_ids and not chunk.place.is_within(place.section_path):
                    section_path = chunk.place.section_path
                chunk_ids.append(chunk.chunk_id)
                places[chunk.chunk_id] = chunk.place
        return replace(
            entry, section_path=section_path, chunk_ids=tuple(chunk_ids), places=places
        )

    def _show(self, chunk: _PublishedChunk, place: ChunkPlace) -> bool:
        """Light the pages picked at ``place``; True when the row is not shown yet."""
        key = (chunk.document_id, chunk.chunk_id)
        is_new = key not in self._shown
        self._shown.add(key)
        pages = chunk.place.shared_pages(place)
        if chunk.is_unrefined and pages and (is_new or key in self._lit_pages):
            self._lit_pages[key] = tuple(
                sorted({*self._lit_pages.get(key, ()), *pages})
            )
        return is_new


def _select_replacements(
    place: ChunkPlace, published: list[_PublishedChunk]
) -> list[_PublishedChunk]:
    """Rows published at ``place``: the same section first, else the same pages.

    Sections come first because neighbouring sections can share a page. Pages
    cover the rows whose section changed, such as page text that became chapters.
    """
    comparable = [chunk for chunk in published if chunk.place.has_same_kind(place)]
    in_section = [
        chunk for chunk in comparable if chunk.place.is_within(place.section_path)
    ]
    if in_section:
        return [
            chunk for chunk in in_section if chunk.place.shared_pages(place)
        ] or in_section
    on_pages = [chunk for chunk in comparable if chunk.place.shared_pages(place)]
    return [
        chunk
        for chunk in on_pages
        if place.scope_id and chunk.place.scope_id == place.scope_id
    ] or on_pages


async def _load_published_chunks(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    document_ids: list[str],
) -> dict[str, list[_PublishedChunk]]:
    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    chunk, document, section = (
        storage.DocumentChunk,
        storage.Document,
        storage.DocumentSection,
    )
    result = await db.execute(
        select(
            chunk.document_id,
            chunk.chunk_id,
            chunk.chunk_type,
            section.section_path,
            chunk.chunk_metadata["scope_id"],
            chunk.chunk_metadata["page_nums"],
            chunk.chunk_metadata["enrichment_state"],
        )
        .join(
            document,
            (document.document_id == chunk.document_id)
            & (
                CorpusRevisionContext.build_revision_column(document)
                == chunk.job_result_id
            ),
        )
        .outerjoin(section, section.section_id == chunk.section_id)
        .where(
            document.user_id == storage.resolve_owner(user_id),
            document.namespace == namespace,
            document.status == "active",
            document.document_id.in_(document_ids),
            AdditiveVisibility.allowsFreshChunk(namespace),
        )
        .order_by(chunk.sort_order, chunk.chunk_id)
    )
    published: dict[str, list[_PublishedChunk]] = defaultdict(list)
    for document_id, chunk_id, chunk_type, section_path, scope_id, pages, state in result:
        row: dict[str, Any] = {
            "section_path": section_path,
            "chunk_type": chunk_type,
            "chunk_metadata": {
                "scope_id": scope_id,
                "page_nums": pages,
                "enrichment_state": state,
            },
        }
        published[document_id].append(
            _PublishedChunk(
                document_id=document_id,
                chunk_id=chunk_id,
                place=ChunkPlace.from_row(row),
                is_unrefined=is_unrefined_page(row),
            )
        )
    return published
