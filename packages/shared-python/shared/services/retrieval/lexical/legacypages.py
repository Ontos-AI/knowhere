"""Reproduce pointer-bearing text in enrichment builds before 4c2c574e."""

from shared.core.config import settings
from shared.services.chunks.page_lines import _PAGE_BOUNDARY_RE, strip_page_markers
from shared.services.retrieval.lexical import preparation
from shared.services.retrieval.lexical.compiler_input import CompilerInput
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.scoring.hierarchy import ProviderToolSpace
from shared.services.retrieval.scoring.knowhere_provider import KnowhereProvider, UnitRow
from shared.services.retrieval.scoring.score_units import _iterate_score_units


# Before 4c2c574e both ordinary text and page chunks retained SAME-AS pointers.
_POINTER_TYPES: frozenset[str] = frozenset({"page", "text"})


class _OriginalPageProvider(KnowhereProvider):
    def unit_text(self, unit: UnitRow) -> str:
        if unit.chunk_type in _POINTER_TYPES:
            return unit.content.strip()
        return super().unit_text(unit)


def rebuildHistoricalPages(body: CompilerInput, current: tuple[LexicalUnit, ...]) -> tuple[LexicalUnit, ...]:
    """Rebuild one complete publication without mixing old and current fields."""
    hasPointer: bool = False
    for chunk in body.chunks:
        for marker in _PAGE_BOUNDARY_RE.finditer(chunk.content):
            # Explicit page ends arrived with the new rule. Only a page pointer
            # is evidence for the earlier representation.
            if chunk.chunk_type not in _POINTER_TYPES or marker.group(1) is not None:
                raise BuildMismatch("Marked pages cannot use historical BM25 inputs", isRetryable=True)
            hasPointer = True
    if not hasPointer or not current:
        raise BuildMismatch("No historical BM25 page pointers", isRetryable=True)

    documentId: str = current[0].documentId
    limit: int = settings.KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS
    for _ in preparation._validateRows(body.sections, body.chunks, limit):
        pass
    provider = _OriginalPageProvider(doc_id=documentId, sections=body.sections, units=body.chunks)
    for _ in preparation._validateUnits(provider, body.sections, limit):
        pass

    paths: dict[str, str] = {section.section_id: section.section_path for section in body.sections}
    populated = {chunk.section_id for chunk in body.chunks}
    historical: list[LexicalUnit] = []
    currentPosition: int = 0
    order: int = 0
    for row in _iterate_score_units(ProviderToolSpace(provider), documentId, tokenize=False):
        if row is None:
            continue
        # The compiler assigns sort order before filtering out ancestor sections.
        # An untitled leaf also uses its body for the path channel.
        for _ in preparation._tokenizeSteps(row, limit):
            pass
        if row["section_id"] in populated:
            unit = preparation._createUnit(provider, paths, row, documentId, current[0].revisionId, order)
            # Stripping the only text of a parent suppresses its self unit.
            # Every other unit must still occur in the same relative order.
            if (currentPosition < len(current) and unit.unitId == current[currentPosition].unitId
                    and unit.sectionId == current[currentPosition].sectionId):
                currentPosition += 1
            elif row["kind"] != "self_only" or any(
                chunk.chunk_type not in _POINTER_TYPES or not chunk.content.strip() or strip_page_markers(chunk.content)
                for chunk in provider.iterateSelfUnits(unit.sectionId)
            ):
                raise BuildMismatch("Unexpected historical BM25 unit", isRetryable=True)
            historical.append(unit)
        order += 1

    result: tuple[LexicalUnit, ...] = tuple(historical)
    if currentPosition != len(current) or result == current:
        raise BuildMismatch("No matching historical BM25 page build", isRetryable=True)
    return result
