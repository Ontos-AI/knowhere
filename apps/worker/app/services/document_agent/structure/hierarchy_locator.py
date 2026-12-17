"""Locate hierarchy titles on PDF pages and resolve page ranges.

Deterministic range assembly from PROFILE ``match_overrides``. Leaf starts
come only from those overrides. Every null-page node is located upstream by
one parent-first whole-line ReAct + VLM path. They are then resolved here,
including parent self-only spans for interstitial pages. Parents without an
override may still inherit start from the earliest located descendant leaf.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from app.services.document_parser.structure.body_boundary import normalize_heading_label

TitleMatchSource = Literal[
    "anchored",
    "bulk_offset",
    "inspect_vlm",
    "inferred_descendant",
    "pdf_outline",
    "react_line_grep_vlm",
    "slide_structure",
    "unconfirmed",
]


_ROMAN_MAP = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def classify_page_number_kind(label: Any) -> str:
    text = str(label or "").strip()
    if not text:
        return "other"
    if re.fullmatch(r"\d+", text):
        return "decimal"
    if re.fullmatch(r"[ivxlcdm]+", text, flags=re.IGNORECASE):
        return "roman"
    if re.fullmatch(r"[A-Za-z]+-\d+", text):
        return "prefixed"
    return "other"


def normalize_page_kind(kind: str) -> str:
    text = (kind or "other").strip().lower()
    if text in {"arabic", "arabic_digits", "decimal"}:
        return "decimal"
    if text == "roman":
        return "roman"
    if text in {"prefixed", "folio"}:
        return "prefixed"
    return text or "other"


def parse_printed_page(label: Any, *, kind: str) -> int | None:
    text = str(label or "").strip()
    if not text:
        return None
    kind_l = normalize_page_kind(kind)
    if kind_l == "decimal":
        return int(text) if text.isdigit() else None
    if kind_l == "roman":
        return _roman_to_int(text)
    if kind_l == "prefixed":
        match = re.fullmatch(r"[A-Za-z]+-(\d+)", text)
        return int(match.group(1)) if match else None
    if text.isdigit():
        return int(text)
    if re.fullmatch(r"[ivxlcdm]+", text, flags=re.IGNORECASE):
        return _roman_to_int(text)
    match = re.fullmatch(r"[A-Za-z]+-(\d+)", text)
    return int(match.group(1)) if match else None


def _roman_to_int(text: str) -> int | None:
    raw = text.strip().lower()
    if not raw or not re.fullmatch(r"[ivxlcdm]+", raw):
        return None
    total = 0
    prev = 0
    for ch in reversed(raw):
        value = _ROMAN_MAP.get(ch)
        if value is None:
            return None
        if value < prev:
            total -= value
        else:
            total += value
            prev = value
    return total if total > 0 else None


@dataclass(frozen=True)
class PageRange:
    start: int
    end: int

    def pages(self) -> list[int]:
        if self.end < self.start:
            return []
        return list(range(self.start, self.end + 1))


@dataclass(frozen=True)
class TitleNode:
    title: str
    level: int
    printed_page: int | None = None
    printed_label: str | None = None
    page_kind: str | None = None
    children: list["TitleNode"] = field(default_factory=list)
    physical_page: int | None = None
    source_position: int | None = None
    occurrence_key: str | None = None
    unresolved_parent: bool = False

    @property
    def path_segment(self) -> str:
        """An anchor key, independent of matching text and calibrated page."""
        return self.occurrence_key or self.title


@dataclass(frozen=True)
class TitleMatch:
    page: int
    source: TitleMatchSource
    matched_line: str
    candidates: list[int]
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedHierarchyRange:
    title: str
    level: int
    start_page: int
    end_page: int
    path_titles: tuple[str, ...]
    match: TitleMatch | None
    evidence: dict[str, Any] = field(default_factory=dict)


def first_leaf_start_under(
    node: TitleNode,
    parent_titles: tuple[str, ...],
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> int | None:
    """Min start page among structural leaves; rehome attachments do not bound scope."""
    min_page: int | None = None
    for leaf_path, _leaf in iter_leaf_title_nodes([node], parent_titles=parent_titles):
        match = match_overrides.get(leaf_path)
        if match is None or _is_rehome_match(match):
            continue
        if min_page is None or match.page < min_page:
            min_page = match.page
    return min_page


def resolve_hierarchy_page_ranges(
    nodes: list[TitleNode],
    *,
    page_count: int,
    body_pages: list[int] | None = None,
    match_overrides: dict[tuple[str, ...], TitleMatch] | None = None,
) -> list[ResolvedHierarchyRange]:
    """Resolve hierarchy nodes into closed page ranges.

    Emits leaf ranges and parent self-only spans when a parent start is strictly
    before its first located descendant leaf. Ranges are closed-closed.
    Leaf starts come only from ``match_overrides`` (PROFILE anchoring).
    """
    if page_count <= 0 or not nodes:
        return []

    pages = sorted(set(body_pages or list(range(1, page_count + 1))))
    pages = [page for page in pages if 1 <= page <= page_count]
    if not pages:
        return []

    allowed_pages = set(pages)
    scope = PageRange(start=pages[0], end=pages[-1])
    resolved: list[ResolvedHierarchyRange] = []
    _resolve_siblings(
        nodes,
        parent_scope=scope,
        allowed_pages=allowed_pages,
        parent_titles=(),
        match_overrides=match_overrides or {},
        resolved=resolved,
    )
    rehome_ranges = _attach_rehome_ranges(
        nodes,
        match_overrides=match_overrides or {},
        structural_ranges=resolved,
    )
    return _ranges_in_tree_order(nodes, [*resolved, *rehome_ranges])


def coverage_by_path(
    ranges: list[ResolvedHierarchyRange],
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Aggregate resolved ranges into one closed span per ancestor path.

    ``resolve_hierarchy_page_ranges`` emits leaves (plus parent self-only
    spans), so an ancestor's span is the union of its descendants' ranges.
    """
    coverage: dict[tuple[str, ...], tuple[int, int]] = {}
    for item in ranges:
        for depth in range(1, len(item.path_titles) + 1):
            path = item.path_titles[:depth]
            span = coverage.get(path)
            if span is None:
                coverage[path] = (item.start_page, item.end_page)
            else:
                coverage[path] = (
                    min(span[0], item.start_page),
                    max(span[1], item.end_page),
                )
    return coverage


