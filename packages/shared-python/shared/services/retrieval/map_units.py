"""The searchable units of one document revision and their statistics, without storage.

The cloud stores them as map-unit rows (``replace_document_map_units``), a
local document in a file of its result. Both are built here, so they are
scored alike.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from shared.services.retrieval.publication_preparation_cache import PublicationPreparationCache
from shared.services.retrieval.scoring.hierarchy import ProviderToolSpace
from shared.services.retrieval.scoring.knowhere_provider import (
    KnowhereProvider,
    SectionRow,
    UnitRow,
)
from shared.services.retrieval.scoring.persisted_score_load import average_idf_from_unit_dfs
from shared.services.retrieval.scoring.score_units import build_score_units


@dataclass(frozen=True)
class MapUnit:
    unit_id: str
    section_id: str
    kind: str
    path_frequencies: Mapping[str, int]
    content_frequencies: Mapping[str, int]
    has_image: bool
    has_table: bool
    sort_order: int

    @property
    def path_token_count(self) -> int:
        return sum(self.path_frequencies.values())

    @property
    def content_token_count(self) -> int:
        return sum(self.content_frequencies.values())


@dataclass
class ChannelStatistics:
    """What scoring needs of one channel (path or content) of a revision's units."""

    document_count: int = 0
    total_length: int = 0
    unit_frequency: Counter[str] = field(default_factory=Counter)

    def add(self, frequencies: Mapping[str, int], token_count: int) -> None:
        if token_count:
            self.document_count += 1
            self.total_length += token_count
        self.unit_frequency.update(frequencies.keys())

    def average_idf(self, unit_count: int) -> float:
        return average_idf_from_unit_dfs(
            unit_count=unit_count, token_document_frequency=self.unit_frequency
        )


@dataclass
class MapUnitStatistics:
    """Statistics of a revision's units, added one at a time so a caller need not keep them all."""

    unit_count: int = 0
    token_count: int = 0
    path: ChannelStatistics = field(default_factory=ChannelStatistics)
    content: ChannelStatistics = field(default_factory=ChannelStatistics)

    def add(self, unit: MapUnit) -> None:
        self.unit_count += 1
        self.token_count += len(unit.path_frequencies) + len(unit.content_frequencies)
        self.path.add(unit.path_frequencies, unit.path_token_count)
        self.content.add(unit.content_frequencies, unit.content_token_count)


def iterate_map_units(
    *, document_id: str, sections: Sequence[SectionRow], chunks: Sequence[UnitRow]
) -> Iterator[MapUnit]:
    provider = KnowhereProvider(doc_id=document_id, sections=sections, units=chunks)
    score_units = build_score_units(ProviderToolSpace(provider), document_id)
    chunk_types_by_section: dict[str, frozenset[str]] = {}
    for sort_order, unit in enumerate(score_units):
        unit_id = str(unit.get("chunk_id") or "").strip()
        section_id = str(unit.get("section_id") or "").strip()
        if not unit_id or not section_id:
            continue
        # ``provider.self_units`` already reflects root-asset remount (assets
        # referenced via ``connect_to`` are moved onto the text section that
        # embeds them), so this is the same ownership the query-time scorer
        # sees, not a new computation.
        section_types = chunk_types_by_section.get(section_id)
        if section_types is None:
            section_types = frozenset(u.chunk_type for u in provider.self_units(section_id))
            chunk_types_by_section[section_id] = section_types
        yield MapUnit(
            unit_id=unit_id,
            section_id=section_id,
            kind=str(unit.get("kind") or "leaf"),
            path_frequencies=PublicationPreparationCache.count_tokens(
                str(unit.get("path_search_text") or "")
            ),
            content_frequencies=PublicationPreparationCache.count_tokens(
                str(unit.get("content_search_text") or "")
            ),
            has_image="image" in section_types,
            has_table="table" in section_types,
            sort_order=sort_order,
        )
