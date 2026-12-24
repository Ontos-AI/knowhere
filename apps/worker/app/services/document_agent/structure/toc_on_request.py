"""A TOC tree whose pages are found on request.

``write_unlocated_toc_tree`` keeps the titles every TOC of the document
lists as one tree, without searching for any of them: a TOC inside another
hangs under the entry the nesting check named, and one inside none adds its
titles at the top level. ``locate_toc_nodes`` later finds the pages of the
nodes a caller names, or of every node, each node with the TOC that lists
it. Every node goes through the anchoring a whole document uses
(``anchor_hierarchy``). For named nodes only its first steps run
(``_locate_named``): the offset of the TOC's first title is carried over
the TOC as far as it holds, and a named node past that is searched for
itself. The tree keeps its shape for good: a
node only gains a page, so section paths never change under their readers.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from loguru import logger

from app.services.document_agent.manifest import (
    TITLE_LOCATE_CONCURRENCY,
    ToolContext,
    fork_tool_context,
)
from app.services.document_agent.pdf_text import page_content_map
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    anchor_hierarchy_from_offset,
    carry_offset_over,
    deserialize_skeleton_anchor,
    deserialize_title_node,
    serialize_skeleton_anchor,
    serialize_title_node,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    collapse_intermediate_single_child_chains,
    extract_toc_nodes,
    iter_title_nodes,
    normalize_page_kind,
    toc_title_tree,
    unused_occurrence_key,
)
from app.services.document_agent.structure.null_page_react import locate_title_start
from app.services.document_agent.structure.toc_anchoring import (
    body_pages_excluding_toc,
    prepare_toc_anchoring,
    select_global_toc_hierarchies,
    split_unnumbered_tocs,
    toc_body_pages_in_scope,
)
from app.services.document_agent.structure.toc_graft import TitlePath, TocPlacement
from app.services.document_agent.structure.toc_nesting import (
    PendingTocNesting,
    nest_pending_tocs,
)
from app.services.document_agent.structure.toc_page_order import out_of_page_order
from app.services.document_agent.title_search_session import TIME_BUDGET_SPENT

_LOG_PREFIX = "[profile.toc_on_request]"

# Searches that end without a page before a title is no longer searched.
TITLE_SEARCH_ATTEMPTS = 3

# ``SkeletonAnchor.source`` of a tree written by ``write_unlocated_toc_tree``.
ON_REQUEST_ANCHOR_SOURCE = "toc_on_request"


def write_unlocated_toc_tree(ctx: ToolContext) -> None:
    """Write the TOC tree to the blackboard without calibrating it.

    Bookmarks that win the outline route carry their pages and are anchored as
    in ``run_toc_anchoring``. Otherwise the tree of the earliest numbered TOC
    is kept with no page on any node, with the later TOCs placed in it as
    their nesting checks say.
    """
    prepared = prepare_toc_anchoring(ctx)
    if prepared is None:
        return
    nodes, records = prepared.nodes, []
    if prepared.pending:
        nodes, records = _place_pending_tocs(
            nodes,
            pending=prepared.pending,
            nesting=nest_pending_tocs(
                primary_toc=prepared.primary[0], pending=prepared.pending, ctx=ctx
            ),
        )
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(
        SkeletonAnchor(
            offset=None,
            offset_status="skipped",
            match_overrides={},
            null_page_report=[],
            bulk_count=0,
            source=ON_REQUEST_ANCHOR_SOURCE,
        )
    )
    ctx.blackboard.skeleton_nodes = [serialize_title_node(node) for node in nodes]
    ctx.blackboard.pending_skeleton_anchors = records
    logger.info(
        "{} unlocated TOC tree kept: nodes={} later_tocs={}",
        _LOG_PREFIX, len(nodes), [record["relationship"] for record in records],
    )


def _place_pending_tocs(
    nodes: list[TitleNode],
    *,
    pending: list[dict[str, Any]],
    nesting: PendingTocNesting,
) -> tuple[list[TitleNode], list[dict[str, Any]]]:
    """Put the titles of every kept pending TOC into the tree; return it with one record per TOC.

    A record says where its TOC's titles are: ``mount_path`` is the entry a
    contained TOC hangs under, ``root_keys`` are the top-level nodes a
    parallel TOC added. A TOC that cannot be hung where its check said (the
    entry already took another TOC) is left out.
    """
    placement = TocPlacement({"root": nodes})
    records: list[dict[str, Any]] = []
    record_of: dict[int, int] = {}
    # Page order, so a host is placed before its sub-TOCs.
    for index, toc in enumerate(pending):
        if index in nesting.paired:
            record = nesting.paired[index]
        elif index not in nesting.parents:
            continue
        elif nesting.parents[index] is None:
            placement.forests[index] = toc_title_tree(toc)
            record = {"toc": toc, "relationship": "parallel", "grafted": True}
        elif placement.mount(
            index,
            host=nesting.parents[index],
            host_path=nesting.host_paths[index],
            nodes=toc_title_tree(toc),
        ):
            record = {"toc": toc, "relationship": "contained", "grafted": True}
        else:
            logger.info(
                "{} pending TOC toc_range={} left out: its host entry is taken",
                _LOG_PREFIX, toc.get("toc_range"),
            )
            continue
        record_of[index] = len(records)
        records.append(record)

    # A parallel TOC's titles join the top level; one that repeats a key there gets its own.
    tree = list(placement.forests["root"])
    tree_keys: dict[int, dict[str, str]] = {}
    for index, forest in placement.forests.items():
        if index == "root":
            continue
        taken = {node.path_segment for node in tree}
        tree_keys[index] = {}
        for node in forest:
            key = node.path_segment
            if key in taken:
                key = unused_occurrence_key(node, taken)
            taken.add(key)
            tree_keys[index][node.path_segment] = key
            tree.append(replace(node, occurrence_key=key) if key != node.path_segment else node)
        records[record_of[index]]["root_keys"] = list(tree_keys[index].values())

    for index, (forest, path) in placement.mounted_at.items():
        record = records[record_of[index]]
        host = nesting.parents[index]
        # A mounted TOC has a host: the root, or another pending TOC.
        record["host"] = host if host == "root" else record_of[cast(int, host)]
        record["mount_path"] = list(
            path if forest == "root" else (tree_keys[forest][path[0]], *path[1:])
        )
    for index in nesting.paired:
        host = records[record_of[index]]["host"]
        if host != "root":
            records[record_of[index]]["host"] = record_of.get(host)
    return tree, records


@dataclass(frozen=True)
class _TocPart:
    """The titles one TOC put in the tree, and the pages its content can be on."""

    tocs: list[dict[str, Any]]
    own_tree: list[TitleNode]
    """The TOC's titles as a tree of their own, as anchoring takes them."""
    mount_path: TitlePath
    """Entry the titles hang under; empty when they are at the top level."""
    root_keys: list[str] | None
    """Top-level nodes a parallel TOC added, in the order of ``own_tree``; None for any other TOC."""
    body_pages: list[int]
    page_count: int

    def tree_path(self, own_path: TitlePath) -> TitlePath:
        """A path of ``own_tree`` as the document tree names it."""
        if self.root_keys is None:
            return (*self.mount_path, *own_path)
        own_keys = [node.path_segment for node in self.own_tree]
        return (self.root_keys[own_keys.index(own_path[0])], *own_path[1:])


