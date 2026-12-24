"""Phase-2 completion aligned with production anchoring.

After Phase-1 returns candidate regime offsets, this module:
1. Builds TitleNodes the same way production does
2. Runs Phase-2 **per regime** (prune → bulk/bisect → recalibrate)
3. Merges physical-page ``match_overrides`` across regimes
4. Backfills printed-page nodes, runs unified null-page ReAct, then final prune

Returns production ``SkeletonAnchor`` plus regime diagnostics for debug payloads.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from loguru import logger

from app.services.document_agent.calibration.types import (
    CalibrationRegime,
    CalibrationResult,
)
from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    classify_page_number_kind,
    extract_toc_nodes,
    iter_leaf_title_nodes,
    normalize_page_kind,
    parse_printed_page,
)
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    apply_null_page_locates_and_prune,
    prune_unanchored_toc_leaves,
)
from app.services.document_agent.structure import anchoring_primitives as _anchoring

# Re-export under prior names so existing imports keep working.
normalize_kind = normalize_page_kind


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
    """Forward to production Phase-2 anchoring."""
    return _anchoring.offset_guided_anchoring(
        nodes=nodes,
        offset=offset,
        ctx=ctx,
        page_count=page_count,
        calibration_overrides=calibration_overrides,
        body_pages=body_pages,
        body_start_page=body_start_page,
        searched=searched,
    )

def pick_primary_offset(result: CalibrationResult) -> int | None:
    """Prefer decimal-regime candidate offset; else first regime with an offset."""
    for regime in result.regimes:
        if normalize_kind(regime.kind) == "decimal" and regime.offset is not None:
            return int(regime.offset)
    for regime in result.regimes:
        if regime.offset is not None:
            return int(regime.offset)
    return None


def seed_overrides_from_samples(
    *,
    result: CalibrationResult,
    nodes: list[Any],
) -> dict[tuple[str, ...], TitleMatch]:
    """Map Phase-1 confirmed samples onto leaf paths when titles match."""
    paths_by_title: dict[str, list[tuple[str, ...]]] = {}
    for path, node in iter_leaf_title_nodes(nodes):
        paths_by_title.setdefault(node.title, []).append(path)

    overrides: dict[tuple[str, ...], TitleMatch] = {}
    for regime in result.regimes:
        for sample in regime.samples:
            if sample.physical is None or not sample.title:
                continue
            title = sample.title.strip()
            paths = paths_by_title.get(title)
            if paths is None:
                paths = next(
                    (values for name, values in paths_by_title.items() if name.lower() == title.lower()),
                    [],
                )
            if len(paths) != 1:
                # Title-only samples cannot distinguish repeated leaves.
                continue
            overrides[paths[0]] = TitleMatch(
                page=int(sample.physical),
                source="inspect_vlm",
                matched_line="",
                candidates=[int(sample.physical)],
                evidence={
                    "calibration": True,
                    "method": "phase1_title_locate",
                    "regime_kind": regime.kind,
                },
            )
    return overrides


def unfound_probe_paths(
    *,
    result: CalibrationResult,
    nodes: list[TitleNode],
) -> set[tuple[str, ...]]:
    """Leaf paths of the titles Phase-1 searched for an offset and did not find.

    A probe is the first leaf of its numbering with its title and printed
    page (``_regime_buckets``). Its own search ended without a page, so no
    offset gives it one.
    """
    leaves = iter_leaf_title_nodes(nodes)
    paths: set[tuple[str, ...]] = set()
    for probe in result.unfound_probes:
        kind = normalize_kind(probe.kind)
        path = next(
            (
                path
                for path, node in leaves
                if node.title == probe.title
                and node.printed_page == probe.printed
                and normalize_kind(node.page_kind or "") == kind
            ),
            None,
        )
        if path is not None:
            paths.add(path)
    return paths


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
            rows.extend(
                _iter_all_title_nodes(node.children, parent_titles=path)
            )
    return rows


def flat_toc_entries(toc_hierarchies: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for hierarchy in toc_hierarchies or []:
        raw = hierarchy.get("toc_with_level") if isinstance(hierarchy, dict) else None
        if isinstance(raw, list):
            entries.extend(e for e in raw if isinstance(e, dict))
    return entries


def _entry_titles_for_regime(
    *,
    regime: CalibrationRegime,
    entries: list[dict[str, Any]],
) -> set[str] | None:
    """Titles belonging to this regime; None means fall back to page_kind match."""
    from app.services.document_parser.structure.body_boundary import (
        normalize_heading_label,
    )

    kind = normalize_kind(regime.kind)
    indices = list(regime.entry_indices or [])
    if not indices and entries:
        indices = [
            idx
            for idx, entry in enumerate(entries)
            if classify_page_number_kind(entry.get("page_number")) == kind
        ]
    if not indices:
        return None
    titles: set[str] = set()
    for idx in indices:
        if idx < 0 or idx >= len(entries):
            continue
        heading = entries[idx].get("heading")
        title = normalize_heading_label(str(heading or ""))
        if title:
            titles.add(title)
    return titles or None


def _leaf_in_regime(
    node: TitleNode,
    *,
    kind: str,
    entry_titles: set[str] | None,
) -> bool:
    if entry_titles is not None:
        return node.title in entry_titles
    leaf_kind = normalize_kind(node.page_kind or classify_page_number_kind(node.printed_label))
    return leaf_kind == kind


def project_nodes_for_regime(
    nodes: list[TitleNode],
    *,
    kind: str,
    entry_titles: set[str] | None,
    unfound: set[tuple[str, ...]],
) -> list[TitleNode]:
    """Copy tree: only this regime's leaves keep a parsed ``printed_page``.

    The leaves at the ``unfound`` paths (``unfound_probe_paths``) keep none.
    """

    def walk(node: TitleNode, parent_titles: tuple[str, ...]) -> TitleNode:
        path = (*parent_titles, node.path_segment)
        children = [walk(child, path) for child in node.children]
        if node.children:
            return replace(node, children=children)
        if path in unfound or not _leaf_in_regime(
            node, kind=kind, entry_titles=entry_titles
        ):
            return replace(node, printed_page=None, children=[])
        printed = node.printed_page
        if printed is None and node.printed_label is not None:
            printed = parse_printed_page(node.printed_label, kind=kind)
        return replace(
            node,
            printed_page=printed,
            page_kind=kind,
            children=[],
        )

    return [walk(node, ()) for node in nodes]


def prune_regime_out_of_scope(
    nodes: list[TitleNode],
    *,
    kind: str,
    entry_titles: set[str] | None,
    offset: int,
    page_count: int,
) -> tuple[list[TitleNode], int]:
    """Drop only this regime's leaves whose printed+offset falls outside the PDF."""
    removed = 0

    def prune(node: TitleNode) -> TitleNode | None:
        nonlocal removed
        if not node.children:
            if _leaf_in_regime(node, kind=kind, entry_titles=entry_titles):
                printed = node.printed_page
                if printed is None and node.printed_label is not None:
                    printed = parse_printed_page(node.printed_label, kind=kind)
                if printed is not None:
                    expected = printed + offset
                    if expected < 1 or expected > page_count:
                        removed += 1
                        return None
                return replace(node, printed_page=printed)
            return node
        children: list[TitleNode] = []
        for child in node.children:
            kept = prune(child)
            if kept is not None:
                children.append(kept)
        if not children:
            removed += 1
            return None
        return replace(node, children=children)

    out: list[TitleNode] = []
    for node in nodes:
        kept = prune(node)
        if kept is not None:
            out.append(kept)
    return out, removed