def open_section_path(
    coverage: dict[tuple[str, ...], tuple[int, int]],
    *,
    start: int,
    end: int,
) -> tuple[str, ...] | None:
    """Innermost section still open on ``start`` whose span covers ``[start, end]``.

    Adjacent sections share their boundary page, so a page can be covered by a
    section ending there and one starting there. The section that starts
    latest is the one open on that page; among those, the deepest wins.
    """
    found: tuple[str, ...] | None = None
    found_start = 0
    for path, span in coverage.items():
        if not (span[0] <= start and end <= span[1]):
            continue
        if (
            found is None
            or span[0] > found_start
            or (span[0] == found_start and len(path) > len(found))
        ):
            found = path
            found_start = span[0]
    return found


def extract_toc_nodes(toc_hierarchies: list[dict[str, Any]] | None) -> list[TitleNode]:
    """Build a title tree from supported TOC hierarchy payloads."""
    flat_entries: list[dict[str, Any]] = []
    for hierarchy in toc_hierarchies or []:
        entries = _extract_flat_entries(hierarchy.get("toc_with_level"))
        if not entries and hierarchy.get("toc_tree"):
            entries = _flatten_tree_entries(hierarchy["toc_tree"])
        flat_entries.extend(entries)
    return _entries_to_tree(flat_entries)