def _toc_parts(ctx: ToolContext, *, body_pages: list[int], page_count: int) -> list[_TocPart]:
    """The primary TOC first, then every pending TOC whose titles are in the tree."""
    numbered, _ = split_unnumbered_tocs(list(ctx.blackboard.toc_hierarchies or []))
    primary, _pending, _summary = select_global_toc_hierarchies(
        hierarchies=numbered, filename=Path(ctx.pdf_path).name
    )
    primary = list(primary or [])
    parts = [
        _TocPart(
            tocs=primary,
            own_tree=collapse_intermediate_single_child_chains(extract_toc_nodes(primary)),
            mount_path=(),
            root_keys=None,
            body_pages=body_pages,
            page_count=page_count,
        )
    ]
    records = list(ctx.blackboard.pending_skeleton_anchors or [])
    placed = {index: record for index, record in enumerate(records) if record.get("grafted")}
    # A pending TOC's content ends before the next TOC it does not contain, as in whole-document calibration.
    nesting = PendingTocNesting(
        parents={index: record.get("host") for index, record in placed.items()}
    )
    tocs = [record["toc"] for record in records]
    for index, record in placed.items():
        scope_end = nesting.scope_end(index, pending=tocs, page_count=page_count)
        parts.append(
            _TocPart(
                tocs=[record["toc"]],
                own_tree=toc_title_tree(record["toc"]),
                mount_path=tuple(record.get("mount_path") or ()),
                root_keys=record.get("root_keys"),
                body_pages=toc_body_pages_in_scope(
                    record["toc"], scope_end=scope_end, body_pages=body_pages
                ),
                page_count=scope_end,
            )
        )
    return parts


