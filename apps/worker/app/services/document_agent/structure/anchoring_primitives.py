"""Shared hierarchy anchoring: Phase-2 bulk/bisect/null-page + SkeletonAnchor.
Phase-1 offset discovery lives in ``document_agent.calibration``.
``anchor_hierarchy`` composes Phase-1 + Phase-2 for production callers.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    first_leaf_start_under,
    iter_leaf_title_nodes,
)
from app.services.document_agent.structure.null_page_react import (
    locate_null_page_overrides,
    locate_title_start,
)
from app.services.document_agent.structure.section_page_verify import (
    check_title_start_page,
    title_start_context_pages,
)
from app.services.document_agent.title_search_session import TIME_BUDGET_SPENT
from loguru import logger
from shared.services.chunks.path_segments import join_document_path, split_escaped_document_path


def prune_out_of_scope_nodes(
    nodes: list[TitleNode],
    *,
    offset: int,
    page_count: int,
) -> tuple[list[TitleNode], int]:
    """Remove leaf nodes whose printed_page + offset exceeds page_count.

    Bottom-up: prune out-of-scope leaves, then remove intermediate nodes
    that become childless after pruning. Returns (pruned_tree, removed_count).
    """
    removed = 0

    def _prune(node: TitleNode) -> TitleNode | None:
        nonlocal removed
        if not node.children:
            if node.printed_page is not None:
                expected = node.printed_page + offset
                if expected > page_count or expected < 1:
                    removed += 1
                    return None
            return node
        pruned_children = []
        for child in node.children:
            result = _prune(child)
            if result is not None:
                pruned_children.append(result)
        if not pruned_children:
            removed += 1
            return None
        return replace(node, children=pruned_children)

    pruned = []
    for node in nodes:
        result = _prune(node)
        if result is not None:
            pruned.append(result)

    if removed:
        logger.info(
            "[structure_anchoring] pruned {} out-of-scope TOC nodes "
            "(printed_page + offset={} exceeds page_count={})",
            removed,
            offset,
            page_count,
        )

    return pruned, removed


def prune_unanchored_toc_leaves(
    nodes: list[TitleNode],
    *,
    match_overrides: dict[tuple[str, ...], TitleMatch],
    keep_null_page_nodes: bool = False,
) -> tuple[list[TitleNode], int]:
    """Remove TOC nodes that have no physical ``match_overrides`` entry.

    Implements Phase-2 ``suffix = no TOC``: after bulk/bisect/recalibrate, any
    leaf that was not successfully anchored is dropped from the coarse tree
    instead of sticky ``inherited_unlocated`` ranges.

    Parents that still have at least one surviving child after recursive prune
    are kept even without their own override, so later descendant-based infer
    can use the subtree. Childless parents are removed unless they themselves
    have an override.

    When ``keep_null_page_nodes`` is True (pre null-page ReAct), nodes with
    ``printed_page is None`` are retained so they can be probed. Call again with
    the default after locate to drop still-unanchored null-page nodes.
    """
    removed = 0

    def _keep(path: tuple[str, ...], node: TitleNode) -> bool:
        if path in match_overrides:
            return True
        return keep_null_page_nodes and node.printed_page is None

    def _prune(
        node: TitleNode, parent_titles: tuple[str, ...]
    ) -> TitleNode | None:
        nonlocal removed
        path = (*parent_titles, node.path_segment)
        if node.children:
            children: list[TitleNode] = []
            for child in node.children:
                kept = _prune(child, path)
                if kept is not None:
                    children.append(kept)
            if children:
                return replace(node, children=children)
            if _keep(path, node):
                return replace(node, children=[])
            removed += 1
            return None
        if _keep(path, node):
            return node
        removed += 1
        return None

    out: list[TitleNode] = []
    for node in nodes:
        kept = _prune(node, ())
        if kept is not None:
            out.append(kept)

    if removed:
        logger.info(
            "[structure_anchoring] pruned {} unanchored TOC nodes "
            "(keep_null_page_nodes={} → no TOC)",
            removed,
            keep_null_page_nodes,
        )
    return out, removed


def toc_range_start(hierarchy: dict[str, Any]) -> int | None:
    toc_range = hierarchy.get("toc_range")
    if not isinstance(toc_range, (list, tuple)) or not toc_range:
        return None
    try:
        return int(toc_range[0])
    except (TypeError, ValueError):
        return None


def toc_range_end(hierarchy: dict[str, Any]) -> int | None:
    toc_range = hierarchy.get("toc_range")
    if not isinstance(toc_range, (list, tuple)) or not toc_range:
        return None
    try:
        return int(toc_range[-1])
    except (TypeError, ValueError):
        return None


# ── Offset-guided bulk anchoring with recalibrate on breakpoints (Phase-2) ──


def _verify_offset_tail(
    *,
    leaves: list[tuple[tuple[str, ...], TitleNode]],
    offset: int,
    ctx: ToolContext,
    page_count: int,
) -> bool:
    """VLM-verify that the offset holds for the last leaf entry (Theorem 1).

    If head offset == tail offset, monotonicity guarantees all intermediate
    entries share the same offset.

    Prefers a tail leaf whose expected page is strictly less than page_count
    (boundary pages are unreliable for VLM verification).
    """
    tail_leaves = [
        (path, node) for path, node in reversed(leaves) if node.printed_page is not None
    ]
    if not tail_leaves:
        return True

    # Prefer non-boundary: printed_page + offset < page_count
    selected = None
    for path, node in tail_leaves:
        pp = node.printed_page
        if pp is None:
            continue
        expected = pp + offset
        if 1 <= expected < page_count:
            selected = (path, node)
            break
    if selected is None:
        # All leaves are at the boundary; fall back to the last one
        selected = tail_leaves[0]

    path, node = selected
    printed_page = node.printed_page
    if printed_page is None:
        return True
    expected_page = printed_page + offset
    if expected_page < 1 or expected_page > page_count:
        return False

    confirmed = _vlm_confirm_single_page(
        ctx=ctx, title=node.title, expected_page=expected_page, page_count=page_count
    )
    logger.info(
        "[structure_anchoring] tail verify: title={!r} expected_page={} confirmed={}",
        node.title,
        expected_page,
        confirmed,
    )
    return confirmed


def _vlm_confirm_single_page(
    *,
    ctx: ToolContext,
    title: str,
    expected_page: int,
    page_count: int,
) -> bool:
    """VLM-confirm that ``title`` starts on ``expected_page`` (tail verify, bisect).

    The page is shown with its neighbours inside the document, as in the
    title search.
    """
    if expected_page < 1 or expected_page > page_count:
        return False
    result = check_title_start_page(
        ctx=ctx,
        title=title,
        page=expected_page,
        context_pages=title_start_context_pages(page=expected_page, right=page_count),
    )
    return bool(result["confirmed"])



def _bisect_offset_breakpoint(
    *,
    leaves: list[tuple[tuple[str, ...], TitleNode]],
    offset: int,
    ctx: ToolContext,
    page_count: int,
) -> int:
    """Return the last leaf index where ``offset`` holds, or ``-1`` if none do.

    Does not assume the first leaf is valid: every candidate index is confirmed
    (or rejected) before it can become the breakpoint. O(log n) VLM calls.
    """
    if not leaves:
        return -1
    lo, hi = 0, len(leaves) - 1
    last_valid = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        _, node = leaves[mid]
        if node.printed_page is None:
            hi = mid - 1
            continue
        expected = node.printed_page + offset
        if _vlm_confirm_single_page(
            ctx=ctx, title=node.title, expected_page=expected, page_count=page_count
        ):
            last_valid = mid
            lo = mid + 1
        else:
            hi = mid - 1
    logger.info(
        "[structure_anchoring] bisect breakpoint: last_valid_index={} / total={}",
        last_valid,
        len(leaves),
    )
    return last_valid


def bulk_offset_matches(
    leaves: list[tuple[tuple[str, ...], TitleNode]],
    offset: int,
    *,
    page_count: int | None = None,
) -> dict[tuple[str, ...], TitleMatch]:
    """Generate TitleMatch overrides for all leaves using offset. No VLM calls."""
    matches: dict[tuple[str, ...], TitleMatch] = {}
    for path_titles, node in leaves:
        if node.printed_page is None:
            continue
        page = node.printed_page + offset
        if page < 1 or (page_count is not None and page > page_count):
            continue
        matches[path_titles] = TitleMatch(
            page=page,
            source="bulk_offset",
            matched_line="",
            candidates=[page],
            evidence={
                "offset": offset,
                "printed_page": node.printed_page,
            },
        )
    return matches


def carry_offset_over(
    titles: list[tuple[tuple[str, ...], TitleNode]],
    *,
    offset: int,
    holds_past_them: bool | None,
    ctx: ToolContext,
    page_count: int,
) -> dict[tuple[str, ...], TitleMatch]:
    """Give ``titles`` their pages by ``offset``, as far as it holds.

    ``titles`` are in TOC order. ``holds_past_them`` is what the located
    title after the last of them shows: the offset still holds there, so it
    holds for every title before it (Theorem 1 of ``_verify_offset_tail``);
    it does not, so it changes somewhere among them; or, when no located
    title follows (None), the last of them is looked at. Where the offset
    changes, one bisection finds the titles it holds for; the ones past the
    change get no page. This is one pass of ``_anchor_segments`` without the
    search that follows a change.
    """
    if holds_past_them is None:
        holds_past_them = _verify_offset_tail(
            leaves=titles, offset=offset, ctx=ctx, page_count=page_count
        )
    if not holds_past_them:
        last_valid = _bisect_offset_breakpoint(
            leaves=titles, offset=offset, ctx=ctx, page_count=page_count
        )
        titles = titles[: last_valid + 1]
    return bulk_offset_matches(titles, offset, page_count=page_count)


def _regime_offset_for_printed_node(
    *,
    path_titles: tuple[str, ...],
    ordered_paths: list[tuple[str, ...]],
    matches: dict[tuple[str, ...], TitleMatch],
) -> int | None:
    """Resolve the calibration-segment offset for one printed TOC node.

    Prefer an offset-bearing match under the node (same binary/regime segment as
    its descendants). If the subtree has none, take the nearest preceding
    offset-bearing match; if still none, the first subsequent one.
    """
    depth = len(path_titles)
    for path in ordered_paths:
        if path == path_titles or len(path) <= depth:
            continue
        if path[:depth] != path_titles:
            continue
        match = matches.get(path)
        if match is None:
            continue
        offset = match.evidence.get("offset")
        if offset is not None:
            return int(offset)

    try:
        index = ordered_paths.index(path_titles)
    except ValueError:
        return None
    for prev in reversed(ordered_paths[:index]):
        match = matches.get(prev)
        if match is None:
            continue
        offset = match.evidence.get("offset")
        if offset is not None:
            return int(offset)
    for nxt in ordered_paths[index + 1 :]:
        if len(nxt) > depth and nxt[:depth] == path_titles:
            continue
        match = matches.get(nxt)
        if match is None:
            continue
        offset = match.evidence.get("offset")
        if offset is not None:
            return int(offset)
    return None


def backfill_printed_offset_matches(
    *,
    nodes: list[TitleNode],
    matches: dict[tuple[str, ...], TitleMatch],
    page_count: int,
) -> dict[tuple[str, ...], TitleMatch]:
    """Blind-write physical pages for every still-unanchored printed TOC node.

    Bulk/bisect only consume printed leaves. After that pass, any remaining node
    with ``printed_page`` (parent or leaf) reuses its calibration-segment offset:
    ``printed_page + offset``, clamped to ``1..page_count``.
    """
    ordered = _iter_all_title_nodes(nodes)
    ordered_paths = [path for path, _node in ordered]
    by_offset: dict[int, list[tuple[tuple[str, ...], TitleNode]]] = {}
    for path_titles, node in ordered:
        if node.printed_page is None or path_titles in matches:
            continue
        offset = _regime_offset_for_printed_node(
            path_titles=path_titles,
            ordered_paths=ordered_paths,
            matches=matches,
        )
        if offset is None:
            continue
        by_offset.setdefault(offset, []).append((path_titles, node))

    out: dict[tuple[str, ...], TitleMatch] = {}
    for offset, group in by_offset.items():
        for path_titles, match in bulk_offset_matches(group, offset).items():
            if 1 <= match.page <= page_count:
                out[path_titles] = replace(
                    match,
                    evidence={**match.evidence, "printed_offset_backfill": True},
                )
    return out


def _recalibrate_after_breakpoint(
    *,
    entry_path: tuple[str, ...],
    entry_node: TitleNode,
    old_offset: int,
    start_page: int,
    ctx: ToolContext,
    page_count: int,
    body_pages: list[int],
    searched: set[tuple[str, ...]],
) -> tuple[int, int] | None:
    """Re-find the first remaining leaf after a breakpoint.

    Searches ``[last confirmed page, page_count]`` (``page_count`` is the last
    page of the TOC's scope) with ``locate_title_start``, the same search
    Phase-1 uses. Physical page order is monotonic across TOC
    entries, so the search starts at the last confirmed physical page (not
    ``entry_printed_page + old_offset + 1``), allowing the new offset to be
    smaller, larger, or negative relative to ``old_offset``. Candidates are
    checked nearest ``entry_printed_page + old_offset`` first: the offset
    broke here, but the start usually moved only a page or two from it.

    Returns ``(found_page, new_offset)``, or ``None`` when the title is not
    found or the offset did not change. A search that ended, not one the time
    limit cut off, adds ``entry_path`` to ``searched``.
    """
    # Lazy import: calibration package must not load at module import.
    from app.services.document_agent.calibration.types import (
        CHAPTER_BEGIN_VISUAL_PREFIX,
    )

    entry_printed_page = entry_node.printed_page
    if entry_printed_page is None:
        return None

    search_start = max(int(start_page), 1)
    if search_start > page_count:
        return None

    match, _attempts, visual_calls, result = locate_title_start(
        ctx=ctx,
        title=entry_node.title,
        parent_titles=entry_path[:-1],
        left=search_start,
        right=page_count,
        body_pages=body_pages,
        visual_query_prefix=CHAPTER_BEGIN_VISUAL_PREFIX,
        reference_page=entry_printed_page + old_offset,
    )
    if result != TIME_BUDGET_SPENT:
        searched.add(entry_path)
    if match is None:
        logger.info(
            "[structure_anchoring] recalibrate miss: title={!r} scope=[{}, {}] "
            "result={} visual_calls={}",
            entry_node.title,
            search_start,
            page_count,
            result,
            visual_calls,
        )
        return None

    found_page = int(match.page)
    new_offset = found_page - entry_printed_page
    if new_offset == old_offset:
        logger.info(
            "[structure_anchoring] recalibrate unchanged offset: "
            "title={!r} offset={} found_page={}",
            entry_node.title,
            new_offset,
            found_page,
        )
        return None

    logger.info(
        "[structure_anchoring] recalibrate: title={!r} new_offset={} "
        "(delta={:+d}, found_page={})",
        entry_node.title,
        new_offset,
        new_offset - old_offset,
        found_page,
    )
    return found_page, new_offset


def offset_guided_anchoring(
    *,
    nodes: list[TitleNode],
    offset: int,
    ctx: ToolContext,
    page_count: int,
    calibration_overrides: dict[tuple[str, ...], TitleMatch],
    body_pages: list[int],
    body_start_page: int = 1,
    searched: set[tuple[str, ...]] | None = None,
) -> dict[tuple[str, ...], TitleMatch] | None:
    """Offset-guided bulk anchoring with recalibrate on breakpoints.

    Strategy:
      1. Tail verify last leaf with current offset
      2. If pass → bulk apply all leaves (Theorem 1)
      3. If fail → binary search for last valid index (``-1`` if none)
      4. Bulk apply only verified prefix (empty when breakpoint is ``-1``)
      5. Re-find remaining[0] with ``locate_title_start`` from the last
         confirmed physical page (or ``body_start_page`` when prefix is empty)
      6. Record remaining[0] at the found page, then repeat on the leaves
         after it with the new offset; every pass drops at least one leaf,
         so the loop ends without a pass cap
      7. If recalibrate fails → leave remaining[0] unanchored and repeat on
         the leaves after it with the same offset

    Returns match_overrides for anchored leaves (including Phase-1 seeds), or
    None when nothing was anchored. The leaves whose own search ended, found or
    not, are added to ``searched``.
    """
    leaves = [
        (path, node)
        for path, node in iter_leaf_title_nodes(nodes)
        if node.printed_page is not None
    ]
    if not leaves:
        return dict(calibration_overrides) or None

    all_matches: dict[tuple[str, ...], TitleMatch] = {}
    all_matches.update(calibration_overrides)

    # Single-leaf regimes (roman front-matter, F-1 appendix, …) still get a
    # deterministic printed→physical override; Phase-1 already calibrated them.
    if len(leaves) == 1:
        all_matches.update(bulk_offset_matches(leaves, offset, page_count=page_count))
    else:
        _anchor_segments(
            leaves=leaves,
            offset=offset,
            ctx=ctx,
            page_count=page_count,
            matches=all_matches,
            scan_floor=max(int(body_start_page), 1),
            body_pages=body_pages,
            searched=set() if searched is None else searched,
        )

    if not all_matches:
        return None

    logger.info(
        "[structure_anchoring] offset bulk anchoring: {} / {} leaves anchored",
        len(all_matches),
        len(leaves),
    )
    return all_matches


def _anchor_segments(
    *,
    leaves: list[tuple[tuple[str, ...], TitleNode]],
    offset: int,
    ctx: ToolContext,
    page_count: int,
    matches: dict[tuple[str, ...], TitleMatch],
    scan_floor: int,
    body_pages: list[int],
    searched: set[tuple[str, ...]],
) -> None:
    """Anchor leaves segment by segment, handling every breakpoint.

    Each pass either anchors all remaining leaves under ``offset`` or drops at
    least the first leaf after the breakpoint, so the loop always ends. Once the
    document's search time is spent, the leaves after the breakpoint stay
    unlocated.
    """
    while leaves:
        if _verify_offset_tail(
            leaves=leaves, offset=offset, ctx=ctx, page_count=page_count
        ):
            matches.update(bulk_offset_matches(leaves, offset, page_count=page_count))
            return

        bp = _bisect_offset_breakpoint(
            leaves=leaves, offset=offset, ctx=ctx, page_count=page_count
        )
        # bp == -1 → no leaf confirmed under this offset; do not invent a prefix.
        confirmed_leaves = leaves[: bp + 1] if bp >= 0 else []
        next_scan_floor = scan_floor
        if confirmed_leaves:
            matches.update(
                bulk_offset_matches(confirmed_leaves, offset, page_count=page_count)
            )
            last_confirmed_node = confirmed_leaves[-1][1]
            if last_confirmed_node.printed_page is not None:
                last_confirmed_page = last_confirmed_node.printed_page + offset
                if 1 <= last_confirmed_page <= page_count:
                    next_scan_floor = max(scan_floor, last_confirmed_page)

        remaining = leaves[bp + 1 :] if bp >= 0 else list(leaves)
        if not remaining:
            return

        first_remaining_path, first_remaining_node = remaining[0]
        recalibrated = _recalibrate_after_breakpoint(
            entry_path=first_remaining_path,
            entry_node=first_remaining_node,
            old_offset=offset,
            start_page=next_scan_floor,
            ctx=ctx,
            page_count=page_count,
            body_pages=body_pages,
            searched=searched,
        )
        leaves = remaining[1:]
        if recalibrated is None:
            if ctx.title_search.is_out_of_time():
                # No later entry gets a search either. Going on would check the
                # tail and bisect again for every one of them, past the budget.
                logger.warning(
                    "[structure_anchoring] title search time spent: {} leaves left "
                    "unlocated",
                    len(remaining),
                )
                return
            # This entry stays unlocated; the next entry gets its own search.
            scan_floor = next_scan_floor
            continue

        found_page, new_offset = recalibrated
        matches.update(
            bulk_offset_matches([remaining[0]], new_offset, page_count=page_count)
        )
        offset = new_offset
        scan_floor = max(next_scan_floor, found_page)


@dataclass
class SkeletonAnchor:
    offset: int | None
    offset_status: str
    match_overrides: dict[tuple[str, ...], TitleMatch]
    null_page_report: list[dict[str, Any]]
    bulk_count: int
    pruned_count: int = 0
    locate_method: str = "offset_only"
    source: str = ""
    # A tree located on request: every title without a page was searched in
    # one pass, so the ones still without a page are given up.
    every_title_searched: bool = False
    # A tree located on request: per title without a page, the searches that ended without one.
    failed_searches: dict[tuple[str, ...], int] = field(default_factory=dict)
    # Not stored. Titles with a printed page whose own search ended in this
    # anchoring, found or not; ``null_page_report`` tells it for the others.
    searched_titles: set[tuple[str, ...]] = field(default_factory=set)


def serialize_title_match(match: TitleMatch) -> dict[str, Any]:
    return {
        "page": match.page,
        "source": match.source,
        "matched_line": match.matched_line,
        "candidates": list(match.candidates),
        "evidence": dict(match.evidence or {}),
    }


def serialize_skeleton_anchor(anchor: SkeletonAnchor) -> dict[str, Any]:
    """Retain legacy keys unless a literal heading would create a false level."""
    overrides: dict[str, Any] = {}
    escaped = any(" / " in part for path in anchor.match_overrides for part in path)
    for path, match in (anchor.match_overrides or {}).items():
        key = join_document_path(path) if escaped else " / ".join(path)
        overrides[key] = serialize_title_match(match)
    return {
        **({"escaped_paths": True} if escaped else {}),
        "offset": anchor.offset,
        "offset_status": anchor.offset_status,
        "match_overrides": overrides,
        "null_page_report": list(anchor.null_page_report or []),
        "bulk_count": int(anchor.bulk_count or 0),
        "pruned_count": int(anchor.pruned_count or 0),
        "locate_method": anchor.locate_method,
        "source": anchor.source,
        **({"every_title_searched": True} if anchor.every_title_searched else {}),
        **(
            {
                "failed_searches": [
                    {"path": list(path), "count": count}
                    for path, count in anchor.failed_searches.items()
                ]
            }
            if anchor.failed_searches
            else {}
        ),
    }


def deserialize_title_match(data: dict[str, Any]) -> TitleMatch:
    return TitleMatch(
        page=int(data["page"]),
        source=str(data.get("source") or "bulk_offset"),  # type: ignore[arg-type]
        matched_line=str(data.get("matched_line") or ""),
        candidates=[int(p) for p in (data.get("candidates") or [])],
        evidence=dict(data.get("evidence") or {}),
    )


def serialize_title_node(node: TitleNode) -> dict[str, Any]:
    return {
        "title": node.title,
        "level": node.level,
        "printed_page": node.printed_page,
        "printed_label": node.printed_label,
        "page_kind": node.page_kind,
        "source_position": node.source_position,
        "occurrence_key": node.occurrence_key,
        "physical_page": node.physical_page,
        "children": [serialize_title_node(child) for child in node.children],
    }


def deserialize_title_node(data: dict[str, Any]) -> TitleNode:
    children_raw = data.get("children") or []
    children = [
        deserialize_title_node(child)
        for child in children_raw
        if isinstance(child, dict)
    ]
    printed_page = data.get("printed_page")
    return TitleNode(
        title=str(data.get("title") or ""),
        source_position=data.get("source_position"),
        occurrence_key=data.get("occurrence_key"),
        physical_page=data.get("physical_page"),
        level=int(data.get("level") or 1),
        printed_page=None if printed_page is None else int(printed_page),
        printed_label=data.get("printed_label")
        if isinstance(data.get("printed_label"), str)
        else None,
        page_kind=data.get("page_kind")
        if isinstance(data.get("page_kind"), str)
        else None,
        children=children,
    )


def deserialize_skeleton_anchor(data: dict[str, Any]) -> SkeletonAnchor:
    raw_overrides = data.get("match_overrides") or {}
    overrides: dict[tuple[str, ...], TitleMatch] = {}
    if isinstance(raw_overrides, dict):
        for key, value in raw_overrides.items():
            if not isinstance(value, dict):
                continue
            if isinstance(key, str) and data.get("escaped_paths"):
                path = tuple(split_escaped_document_path(key))
            elif isinstance(key, str):
                path = tuple(part.strip() for part in key.split(" / ") if part.strip())
            elif isinstance(key, (list, tuple)):
                path = tuple(str(part) for part in key)
            else:
                continue
            if path:
                overrides[path] = deserialize_title_match(value)
    return SkeletonAnchor(
        offset=data.get("offset") if data.get("offset") is None else int(data["offset"]),
        offset_status=str(data.get("offset_status") or "failed"),
        match_overrides=overrides,
        null_page_report=list(data.get("null_page_report") or []),
        bulk_count=int(data.get("bulk_count") or 0),
        pruned_count=int(data.get("pruned_count") or 0),
        locate_method=str(data.get("locate_method") or "offset_only"),
        source=str(data.get("source") or ""),
        every_title_searched=bool(data.get("every_title_searched")),
        failed_searches={
            tuple(item["path"]): int(item["count"]) for item in data.get("failed_searches") or []
        },
    )


def _iter_all_title_nodes(
    nodes: list[TitleNode],
    *,
    parent_titles: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], TitleNode]]:
    rows: list[tuple[tuple[str, ...], TitleNode]] = []
    for node in nodes:
        path = (*parent_titles, node.path_segment)
        rows.append((path, node))
        if node.children:
            rows.extend(_iter_all_title_nodes(node.children, parent_titles=path))
    return rows


def _filter_overrides_to_tree(
    nodes: list[TitleNode],
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> dict[tuple[str, ...], TitleMatch]:
    if not nodes:
        return {}
    surviving = {path for path, _node in _iter_all_title_nodes(nodes)}
    return {
        path: match
        for path, match in match_overrides.items()
        if path in surviving
    }


UNCONFIRMED_SECTION_TITLE = "未确认"


def _section_start(
    node: TitleNode,
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> int | None:
    """Start page of a top-level node: its own match, else its first leaf."""
    own = match_overrides.get((node.path_segment,))
    if own is not None:
        return int(own.page)
    return first_leaf_start_under(node, (), match_overrides)


def _estimate_unconfirmed_start(
    *,
    segment: list[TitleNode],
    preceding: list[TitleNode],
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> tuple[int, dict[str, Any]] | None:
    """Where the segment would start if the page offset had not changed.

    Takes the first entry in the segment with a printed page and adds the
    offset (physical − printed) of the last located entry before the segment.
    """
    first_printed = next(
        (
            (path, node)
            for path, node in _iter_all_title_nodes(segment)
            if node.printed_page is not None
        ),
        None,
    )
    if first_printed is None:
        return None
    last_located = next(
        (
            (path, node, match_overrides[path])
            for path, node in reversed(_iter_all_title_nodes(preceding))
            if node.printed_page is not None and path in match_overrides
        ),
        None,
    )
    if last_located is None:
        return None
    located_path, located_node, located_match = last_located
    offset = int(located_match.page) - int(located_node.printed_page or 0)
    printed_path, printed_node = first_printed
    start = int(printed_node.printed_page or 0) + offset
    return start, {
        "printed_title_path": list(printed_path),
        "printed_page": printed_node.printed_page,
        "offset_from_path": list(located_path),
        "offset": offset,
    }


def insert_unconfirmed_sections(
    *,
    toc_nodes: list[TitleNode],
    nodes: list[TitleNode],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    page_count: int,
) -> tuple[list[TitleNode], dict[tuple[str, ...], TitleMatch]]:
    """Hold each run of unlocated top-level TOC entries in an "unconfirmed" node.

    ``toc_nodes`` is the TOC tree before any prune; ``nodes`` is the final
    pruned tree. For every run of consecutive top-level TOC entries missing
    from ``nodes`` that follows a located chapter, insert one childless node
    at the run's position, starting where the run would start under the last
    located offset. The node is skipped when that start is not after the
    previous located chapter start and before the next one (or inside the
    document when no chapter follows), or when the start cannot be estimated.
    Deeper unlocated entries are left alone.
    """
    located_by_title = {node.path_segment: node for node in nodes}
    out_nodes = list(nodes)
    out_overrides = dict(match_overrides)
    inserted = 0
    end = 0
    while end < len(toc_nodes):
        begin = end
        if toc_nodes[begin].path_segment in located_by_title:
            end += 1
            continue
        while end < len(toc_nodes) and toc_nodes[end].path_segment not in located_by_title:
            end += 1
        if begin == 0:
            continue
        # Runs are maximal, so the entries just outside the run are located.
        previous = located_by_title[toc_nodes[begin - 1].path_segment]
        following = (
            located_by_title[toc_nodes[end].path_segment] if end < len(toc_nodes) else None
        )
        segment = toc_nodes[begin:end]
        previous_start = _section_start(previous, out_overrides)
        estimate = _estimate_unconfirmed_start(
            segment=segment,
            preceding=toc_nodes[:begin],
            match_overrides=out_overrides,
        )
        if previous_start is None or estimate is None:
            continue
        start, estimated_from = estimate
        if start <= previous_start or start > page_count:
            continue
        if following is not None:
            following_start = _section_start(following, out_overrides)
            if following_start is None or start >= following_start:
                continue

        inserted += 1
        title = (
            UNCONFIRMED_SECTION_TITLE
            if inserted == 1
            else f"{UNCONFIRMED_SECTION_TITLE} {inserted}"
        )
        out_nodes.insert(
            out_nodes.index(previous) + 1,
            TitleNode(title=title, level=segment[0].level, children=[]),
        )
        out_overrides[(title,)] = TitleMatch(
            page=start,
            source="unconfirmed",
            matched_line="",
            candidates=[start],
            evidence={
                "unconfirmed": True,
                "toc_titles": [node.title for node in segment],
                "estimated_from": estimated_from,
            },
        )
        logger.info(
            "[structure_anchoring] unconfirmed section {!r} at page {} holds "
            "{} unlocated top-level TOC entries",
            title,
            start,
            len(segment),
        )
    return out_nodes, out_overrides


def apply_null_page_locates_and_prune(
    *,
    nodes: list[TitleNode],
    toc_nodes: list[TitleNode],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    body_pages: list[int],
    page_count: int,
    ctx: ToolContext | None,
    structural_parent_paths: set[tuple[str, ...]],
) -> tuple[
    list[TitleNode],
    dict[tuple[str, ...], TitleMatch],
    list[dict[str, Any]],
    int,
    int,
]:
    """Shared Phase-2 tail: printed backfill → null-page ReAct → final prune
    → unconfirmed sections.

    Callers collect ``structural_parent_paths`` and run ``prune(..., keep_null=True)``
    before this helper, and pass the unpruned TOC tree as ``toc_nodes``. Returns
    ``pre_react_override_count`` so callers can freeze ``bulk_count`` after
    backfill and before ReAct hits are added.
    """
    working = nodes
    overrides = dict(match_overrides)
    backfilled = backfill_printed_offset_matches(
        nodes=working,
        matches=overrides,
        page_count=page_count,
    )
    if backfilled:
        overrides.update(backfilled)
        logger.info(
            "[structure_anchoring] printed-offset backfill: {} nodes",
            len(backfilled),
        )
    pre_react_override_count = len(overrides)

    overrides, null_page_report = locate_null_page_overrides(
        nodes=working,
        toc_nodes=toc_nodes,
        match_overrides=overrides,
        body_pages=body_pages,
        ctx=ctx,
        structural_parent_paths=structural_parent_paths,
    )

    working, failed_null_removed = prune_unanchored_toc_leaves(
        working,
        match_overrides=overrides,
        keep_null_page_nodes=False,
    )
    overrides = _filter_overrides_to_tree(working, overrides)
    working, overrides = insert_unconfirmed_sections(
        toc_nodes=toc_nodes,
        nodes=working,
        match_overrides=overrides,
        page_count=page_count,
    )
    return (
        working,
        overrides,
        null_page_report,
        failed_null_removed,
        pre_react_override_count,
    )


def anchor_hierarchy_from_offset(
    *,
    nodes: list[TitleNode],
    offset_hint: int | None,
    calibration_overrides: dict[tuple[str, ...], TitleMatch] | None = None,
    page_texts: dict[int, str],
    body_pages: list[int],
    page_count: int,
    ctx: ToolContext | None,
) -> tuple[list[TitleNode], SkeletonAnchor]:
    """Production prune → bulk → null-page ReAct → final prune.

    Phase-2 entry after ``calibrate_offset`` (Phase-1).
    """
    seed_overrides = dict(calibration_overrides or {})
    pruned_count = 0
    working = nodes
    body_start_page = min(body_pages) if body_pages else 1

    offset_matches: dict[tuple[str, ...], TitleMatch] | None = None
    if offset_hint is not None and ctx is not None and working:
        offset_matches = offset_guided_anchoring(
            nodes=working,
            offset=offset_hint,
            ctx=ctx,
            page_count=page_count,
            calibration_overrides=seed_overrides,
            body_pages=body_pages,
            body_start_page=body_start_page,
        )
    elif offset_hint is not None and working:
        working, pruned_count = prune_out_of_scope_nodes(
            working, offset=offset_hint, page_count=page_count
        )

    if offset_matches is not None:
        match_overrides = offset_matches
        locate_method = "offset_guided_bulk"
    else:
        match_overrides = seed_overrides
        locate_method = "offset_only"

    # Capture parent identity before prune so empty shells retain ``kind=parent``.
    structural_parent_paths = {
        path
        for path, node in _iter_all_title_nodes(working)
        if node.children
    }
    working, unanchored_removed = prune_unanchored_toc_leaves(
        working,
        match_overrides=match_overrides,
        keep_null_page_nodes=True,
    )
    pruned_count += unanchored_removed
    match_overrides = _filter_overrides_to_tree(working, match_overrides)

    (
        working,
        match_overrides,
        null_page_report,
        failed_null_removed,
        pre_react_override_count,
    ) = apply_null_page_locates_and_prune(
        nodes=working,
        toc_nodes=nodes,
        match_overrides=match_overrides,
        body_pages=body_pages,
        page_count=page_count,
        ctx=ctx,
        structural_parent_paths=structural_parent_paths,
    )
    pruned_count += failed_null_removed
    bulk_count = pre_react_override_count if offset_matches is not None else 0

    if offset_hint is None:
        offset_status = "failed" if ctx is not None else "skipped"
    else:
        offset_status = "ok"

    return working, SkeletonAnchor(
        offset=offset_hint,
        offset_status=offset_status,
        match_overrides=match_overrides,
        null_page_report=null_page_report,
        bulk_count=bulk_count,
        pruned_count=pruned_count,
        locate_method=locate_method,
    )