def _resolve_siblings(
    nodes: list[TitleNode],
    *,
    parent_scope: PageRange,
    allowed_pages: set[int],
    parent_titles: tuple[str, ...],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    resolved: list[ResolvedHierarchyRange],
) -> None:
    boundary_nodes = [
        node
        for node in nodes
        if not _is_rehome_leaf(
            node,
            (*parent_titles, node.path_segment),
            match_overrides,
        )
    ]
    located: list[tuple[TitleNode, int, TitleMatch | None]] = []
    lower_bound = parent_scope.start

    for index, node in enumerate(boundary_nodes):
        path_titles = (*parent_titles, node.path_segment)
        pages = _allowed_pages_between(lower_bound, parent_scope.end, allowed_pages)
        match = _locate_match_for_node(
            node,
            path_titles=path_titles,
            scope_pages=pages,
            match_overrides=match_overrides,
        )
        if match is None:
            start_page = lower_bound
        else:
            start_page = max(parent_scope.start, min(match.page, parent_scope.end))
        located.append((node, start_page, match))
        if match is not None:
            lower_bound = start_page
        elif index + 1 < len(boundary_nodes):
            next_match = _find_next_located_sibling(
                nodes=boundary_nodes,
                start_index=index + 1,
                lower_bound=lower_bound,
                parent_end=parent_scope.end,
                allowed_pages=allowed_pages,
                match_overrides=match_overrides,
                parent_titles=parent_titles,
            )
            if next_match is not None:
                lower_bound = next_match.page

    for index, (node, start_page, match) in enumerate(located):
        next_start = _next_located_start(located, index + 1)
        end_page = next_start if next_start is not None else parent_scope.end
        # A rejected parent is a hard ownership boundary, unlike the normal
        # shared transition page between two verified headings.
        if index + 1 < len(located) and located[index + 1][0].unresolved_parent:
            end_page = located[index + 1][1] - 1
        if node.unresolved_parent and next_start is not None and next_start > start_page:
            end_page = next_start - 1
        if end_page < start_page:
            end_page = start_page

        path_titles = (*parent_titles, node.path_segment)
        evidence = _range_evidence(match)
        if match is None:
            evidence.update(
                _unlocated_warning_evidence(
                    title=node.title,
                    path_titles=path_titles,
                    start_page=start_page,
                    end_page=end_page,
                    parent_scope=parent_scope,
                )
            )

        if node.children:
            first_child_start = first_leaf_start_under(
                node, parent_titles, match_overrides
            )
            if (
                match is not None
                and first_child_start is not None
                and start_page < first_child_start
            ):
                resolved.append(
                    ResolvedHierarchyRange(
                        title=node.title,
                        level=node.level,
                        start_page=start_page,
                        end_page=first_child_start,
                        path_titles=path_titles,
                        match=match,
                        evidence={**evidence, "skeleton_kind": "parent_self_only"},
                    )
                )
            _resolve_siblings(
                node.children,
                parent_scope=PageRange(start_page, end_page),
                allowed_pages=allowed_pages,
                parent_titles=path_titles,
                match_overrides=match_overrides,
                resolved=resolved,
            )
            continue

        resolved.append(
            ResolvedHierarchyRange(
                title=node.title,
                level=node.level,
                start_page=start_page,
                end_page=end_page,
                path_titles=path_titles,
                match=match,
                evidence=evidence,
            )
        )


def _is_rehome_match(match: TitleMatch | None) -> bool:
    if match is None:
        return False
    return bool((match.evidence or {}).get("toc_rehome"))


def _is_rehome_leaf(
    node: TitleNode,
    path_titles: tuple[str, ...],
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> bool:
    return not node.children and _is_rehome_match(match_overrides.get(path_titles))


def _rehome_host_range(
    *,
    structural_ranges: list[ResolvedHierarchyRange],
    physical_page: int,
) -> ResolvedHierarchyRange:
    candidates = [
        item
        for item in structural_ranges
        if item.start_page <= physical_page <= item.end_page
    ]
    if not candidates:
        raise ValueError(
            "rehome leaf has no resolved host scope "
            f"page={physical_page}"
        )
    latest_start = max(item.start_page for item in candidates)
    return next(
        item
        for item in reversed(candidates)
        if item.start_page == latest_start
    )


def _attach_rehome_ranges(
    nodes: list[TitleNode],
    *,
    match_overrides: dict[tuple[str, ...], TitleMatch],
    structural_ranges: list[ResolvedHierarchyRange],
    parent_titles: tuple[str, ...] = (),
) -> list[ResolvedHierarchyRange]:
    attached: list[ResolvedHierarchyRange] = []
    for node in nodes:
        path_titles = (*parent_titles, node.path_segment)
        if _is_rehome_leaf(node, path_titles, match_overrides):
            match = match_overrides.get(path_titles)
            if match is None:
                raise ValueError(f"rehome leaf override missing path={path_titles!r}")
            host_range = _rehome_host_range(
                structural_ranges=structural_ranges,
                physical_page=match.page,
            )
            attached.append(
                ResolvedHierarchyRange(
                    title=node.title,
                    level=node.level,
                    start_page=host_range.start_page,
                    end_page=host_range.end_page,
                    path_titles=path_titles,
                    match=match,
                    evidence={
                        **_range_evidence(match),
                        "status": "rehome_attached",
                        "skeleton_kind": "rehome_attachment",
                        "scope_host_path": list(host_range.path_titles),
                    },
                )
            )
            continue
        if node.children:
            attached.extend(
                _attach_rehome_ranges(
                    node.children,
                    match_overrides=match_overrides,
                    structural_ranges=structural_ranges,
                    parent_titles=path_titles,
                )
            )
    return attached


def _ranges_in_tree_order(
    nodes: list[TitleNode],
    ranges: list[ResolvedHierarchyRange],
) -> list[ResolvedHierarchyRange]:
    by_path = dict(iter_title_nodes(nodes))
    order = {path: index for index, path in enumerate(by_path)}
    for item in ranges:
        titles = [by_path[item.path_titles[:depth]].title
                  for depth in range(1, len(item.path_titles) + 1)]
        if tuple(titles) != item.path_titles:
            item.evidence["original_titles"] = titles
    return sorted(ranges, key=lambda item: order[item.path_titles])


def iter_title_nodes(
    nodes: list[TitleNode],
    *,
    parent_titles: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], TitleNode]]:
    items: list[tuple[tuple[str, ...], TitleNode]] = []
    for node in nodes:
        path_titles = (*parent_titles, node.path_segment)
        items.append((path_titles, node))
        items.extend(iter_title_nodes(node.children, parent_titles=path_titles))
    return items