def _part_of(parts: list[_TocPart], path: TitlePath) -> int:
    """Index of the TOC that lists the node at ``path``: the innermost one whose titles it is among."""
    inner = [
        index
        for index, part in enumerate(parts)
        if part.mount_path and path[: len(part.mount_path)] == part.mount_path != path
    ]
    if inner:
        return max(inner, key=lambda index: len(parts[index].mount_path))
    return next(
        (index for index, part in enumerate(parts) if part.root_keys and path[0] in part.root_keys),
        0,
    )


def locate_toc_nodes(
    ctx: ToolContext, *, paths: Collection[TitlePath] | None
) -> set[TitlePath]:
    """Find the pages of the named tree nodes; every unlocated node when ``paths`` is None.

    A node that already has a page keeps it. Searches stay between the
    nearest located nodes around them. Named nodes are located as
    ``_locate_named`` says, which can give other titles of their TOC a page
    as well; with ``paths`` None each TOC's unlocated nodes go to
    ``anchor_hierarchy`` as a tree of their own. Returns the paths that
    gained a page.

    A node not found when it is named is searched again the next time it is
    named, until ``TITLE_SEARCH_ATTEMPTS`` searches ended without a page
    (``SkeletonAnchor.failed_searches``). A title searched for its
    numbering's offset and not found counts the same. A title with such a
    search gets its page from a search of its own only: no offset is carried
    over it. After a pass over every node
    (``paths`` None) the ones still without a page are given up
    (``SkeletonAnchor.every_title_searched``).

    When the search time runs out (``TitleSearchSession``), the pages found so
    far are kept and the titles whose own search did not finish stay as they
    were: they count no search, and a pass over every node gives none up.
    """
    anchor_raw, nodes_raw = ctx.blackboard.skeleton_anchor, ctx.blackboard.skeleton_nodes
    if not isinstance(anchor_raw, dict) or not isinstance(nodes_raw, list):
        return set()
    anchor = deserialize_skeleton_anchor(anchor_raw)
    nodes = [deserialize_title_node(node) for node in nodes_raw if isinstance(node, dict)]
    known = dict(anchor.match_overrides)
    order = [path for path, _ in iter_title_nodes(nodes)]
    searched_out = searched_out_paths(anchor)
    wanted = [
        path
        for path in order
        if path not in known
        and path not in searched_out
        and (paths is None or path in paths)
    ]
    if not wanted:
        return set()

    page_count = int(ctx.blackboard.page_count or 0)
    toc_pages = list(getattr(ctx.blackboard.toc_result, "toc_pages", None) or [])
    parts = _toc_parts(
        ctx, body_pages=body_pages_excluding_toc(toc_pages, page_count), page_count=page_count
    )
    wanted_of: dict[int, list[TitlePath]] = {}
    for path in wanted:
        wanted_of.setdefault(_part_of(parts, path), []).append(path)

    from gevent.pool import Pool as GeventPool

    page_texts = page_content_map(ctx.blackboard.page_full_text_cache)
    pool = GeventPool(size=min(TITLE_LOCATE_CONCURRENCY, len(wanted_of)))
    jobs = [
        pool.spawn(
            _locate_part,
            parts[index],
            wanted=part_wanted,
            order=order,
            known=known,
            named=paths is not None,
            unfound=set(anchor.failed_searches),
            page_texts=page_texts,
            ctx=fork_tool_context(ctx),
        )
        for index, part_wanted in wanted_of.items()
    ]
    pool.join()
    found: dict[TitlePath, tuple[TitleMatch, int, int]] = {}
    null_page_report: list[dict[str, Any]] = []
    finished_searches: set[TitlePath] = set()
    for job in jobs:
        part_found, part_report, part_searched = job.get()
        found.update(part_found)
        null_page_report.extend(part_report)
        finished_searches |= part_searched

    # Page of the nearest located title after each one; located pages only rise.
    following: dict[TitlePath, int] = {}
    highest = page_count
    for path in reversed(order):
        following[path] = highest
        if path in known:
            highest = int(known[path].page)
    # A page outside the located titles around it is a wrong hit. Among the
    # rest, the ones that break the TOC order are given up (``out_of_page_order``).
    fitting: list[TitlePath] = []
    preceding = 0
    for path in order:
        if path in known:
            preceding = int(known[path].page)
        elif path in found:
            match, first_page, last_page = found[path]
            if max(preceding, first_page) <= int(match.page) <= min(following[path], last_page):
                fitting.append(path)
    misplaced = out_of_page_order([int(found[path][0].page) for path in fitting])
    gained = {
        path: found[path][0] for index, path in enumerate(fitting) if index not in misplaced
    }
    was_cut_short = ctx.title_search.was_cut_short
    searched = finished_searches if was_cut_short else {*wanted, *finished_searches}
    failed_searches = {
        **anchor.failed_searches,
        **{
            path: anchor.failed_searches.get(path, 0) + 1
            for path in order
            if path in searched and path not in gained
        },
    }
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(
        replace(
            anchor,
            match_overrides={**known, **gained},
            null_page_report=[*anchor.null_page_report, *null_page_report],
            every_title_searched=anchor.every_title_searched
            or (paths is None and not was_cut_short),
            failed_searches={
                path: count for path, count in failed_searches.items() if path not in gained
            },
        )
    )
    logger.info(
        "{} located on request: wanted={} gained={} searched_out={} tocs={} cut_short={}",
        _LOG_PREFIX,
        len(wanted),
        len(gained),
        sum(count >= TITLE_SEARCH_ATTEMPTS for count in failed_searches.values()),
        len(wanted_of),
        was_cut_short,
    )
    return set(gained)