def anchor_hierarchy_from_regimes(
    *,
    nodes: list[TitleNode],
    result: CalibrationResult,
    entries: list[dict[str, Any]] | None,
    page_texts: dict[int, str],
    body_pages: list[int],
    page_count: int,
    ctx: ToolContext | None,
) -> tuple[list[TitleNode], SkeletonAnchor]:
    """Phase-2: per-regime offset bulk/bisect, then merge physical overrides.

    A probe Phase-1 did not find is left out of every regime's leaves, so it
    ends as any leaf that was searched and not found does.
    """
    flat_entries = list(entries or [])
    unfound = unfound_probe_paths(result=result, nodes=nodes)
    seed = seed_overrides_from_samples(result=result, nodes=nodes)
    merged: dict[tuple[str, ...], TitleMatch] = dict(seed)
    searched_titles: set[tuple[str, ...]] = {*unfound, *seed}
    working = nodes
    total_pruned = 0
    regime_bulk = 0

    usable_regimes = [
        regime
        for regime in result.regimes
        if regime.offset is not None
    ]

    for regime in usable_regimes:
        kind = normalize_kind(regime.kind)
        offset = int(regime.offset)  # type: ignore[arg-type]
        entry_titles = _entry_titles_for_regime(regime=regime, entries=flat_entries)
        if not working:
            continue

        projected = project_nodes_for_regime(
            working, kind=kind, entry_titles=entry_titles, unfound=unfound
        )
        regime_paths = {
            path
            for path, node in iter_leaf_title_nodes(projected)
            if node.printed_page is not None
        }
        regime_seed = {
            path: match
            for path, match in seed.items()
            if path in regime_paths
        }

        if ctx is None:
            # Offline: still apply deterministic printed+offset for this regime.
            from app.services.document_agent.structure.anchoring_primitives import (
                bulk_offset_matches,
            )

            working, pruned = prune_regime_out_of_scope(
                working,
                kind=kind,
                entry_titles=entry_titles,
                offset=offset,
                page_count=page_count,
            )
            total_pruned += pruned
            projected = project_nodes_for_regime(
                working, kind=kind, entry_titles=entry_titles, unfound=unfound
            )
            leaves = [
                (path, node)
                for path, node in iter_leaf_title_nodes(projected)
                if node.printed_page is not None
            ]
            if leaves:
                matches = bulk_offset_matches(
                    leaves, offset, page_count=page_count
                )
                matches.update(regime_seed)
                merged.update(matches)
                regime_bulk += len(matches)
            continue

        body_start_page = min(body_pages) if body_pages else 1
        matches = offset_guided_anchoring(
            nodes=projected,
            offset=offset,
            ctx=ctx,
            page_count=page_count,
            calibration_overrides=regime_seed,
            body_pages=body_pages,
            body_start_page=body_start_page,
            searched=searched_titles,
        )
        if matches:
            merged.update(matches)
            regime_bulk += len(
                {
                    path
                    for path in matches
                    if path in regime_paths or path in regime_seed
                }
            )
            logger.info(
                "[calibration.phase2] regime={} offset={} anchored={}",
                kind,
                offset,
                len(matches),
            )
        elif regime_seed:
            merged.update(regime_seed)
            logger.info(
                "[calibration.phase2] regime={} offset={} seed_only={}",
                kind,
                offset,
                len(regime_seed),
            )

    # Capture parent identity before prune so empty shells retain ``kind=parent``.
    structural_parent_paths = {
        path
        for path, node in _iter_all_title_nodes(working)
        if node.children
    }
    # Failed printed-page leaves → drop; keep null-page nodes for ReAct.
    working, unanchored_removed = prune_unanchored_toc_leaves(
        working,
        match_overrides=merged,
        keep_null_page_nodes=True,
    )
    total_pruned += unanchored_removed
    if working:
        surviving_paths = {
            path
            for path, _node in _iter_all_title_nodes(working)
        }
        merged = {
            path: match
            for path, match in merged.items()
            if path in surviving_paths
        }

    (
        working,
        match_overrides,
        null_page_report,
        failed_null_removed,
        pre_react_override_count,
    ) = apply_null_page_locates_and_prune(
        nodes=working,
        toc_nodes=nodes,
        match_overrides=merged,
        body_pages=body_pages,
        page_count=page_count,
        ctx=ctx,
        structural_parent_paths=structural_parent_paths,
    )
    total_pruned += failed_null_removed

    # Freeze bulk after printed backfill and before ReAct (ReAct hits stay out).
    bulk_count = pre_react_override_count if regime_bulk > 0 else 0

    primary = pick_primary_offset(result)
    if primary is None and usable_regimes:
        primary = int(usable_regimes[0].offset)  # type: ignore[arg-type]

    if primary is None:
        offset_status = "failed" if ctx is not None else "skipped"
    else:
        offset_status = "ok"

    locate_method = (
        "offset_guided_bulk"
        if match_overrides and (regime_bulk > 0 or seed)
        else "offset_only"
    )

    return working, SkeletonAnchor(
        offset=primary,
        offset_status=offset_status,
        match_overrides=match_overrides,
        null_page_report=null_page_report,
        bulk_count=bulk_count,
        pruned_count=total_pruned,
        locate_method=locate_method,
        searched_titles=searched_titles,
    )


