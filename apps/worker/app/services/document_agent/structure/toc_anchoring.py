"""Profile-time TOC anchoring: run existing calibration after TOC extract."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from loguru import logger

from app.services.document_agent.manifest import ToolContext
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
)
from app.services.document_agent.structure.toc_nesting import PendingTocNesting, nest_pending_tocs
from app.services.document_parser.structure.body_boundary import normalize_heading_label

_LOG_PREFIX = "[profile.toc_anchoring]"
PENDING_TOC_CALIBRATION_CONCURRENCY = 10


def fork_ctx_for_pending(ctx: ToolContext) -> ToolContext:
    """Shallow-fork ctx for one pending TOC job.

    Shares ``page_full_text_cache`` and other blackboard fields by reference;
    isolates ``page_text_search_view`` so concurrent strip/grep cannot race.
    """
    return ToolContext(
        pdf_path=ctx.pdf_path,
        job_id=ctx.job_id,
        blackboard=replace(ctx.blackboard, page_text_search_view=None),
        trace=ctx.trace,
        output_dir=ctx.output_dir,
        settings=ctx.settings,
    )


def run_toc_anchoring(ctx: ToolContext) -> None:
    """Anchor TOC structure onto the profile blackboard.

    Outline is one route inside this stage: when bookmarks survive self-check and
    beat the confirmed printed TOC pages on coverage, anchor from outline with
    physical overrides (no calibrate VLM). Otherwise keep the extracted TOC tree
    and run the existing VLM calibration path.

    Before calibration the pending TOCs are nested under the primary and each
    other; paired duplicates skip calibration, and each other pending TOC
    calibrates within the scope its nesting gives. After calibration (primary +
    unpaired pending), each forest runs global paged-leaf rehome, then
    relationships are set (nesting first, evidenced spans for equal-span copies
    and unanswered nesting checks) and contained forests are grafted. Blackboard writes happen only
    after that sequence.

    Unnumbered TOCs skip all of that; they are kept only for their TOC pages.
    """
    from app.services.document_agent.calibration.orchestrator import (
        anchor_hierarchy,
    )

    page_count = int(ctx.blackboard.page_count or 0)
    if page_count <= 0:
        return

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
        return

    if unnumbered:
        logger.info(
            "{} unnumbered TOCs kept, not anchored: {}",
            _LOG_PREFIX,
            [hierarchy.get("toc_range") for hierarchy in unnumbered],
        )
    if not hierarchies:
        return

    filename = Path(ctx.pdf_path).name
    primary, pending, _summary = select_global_toc_hierarchies(
        hierarchies=hierarchies,
        filename=filename,
    )
    if not primary:
        return
    nodes = extract_toc_nodes(primary)
    if not nodes:
        return

    nodes = collapse_intermediate_single_child_chains(nodes)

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

    # scope-local TOC pre-pass: future hook (no-op this period)
    resolve_nodes, skeleton_anchor = _rehome_calibrated_forest(
        resolve_nodes,
        skeleton_anchor,
        toc_pages=toc_pages,
    )
    _rehome_pending_records(pending_records, toc_pages=toc_pages)

    if pending_records:
        _assign_toc_relationships(
            nesting=nesting,
            pending=pending,
            pending_records=pending_records,
            root_anchor=skeleton_anchor,
            root_toc=primary[0],
        )
        resolve_nodes, skeleton_anchor = _graft_contained_pending(
            resolve_nodes=resolve_nodes,
            skeleton_anchor=skeleton_anchor,
            pending_records=pending_records,
            page_count=page_count,
            section_start_pages=section_start_pages(toc_pages, page_count),
        )
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(skeleton_anchor)
    ctx.blackboard.skeleton_nodes = [
        serialize_title_node(node) for node in resolve_nodes
    ]
    ctx.blackboard.pending_skeleton_anchors = pending_records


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
    TOCs that can be anchored (unnumbered TOC pages left out). With none, the
    outline wins without a judge call.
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

    kept, _dropped = verify_entries(
        flatten_outline_entries(roots),
        page_texts,
    )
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
        toc_pages=toc_pages,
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
    toc_pages: list[int] | None = None,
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
    overrides = physical_page_overrides(hierarchies, source=source)
    resolve_nodes, skeleton_anchor = anchor_hierarchy_from_offset(
        nodes=nodes,
        offset_hint=0,
        calibration_overrides=overrides,
        page_texts=page_texts,
        body_pages=body_pages,
        page_count=page_count,
        ctx=ctx,
    )
    skeleton_anchor = replace(skeleton_anchor, source=source)
    # scope-local TOC pre-pass: future hook (no-op this period)
    resolve_nodes, skeleton_anchor = _rehome_calibrated_forest(
        resolve_nodes,
        skeleton_anchor,
        toc_pages=toc_pages,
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


def _rehome_calibrated_forest(
    nodes: list[TitleNode],
    skeleton_anchor: SkeletonAnchor,
    *,
    toc_pages: list[int] | None = None,
) -> tuple[list[TitleNode], SkeletonAnchor]:
    from app.services.document_agent.structure.toc_rehome import rehome_skeleton_forest

    rehomed_nodes, rehomed_anchor, _events = rehome_skeleton_forest(
        nodes,
        skeleton_anchor,
        toc_pages=toc_pages,
    )
    return rehomed_nodes, rehomed_anchor


def _rehome_pending_records(
    pending_records: list[dict[str, Any]],
    *,
    toc_pages: list[int] | None = None,
) -> None:
    from app.services.document_agent.structure.toc_rehome import rehome_skeleton_forest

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
        rehomed_nodes, rehomed_anchor, _events = rehome_skeleton_forest(
            nodes,
            deserialize_skeleton_anchor(anchor_raw),
            toc_pages=toc_pages,
        )
        record["nodes"] = [serialize_title_node(node) for node in rehomed_nodes]
        record["skeleton_anchor"] = serialize_skeleton_anchor(rehomed_anchor)


def physical_page_overrides(
    hierarchies: list[dict[str, Any]],
    *,
    source: TitleMatchSource,
) -> dict[tuple[str, ...], TitleMatch]:
    """Build path→physical TitleMatch from rows carrying ``physical_page``."""
    overrides: dict[tuple[str, ...], TitleMatch] = {}
    for hierarchy in hierarchies:
        entries = hierarchy.get("toc_with_level") or []
        if not isinstance(entries, list):
            continue
        stack: list[tuple[int, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            title = normalize_heading_label(str(entry.get("heading") or ""))
            if not title or len(title) < 2:
                continue
            try:
                level = int(entry.get("level") or 1)
            except (TypeError, ValueError):
                level = 1
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            path = tuple(item[1] for item in stack)
            raw_page = entry.get("physical_page")
            if raw_page is None:
                continue
            try:
                page = int(raw_page)
            except (TypeError, ValueError):
                continue
            if page < 1:
                continue
            overrides[path] = TitleMatch(
                page=page,
                source=source,
                matched_line="",
                candidates=[page],
            )
    return overrides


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


def find_tightest_containing_host(
    candidate_span: tuple[int, int],
    hosts: list[tuple[Any, tuple[int, int]]],
) -> Any | None:
    """Return host key whose evidenced span tightly covers ``candidate_span``."""
    best_key: Any | None = None
    best_size: int | None = None
    c0, c1 = candidate_span
    if c0 > c1:
        return None
    for key, (h0, h1) in hosts:
        if h0 <= c0 and c1 <= h1 and (h0, h1) != (c0, c1):
            size = h1 - h0
            if best_size is None or size < best_size:
                best_size = size
                best_key = key
    return best_key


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


def _toc_range_for_host(
    *,
    host_key: Any,
    root_toc: dict[str, Any] | None,
    pending_records: list[dict[str, Any]],
) -> list[Any]:
    if host_key == "root":
        return list((root_toc or {}).get("toc_range") or [])
    if isinstance(host_key, int) and 0 <= host_key < len(pending_records):
        toc = pending_records[host_key].get("toc")
        if isinstance(toc, dict):
            return list(toc.get("toc_range") or [])
    return []


def _assign_toc_relationships(
    *,
    nesting: PendingTocNesting,
    pending: list[dict[str, Any]],
    pending_records: list[dict[str, Any]],
    root_anchor: SkeletonAnchor,
    root_toc: dict[str, Any],
) -> None:
    """Set each calibrated pending record's relationship.

    1. A TOC whose evidenced span equals the root's or an earlier unpaired
       TOC's is a paired copy of it.
    2. A nested TOC takes its parent from the nesting. A parent with no forest
       to graft into (failed, unresolvable or paired) passes its sub-TOCs up to
       the nearest ancestor that has one.
    3. A TOC whose nesting check gave no answer is placed by evidenced spans:
       under the TOC whose span most tightly contains its own, else at
       document level.
    """
    root_span = evidenced_physical_span(root_anchor.match_overrides)
    spans: list[tuple[int, int] | None] = []
    for record in pending_records:
        span: tuple[int, int] | None = None
        if record.get("relationship") not in {"paired", "unresolvable"}:
            span = evidenced_physical_span(
                deserialize_skeleton_anchor(record["skeleton_anchor"]).match_overrides
            )
            if span is None:
                record["relationship"] = "unresolvable"
        spans.append(span)

    for index, record in enumerate(pending_records):
        span = spans[index]
        if span is None:
            continue
        equal_host: Any = None
        if span == root_span:
            equal_host = "root"
        else:
            equal_host = next(
                (
                    earlier
                    for earlier in range(index)
                    if spans[earlier] == span
                    and pending_records[earlier].get("relationship") != "paired"
                ),
                None,
            )
        if equal_host is None:
            continue
        host_range = _toc_range_for_host(
            host_key=equal_host,
            root_toc=root_toc,
            pending_records=pending_records,
        )
        record["relationship"] = "paired"
        record["host"] = equal_host
        record["paired_with_range"] = host_range
        record["paired_reason"] = "equal evidenced physical span"
        toc = record.get("toc")
        if isinstance(toc, dict):
            toc["paired_with_range"] = list(host_range)
        _log_relationship(record)

    def has_forest(index: int) -> bool:
        return pending_records[index].get("relationship") not in {
            "paired",
            "unresolvable",
        }

    record_index = {
        id(record.get("toc")): index for index, record in enumerate(pending_records)
    }

    def forest_index(pending_index: int) -> int | None:
        index = record_index.get(id(pending[pending_index]))
        if index is None or not has_forest(index):
            return None
        return index

    for pending_index, parent in nesting.parents.items():
        index = forest_index(pending_index)
        if index is None:
            continue
        while isinstance(parent, int) and forest_index(parent) is None:
            parent = nesting.parents[parent]
        host = forest_index(parent) if isinstance(parent, int) else parent
        _set_nesting(pending_records[index], host=host)

    hosts: list[tuple[Any, tuple[int, int]]] = []
    if root_span is not None:
        hosts.append(("root", root_span))
    for index, span in enumerate(spans):
        if span is not None and has_forest(index):
            hosts.append((index, span))
    for pending_index in sorted(nesting.unknown):
        index = forest_index(pending_index)
        if index is None:
            continue
        span = spans[index]
        if span is None:
            continue
        host = find_tightest_containing_host(
            span,
            [(key, host_span) for key, host_span in hosts if key != index],
        )
        _set_nesting(pending_records[index], host=host)


def _set_nesting(record: dict[str, Any], *, host: Any) -> None:
    """Contained under ``host`` (``"root"`` or a record index), or parallel when None."""
    if host is None:
        record["relationship"] = "parallel"
        record.pop("host", None)
    else:
        record["relationship"] = "contained"
        record["host"] = host
    _log_relationship(record)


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

    nodes = extract_toc_nodes([pending_toc])
    if not nodes:
        return None
    nodes = collapse_intermediate_single_child_chains(nodes)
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

    pool_size = min(PENDING_TOC_CALIBRATION_CONCURRENCY, len(indices))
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
            ctx=fork_ctx_for_pending(ctx),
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


def _host_depth(pending_records: list[dict[str, Any]], index: int) -> int:
    """Number of pending hosts above a record; a ``"root"`` host counts as none."""
    depth = 0
    host = pending_records[index].get("host")
    while isinstance(host, int):
        depth += 1
        host = pending_records[host].get("host")
    return depth


def _graft_contained_pending(
    *,
    resolve_nodes: list[TitleNode],
    skeleton_anchor: SkeletonAnchor,
    pending_records: list[dict[str, Any]],
    page_count: int,
    section_start_pages: list[int],
) -> tuple[list[TitleNode], SkeletonAnchor]:
    from app.services.document_agent.structure.toc_graft import graft_contained_toc

    pending_forests: dict[int, tuple[list[TitleNode], dict[tuple[str, ...], TitleMatch]]] = {}
    contained_order: list[tuple[int, int]] = []
    for index, record in enumerate(pending_records):
        if record.get("relationship") != "contained":
            continue
        nodes_raw = record.get("nodes") or []
        anchor_raw = record.get("skeleton_anchor")
        if not isinstance(anchor_raw, dict) or not nodes_raw:
            continue
        contained_nodes = [
            deserialize_title_node(node) for node in nodes_raw if isinstance(node, dict)
        ]
        if not contained_nodes:
            continue
        contained_anchor = deserialize_skeleton_anchor(anchor_raw)
        if evidenced_physical_span(contained_anchor.match_overrides) is None:
            continue
        pending_forests[index] = (
            contained_nodes,
            dict(contained_anchor.match_overrides),
        )
        # Deepest first, so a sub-TOC is in its host's forest before the host
        # itself is grafted.
        contained_order.append((-_host_depth(pending_records, index), index))

    for index, record in enumerate(pending_records):
        if index in pending_forests:
            continue
        if record.get("relationship") not in {"parallel", "contained"}:
            continue
        nodes_raw = record.get("nodes") or []
        anchor_raw = record.get("skeleton_anchor")
        if not isinstance(anchor_raw, dict) or not nodes_raw:
            continue
        host_nodes = [
            deserialize_title_node(node) for node in nodes_raw if isinstance(node, dict)
        ]
        if not host_nodes:
            continue
        pending_forests[index] = (
            host_nodes,
            dict(deserialize_skeleton_anchor(anchor_raw).match_overrides),
        )

    contained_order.sort()
    nodes = resolve_nodes
    overrides = dict(skeleton_anchor.match_overrides)

    for _depth, index in contained_order:
        record = pending_records[index]
        forest = pending_forests.get(index)
        if forest is None:
            continue
        contained_nodes, contained_overrides = forest
        host = record.get("host")
        if host == "root":
            grafted = graft_contained_toc(
                primary_nodes=nodes,
                primary_overrides=overrides,
                contained_nodes=contained_nodes,
                contained_overrides=contained_overrides,
                page_count=page_count,
                section_start_pages=section_start_pages,
            )
            nodes = grafted.nodes
            overrides = grafted.match_overrides
            record["grafted"] = True
            record["graft"] = grafted.events
            continue
        if not isinstance(host, int) or host not in pending_forests:
            record["relationship"] = "parallel"
            record.pop("host", None)
            record.pop("grafted", None)
            record.pop("graft", None)
            continue
        host_nodes, host_overrides = pending_forests[host]
        grafted = graft_contained_toc(
            primary_nodes=host_nodes,
            primary_overrides=host_overrides,
            contained_nodes=contained_nodes,
            contained_overrides=contained_overrides,
            page_count=page_count,
            section_start_pages=section_start_pages,
        )
        pending_forests[host] = (grafted.nodes, grafted.match_overrides)
        host_record = pending_records[host]
        host_record["nodes"] = [
            serialize_title_node(node) for node in grafted.nodes
        ]
        host_anchor = deserialize_skeleton_anchor(
            host_record.get("skeleton_anchor") or {}
        )
        host_record["skeleton_anchor"] = serialize_skeleton_anchor(
            replace(host_anchor, match_overrides=grafted.match_overrides)
        )
        record["grafted"] = True
        record["graft"] = grafted.events

    return nodes, replace(skeleton_anchor, match_overrides=overrides)