def _locate_part(
    part: _TocPart,
    *,
    wanted: list[TitlePath],
    order: list[TitlePath],
    known: dict[TitlePath, TitleMatch],
    named: bool,
    unfound: set[TitlePath],
    page_texts: dict[int, str],
    ctx: ToolContext,
) -> tuple[
    dict[TitlePath, tuple[TitleMatch, int, int]], list[dict[str, Any]], set[TitlePath]
]:
    """Locate one TOC's ``wanted`` nodes: each found match with the first and last page it may be on.

    ``named`` says the caller named them: ``_locate_named`` locates them,
    and other titles of the TOC with them. ``unfound`` are the titles a
    search of their own did not find before this call. The last value is the
    titles whose own search ended in this call, for the caller to count: the
    ``wanted`` ones, and with ``named`` also the titles searched for an offset
    and not found.
    """
    from app.services.document_agent.calibration.orchestrator import anchor_hierarchy

    first, last = order.index(wanted[0]), order.index(wanted[-1])
    floor = max((int(known[path].page) for path in order[:first] if path in known), default=None)
    ceiling = min(
        (int(known[path].page) for path in order[last + 1 :] if path in known), default=None
    )
    window = [
        page
        for page in part.body_pages
        if (floor is None or page >= floor) and (ceiling is None or page <= ceiling)
    ]
    if not window:
        return {}, [], set()
    own_paths = {
        part.tree_path(own_path): own_path for own_path, _ in iter_title_nodes(part.own_tree)
    }
    wanted_own = {own_paths[path] for path in wanted}
    if named:
        found_own, report, searched_own = _locate_named(
            part,
            wanted_own=wanted_own,
            unfound={own_paths[path] for path in unfound if path in own_paths},
            located_pages={
                own_paths[path]: int(match.page)
                for path, match in known.items()
                if path in own_paths
            },
            window=window,
            page_texts=page_texts,
            ctx=ctx,
        )
        return (
            {part.tree_path(own_path): bounds for own_path, bounds in found_own.items()},
            report,
            {part.tree_path(own_path) for own_path in searched_own},
        )
    _working, located = anchor_hierarchy(
        nodes=_subtree(part.own_tree, keep=wanted_own),
        toc_hierarchies=part.tocs,
        page_texts=page_texts,
        body_pages=part.body_pages,
        page_count=part.page_count,
        ctx=ctx,
        locate_body_pages=window,
    )
    # An ancestor is in the tree only to carry its descendants' paths: the
    # window is not its own, and with part of its children its page is not
    # what anchoring would give it in the whole tree.
    return (
        {
            part.tree_path(own_path): (match, window[0], window[-1])
            for own_path, match in located.match_overrides.items()
            if own_path in wanted_own
        },
        list(located.null_page_report),
        {
            part.tree_path(own_path)
            for own_path in (
                located.searched_titles | _finished_null_page_searches(located.null_page_report)
            )
            & wanted_own
        },
    )