def finalize_calibration_result(
    *,
    result: CalibrationResult,
    entries: list[dict[str, Any]],
    toc_hierarchies: list[dict[str, Any]],
    ctx: ToolContext | None,
    page_count: int,
    page_texts: dict[int, str] | None = None,
    body_pages: list[int] | None = None,
    nodes: list[TitleNode] | None = None,
) -> tuple[list[TitleNode], SkeletonAnchor, CalibrationResult]:
    """Run production multi-regime Phase-2 from candidate offsets."""
    texts = dict(page_texts or {})
    bodies = list(body_pages or sorted(texts.keys()) or list(range(1, page_count + 1)))
    if nodes is None:
        from app.services.document_agent.structure.hierarchy_locator import (
            collapse_intermediate_single_child_chains,
        )

        nodes = collapse_intermediate_single_child_chains(
            extract_toc_nodes(toc_hierarchies)
        )

    working, anchor = anchor_hierarchy_from_regimes(
        nodes=nodes,
        result=result,
        entries=entries or flat_toc_entries(toc_hierarchies),
        page_texts=texts,
        body_pages=bodies,
        page_count=page_count,
        ctx=ctx,
    )
    logger.info(
        "[calibration.completion] offset={} status={} bulk={} pruned={} nodes={} regimes={}",
        anchor.offset,
        anchor.offset_status,
        anchor.bulk_count,
        anchor.pruned_count,
        len(working),
        len(result.regimes),
    )

    notes_parts = [result.notes] if result.notes else []
    notes_parts.append(
        f"phase2 production locate_method={anchor.locate_method} "
        f"bulk={anchor.bulk_count}"
    )
    finalized = CalibrationResult(
        status="ok" if anchor.offset_status == "ok" and anchor.bulk_count > 0 else "failed",
        regimes=list(result.regimes),
        offset=anchor.offset,
        offset_status=anchor.offset_status,
        tool_calls=result.tool_calls,
        notes="; ".join(p for p in notes_parts if p),
        failure_kind=result.failure_kind,
        region_index=result.region_index,
        unfound_probes=list(result.unfound_probes),
        scans=list(result.scans),
    )
    return working, anchor, finalized
