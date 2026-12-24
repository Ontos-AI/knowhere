"""Profile-time TOC anchoring: run existing calibration after TOC extract."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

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
    deserialize_skeleton_anchor,
    deserialize_title_node,
    serialize_skeleton_anchor,
    serialize_title_node,
    toc_range_end,
    toc_range_start,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleMatchSource,
    TitleNode,
    collapse_intermediate_single_child_chains,
    extract_toc_nodes,
    iter_title_nodes,
    toc_title_tree,
)
from app.services.document_agent.structure.toc_nesting import PendingTocNesting, nest_pending_tocs
from app.services.document_agent.structure.toc_page_order import drop_leaves_out_of_page_order

_LOG_PREFIX = "[profile.toc_anchoring]"


def run_toc_anchoring(ctx: ToolContext) -> None:
    """Anchor TOC structure onto the profile blackboard.

    Outline is one route inside this stage: with no numbered printed TOC, the
    bookmarks win as they are; otherwise bookmarks that survive self-check
    must beat the numbered TOC pages on coverage. The winner anchors with
    physical overrides (no calibrate VLM). Otherwise keep the extracted TOC
    tree and run the existing VLM calibration path.

    Before calibration the pending TOCs are nested under the primary and each
    other; paired duplicates and TOCs the nesting left out skip calibration,
    and each other pending TOC calibrates within the scope its nesting gives.
    After calibration (primary + kept pending), each forest drops the leaves
    whose page breaks the TOC order (``toc_page_order``), then every pending
    forest takes the place its nesting gave: under the entry of its host, or
    at document level. Blackboard writes happen only after that sequence.

    Unnumbered TOCs skip all of that; they are kept only for their TOC pages.
    """
    from app.services.document_agent.calibration.orchestrator import (
        anchor_hierarchy,
    )

    prepared = prepare_toc_anchoring(ctx)
    if prepared is None:
        return
    page_texts, body_pages = prepared.page_texts, prepared.body_pages
    page_count, primary, pending, nodes = (
        prepared.page_count, prepared.primary, prepared.pending, prepared.nodes,
    )

    resolve_nodes, skeleton_anchor = anchor_hierarchy(
        nodes=nodes,
        toc_hierarchies=primary,
        page_texts=page_texts,
        body_pages=body_pages,
        page_count=page_count,
        ctx=ctx,
    )
    pending_records: list[dict[str, Any]] = []
    nesting = PendingTocNesting()
    if pending:
        nesting = nest_pending_tocs(primary_toc=primary[0], pending=pending, ctx=ctx)
        calibrated: list[dict[str, Any]] = []
        if nesting.calibrated_indices():
            calibrated = _calibrate_pending_tocs(
                pending=pending,
                nesting=nesting,
                ctx=ctx,
                page_texts=page_texts,
                page_count=page_count,
                body_pages=body_pages,
            )
        pending_records = _merge_pending_records(
            pending=pending,
            paired_by_index=nesting.paired,
            calibrated=calibrated,
        )

    resolve_nodes, skeleton_anchor = drop_leaves_out_of_page_order(
        resolve_nodes, skeleton_anchor
    )
    _drop_pending_leaves_out_of_page_order(pending_records)

    if pending_records:
        resolve_nodes, skeleton_anchor = _place_pending_records(
            nesting=nesting,
            pending=pending,
            pending_records=pending_records,
            resolve_nodes=resolve_nodes,
            skeleton_anchor=skeleton_anchor,
        )
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(skeleton_anchor)
    ctx.blackboard.skeleton_nodes = [
        serialize_title_node(node) for node in resolve_nodes
    ]
    ctx.blackboard.pending_skeleton_anchors = pending_records


@dataclass(frozen=True)
class TocAnchoring:
    """What is left to anchor once the outline route did not win: the earliest TOC's tree."""

    page_count: int
    page_texts: dict[int, str]
    body_pages: list[int]
    primary: list[dict[str, Any]]
    pending: list[dict[str, Any]]
    nodes: list[TitleNode]