def _finished_null_page_searches(report: list[dict[str, Any]]) -> set[TitlePath]:
    """The titles of a null-page report whose search the time limit did not cut off."""
    return {
        tuple(entry["path_titles"]) for entry in report if entry["result"] != TIME_BUDGET_SPENT
    }


def _locate_named(
    part: _TocPart,
    *,
    wanted_own: set[TitlePath],
    unfound: set[TitlePath],
    located_pages: dict[TitlePath, int],
    window: list[int],
    page_texts: dict[int, str],
    ctx: ToolContext,
) -> tuple[
    dict[TitlePath, tuple[TitleMatch, int, int]], list[dict[str, Any]], set[TitlePath]
]:
    """Locate the named nodes of one TOC: each found match with the first and last page it may be on.

    Returns with them the titles to count as searched: the ones step 1
    searched and did not find, and the named ones whose own search ended.

    Three steps, each a step of the anchoring of a whole document:

    1. A page numbering of the TOC that has no located title yet is
       calibrated as a whole document is (``calibrate_offset``: the first
       titles of each numbering are searched), and its offset is carried
       from the first title on (``carry``).
    2. A named title still without a page is searched for itself, between
       the located titles around it and nearest the page that the offset of
       the located title before it gives; with no such title the search
       does not walk the range from its first page. Its own offset is then
       carried over the titles after it.
    3. Named titles without a printed page are searched as in a whole
       document (``anchor_hierarchy_from_offset`` with no offset).

    Carrying an offset looks at the last title, or stops at a located one;
    where the offset changes one bisection keeps the titles it holds for
    (``carry_offset_over``). The titles past the change keep no page until
    one of them is named. A title whose own search ended without a page
    (``unfound``, and the ones step 1 does not find) gets none from an
    offset. ``located_pages`` are the pages of the titles
    located before this call. A carried page may be on any page of the
    TOC's content.
    """
    from app.services.document_agent.calibration import service
    from app.services.document_agent.calibration.procedure import unfound_probe_paths
    from app.services.document_agent.calibration.types import CHAPTER_BEGIN_VISUAL_PREFIX

    by_path = dict(iter_title_nodes(part.own_tree))
    order = list(by_path)
    pages = dict(located_pages)
    found: dict[TitlePath, tuple[TitleMatch, int, int]] = {}
    unfound_probes: set[TitlePath] = set()
    searched: set[TitlePath] = set()

    def numbering(kind: str) -> list[tuple[TitlePath, TitleNode, int]]:
        """The titles printed with ``kind`` page numbers, in TOC order, with the printed page."""
        return [
            (path, node, node.printed_page)
            for path, node in by_path.items()
            if node.printed_page is not None and normalize_page_kind(node.page_kind or "") == kind
        ]

    def carry(titles: list[tuple[TitlePath, TitleNode, int]], offset: int) -> None:
        """Give ``titles`` their pages by ``offset``, up to the first located one."""
        run: list[tuple[TitlePath, TitleNode]] = []
        holds_past_them: bool | None = None
        for path, node, printed in titles:
            if path in pages:
                holds_past_them = pages[path] == printed + offset
                break
            if path in unfound or path in unfound_probes:
                continue
            run.append((path, node))
        carried = carry_offset_over(
            run,
            offset=offset,
            holds_past_them=holds_past_them,
            ctx=ctx,
            page_count=part.page_count,
        )
        for path, match in carried.items():
            pages[path] = int(match.page)
            found[path] = (match, part.body_pages[0], part.body_pages[-1])

    named = [
        (path, by_path[path], normalize_page_kind(by_path[path].page_kind or ""))
        for path in order
        if path in wanted_own and by_path[path].printed_page is not None
    ]
    uncalibrated = {
        kind
        for _, _, kind in named
        if not any(path in pages for path, _, _ in numbering(kind))
    }
    if uncalibrated:
        phase1 = service.calibrate_offset(
            toc_hierarchies=part.tocs,
            ctx=ctx,
            page_texts=page_texts,
            body_pages=part.body_pages,
            page_count=part.page_count,
        )
        # Every numbering is searched again; a title that has its page is not one without.
        unfound_probes = {
            path
            for path in unfound_probe_paths(result=phase1, nodes=part.own_tree)
            if path not in pages
        }
        for regime in phase1.regimes:
            kind = normalize_page_kind(regime.kind)
            if regime.offset is not None and kind in uncalibrated:
                carry(numbering(kind), int(regime.offset))

    for path, node, kind in named:
        if path in pages:
            continue
        index = order.index(path)
        floor = max((pages[other] for other in order[:index] if other in pages), default=window[0])
        ceiling = min(
            (pages[other] for other in order[index + 1 :] if other in pages), default=window[-1]
        )
        search_pages = [page for page in window if floor <= page <= ceiling]
        if not search_pages:
            continue
        titles = numbering(kind)
        at = [other for other, _, _ in titles].index(path)
        printed = titles[at][2]
        # The offset of the located title before it says where it would be.
        expected = next(
            (
                printed + pages[other] - other_printed
                for other, _, other_printed in reversed(titles[:at])
                if other in pages
            ),
            None,
        )
        match, _attempts, _visual_calls, result = locate_title_start(
            ctx=ctx,
            title=node.title,
            parent_titles=path[:-1],
            left=search_pages[0],
            right=search_pages[-1],
            body_pages=search_pages,
            visual_query_prefix=CHAPTER_BEGIN_VISUAL_PREFIX,
            reference_page=expected,
            # With no page to expect it on, the first pages of the range say nothing about it.
            offer_range_pages=expected is not None,
        )
        if result != TIME_BUDGET_SPENT:
            searched.add(path)
        if match is None:
            continue
        pages[path] = int(match.page)
        found[path] = (match, search_pages[0], search_pages[-1])
        carry(titles[at + 1 :], int(match.page) - printed)

    unprinted = {path for path in wanted_own if by_path[path].printed_page is None}
    if not unprinted:
        return found, [], unfound_probes | searched
    _working, anchored = anchor_hierarchy_from_offset(
        nodes=_subtree(part.own_tree, keep=wanted_own),
        offset_hint=None,
        calibration_overrides={path: found[path][0] for path in wanted_own if path in found},
        page_texts=page_texts,
        body_pages=window,
        page_count=part.page_count,
        ctx=ctx,
    )
    for path, match in anchored.match_overrides.items():
        if path in unprinted:
            found[path] = (match, window[0], window[-1])
    searched |= _finished_null_page_searches(anchored.null_page_report) & unprinted
    return found, list(anchored.null_page_report), unfound_probes | searched


