"""The chapter tree a page-memory document publishes, and the Fine units it has settled.

A tree located on request (``toc_on_request``) lists every title of the TOC
from the start; a title gains its pages when someone asks for them. A
chapter's range runs from its page to the page of the next title of its
level. Once both are located, all its pages lie in Fine units; locating a
title inside it divides them further. Pages already refined are not refined
again (``units_left_to_refine``).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from app.services.document_agent.structure.anchoring_primitives import (
    deserialize_skeleton_anchor,
    deserialize_title_node,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    iter_title_nodes,
)
from app.services.document_agent.structure.toc_on_request import (
    ON_REQUEST_ANCHOR_SOURCE,
    TitlePath,
    given_up_paths,
    range_end_path,
    searched_out_paths,
    settled_paths,
)
from app.services.page_memory._utils import CoarseScope
from app.services.page_memory.skeleton_extractor import SectionSkeleton
from shared.services.chunks.path_segments import join_document_path


@dataclass(frozen=True)
class DirectorySection:
    """One title of the chapter tree; its pages are None until they are located."""

    path: str
    title: str
    level: int
    page_start: int | None
    page_end: int | None
    # Without a page and no longer searched (``searched_out_paths``).
    searched_out: bool = False


def directory_sections(
    *, anatomy: Any, skeletons: list[SectionSkeleton], filename: str, page_count: int
) -> list[DirectorySection]:
    """Every title of the document's chapter tree, in reading order.

    A node has a start page once it is located. Its end page is known once
    the title it ends at (``range_end_path``) is located too, or when the
    document ends first. A title given up does not end a range: the range
    runs on to the next title that is not.
    """
    tree = _on_request_tree(anatomy)
    if tree is None:
        return _sections_of_skeletons(skeletons, filename=filename)
    nodes, located = tree.nodes, tree.located
    order = iter_title_nodes(nodes)
    paths = [path for path, _ in order]
    sections: list[DirectorySection] = []
    for index, (path, node) in enumerate(order):
        following = range_end_path(paths, index, given_up=tree.given_up)
        start = int(located[path].page) if path in located else None
        end: int | None = None
        if start is not None and following is None:
            end = page_count
        elif start is not None and following in located:
            end = int(located[following].page)
        sections.append(
            DirectorySection(
                path=section_path_of(path, filename=filename),
                title=node.title,
                level=len(path),
                page_start=start,
                page_end=end,
                searched_out=start is None and path in tree.searched_out,
            )
        )
    return sections


def settled_scopes(*, anatomy: Any, coarse_scopes: list[CoarseScope]) -> dict[str, tuple[int, int]]:
    """Fine units with both ends of their range located: ``scope_id`` to its first and last page.

    Every scope of a document without an on-request tree, or of a tree with
    no title left to locate: the located titles divide the whole document,
    and a title given up lies in the range before it. Otherwise the scopes
    made of settled titles only (``settled_paths``).
    """
    every = {scope.scope_id: (scope.start_page, scope.end_page) for scope in coarse_scopes}
    tree = _on_request_tree(anatomy)
    if tree is None or not unlocated_titles(anatomy):
        return every
    settled = {
        _stripped(path) for path in settled_paths(tree.nodes, tree.located, tree.given_up)
    }
    return {
        scope.scope_id: every[scope.scope_id]
        for scope in coarse_scopes
        if scope.skeletons
        and all(
            tuple(skeleton.evidence.get("path_titles") or ()) in settled
            for skeleton in scope.skeletons
        )
    }


def units_left_to_refine(
    *,
    scopes: Mapping[str, tuple[int, int]],
    section_scopes: Mapping[str, str],
    refined_sections: Mapping[str, str],
) -> tuple[dict[str, tuple[int, int]], dict[str, str]]:
    """The settled units outside every refined one, and each section's unit.

    ``refined_sections`` is section path to the refined unit that held the
    section when it was refined. Such a section stays in that unit: the
    smaller unit its pages make once a title inside is located is left out.
    """
    kept = {**section_scopes, **refined_sections}
    replaced = set(section_scopes.values()) - set(kept.values())
    return (
        {scope_id: pages for scope_id, pages in scopes.items() if scope_id not in replaced},
        kept,
    )


def unlocated_titles(anatomy: Any) -> int:
    """How many titles of the tree still wait for a page.

    Those without one outside every chapter with a known range, except the
    ones given up.
    """
    tree = _on_request_tree(anatomy)
    if tree is None:
        return 0
    settled = settled_paths(tree.nodes, tree.located, tree.given_up)
    return sum(
        path not in tree.located and path not in settled and path not in tree.given_up
        for path, _ in iter_title_nodes(tree.nodes)
    )


def range_paths(
    anatomy: Any, *, section_paths: Collection[str], filename: str
) -> set[TitlePath]:
    """The tree nodes whose pages settle the ranges of the named sections.

    A section's range ends at the next title of its level
    (``range_end_path``), so that title is named with it; the last title's
    ends with the document. A title no longer searched ends no range: the
    next one is named. A path the tree does not have names nothing.
    """
    tree = _on_request_tree(anatomy)
    if tree is None:
        return set()
    order = [path for path, _ in iter_title_nodes(tree.nodes)]
    named: set[TitlePath] = set()
    for index, path in enumerate(order):
        if section_path_of(path, filename=filename) not in section_paths:
            continue
        named.add(path)
        end = range_end_path(order, index, given_up=tree.searched_out)
        if end is not None:
            named.add(end)
    return named


def section_scope_ids(
    *, coarse_scopes: list[CoarseScope], settled: Collection[str], filename: str
) -> dict[str, str]:
    """The settled Fine unit that holds each section's pages, by section path.

    A title without a page is in the unit of the located title before it. A
    section whose first subsection starts on its own page has no pages of
    its own and no unit.
    """
    scope_ids: dict[str, str] = {}
    for scope in coarse_scopes:
        if scope.scope_id not in settled:
            continue
        for skeleton in scope.skeletons:
            titles: tuple[str, ...] = tuple(skeleton.evidence.get("path_titles") or ())
            if titles:
                scope_ids[join_document_path([filename, *titles])] = scope.scope_id
    return scope_ids


def section_path_of(path: TitlePath, *, filename: str) -> str:
    return join_document_path([filename, *_stripped(path)])


def _stripped(path: TitlePath) -> TitlePath:
    # ``_range_to_skeleton`` strips each title the same way before it joins a path.
    return tuple(part.strip() for part in path if part.strip())


@dataclass(frozen=True)
class _OnRequestTree:
    nodes: list[TitleNode]
    located: dict[TitlePath, TitleMatch]
    # Titles without a page that no range waits for (``given_up_paths``).
    given_up: set[TitlePath]
    # Of those, the ones no longer searched (``searched_out_paths``).
    searched_out: set[TitlePath]


def _on_request_tree(anatomy: Any) -> _OnRequestTree | None:
    anchor_raw = getattr(anatomy, "skeleton_anchor", None)
    nodes_raw = getattr(anatomy, "skeleton_nodes", None)
    if not isinstance(anchor_raw, dict) or not isinstance(nodes_raw, list):
        return None
    anchor = deserialize_skeleton_anchor(anchor_raw)
    if anchor.source != ON_REQUEST_ANCHOR_SOURCE:
        return None
    nodes = [deserialize_title_node(node) for node in nodes_raw if isinstance(node, dict)]
    return _OnRequestTree(
        nodes=nodes,
        located=dict(anchor.match_overrides),
        given_up=given_up_paths(nodes, anchor),
        searched_out=searched_out_paths(anchor),
    )


def _sections_of_skeletons(
    skeletons: list[SectionSkeleton], *, filename: str
) -> list[DirectorySection]:
    """The sections located skeletons publish: each skeleton's path and its ancestors."""
    spans: dict[tuple[str, ...], tuple[int, int]] = {}
    titles: dict[tuple[str, ...], str] = {}
    for skeleton in skeletons:
        parts: tuple[str, ...] = tuple(skeleton.evidence.get("path_titles") or ())
        shown: dict[str, str] = skeleton.evidence.get("section_title_overrides") or {}
        for depth in range(1, len(parts) + 1):
            key = parts[:depth]
            start, end = spans.get(key, (skeleton.start_page, skeleton.end_page))
            spans[key] = (min(start, skeleton.start_page), max(end, skeleton.end_page))
            part = parts[depth - 1]
            titles.setdefault(key, shown[part] if part in shown else part)
    return [
        DirectorySection(
            path=join_document_path([filename, *key]),
            title=titles[key],
            level=len(key),
            page_start=start,
            page_end=end,
        )
        for key, (start, end) in spans.items()
    ]