def prepare_toc_anchoring(ctx: ToolContext) -> TocAnchoring | None:
    """Run the outline route and return the tree calibration would anchor.

    None when nothing is left to anchor: no pages, the outline won and wrote
    its skeleton, or no numbered TOC lists a title.
    """
    page_count = int(ctx.blackboard.page_count or 0)
    if page_count <= 0:
        return None

    page_texts = page_content_map(ctx.blackboard.page_full_text_cache)
    if not page_texts:
        raise ValueError(
            "page_full_text_cache missing; run text scan before TOC anchoring"
        )

    toc_result = ctx.blackboard.toc_result
    toc_pages = list(getattr(toc_result, "toc_pages", None) or [])
    body_pages = body_pages_excluding_toc(toc_pages, page_count)
    hierarchies, unnumbered = split_unnumbered_tocs(
        list(ctx.blackboard.toc_hierarchies or [])
    )

    if _try_outline_anchoring_route(
        ctx,
        page_texts=page_texts,
        toc_pages=toc_pages,
        judge_toc_pages=pages_excluding_toc(
            toc_pages, unnumbered_toc_pages(unnumbered)
        ),
        body_pages=body_pages,
        page_count=page_count,
    ):
        return None

    if unnumbered:
        logger.info(
            "{} unnumbered TOCs kept, not anchored: {}",
            _LOG_PREFIX,
            [hierarchy.get("toc_range") for hierarchy in unnumbered],
        )
    if not hierarchies:
        return None

    primary, pending, _summary = select_global_toc_hierarchies(
        hierarchies=hierarchies,
        filename=Path(ctx.pdf_path).name,
    )
    if not primary:
        return None
    nodes = extract_toc_nodes(primary)
    if not nodes:
        return None
    return TocAnchoring(
        page_count=page_count,
        page_texts=page_texts,
        body_pages=body_pages,
        primary=primary,
        pending=pending,
        nodes=collapse_intermediate_single_child_chains(nodes),
    )


def _try_outline_anchoring_route(
    ctx: ToolContext,
    *,
    page_texts: dict[int, str],
    toc_pages: list[int],
    judge_toc_pages: list[int],
    body_pages: list[int],
    page_count: int,
) -> bool:
    """Return True when outline wins and skeleton state has been written.

    Consumes ``blackboard.pdf_outline_roots`` written during the find-stage
    ``probe.outline`` call; does not re-open the PDF here.

    The judge compares the outline only with ``judge_toc_pages``, the pages of
    TOCs that can be anchored (unnumbered TOC pages left out). Before that
    comparison each bookmark must find its title on its page.

    With no such pages the outline wins as it is, without the judge or the
    self-check: nothing could replace it, and a bookmark often points at its
    section's opening page rather than the page that prints its title. Dropping
    it there would hang its children under the previous branch.
    """
    from app.services.document_agent.structure.outline_check import (
        build_tree_digest_from_entries,
        flatten_outline_entries,
        verify_entries,
    )
    from app.services.document_agent.tools.judge_toc_source import (
        OUTLINE_CHOICE,
        judge_toc_source,
    )

    roots = list(ctx.blackboard.pdf_outline_roots or [])
    if not roots:
        return False

    entries = flatten_outline_entries(roots)
    kept = verify_entries(entries, page_texts)[0] if judge_toc_pages else entries
    paged_kept = [entry for entry in kept if entry.get("page") is not None]
    if not paged_kept:
        return False

    if judge_toc_pages:
        judge_result = judge_toc_source(
            ctx,
            {
                "outline_digest": build_tree_digest_from_entries(kept),
                "toc_pages": judge_toc_pages,
            },
        )
        if judge_result.status != "ok":
            return False
        if (judge_result.payload or {}).get("choice") != OUTLINE_CHOICE:
            return False

    # Judge digest used full ``kept`` (incl. null pages). Anchoring / null-page
    # ReAct only consume resolvable outline destinations (``paged_kept``).
    toc_with_level: list[dict[str, Any]] = [
        {
            "heading": entry["heading"],
            "level": entry["level"],
            "physical_page": int(entry["page"]),
        }
        for entry in paged_kept
    ]

    hierarchy = {
        "source": "pdf_outline",
        "toc_with_level": toc_with_level,
    }
    if not write_physical_page_skeleton(
        ctx,
        hierarchies=[hierarchy],
        page_texts=page_texts,
        body_pages=body_pages,
        page_count=page_count,
        source="pdf_outline",
    ):
        return False

    ctx.blackboard.toc_hierarchies = [hierarchy]
    if ctx.blackboard.toc_result is not None:
        ctx.blackboard.toc_result.method = "pdf_outline"
        ctx.blackboard.toc_result.notes = (
            "outline won coverage compare at toc anchoring; "
            f"kept confirmed toc_pages={toc_pages}"
        )
    return True