def searched_out_paths(anchor: SkeletonAnchor) -> set[TitlePath]:
    """The titles without a page that are no longer searched."""
    return {
        path for path, count in anchor.failed_searches.items() if count >= TITLE_SEARCH_ATTEMPTS
    }


def given_up_paths(nodes: list[TitleNode], anchor: SkeletonAnchor) -> set[TitlePath]:
    """The titles without a page that no range waits for.

    Every one of them after a pass over every title; before that, the ones
    no longer searched.
    """
    if anchor.every_title_searched:
        return {path for path, _ in iter_title_nodes(nodes) if path not in anchor.match_overrides}
    return searched_out_paths(anchor)


def range_end_path(
    order: list[TitlePath], index: int, *, given_up: Collection[TitlePath] = ()
) -> TitlePath | None:
    """The title the chapter at ``index`` ends at: the next one in reading order that is not below it.

    That is its next sibling, or the title after its parent's range when it
    is the last one of its level; None when the document ends first. A
    title ``given_up`` does not end a range.
    """
    path = order[index]
    return next(
        (
            later
            for later in order[index + 1 :]
            if later[: len(path)] != path and later not in given_up
        ),
        None,
    )


def settled_paths(
    nodes: list[TitleNode],
    match_overrides: dict[TitlePath, Any],
    given_up: Collection[TitlePath] = (),
) -> set[TitlePath]:
    """The titles whose pages lie in settled Fine units.

    A chapter's range runs to the next title of its level
    (``range_end_path``). Once both have pages, the chapter and every title
    below it are settled: the titles located below it divide its pages, and
    one without a page shares the pages of the located title before it.

    Where the level goes down, a chapter's own pages end at its first
    subsection. With both located, those pages are settled even while the
    chapter's range is not.

    A title ``given_up`` ends no range and is no first subsection. It is
    settled with the located title before it, whose pages it shares.
    """
    order = [path for path, _ in iter_title_nodes(nodes)]
    settled: set[TitlePath] = set()
    for index, path in enumerate(order):
        if path not in match_overrides:
            continue
        below = [later for later in order[index + 1 :] if later[: len(path)] == path]
        first_below = next((later for later in below if later not in given_up), None)
        end = range_end_path(order, index, given_up=given_up)
        if end is None or end in match_overrides:
            settled.add(path)
            settled.update(below)
        elif first_below in match_overrides:
            settled.add(path)
    located_before: TitlePath | None = None
    for path in order:
        if path in match_overrides:
            located_before = path
        elif path in given_up and located_before in settled:
            settled.add(path)
    return settled


def _subtree(nodes: list[TitleNode], *, keep: set[TitlePath], parent: TitlePath = ()) -> list[TitleNode]:
    """The named nodes with their ancestors, in tree order."""
    kept: list[TitleNode] = []
    for node in nodes:
        path = (*parent, node.path_segment)
        children = _subtree(node.children, keep=keep, parent=path)
        if path in keep or children:
            kept.append(replace(node, children=children))
    return kept