def _locate_match_for_node(
    node: TitleNode,
    *,
    path_titles: tuple[str, ...],
    scope_pages: list[int],
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> TitleMatch | None:
    match = _match_override(path_titles, match_overrides, scope_pages)
    if match is not None:
        return match
    if node.children:
        # Parent active locate is upstream (null_page_react / backfill).
        return _infer_start_from_descendant_overrides(
            node, parent_titles=path_titles[:-1], match_overrides=match_overrides,
            scope_pages=scope_pages,
        )
    return None


def _find_next_located_sibling(
    *,
    nodes: list[TitleNode],
    start_index: int,
    lower_bound: int,
    parent_end: int,
    allowed_pages: set[int],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    parent_titles: tuple[str, ...],
) -> TitleMatch | None:
    pages = _allowed_pages_between(lower_bound, parent_end, allowed_pages)
    for sibling in nodes[start_index:]:
        path_titles = (*parent_titles, sibling.path_segment)
        match = _locate_match_for_node(
            sibling,
            path_titles=path_titles,
            scope_pages=pages,
            match_overrides=match_overrides,
        )
        if match is not None:
            return match
    return None


def _infer_start_from_descendant_overrides(
    node: TitleNode,
    parent_titles: tuple[str, ...],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    scope_pages: list[int],
) -> TitleMatch | None:
    """Final fallback: parent start = earliest located descendant leaf page."""
    if not node.children or not match_overrides:
        return None
    leaves = iter_leaf_title_nodes([node], parent_titles=parent_titles)
    min_page: int | None = None
    min_match: TitleMatch | None = None
    for leaf_path, _leaf_node in leaves:
        m = match_overrides.get(leaf_path)
        if m is None or _is_rehome_match(m):
            continue
        if m.page not in scope_pages:
            continue
        if min_page is None or m.page < min_page:
            min_page = m.page
            min_match = m
    if min_match is None:
        return None
    return TitleMatch(
        page=min_match.page,
        source="inferred_descendant",
        matched_line="",
        candidates=[min_match.page],
        evidence={
            "inferred_from": "descendant_leaf_override",
            "leaf_source": min_match.source,
            "status": "degraded",
        },
    )


def _match_override(
    path_titles: tuple[str, ...],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    scope_pages: list[int],
) -> TitleMatch | None:
    match = match_overrides.get(path_titles)
    if match is None or match.page not in scope_pages:
        return None
    return match


def iter_leaf_title_nodes(
    nodes: list[TitleNode],
    *,
    parent_titles: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], TitleNode]]:
    leaves: list[tuple[tuple[str, ...], TitleNode]] = []
    for node in nodes:
        path_titles = (*parent_titles, node.path_segment)
        if node.children:
            leaves.extend(iter_leaf_title_nodes(node.children, parent_titles=path_titles))
        else:
            leaves.append((path_titles, node))
    return leaves


def _next_located_start(
    located: list[tuple[TitleNode, int, TitleMatch | None]],
    start_index: int,
) -> int | None:
    for _node, start_page, match in located[start_index:]:
        if match is not None:
            return start_page
    return None


def _range_evidence(match: TitleMatch | None) -> dict[str, Any]:
    if match is None:
        return {"source": "unlocated", "candidates": []}
    return {
        "source": match.source,
        "matched_line": match.matched_line,
        "candidates": match.candidates,
        **match.evidence,
    }


def _unlocated_warning_evidence(
    *,
    title: str,
    path_titles: tuple[str, ...],
    start_page: int,
    end_page: int,
    parent_scope: PageRange,
) -> dict[str, Any]:
    warning = {
        "code": "section_title_unlocated",
        "title": title,
        "path_titles": list(path_titles),
        "assigned_range": [start_page, end_page],
        "parent_scope": [parent_scope.start, parent_scope.end],
        "message": (
            "Section title was not found on any allowed body page; assigned range "
            "from neighboring hierarchy boundaries."
        ),
    }
    return {
        "status": "inherited_unlocated",
        "warning": warning,
        "warnings": [warning],
    }