def write_physical_page_skeleton(
    ctx: ToolContext,
    *,
    hierarchies: list[dict[str, Any]],
    page_texts: dict[int, str],
    body_pages: list[int],
    page_count: int,
    source: TitleMatchSource,
) -> bool:
    """Anchor rows that already carry ``physical_page`` (no calibrate VLM).

    Used by the PDF outline route and the slide-structure route. Trust the tree
    shape: do not collapse single-child chains (VLM path still collapses). Path
    keys must stay aligned with ``physical_page_overrides``.
    """
    nodes = extract_toc_nodes(hierarchies)
    if not nodes:
        return False
    overrides = _physical_matches(nodes, source=source)
    resolve_nodes, skeleton_anchor = anchor_hierarchy_from_offset(
        nodes=nodes,
        offset_hint=0,
        calibration_overrides=overrides,
        page_texts=page_texts,
        body_pages=body_pages,
        page_count=page_count,
        ctx=ctx,
    )
    resolve_nodes, skeleton_anchor = drop_leaves_out_of_page_order(
        resolve_nodes, replace(skeleton_anchor, source=source)
    )
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(skeleton_anchor)
    ctx.blackboard.skeleton_nodes = [
        serialize_title_node(node) for node in resolve_nodes
    ]
    ctx.blackboard.pending_skeleton_anchors = []
    logger.info(
        "{} physical-page anchoring ({}): overrides={} pruned={} nodes={}",
        _LOG_PREFIX,
        source,
        len(skeleton_anchor.match_overrides),
        skeleton_anchor.pruned_count,
        len(resolve_nodes),
    )
    return True


def _drop_pending_leaves_out_of_page_order(pending_records: list[dict[str, Any]]) -> None:
    for record in pending_records:
        nodes_raw = record.get("nodes") or []
        anchor_raw = record.get("skeleton_anchor")
        if not isinstance(anchor_raw, dict) or not nodes_raw:
            continue
        nodes = [
            deserialize_title_node(node)
            for node in nodes_raw
            if isinstance(node, dict)
        ]
        if not nodes:
            continue
        kept_nodes, kept_anchor = drop_leaves_out_of_page_order(
            nodes, deserialize_skeleton_anchor(anchor_raw)
        )
        record["nodes"] = [serialize_title_node(node) for node in kept_nodes]
        record["skeleton_anchor"] = serialize_skeleton_anchor(kept_anchor)


def physical_page_overrides(
    hierarchies: list[dict[str, Any]],
    *,
    source: TitleMatchSource,
) -> dict[tuple[str, ...], TitleMatch]:
    """Build path→physical TitleMatch from rows carrying ``physical_page``."""
    return _physical_matches(extract_toc_nodes(hierarchies), source=source)


def _physical_matches(
    nodes: list[TitleNode], *, source: TitleMatchSource
) -> dict[tuple[str, ...], TitleMatch]:
    """Consume the same tree that will be pruned and serialized."""
    return {
        path: TitleMatch(
            page=page,
            source=source,
            matched_line="",
            candidates=[page],
        )
        for path, node in iter_title_nodes(nodes)
        if (page := node.physical_page) is not None and page > 0
    }


def is_unnumbered_toc(hierarchy: dict[str, Any]) -> bool:
    """A page-extracted TOC with entries, none of which carries a page number.

    Such a TOC cannot be calibrated, so it is kept only for its TOC pages,
    which get a TOC node (see ``skeleton_extractor``). A TOC with some
    numbered entries is numbered.
    """
    if hierarchy.get("toc_range_unit") != "page":
        return False
    rows = hierarchy.get("toc_with_level") or []
    return bool(rows) and not any(
        isinstance(row, dict)
        and row.get("page_number") is not None
        and str(row.get("page_number")).strip()
        for row in rows
    )


