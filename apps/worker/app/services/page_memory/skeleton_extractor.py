"""Build page-memory section skeletons from profile-time anatomy.

Section boundaries come from TOC anchoring persisted on anatomy
(``skeleton_anchor``). This module only resolves page ranges.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from unicodedata import normalize
from typing import Any

from app.services.document_agent.manifest import (
    PageAnatomyMap,
)
from app.services.document_agent.structure.hierarchy_locator import (
    ResolvedHierarchyRange,
    extract_toc_nodes,
    open_section_path,
    resolve_hierarchy_page_ranges,
    resolve_reading_order_page_ranges,
)
from app.services.document_agent.structure.anchoring_primitives import (
    deserialize_skeleton_anchor,
    deserialize_title_node,
    toc_range_end,
    toc_range_start,
)
from app.services.document_agent.structure.toc_on_request import ON_REQUEST_ANCHOR_SOURCE
from app.services.document_agent.structure.toc_anchoring import (
    evidenced_physical_span,
    pending_toc_body_scope,
    section_start_pages,
    select_global_toc_hierarchies,
    split_unnumbered_tocs,
)
from loguru import logger
from app.services.page_memory._utils import (
    is_document_prefix,
    is_fallback_root,
    is_toc_node,
)
from shared.services.chunks.path_segments import (
    append_document_path,
    join_document_path,
    split_escaped_document_path,
)

_TOC_NODE_TITLE = "TOC"


def _null_page_locate_bucket(
    null_page_report: list[dict[str, Any]],
    *,
    kind: str,
) -> dict[str, Any]:
    """Summarize leaf or parent null-page locate rows (M2: no mixed bucket)."""
    rows = [row for row in null_page_report if row.get("kind") == kind]
    return {
        "attempted": len(rows),
        "located": sum(1 for row in rows if row.get("page") is not None),
        "unresolved": sum(1 for row in rows if row.get("result") == "unresolved"),
        "visual_verify_calls": sum(
            int(row.get("visual_verify_calls") or 0) for row in rows
        ),
        "entries": rows,
    }


@dataclass(frozen=True)
class SectionSkeleton:
    section_path: str
    level: int
    start_page: int
    end_page: int
    title: str
    parent_path: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_section_skeletons(
    *,
    anatomy: PageAnatomyMap | Any | None,
    filename: str,
    page_texts: dict[int, str],
) -> list[SectionSkeleton]:
    """Convert PageAnatomyMap hierarchy evidence into section skeletons.

    Section page ranges are anchored purely from the TOC hierarchy (every
    level, every document). Calibration runs at PROFILE; this stage only
    resolves persisted ``skeleton_anchor``.
    """
    page_count = _page_count(anatomy)
    root_path = f"{filename}/Root"
    if page_count <= 0:
        return [_root_skeleton(root_path=root_path, filename=filename, page_count=0)]

    # Unnumbered TOCs never become the primary or a pending TOC; they only
    # get a TOC node in ``_toc_ownership_skeletons``.
    numbered_tocs, _ = split_unnumbered_tocs(
        list(getattr(anatomy, "toc_hierarchies", None) or [])
    )
    toc_hierarchies, pending_tocs, toc_selection = select_global_toc_hierarchies(
        hierarchies=numbered_tocs,
        filename=filename,
    )
    toc_nodes = extract_toc_nodes(toc_hierarchies)
    if not toc_nodes:
        return [
            _root_skeleton(
                root_path=root_path,
                filename=filename,
                page_count=page_count,
                reason="no_toc",
            )
        ]

    skeleton_anchor_raw = getattr(anatomy, "skeleton_anchor", None)
    skeleton_nodes_raw = getattr(anatomy, "skeleton_nodes", None)
    if not isinstance(skeleton_anchor_raw, dict) or not isinstance(
        skeleton_nodes_raw, list
    ):
        raise ValueError(
            "anatomy.skeleton_anchor/skeleton_nodes missing after TOC extract"
        )

    skeleton_anchor = deserialize_skeleton_anchor(skeleton_anchor_raw)
    resolve_nodes = [
        deserialize_title_node(node)
        for node in skeleton_nodes_raw
        if isinstance(node, dict)
    ]
    if skeleton_anchor.pruned_count and not resolve_nodes:
        return [
            _root_skeleton(
                root_path=root_path,
                filename=filename,
                page_count=page_count,
                reason="all_toc_nodes_out_of_scope",
            )
        ]

    toc_result = getattr(anatomy, "toc_result", None)
    start_pages = section_start_pages(
        getattr(toc_result, "toc_pages", None),
        page_count,
    )
    pending_records = list(getattr(anatomy, "pending_skeleton_anchors", None) or [])
    parallel_pending = _parallel_pending_tocs(
        pending_tocs=pending_tocs,
        pending_records=pending_records,
    )
    primary_page_count = page_count
    primary_start_pages = start_pages
    pending_starts = [
        start
        for toc, record in parallel_pending
        if (start := _parallel_forest_start_page(toc, record)) is not None
    ]
    if pending_starts:
        primary_page_count = min(pending_starts) - 1
        primary_start_pages = [
            page for page in start_pages if page <= primary_page_count
        ]

    match_overrides = skeleton_anchor.match_overrides
    null_page_report = skeleton_anchor.null_page_report
    if skeleton_anchor.locate_method == "offset_guided_bulk":
        locate_summary: dict[str, Any] = {
            "locate_method": "offset_guided_bulk",
            "offset": skeleton_anchor.offset,
            "bulk_count": skeleton_anchor.bulk_count,
            "pruned_out_of_scope": skeleton_anchor.pruned_count,
        }
    else:
        locate_summary = {
            "locate_method": "offset_only",
            "offset": skeleton_anchor.offset,
            "reason": "offset_guided_anchoring_skipped_or_empty",
            "pruned_out_of_scope": skeleton_anchor.pruned_count,
        }
    locate_summary["null_page_leaf_locate"] = _null_page_locate_bucket(
        null_page_report, kind="leaf"
    )
    locate_summary["null_page_parent_locate"] = _null_page_locate_bucket(
        null_page_report, kind="parent"
    )

    # A tree located on request has pages at any level, in any order.
    resolve_ranges = (
        resolve_reading_order_page_ranges
        if skeleton_anchor.source == ON_REQUEST_ANCHOR_SOURCE
        else resolve_hierarchy_page_ranges
    )
    ranges = resolve_ranges(
        resolve_nodes,
        page_count=primary_page_count,
        body_pages=primary_start_pages,
        match_overrides=match_overrides,
    )
    if not ranges:
        return [
            _root_skeleton(
                root_path=root_path,
                filename=filename,
                page_count=page_count,
                reason="unresolved_hierarchy",
            )
        ]

    skeletons = [
        _range_to_skeleton(
            item,
            filename=filename,
            page_count=page_count,
            locate_summary=locate_summary,
            toc_selection=toc_selection,
        )
        for item in ranges
    ]

    forests = [skeletons]
    if parallel_pending:
        secondary_skeletons = _resolve_pending_tocs(
            parallel_pending=parallel_pending,
            page_texts=page_texts,
            page_count=page_count,
            filename=filename,
            start_pages=start_pages,
        )
        forests.extend(secondary_skeletons)

    skeletons = _address_forests(
        forests, filename, by_node_key=skeleton_anchor.source == ON_REQUEST_ANCHOR_SOURCE
    )
    first_chapter_page: int = min(
        (skeleton.start_page for skeleton in skeletons),
        default=page_count + 1,
    )
    toc_nodes = _toc_ownership_skeletons(
        skeletons=skeletons,
        filename=filename,
        anatomy=anatomy,
    )
    skeletons.extend(toc_nodes)

    claimed_toc_pages: set[int] = {
        page
        for node in toc_nodes
        for page in range(node.start_page, node.end_page + 1)
    }
    prefix_pages: list[int] = [
        page
        for page in range(1, min(first_chapter_page, page_count + 1))
        if page not in claimed_toc_pages
    ]
    if prefix_pages:
        skeletons.insert(
            0,
            SectionSkeleton(
                section_path=join_document_path([filename]),
                level=0,
                start_page=prefix_pages[0],
                end_page=prefix_pages[-1],
                title="Root",
                parent_path=None,
                evidence={"source": "document_prefix"},
            ),
        )

    _log_unlocated_title_warnings(filename=filename, skeletons=skeletons)
    return skeletons


def sibling_labels(headings: list[tuple[str, int]], *, literal_titles: set[str] | None = None) -> list[str]:
    """Only repeated siblings need a page label. Reserve literal titles first."""
    counts = Counter(title for title, _ in headings)
    pages = Counter(headings)
    reserved = {normalize("NFKC", title) for title in counts}
    output: list[str] = []
    for title, page in headings:
        label = title
        if counts[title] > 1:
            ordinal = int(pages[title, page] > 1)
            while True:
                suffix = f"，第{ordinal}处" if ordinal else ""
                label = f"{title}（第{page}页{suffix}）"
                candidate = normalize("NFKC", label)
                if candidate not in reserved and (not literal_titles or candidate not in literal_titles):
                    break
                ordinal += 1
            reserved.add(normalize("NFKC", label))
        output.append(label)
    return output


# Each parallel outline has its own source positions, but their roots share
# one address space when published into a document.
_OutlineKey = tuple[int, tuple[str, ...]]


def _address_forests(
    forests: list[list[SectionSkeleton]], filename: str, *, by_node_key: bool = False
) -> list[SectionSkeleton]:
    """Give every skeleton its published section path.

    Repeated sibling titles are told apart by their start page. With
    ``by_node_key`` each node keeps its tree key instead, which does not
    depend on a page: a tree located on request publishes a section before
    its page is known, and that path must not change later.
    """
    headings: dict[_OutlineKey, tuple[str, int]] = {}
    siblings: dict[_OutlineKey | None, list[_OutlineKey]] = {}
    for index, forest in enumerate(forests):
        for item in forest:
            path = tuple(item.evidence["path_titles"])
            titles = item.evidence.get("original_titles", path)
            for depth, title in enumerate(titles, 1):
                key = (index, path[:depth])
                if key not in headings:
                    parent = (index, path[:depth - 1]) if depth > 1 else None
                    siblings.setdefault(parent, []).append(key)
                    headings[key] = (title, item.start_page)

    literals = {normalize("NFKC", title) for title, _ in headings.values()}
    labels: dict[_OutlineKey, str] = {}
    for group in siblings.values():
        if by_node_key:
            labels.update((key, key[1][-1]) for key in group)
            continue
        labels.update(zip(group, sibling_labels([headings[key] for key in group], literal_titles=literals), strict=True))

    def address(index: int, path: tuple[str, ...]) -> list[str]:
        return [labels[index, path[:depth]] for depth in range(1, len(path) + 1)]

    output: list[SectionSkeleton] = []
    for index, forest in enumerate(forests):
        for item in forest:
            evidence = dict(item.evidence)
            path = tuple(evidence["path_titles"])
            titles = evidence.pop("original_titles", path)
            parts = address(index, path)
            overrides = {part: title for part, title in zip(parts, titles, strict=True) if part != title}
            if overrides:
                evidence["section_title_overrides"] = overrides
            evidence["path_titles"] = parts
            output.append(replace(
                item,
                section_path=join_document_path([filename, *parts]),
                parent_path=join_document_path([filename, *parts[:-1]]) if len(parts) > 1 else filename,
                evidence=evidence,
            ))
    return output


def _range_to_skeleton(
    item: ResolvedHierarchyRange,
    *,
    filename: str,
    page_count: int,
    locate_summary: dict[str, Any],
    toc_selection: dict[str, Any],
) -> SectionSkeleton:
    start_page = _clamp_page(item.start_page, page_count)
    end_page = _clamp_page(item.end_page, page_count)
    # Keep original TOC titles (incl. numbering) in section_path / HIERARCHY.
    path_titles = [
        str(title).strip() for title in item.path_titles if str(title).strip()
    ]
    section_path = join_document_path([filename, *path_titles])
    parent_path = (
        join_document_path([filename, *path_titles[:-1]])
        if len(path_titles) > 1
        else filename
    )
    evidence = {
        **item.evidence,
        "resolver": "hierarchy_locator",
        "path_titles": path_titles,
        "page_locate_summary": locate_summary,
    }
    if toc_selection:
        evidence["toc_selection"] = toc_selection
    return SectionSkeleton(
        section_path=section_path,
        level=item.level,
        start_page=start_page,
        end_page=end_page,
        title=item.title,
        parent_path=parent_path,
        evidence=evidence,
    )


def _root_skeleton(
    *,
    root_path: str,
    filename: str,
    page_count: int,
    reason: str = "no_pages",
) -> SectionSkeleton:
    end_page = max(page_count, 1)
    return SectionSkeleton(
        section_path=root_path,
        level=1,
        start_page=1,
        end_page=end_page,
        title="Root",
        parent_path=filename,
        evidence={"source": "fallback_root", "reason": reason},
    )


def _page_count(anatomy: Any | None) -> int:
    return max(int(getattr(anatomy, "page_count", 0) or 0), 0)


def _parallel_pending_tocs(
    *,
    pending_tocs: list[dict[str, Any]],
    pending_records: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    records_by_range: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in pending_records:
        toc = record.get("toc")
        if isinstance(toc, dict):
            records_by_range[tuple(toc.get("toc_range") or [])] = record

    parallel_pending: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for pending_toc in pending_tocs:
        record = records_by_range.get(tuple(pending_toc.get("toc_range") or []))
        if record is None:
            continue
        relationship = record.get("relationship")
        # Its titles are in the primary tree already, it is a copy, or it has no place.
        if record.get("grafted") or relationship in {"unresolvable", "paired"}:
            continue
        if relationship != "parallel":
            raise ValueError("pending TOC relationship missing after PROFILE classify")
        parallel_pending.append((pending_toc, record))
    return parallel_pending


def _parallel_forest_start_page(
    pending_toc: dict[str, Any],
    record: dict[str, Any],
) -> int | None:
    anchor_raw = record.get("skeleton_anchor")
    if isinstance(anchor_raw, dict):
        span = evidenced_physical_span(
            deserialize_skeleton_anchor(anchor_raw).match_overrides
        )
        if span is not None:
            return span[0]
    return toc_range_start(pending_toc)


def _resolve_pending_tocs(
    *,
    parallel_pending: list[tuple[dict[str, Any], dict[str, Any]]],
    page_texts: dict[int, str],
    page_count: int,
    filename: str,
    start_pages: list[int],
) -> list[list[SectionSkeleton]]:
    """Resolve parallel pending TOCs as secondary forests."""
    if not parallel_pending:
        return []

    parallel_tocs = [toc for toc, _record in parallel_pending]
    all_secondary_skeletons: list[list[SectionSkeleton]] = []

    for i, (pending_toc, record) in enumerate(parallel_pending):
        toc_range = pending_toc.get("toc_range")
        relationship = record.get("relationship")
        resolve_nodes_raw = record.get("nodes") or []
        resolve_nodes = [
            deserialize_title_node(node)
            for node in resolve_nodes_raw
            if isinstance(node, dict)
        ]
        skeleton_anchor_raw = record.get("skeleton_anchor")
        if not isinstance(skeleton_anchor_raw, dict) or not resolve_nodes:
            raise ValueError(
                "pending TOC skeleton_anchor/nodes missing after PROFILE classify"
            )
        skeleton_anchor = deserialize_skeleton_anchor(skeleton_anchor_raw)
        offset = skeleton_anchor.offset
        if offset is None:
            raise ValueError("pending TOC offset missing after PROFILE classify")

        _, toc_start_pages = pending_toc_body_scope(
            pending_tocs=parallel_tocs,
            index=i,
            page_count=page_count,
            body_pages=start_pages,
        )
        next_starts = [
            start
            for next_toc, next_record in parallel_pending[i + 1 :]
            if (start := _parallel_forest_start_page(next_toc, next_record)) is not None
        ]
        toc_scope_end = (min(next_starts) - 1) if next_starts else page_count
        toc_start_pages = [page for page in toc_start_pages if page <= toc_scope_end]
        match_overrides = skeleton_anchor.match_overrides
        null_page_report = skeleton_anchor.null_page_report
        locate_summary: dict[str, Any] = {
            "locate_method": skeleton_anchor.locate_method,
            "offset": skeleton_anchor.offset,
            "bulk_count": skeleton_anchor.bulk_count,
            "pruned_out_of_scope": skeleton_anchor.pruned_count,
            "toc_relationship": relationship,
        }
        locate_summary["null_page_leaf_locate"] = _null_page_locate_bucket(
            null_page_report, kind="leaf"
        )
        locate_summary["null_page_parent_locate"] = _null_page_locate_bucket(
            null_page_report, kind="parent"
        )

        ranges = resolve_hierarchy_page_ranges(
            resolve_nodes,
            page_count=toc_scope_end,
            body_pages=toc_start_pages,
            match_overrides=match_overrides,
        )

        toc_selection_info: dict[str, Any] = {
            "toc_range": toc_range,
            "offset": offset,
            "relationship": relationship,
        }
        forest: list[SectionSkeleton] = []
        for item in ranges:
            skeleton = _range_to_skeleton(
                item,
                filename=filename,
                page_count=toc_scope_end,
                locate_summary=locate_summary,
                toc_selection=toc_selection_info,
            )
            forest.append(skeleton)
        all_secondary_skeletons.append(forest)

        logger.info(
            "[page_memory.skeleton] pending TOC toc_range={}: "
            "relationship={} offset={} skeletons={}",
            toc_range,
            relationship,
            offset,
            len(ranges),
        )

    return all_secondary_skeletons


def _clamp_page(page: int, page_count: int) -> int:
    return min(max(page, 1), max(page_count, 1))


def _paired_host_range(
    hierarchy: dict[str, Any],
    records_by_range: dict[tuple[Any, ...], dict[str, Any]],
) -> list[int] | None:
    record = records_by_range.get(tuple(hierarchy.get("toc_range") or []))
    raw = None
    if isinstance(record, dict) and record.get("relationship") == "paired":
        raw = record.get("paired_with_range")
    if raw is None:
        raw = hierarchy.get("paired_with_range")
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    try:
        return [int(raw[0]), int(raw[-1])]
    except (TypeError, ValueError):
        return None


def _toc_ownership_skeletons(
    *,
    skeletons: list[SectionSkeleton],
    filename: str,
    anatomy: Any,
) -> list[SectionSkeleton]:
    """Claim each TOC's pages as its own ``TOC`` node under its covering parent.

    Numbered and unnumbered TOCs alike get one node each; a paired copy's pages
    join the node of the TOC it copies. One node under a parent is ``TOC``;
    several distinct TOCs under one parent are each ``TOC p.<first page>``.
    """
    toc_pages = sorted(
        {
            int(page)
            for page in (
                getattr(getattr(anatomy, "toc_result", None), "toc_pages", None) or []
            )
        }
    )
    if not toc_pages:
        return []

    coverage = _coverage_from_chapter_skeletons(skeletons, filename=filename)
    pending_records = list(getattr(anatomy, "pending_skeleton_anchors", None) or [])
    records_by_range: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in pending_records:
        toc = record.get("toc")
        if isinstance(toc, dict):
            records_by_range[tuple(toc.get("toc_range") or [])] = record

    hierarchies = list(getattr(anatomy, "toc_hierarchies", None) or [])
    # One entry per owning TOC, keyed by its (start, end) TOC range.
    parent_by_owner: dict[tuple[int, int], str] = {}
    pages_by_owner: dict[tuple[int, int], set[int]] = {}

    def _parent_path_for_span(start: int, end: int) -> str:
        covering = open_section_path(coverage, start=start, end=end)
        return join_document_path([filename, *covering]) if covering else filename

    for hierarchy in hierarchies:
        start = toc_range_start(hierarchy)
        end = toc_range_end(hierarchy)
        if start is None or end is None:
            continue
        if _paired_host_range(hierarchy, records_by_range) is not None:
            continue
        pages = [page for page in toc_pages if start <= page <= end]
        if not pages:
            continue
        parent_by_owner[(start, end)] = _parent_path_for_span(pages[0], pages[-1])
        pages_by_owner.setdefault((start, end), set()).update(pages)

    for hierarchy in hierarchies:
        start = toc_range_start(hierarchy)
        end = toc_range_end(hierarchy)
        if start is None or end is None:
            continue
        host_range = _paired_host_range(hierarchy, records_by_range)
        if host_range is None:
            continue
        pages = [page for page in toc_pages if start <= page <= end]
        if not pages:
            continue
        host_key = (host_range[0], host_range[-1])
        if host_key not in parent_by_owner:
            parent_by_owner[host_key] = _parent_path_for_span(*host_key)
        pages_by_owner.setdefault(host_key, set()).update(pages)

    nodes_per_parent = Counter(parent_by_owner.values())
    by_path = {item.section_path: item for item in skeletons}
    nodes: list[SectionSkeleton] = []
    for owner, pages in pages_by_owner.items():
        ordered = sorted(pages)
        parent_path = parent_by_owner[owner]
        parent = by_path.get(parent_path)
        title = (
            _TOC_NODE_TITLE
            if nodes_per_parent[parent_path] == 1
            else f"{_TOC_NODE_TITLE} p.{ordered[0]}"
        )
        section_path = (
            append_document_path(parent_path, title)
            if parent_path != filename
            else join_document_path([filename, title])
        )
        nodes.append(
            SectionSkeleton(
                section_path=section_path,
                level=(parent.level + 1) if parent is not None else 1,
                start_page=ordered[0],
                end_page=ordered[-1],
                title=title,
                parent_path=parent_path,
                evidence={"source": "toc_node"},
            )
        )
    return nodes


def _coverage_from_chapter_skeletons(
    skeletons: list[SectionSkeleton],
    *,
    filename: str,
) -> dict[tuple[str, ...], tuple[int, int]]:
    coverage: dict[tuple[str, ...], tuple[int, int]] = {}
    for skeleton in skeletons:
        if (
            is_toc_node(skeleton)
            or is_document_prefix(skeleton)
            or is_fallback_root(skeleton)
        ):
            continue
        titles = _path_titles_for_coverage(skeleton, filename=filename)
        if not titles:
            continue
        for depth in range(1, len(titles) + 1):
            path = titles[:depth]
            span = coverage.get(path)
            if span is None:
                coverage[path] = (skeleton.start_page, skeleton.end_page)
            else:
                coverage[path] = (
                    min(span[0], skeleton.start_page),
                    max(span[1], skeleton.end_page),
                )
    return coverage


def _path_titles_for_coverage(
    skeleton: SectionSkeleton,
    *,
    filename: str,
) -> tuple[str, ...]:
    raw = (skeleton.evidence or {}).get("path_titles")
    if isinstance(raw, list) and raw:
        return tuple(str(title).strip() for title in raw if str(title).strip())
    parts = split_escaped_document_path(skeleton.section_path)
    if parts and parts[0] == filename:
        return tuple(parts[1:])
    return tuple(parts[1:] if len(parts) > 1 else ())


def _log_unlocated_title_warnings(
    *,
    filename: str,
    skeletons: list[SectionSkeleton],
) -> None:
    for skeleton in skeletons:
        for warning in skeleton.evidence.get("warnings", []) or []:
            logger.warning(
                "[page_memory.skeleton] title unlocated filename={} title={!r} "
                "assigned_range={} parent_scope={} path_titles={}",
                filename,
                warning.get("title"),
                warning.get("assigned_range"),
                warning.get("parent_scope"),
                warning.get("path_titles"),
            )


def collapse_single_child_chains(
    skeletons: list[SectionSkeleton],
) -> list[SectionSkeleton]:
    """Collapse single-child chains in a flat skeleton list.

    Rebuilds the parent/child tree from ``parent_path`` references, then
    bottom-up merges any parent whose only child is itself a parent (has its
    own children).  Titles concatenate as ``"{parent.title} {child.title}"``,
    the parent keeps its own ``section_path`` and page range, and grandchildren
    are promoted one level and re-parented.

    Returns a sorted flat skeleton list.
    """
    from app.services.page_memory._utils import sort_skeletons

    if not skeletons:
        return []

    # Build child lookup: parent_path → list of children skeletons
    by_path: dict[str, SectionSkeleton] = {s.section_path: s for s in skeletons}
    children_of: dict[str, list[str]] = {}
    roots: list[str] = []

    for s in skeletons:
        pp = s.parent_path
        if pp is None or pp not in by_path:
            roots.append(s.section_path)
        else:
            children_of.setdefault(pp, []).append(s.section_path)

    # Bottom-up collapse via post-order traversal
    result: list[SectionSkeleton] = []

    def _collapse_node(path: str) -> None:
        node = by_path[path]
        child_paths = children_of.get(path, [])

        # Recurse into children first (bottom-up)
        for cp in list(child_paths):
            _collapse_node(cp)

        # Re-read children after recursive collapse may have mutated by_path
        child_paths = children_of.get(path, [])

        if (
            len(child_paths) == 1
            and not node.evidence.get("section_title_overrides")
            and not is_document_prefix(node)
            and not is_toc_node(by_path[child_paths[0]])
        ):
            only_child_path = child_paths[0]
            only_child = by_path[only_child_path]
            grandchild_paths = children_of.get(only_child_path, [])

            # Merge: parent absorbs its only child
            collapsed_from = list(node.evidence.get("collapsed_from", []))
            collapsed_from.append(only_child_path)
            collapsed_from.extend(only_child.evidence.get("collapsed_from", []))

            merged_title = f"{node.title} {only_child.title}"
            merged_evidence = dict(node.evidence)
            merged_evidence["collapsed_from"] = collapsed_from

            merged = SectionSkeleton(
                section_path=node.section_path,
                level=node.level,
                start_page=node.start_page,
                end_page=node.end_page,
                title=merged_title,
                parent_path=node.parent_path,
                evidence=merged_evidence,
            )
            by_path[path] = merged

            # Promote grandchildren under the merged node
            new_children: list[str] = []
            for gc_path in grandchild_paths:
                gc = by_path[gc_path]
                label: str = (
                    split_escaped_document_path(gc_path)[-1]
                    if gc.evidence.get("section_title_overrides") else gc.title
                )
                new_path = append_document_path(node.section_path, label)
                promoted = SectionSkeleton(
                    section_path=new_path,
                    level=gc.level - 1,
                    start_page=gc.start_page,
                    end_page=gc.end_page,
                    title=gc.title,
                    parent_path=node.section_path,
                    evidence=dict(gc.evidence),
                )
                by_path[new_path] = promoted
                new_children.append(new_path)
                # Transfer grandchild's children to the new path
                if gc_path in children_of:
                    children_of[new_path] = children_of.pop(gc_path)
                    # Update parent_path of great-grandchildren
                    for ggc_path in children_of.get(new_path, []):
                        ggc = by_path[ggc_path]
                        by_path[ggc_path] = SectionSkeleton(
                            section_path=ggc.section_path,
                            level=ggc.level,
                            start_page=ggc.start_page,
                            end_page=ggc.end_page,
                            title=ggc.title,
                            parent_path=new_path,
                            evidence=dict(ggc.evidence),
                        )
                # Remove old gc entry
                by_path.pop(gc_path, None)

            children_of[path] = new_children
            # Remove the absorbed child
            children_of.pop(only_child_path, None)
            by_path.pop(only_child_path, None)

    for root_path in roots:
        _collapse_node(root_path)

    # Flatten all remaining nodes
    def _collect(path: str) -> None:
        if path in by_path:
            result.append(by_path[path])
        for cp in children_of.get(path, []):
            _collect(cp)

    for root_path in roots:
        _collect(root_path)

    return sort_skeletons(result)
