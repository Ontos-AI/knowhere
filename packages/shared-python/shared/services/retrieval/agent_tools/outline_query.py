"""Seek through ordered outline targets, fetching at most one page plus lookahead."""

from collections.abc import AsyncIterator

from sqlalchemy import ColumnElement, and_, case, func, literal, or_, select, tuple_
from sqlalchemy.orm import aliased

from shared.services.retrieval.agent_tools.outline_cursor import OutlinePosition
from shared.services.retrieval.agent_tools.outline_section import OutlineSection, listsSection
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.scope import ScopeTarget
from shared.services.retrieval.corpus_storage import CorpusStorage

_BATCH_SIZE: int = 8


async def loadRootLevels(
    ctx: ToolContext, storage: CorpusStorage, targets: list[ScopeTarget],
) -> dict[ScopeTarget, int]:
    """Check even subtrees beyond this page, before returning a partial success."""
    levels: dict[ScopeTarget, int] = {target: 0 for target in targets if target.section_path is None}
    roots: set[ScopeTarget] = set(targets) - levels.keys()
    if not roots:
        return levels
    section = storage.DocumentSection
    root = aliased(section)
    revisions = {(target.document_id, target.job_result_id) for target in roots}
    prefix = root.section_path + " / "
    hasChildren = select(section.section_id).where(
        section.document_id == root.document_id,
        section.job_result_id == root.job_result_id,
        func.substr(section.section_path, 1, func.length(prefix)) == prefix,
        listsSection(ctx, storage, revisions).is_(True),
    ).correlate(root).exists()
    rows = await ctx.db.execute(select(
        root.document_id, root.job_result_id, root.section_path, root.section_level,
    ).where(
        tuple_(root.document_id, root.job_result_id, root.section_path).in_([
            (target.document_id, target.job_result_id, target.section_path) for target in roots
        ]),
        hasChildren,
    ))
    for documentId, revision, path, level in rows:
        levels[ScopeTarget(documentId, revision, path)] = level
    return levels


def _visiblePaths(
    ctx: ToolContext, storage: CorpusStorage, revisions: set[tuple[str, str]],
) -> ColumnElement[bool]:
    """Mirror the legacy path-prefix walk, including parents with no chunk or parent link."""
    section = storage.DocumentSection
    paths = select(section.document_id, section.section_path).where(
        tuple_(section.document_id, section.job_result_id).in_(revisions),
        # Keep both membership checks as booleans, as in the full map.
        # A generic plan can otherwise turn IN into a nested semi-join.
        listsSection(ctx, storage, revisions).is_(True),
    ).cte("visible_paths", recursive=True)
    # The last literal separator delimits the parent. UNION deduplicates shared
    # ancestors before the next step and keeps this independent of the page size.
    distance = func.strpos(func.reverse(paths.c.section_path), " / ")
    paths = paths.union(select(
        paths.c.document_id, func.left(paths.c.section_path, -distance - 2),
    ).where(distance > 0))
    return tuple_(section.document_id, section.section_path).in_(
        select(paths.c.document_id, paths.c.section_path)
    ).is_(True)


def _targetOrder(
    section: type[OutlineSection], targets: list[ScopeTarget], levels: dict[ScopeTarget, int],
    depth: int | None, documents: set[str], end: int,
) -> ColumnElement[int]:
    # The earliest matching target owns an overlapping row, even when an
    # earlier page already consumed that target. Depth is relative to its root.
    conditions: list[tuple[ColumnElement[bool], int]] = []
    for index, target in enumerate(targets[:end]):
        if target.document_id not in documents:
            continue
        matches = [section.document_id == target.document_id]
        if target.section_path is not None:
            prefix: str = target.section_path + " / "
            matches.append(or_(
                section.section_path == target.section_path,
                func.substr(section.section_path, 1, len(prefix)) == prefix,
            ))
        if depth is not None:
            matches.append(section.section_level <= levels[target] + depth)
        conditions.append((and_(*matches), index))
    return case(*conditions, else_=-1)


async def readPageSections(
    ctx: ToolContext, storage: CorpusStorage, targets: list[ScopeTarget],
    levels: dict[ScopeTarget, int], depth: int | None, position: OutlinePosition | None, count: int,
) -> AsyncIterator[tuple[OutlinePosition, OutlineSection]]:
    section = storage.DocumentSection
    start: int = position.targetIndex if position else 0
    # A large document typically fills a page alone. Batch the remaining
    # documents when the first one is short or entirely invisible.
    size: int = 1
    while start < len(targets) and count:
        end: int = min(start + size, len(targets))
        batch = targets[start:end]
        revisions = {(target.document_id, target.job_result_id) for target in batch}
        single: bool = len(batch) == 1 and not batch[0].section_path and not any(
            target.document_id == batch[0].document_id for target in targets[:start]
        )
        filters: list[ColumnElement[bool]] = [
            tuple_(section.document_id, section.job_result_id).in_(revisions),
        ]
        if single:
            order = literal(start)
            if depth is not None:
                filters.append(section.section_level <= depth)
        else:
            order = _targetOrder(section, targets, levels, depth, {t.document_id for t in batch}, end)
            filters.append(order >= start)
        if position and start == position.targetIndex:
            filters.append(tuple_(section.sort_order, section.section_id) >= (
                position.sortOrder, position.sectionId,
            ))
        # Off additive publication a listed section's ancestors are listed themselves.
        filters.append(
            _visiblePaths(ctx, storage, revisions)
            if storage.usesAdditivePublication()
            else listsSection(ctx, storage, revisions)
        )
        rows = await ctx.db.execute(
            select(section, order).where(*filters)
            .order_by(order, section.sort_order, section.section_id).limit(count)
        )
        for row, index in rows:
            yield OutlinePosition(index, row.sort_order, row.section_id), row
            count -= 1
        start, size = end, _BATCH_SIZE