def _allowed_pages_between(start: int, end: int, allowed_pages: set[int]) -> list[int]:
    if end < start:
        return []
    return [page for page in range(start, end + 1) if page in allowed_pages]


def _extract_flat_entries(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [
            entry
            for entry in payload
            if isinstance(entry, dict) and entry.get("heading")
        ]
    if not isinstance(payload, str):
        return []
    return _parse_markdown_toc_entries(payload)


def _parse_markdown_toc_entries(markdown: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    headers: list[str] | None = None
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells or all(set(cell) <= {"-", ":"} for cell in cells):
            continue
        if headers is None:
            headers = [cell.lower() for cell in cells]
            continue
        row = dict(zip(headers, cells))
        level = _safe_int(row.get("level"))
        heading = row.get("heading")
        if heading and level:
            raw_page = row.get("page_number")
            entries.append(
                {
                    "heading": heading,
                    "level": level,
                    # Preserve raw label (roman / prefixed / decimal); parsing is
                    # regime-aware at TitleNode construction time.
                    "page_number": raw_page.strip()
                    if isinstance(raw_page, str)
                    else raw_page,
                }
            )
    return entries


def _flatten_tree_entries(
    tree: dict[str, Any],
    *,
    level: int = 1,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for title, children in tree.items():
        entries.append({"heading": title, "level": level})
        if isinstance(children, dict):
            entries.extend(_flatten_tree_entries(children, level=level + 1))
    return entries


def _entries_to_tree(entries: list[dict[str, Any]]) -> list[TitleNode]:
    roots: list[TitleNode] = []
    stack: list[tuple[int, TitleNode]] = []

    for position, entry in enumerate(entries, 1):
        # Keep original TOC heading (incl. numbering). Prefix stripping belongs
        # only in normalized text-match helpers used for null-page parents.
        title = normalize_heading_label(str(entry.get("heading") or ""))
        level = _safe_int(entry.get("level")) or 1
        if not title or len(title) < 2:
            continue
        raw_label = entry.get("page_number")
        printed_label = (
            None
            if raw_label is None or raw_label == ""
            else str(raw_label).strip()
        )
        page_kind = classify_page_number_kind(printed_label) if printed_label else None
        printed_page = (
            parse_printed_page(printed_label, kind=page_kind or "other")
            if printed_label
            else None
        )
        node = TitleNode(
            title=title,
            level=level,
            printed_page=printed_page,
            printed_label=printed_label,
            page_kind=page_kind,
            source_position=_safe_int(entry.get("source_position")) or position,
            physical_page=_safe_int(entry.get("physical_page")),
            unresolved_parent=bool(entry.get("unresolved_parent")),
        )
        while stack and stack[-1][0] >= level:
            stack.pop()
        if stack:
            stack[-1][1].children.append(node)
        else:
            roots.append(node)
        stack.append((level, node))

    return _key_siblings(roots)


def _key_siblings(nodes: list[TitleNode]) -> list[TitleNode]:
    """Reserve literal headings first, including ones resembling generated keys."""
    counts = Counter(node.title for node in nodes)
    reserved = set(counts)
    result: list[TitleNode] = []
    for node in nodes:
        key = node.occurrence_key
        if counts[node.title] > 1 and key is None:
            key = f"{node.title}#{node.source_position}"
            while key in reserved:
                key += "#"
            reserved.add(key)
        result.append(replace(node, occurrence_key=key, children=_key_siblings(node.children)))
    return result


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def collapse_intermediate_single_child_chains(
    nodes: list[TitleNode],
) -> list[TitleNode]:
    """Collapse single-child chains of intermediate (non-leaf) nodes.

    Leaf nodes (children=[]) are never absorbed into their parent title.
    Shared by page_memory C4 and calibration finalize.
    """
    from dataclasses import replace as _replace

    def _collapse(node: TitleNode) -> TitleNode:
        collapsed_children = [_collapse(c) for c in node.children]

        if len(collapsed_children) == 1:
            only_child = collapsed_children[0]
            if only_child.children:
                merged_title = f"{node.title} {only_child.title}"
                merged_printed_page = only_child.printed_page or node.printed_page
                merged_printed_label = only_child.printed_label or node.printed_label
                merged_page_kind = only_child.page_kind or node.page_kind
                promoted = [
                    _replace(gc, level=max(1, gc.level - 1))
                    for gc in only_child.children
                ]
                return _replace(
                    node,
                    title=merged_title,
                    printed_page=merged_printed_page,
                    printed_label=merged_printed_label,
                    page_kind=merged_page_kind,
                    children=promoted,
                )

        return _replace(node, children=collapsed_children)

    return _key_siblings([_collapse(n) for n in nodes])