def split_unnumbered_tocs(
    hierarchies: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split TOC hierarchies into ``(numbered, unnumbered)``, keeping order.

    Only the numbered ones go to ``select_global_toc_hierarchies``: unnumbered
    TOCs never become the primary or a pending TOC, so they get no pairing,
    nesting, calibration or graft and never end another TOC's scope.
    """
    numbered: list[dict[str, Any]] = []
    unnumbered: list[dict[str, Any]] = []
    for hierarchy in hierarchies:
        if is_unnumbered_toc(hierarchy):
            unnumbered.append(hierarchy)
        else:
            numbered.append(hierarchy)
    return numbered, unnumbered


def unnumbered_toc_pages(unnumbered: list[dict[str, Any]]) -> list[int]:
    """Pages inside the ``toc_range`` of each unnumbered TOC, in order."""
    pages: list[int] = []
    for hierarchy in unnumbered:
        start = toc_range_start(hierarchy)
        end = toc_range_end(hierarchy)
        if start is None or end is None:
            continue
        pages.extend(range(start, end + 1))
    return pages


def select_global_toc_hierarchies(
    *,
    hierarchies: list[dict[str, Any]],
    filename: str,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]], dict[str, Any]]:
    """Split TOC hierarchies into earliest forest root and the rest.

    The earliest TOC is only the serialization root for ``skeleton_nodes``;
    how the other TOCs nest under it and each other comes from the TOC nesting.
    """
    if len(hierarchies) <= 1:
        return (hierarchies or None), [], {}

    page_based = [
        hierarchy
        for hierarchy in hierarchies
        if hierarchy.get("toc_range_unit") == "page"
        and toc_range_start(hierarchy) is not None
    ]
    if not page_based or len(page_based) != len(hierarchies):
        return hierarchies, [], {}

    sorted_items = sorted(
        enumerate(hierarchies),
        key=lambda item: toc_range_start(item[1]) or 0,
    )
    primary_index = sorted_items[0][0]
    pending_indices = [index for index, _hierarchy in sorted_items[1:]]

    selected = [hierarchies[primary_index]]
    pending = [hierarchies[i] for i in pending_indices]

    if pending:
        logger.info(
            "{} toc split: root_forest={} peers={} filename={}",
            _LOG_PREFIX,
            len(selected),
            len(pending),
            filename,
        )
    summary = {
        "strategy": "earliest_forest_rest_pending",
        "input_count": len(hierarchies),
        "primary_count": len(selected),
        "pending_count": len(pending),
    }
    return selected, pending, summary


def pages_excluding_toc(pages: Any, toc_pages: Any) -> list[int]:
    """Return ``pages`` with TOC pages removed (stable order).

    Same exclusion source as anchoring ``body_pages``: ``toc_result.toc_pages``.
    """
    excluded = _toc_page_set(toc_pages)
    result: list[int] = []
    for raw in pages or []:
        try:
            page = int(raw)
        except (TypeError, ValueError):
            continue
        if page not in excluded:
            result.append(page)
    return result


def _toc_page_set(toc_pages: Any) -> set[int]:
    pages: set[int] = set()
    for raw in toc_pages or []:
        try:
            pages.add(int(raw))
        except (TypeError, ValueError):
            continue
    return pages


def body_pages_excluding_toc(toc_pages: Any, page_count: int) -> list[int]:
    return pages_excluding_toc(range(1, page_count + 1), toc_pages)


def section_start_pages(toc_pages: Any, page_count: int) -> list[int]:
    """Pages a resolved section may start on: body pages plus each TOC's last page.

    A section can begin below the end of a TOC on the TOC's last page. Only
    range resolution uses this; title searches keep ``body_pages_excluding_toc``
    so a TOC entry is never mistaken for its heading.
    """
    toc_set = _toc_page_set(toc_pages)
    last_toc_pages = {page for page in toc_set if page + 1 not in toc_set}
    return [
        page
        for page in range(1, page_count + 1)
        if page not in toc_set or page in last_toc_pages
    ]


def pending_toc_body_scope(
    *,
    pending_tocs: list[dict[str, Any]],
    index: int,
    page_count: int,
    body_pages: list[int],
) -> tuple[int, list[int]]:
    """Scope of one of ``pending_tocs`` that ends before the next of them."""
    next_starts: list[int] = []
    for j in range(index + 1, len(pending_tocs)):
        start = toc_range_start(pending_tocs[j])
        if start is not None:
            next_starts.append(start)
    toc_scope_end = (min(next_starts) - 1) if next_starts else page_count
    return toc_scope_end, toc_body_pages_in_scope(
        pending_tocs[index],
        scope_end=toc_scope_end,
        body_pages=body_pages,
    )


def toc_body_pages_in_scope(
    toc: dict[str, Any],
    *,
    scope_end: int,
    body_pages: list[int],
) -> list[int]:
    """Body pages after the TOC's own pages, up to ``scope_end``."""
    toc_end = toc_range_end(toc)
    toc_scope_start = (toc_end + 1) if toc_end is not None else None
    return [
        page
        for page in body_pages
        if page <= scope_end
        and (toc_scope_start is None or page >= toc_scope_start)
    ]


def evidenced_physical_span(
    match_overrides: dict[tuple[str, ...], TitleMatch],
) -> tuple[int, int] | None:
    """Min/max physical pages from overrides; no end-of-document extrapolation."""
    pages = [match.page for match in match_overrides.values() if match.page is not None]
    if not pages:
        return None
    return min(pages), max(pages)


def _merge_pending_records(
    *,
    pending: list[dict[str, Any]],
    paired_by_index: dict[int, dict[str, Any]],
    calibrated: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    calibrated_by_id = {id(record.get("toc")): record for record in calibrated}
    merged: list[dict[str, Any]] = []
    for index, toc in enumerate(pending):
        paired = paired_by_index.get(index)
        if paired is not None:
            merged.append(paired)
            continue
        calibrated_record = calibrated_by_id.get(id(toc))
        if calibrated_record is not None:
            merged.append(calibrated_record)
    _remap_paired_host_indices(pending=pending, pending_records=merged)
    return merged


def _remap_paired_host_indices(
    *,
    pending: list[dict[str, Any]],
    pending_records: list[dict[str, Any]],
) -> None:
    toc_id_to_index = {
        id(record.get("toc")): index for index, record in enumerate(pending_records)
    }
    for record in pending_records:
        if record.get("relationship") != "paired":
            continue
        host = record.get("host")
        if host == "root" or host is None:
            continue
        if not isinstance(host, int) or not (0 <= host < len(pending)):
            continue
        remapped = toc_id_to_index.get(id(pending[host]))
        record["host"] = remapped


def _place_pending_records(
    *,
    nesting: PendingTocNesting,
    pending: list[dict[str, Any]],
    pending_records: list[dict[str, Any]],
    resolve_nodes: list[TitleNode],
    skeleton_anchor: SkeletonAnchor,
) -> tuple[list[TitleNode], SkeletonAnchor]:
    """Give each calibrated pending forest the place its nesting check found.

    A TOC inside none is ``parallel`` and keeps its forest. A TOC inside
    another is ``contained``: its forest is hung under the entry of the host
    the check named, in the primary tree or a parallel forest. A forest with
    no located title, or one that cannot be hung (its host has no forest, or
    the entry was pruned from it or has entries there), is ``unresolvable``.
    """
    from app.services.document_agent.structure.toc_graft import TocPlacement

    record_of = {id(record.get("toc")): index for index, record in enumerate(pending_records)}
    hosts: dict[int, tuple[Any, tuple[str, ...]]] = {}
    forests: dict[Any, list[TitleNode]] = {"root": resolve_nodes}
    overrides: dict[Any, dict[tuple[str, ...], TitleMatch]] = {
        "root": dict(skeleton_anchor.match_overrides)
    }
    # Page order, so a host is placed before its sub-TOCs.
    for pending_index in nesting.calibrated_indices():
        index = record_of.get(id(pending[pending_index]))
        if index is None or pending_records[index].get("relationship") == "unresolvable":
            continue
        record = pending_records[index]
        matches = dict(deserialize_skeleton_anchor(record["skeleton_anchor"]).match_overrides)
        if evidenced_physical_span(matches) is None:
            pending_records[index] = _unresolvable(record)
            continue
        parent = nesting.parents[pending_index]
        if parent is None:
            record["relationship"] = "parallel"
            forests[index] = _record_nodes(record)
            overrides[index] = matches
            _log_relationship(record)
        else:
            host = parent if parent == "root" else record_of.get(id(pending[parent]))
            hosts[index] = (host, nesting.host_paths[pending_index])

    placement = TocPlacement(forests)
    for index, (host, host_path) in hosts.items():
        record = pending_records[index]
        placed = placement.mount(
            index, host=host, host_path=host_path, nodes=_record_nodes(record)
        )
        if placed is None:
            pending_records[index] = _unresolvable(record)
            continue
        forest, path = placed
        matches = deserialize_skeleton_anchor(record["skeleton_anchor"]).match_overrides
        overrides[forest].update({(*path, *own): match for own, match in matches.items()})
        record["relationship"] = "contained"
        record["host"] = host
        record["mount_path"] = list(path)
        record["grafted"] = True
        _log_relationship(record)

    for forest, nodes in placement.forests.items():
        if forest == "root":
            continue
        record = pending_records[forest]
        record["nodes"] = [serialize_title_node(node) for node in nodes]
        record["skeleton_anchor"] = serialize_skeleton_anchor(
            replace(
                deserialize_skeleton_anchor(record["skeleton_anchor"]),
                match_overrides=overrides[forest],
            )
        )
    return placement.forests["root"], replace(
        skeleton_anchor, match_overrides=overrides["root"]
    )


def _record_nodes(record: dict[str, Any]) -> list[TitleNode]:
    return [deserialize_title_node(node) for node in record["nodes"] if isinstance(node, dict)]


def _unresolvable(record: dict[str, Any]) -> dict[str, Any]:
    unresolvable = {"toc": record["toc"], "relationship": "unresolvable"}
    _log_relationship(unresolvable)
    return unresolvable


def _log_relationship(record: dict[str, Any]) -> None:
    logger.info(
        "{} classify toc_range={} relationship={} host={}",
        _LOG_PREFIX,
        (record.get("toc") or {}).get("toc_range"),
        record["relationship"],
        record.get("host"),
    )


def _calibrate_one_pending_toc(
    *,
    pending_toc: dict[str, Any],
    toc_scope_end: int,
    ctx: ToolContext,
    page_texts: dict[int, str],
    body_pages: list[int],
) -> dict[str, Any] | None:
    from app.services.document_agent.calibration.procedure import (
        finalize_calibration_result,
        pick_primary_offset,
    )
    from app.services.document_agent.calibration.service import (
        calibrate_offset,
    )

    nodes = toc_title_tree(pending_toc)
    if not nodes:
        return None
    toc_body_pages = toc_body_pages_in_scope(
        pending_toc,
        scope_end=toc_scope_end,
        body_pages=body_pages,
    )
    phase1 = calibrate_offset(
        toc_hierarchies=[pending_toc],
        ctx=ctx,
        page_texts=page_texts,
        body_pages=toc_body_pages,
        page_count=toc_scope_end,
    )
    offset = pick_primary_offset(phase1)
    if offset is None:
        logger.info(
            "{} pending TOC toc_range={}: calibration failed, skipping",
            _LOG_PREFIX,
            pending_toc.get("toc_range"),
        )
        return None
    resolve_nodes, skeleton_anchor, _finalized = finalize_calibration_result(
        result=phase1,
        entries=list(pending_toc.get("toc_with_level") or []),
        toc_hierarchies=[pending_toc],
        ctx=ctx,
        page_count=toc_scope_end,
        page_texts=page_texts,
        body_pages=toc_body_pages,
        nodes=nodes,
    )
    if evidenced_physical_span(skeleton_anchor.match_overrides) is None:
        logger.info(
            "{} pending TOC toc_range={}: no evidenced pages, unresolvable",
            _LOG_PREFIX,
            pending_toc.get("toc_range"),
        )
        return {
            "toc": pending_toc,
            "relationship": "unresolvable",
        }
    return {
        "toc": pending_toc,
        "nodes": [serialize_title_node(node) for node in resolve_nodes],
        "skeleton_anchor": serialize_skeleton_anchor(skeleton_anchor),
    }


def _calibrate_pending_tocs(
    *,
    pending: list[dict[str, Any]],
    nesting: PendingTocNesting,
    ctx: ToolContext,
    page_texts: dict[int, str],
    page_count: int,
    body_pages: list[int],
) -> list[dict[str, Any]]:
    """Calibrate every unpaired pending TOC, each within the scope its nesting gives."""
    indices = nesting.calibrated_indices()
    if not indices:
        return []

    from gevent.pool import Pool as GeventPool

    pool_size = min(TITLE_LOCATE_CONCURRENCY, len(indices))
    logger.info(
        "{} pending TOC calibration: count={} concurrency={}",
        _LOG_PREFIX,
        len(indices),
        pool_size,
    )
    pool = GeventPool(size=pool_size)
    jobs = [
        pool.spawn(
            _calibrate_one_pending_toc,
            pending_toc=pending[index],
            toc_scope_end=nesting.scope_end(
                index,
                pending=pending,
                page_count=page_count,
            ),
            ctx=fork_tool_context(ctx),
            page_texts=page_texts,
            body_pages=body_pages,
        )
        for index in indices
    ]
    pool.join()

    records: list[dict[str, Any]] = []
    for job in jobs:
        try:
            record = job.get()
        except Exception as exc:
            logger.warning("{} pending TOC calibration job failed: {}", _LOG_PREFIX, exc)
            continue
        if record is not None:
            records.append(record)
    return records


