"""Shared section_path resolution for agent tools and harness bridge.

``corpus.read`` needs to turn an agent-supplied
``section_path`` into one canonical DB path. Agents often cite a suffix (e.g.
``3 工程地质 / 3.2 覆盖层``) while the stored path includes ancestors
(``附件目录 / 3 工程地质 / 3.2 覆盖层``). Exact match alone fails silently
downstream; this module adds a segment-bound suffix fallback and surfaces
ambiguity instead of guessing. When reading a repeated heading the address
may also qualify a title with a page number. Original titles can identify
ambiguities, but only a literal address or suffix can read a body.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.agent_tools.registry import ReadableAddresses
from shared.services.retrieval.corpus_storage import DEMO_NAMESPACE, CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility
from shared.services.retrieval.search.lexical_text import (
    normalize_section_path,
    split_section_path,
)


def section_path_received(
    readable: ReadableAddresses, document_id: str, section_path: str
) -> bool:
    """Whether ``section_path`` runs contiguously inside a received path of the document.

    Ancestor and suffix refs pass, matching how ``corpus.read`` resolves paths.
    """
    wanted = split_section_path(section_path)
    size = len(wanted)
    for seen_document_id, seen_path in readable:
        if seen_document_id != document_id:
            continue
        parts = split_section_path(seen_path)
        if any(parts[i : i + size] == wanted for i in range(len(parts) - size + 1)):
            return True
    return False


def paths_matching_section_ref(normalized: str, candidate_paths: list[str]) -> list[str]:
    """Return paths that equal ``normalized`` or end with `` / {normalized}``."""
    if not normalized:
        return []
    suffix = f" / {normalized}"
    matches = [
        path
        for path in candidate_paths
        if path == normalized or (normalized != "Root" and path.endswith(suffix))
    ]
    return sorted(dict.fromkeys(matches))


def _matchesSectionTitles(
    path: str, requested: list[str], titles: dict[str, str | None],
) -> bool:
    """Match each segment against its address or the title stored at that exact path."""
    for segment in reversed(requested):
        parent, _, name = path.rpartition(" / ")
        if segment != name and segment != titles.get(path):
            return False
        path = parent
    return True


def format_ambiguous_section_path_error(normalized: str, matches: list[str]) -> str:
    return (
        f"ambiguous section_path {normalized!r}: matches {len(matches)} sections — "
        "use the full path from outline/grep/refs: "
        + "; ".join(matches)
    )


def section_path_anchor_filter(resolved_path: str, document_id: str = ""):
    corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
    """SQL filter for one section (``mode=self`` anchor)."""
    return corpusStorage.DocumentSection.section_path == resolved_path


def section_path_subtree_filter(resolved_path: str, document_id: str = ""):
    corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
    """SQL filter for a section and all descendants (``mode=descendants``)."""
    return or_(
        corpusStorage.DocumentSection.section_path == resolved_path,
        corpusStorage.DocumentSection.section_path.like(f"{resolved_path} / %"),
    )


async def resolve_section_path_anchor(
    db: AsyncSession,
    *,
    document_id: str,
    job_result_id: str,
    section_path: str,
) -> tuple[str | None, str | None]:
    """Resolve one canonical ``section_path`` or return ``(None, error)``."""
    corpusStorage: CorpusStorage = CorpusStorage.resolve_document(document_id)
    normalized: str = normalize_section_path(section_path)
    scope: tuple[ColumnElement[bool], ...] = (
        corpusStorage.DocumentSection.document_id == document_id,
        corpusStorage.DocumentSection.job_result_id == job_result_id,
        AdditiveVisibility.allowsAddressedSection(DEMO_NAMESPACE if corpusStorage.is_demo else "default"),
    )
    exact: Result[tuple[str]] = await db.execute(
        select(corpusStorage.DocumentSection.section_path).where(
            *scope, corpusStorage.DocumentSection.section_path == normalized,
        )
    )
    if exact.first() is not None:
        return normalized, None

    # Include matching ancestor titles in the same lookup as the leaf. A page
    # qualifier can appear anywhere in the path, including above a plain leaf.
    requested: list[str] = normalized.split(" / ")
    rows: Result[tuple[str, str | None]] = await db.execute(
        select(corpusStorage.DocumentSection.section_path, corpusStorage.DocumentSection.section_title)
        .where(*scope, or_(
            corpusStorage.DocumentSection.section_path.like(f"% / {requested[-1]}"),
            corpusStorage.DocumentSection.section_title.in_(requested),
        ))
    )
    titles: dict[str, str | None] = {path: title for path, title in rows}
    matches: list[str] = paths_matching_section_ref(normalized, list(titles))
    if normalized != "Root":
        candidates: list[str] = [
            path for path in titles if _matchesSectionTitles(path, requested, titles)
        ]
        if len(candidates) > 1:
            matches = sorted(candidates)
    if not matches:
        return None, f"unknown section_path for {document_id}: {normalized}"
    if len(matches) > 1:
        return None, format_ambiguous_section_path_error(normalized, matches)
    return matches[0], None
