"""Fine-grained hierarchy builder for page-memory native hierarchy (Step 3).

Page-memory candidates are already confirmed visual headings from PDF/PPT pages.
They must not run through the chunk-track heading executor, whose compact/body
row semantics are designed for raw text.  This module calls a dedicated
``page-memory-hierarchy`` prompt and builds deeper ``SectionSkeleton`` entries
under each coarse TOC leaf.

Boundary trimming is code-side: VLM extracts all outline titles in reading
order; ``_collect_candidates`` drops titles at/before the coarse start anchor
and at/after the next-skeleton end anchor. If the end anchor is missing,
candidates on the scan boundary page are dropped (page-level fallback).
"""

from __future__ import annotations

import os
import re
from typing import Any

from loguru import logger

from app.services.document_parser.structure.body_boundary import normalize_match_text
from app.services.page_memory.page_tagger import PageTagResult
from app.services.page_memory.hierarchy_level_resolver import PageHierarchyLevelResolver
from app.services.page_memory.skeleton_extractor import SectionSkeleton, sibling_labels
from app.services.page_memory._utils import (
    is_document_prefix,
    is_toc_node,
    page_scope_info,
    sort_skeletons,
)
from shared.services.ai.llm_overrides import get_text_client
from shared.services.chunks.path_segments import (
    append_document_path,
    split_escaped_document_path,
)


EndTitleAnchor = str | list[str] | tuple[str, ...] | None


def refine_fat_leaf_skeletons(
    *,
    coarse_skeletons: list[SectionSkeleton],
    tag_results: list[PageTagResult],
    fat_leaf_pages: set[int],
    next_title_by_path: dict[str, EndTitleAnchor] | None = None,
    model_name: str | None = None,
    max_tokens: int = 2000,
    max_depth: int = 6,
    trace_recorder: Any | None = None,
) -> list[SectionSkeleton]:
    """Refine coarse TOC leaf skeletons using VLM-observed title candidates.

    For each coarse skeleton that overlaps fat-leaf pages:
    1. Collect ``observed_titles`` in reading order and trim by start/end
       coarse anchors (tail miss → drop the boundary page).
    2. Ask the page-memory hierarchy prompt to assign relative levels.
    3. Rebuild the nested tree and graft it under the coarse leaf.

    Thin leaves (not in ``fat_leaf_pages``) are passed through unchanged.
    """
    if not fat_leaf_pages:
        return coarse_skeletons

    next_map = next_title_by_path or {}
    refined: list[SectionSkeleton] = []

    for index, skeleton in enumerate(coarse_skeletons):
        if is_document_prefix(skeleton) or is_toc_node(skeleton):
            refined.append(skeleton)
            continue
        exclusive_end = _exclusive_end(coarse_skeletons, index)
        skel_pages = set(range(skeleton.start_page, exclusive_end + 1))
        overlap = skel_pages & fat_leaf_pages

        if not overlap:
            refined.append(skeleton)
            continue

        end_title = next_map.get(skeleton.section_path)
        candidates = _collect_candidates(
            skeleton=skeleton,
            exclusive_end=exclusive_end,
            tag_results=tag_results,
            fat_leaf_pages=fat_leaf_pages,
            start_title=skeleton.title,
            end_title=end_title,
        )

        if not candidates:
            refined.append(skeleton)
            continue

        deeper = _run_hierarchy_on_candidates(
            candidates=candidates,
            skeleton=skeleton,
            scan_end_page=exclusive_end,
            model_name=model_name,
            max_tokens=max_tokens,
            max_depth=max_depth,
            trace_recorder=trace_recorder,
        )

        if deeper:
            # The first observed heading may start after the coarse section's
            # opening body pages. Keep its parent so assembly owns that prefix.
            if deeper[0].start_page > skeleton.start_page:
                refined.append(skeleton)
            refined.extend(deeper)
        else:
            refined.append(skeleton)

    logger.info(
        "[page_memory.fine_hierarchy] refined {} → {} skeletons ({} fat-leaf pages)",
        len(coarse_skeletons),
        len(refined),
        len(fat_leaf_pages),
    )
    return refined


def compute_fat_leaf_pages(
    skeletons: list[SectionSkeleton],
    min_pages: int,
    toc_pages: list[int] | None = None,
) -> set[int]:
    """Compute the set of page indices belonging to fat-leaf sections.

    A "fat leaf" is a coarse skeleton (TOC leaf node) whose page range
    exceeds ``min_pages``.  Only these pages get VLM title detection.

    Uses exclusive end boundaries when sibling starts are visible in
    ``skeletons``. For single-leaf scopes the closed ``end_page`` is used,
    which includes the shared boundary page with the next leaf.

    ``toc_pages`` are excluded from both the fat span test and the returned
    page set (same body-page rule as scope processing).
    """
    excluded = {int(page) for page in (toc_pages or [])}
    fat_pages: set[int] = set()
    for idx, skel in enumerate(skeletons):
        if is_document_prefix(skel) or is_toc_node(skel):
            continue
        exclusive_end = _exclusive_end(skeletons, idx)
        body_pages = [
            page
            for page in range(skel.start_page, exclusive_end + 1)
            if page not in excluded
        ]
        if len(body_pages) > min_pages:
            fat_pages.update(body_pages)
    return fat_pages


def build_next_title_by_path(
    skeletons: list[SectionSkeleton],
) -> dict[str, EndTitleAnchor]:
    """Map each skeleton ``section_path`` to the next boundary title(s) in reading order.

    Order matches ``sort_skeletons``: by ``start_page`` only, stable so
    same-page relative order (TOC emit / parent-before-child) is preserved.
    When the next skeleton crosses into a new ancestor subtree whose parent
    started on the same page as its first child (so no ``parent_self_only``
    skeleton was emitted), every newly entered ancestor title along that path
    is included alongside the next leaf title so boundary pages stop at the
    parent heading too.
    """
    ordered = sort_skeletons(skeletons)
    next_map: dict[str, EndTitleAnchor] = {}
    for index, skeleton in enumerate(ordered):
        if index + 1 >= len(ordered):
            next_map[str(skeleton.section_path)] = None
            continue
        next_skel = ordered[index + 1]
        anchors = _transition_boundary_titles(skeleton, next_skel)
        if not anchors:
            next_map[str(skeleton.section_path)] = None
        elif len(anchors) == 1:
            next_map[str(skeleton.section_path)] = anchors[0]
        else:
            next_map[str(skeleton.section_path)] = anchors
    return next_map


def _transition_boundary_titles(
    current: SectionSkeleton,
    following: SectionSkeleton,
) -> list[str]:
    cur_parts = [
        p.strip()
        for p in split_escaped_document_path(str(current.section_path or ""))
        if p.strip()
    ]
    nxt_parts = [
        p.strip()
        for p in split_escaped_document_path(str(following.section_path or ""))
        if p.strip()
    ]
    common = 0
    while (
        common < len(cur_parts)
        and common < len(nxt_parts)
        and cur_parts[common] == nxt_parts[common]
    ):
        common += 1
    titles: list[str] = []
    seen: set[str] = set()
    # Skip document filename segment at index 0.
    overrides = following.evidence.get("section_title_overrides", {})
    for segment in nxt_parts[max(common, 1) :]:
        part = overrides.get(segment, segment)
        if part and part not in seen:
            seen.add(part)
            titles.append(part)
    leaf_title = str(getattr(following, "title", "") or "").strip()
    if leaf_title and leaf_title not in seen:
        titles.append(leaf_title)
    return titles


# ── Internal helpers ─────────────────────────────────────────────────


def _collect_candidates(
    *,
    skeleton: SectionSkeleton,
    exclusive_end: int,
    tag_results: list[PageTagResult],
    fat_leaf_pages: set[int],
    start_title: str,
    end_title: EndTitleAnchor,
) -> list[dict[str, Any]]:
    """Gather VLM-observed titles within a skeleton's page range.

    Preserves page ascending order and within-page VLM reading order
    (``observed_titles`` as returned by the VLM; prominence is metadata only).
    Then trims by coarse start/end anchors:

    - Drop the start anchor and everything before it.
    - Drop the end anchor (next skeleton title) and everything after it.
    - If the end anchor is missing, drop all candidates on ``exclusive_end``
      (page-level fallback so the next section cannot bleed in).

    Returns list of ``{id, heading, page, prominence}``.
    """
    raw: list[dict[str, Any]] = []
    tag_by_page = {t.page_index: t for t in tag_results}

    for page in range(skeleton.start_page, exclusive_end + 1):
        if page not in fat_leaf_pages:
            continue
        tag = tag_by_page.get(page)
        if tag is None or not tag.observed_titles:
            continue
        for title_entry in tag.observed_titles:
            text = str(title_entry.get("text", "") or "").strip()
            if not text or len(text) < 2:
                continue
            key = _title_key(text)
            if not key:
                continue
            raw.append({
                "heading": text,
                "page": page,
                "prominence": title_entry.get("prominence"),
                "key": key,
            })

    trimmed = _trim_by_coarse_anchors(
        raw,
        start_title=start_title,
        end_title=end_title,
        section_path=skeleton.section_path,
        boundary_page=exclusive_end,
    )

    candidates: list[dict[str, Any]] = []
    first_heading: dict[str, str] = {}
    candidate_id = 0
    for item in trimmed:
        # Preserve exact repeats without changing how formatting variants are filtered.
        if first_heading.setdefault(item["key"], item["heading"]) != item["heading"]:
            continue
        candidate_id += 1
        candidates.append({
            "id": candidate_id,
            "heading": item["heading"],
            "page": item["page"],
            "prominence": item.get("prominence"),
        })
    return candidates


def _trim_by_coarse_anchors(
    raw: list[dict[str, Any]],
    *,
    start_title: str,
    end_title: EndTitleAnchor,
    section_path: str,
    boundary_page: int,
) -> list[dict[str, Any]]:
    """Hard-trim reading-order titles by start/end coarse anchors.

    Tail miss policy: if ``end_title`` is set but not found among candidates,
    drop every entry on ``boundary_page`` (the scope's last scanned page).
    Head miss stays lenient — only drop exact parent-title duplicates.
    """
    start_key = _title_key(start_title)
    end_keys = _end_title_keys(end_title)

    trimmed = list(raw)
    if start_key:
        start_idx = next(
            (i for i, item in enumerate(trimmed) if item.get("key") == start_key),
            None,
        )
        if start_idx is None:
            logger.warning(
                "[page_memory.fine_hierarchy] start anchor not found for {}; "
                "keeping all candidates before end trim",
                section_path,
            )
            trimmed = [item for item in trimmed if item.get("key") != start_key]
        else:
            trimmed = trimmed[start_idx + 1 :]

    if end_keys:
        end_idx = next(
            (i for i, item in enumerate(trimmed) if item.get("key") in end_keys),
            None,
        )
        if end_idx is None:
            logger.warning(
                "[page_memory.fine_hierarchy] end anchor {!r} not found for {}; "
                "dropping all candidates on boundary page {}",
                end_title,
                section_path,
                boundary_page,
            )
            trimmed = [
                item for item in trimmed if int(item.get("page") or 0) != boundary_page
            ]
        else:
            trimmed = trimmed[:end_idx]

    return trimmed


def _end_title_keys(end_title: EndTitleAnchor) -> set[str]:
    if not end_title:
        return set()
    if isinstance(end_title, str):
        key = _title_key(end_title)
        return {key} if key else set()
    keys: set[str] = set()
    for item in end_title:
        key = _title_key(str(item or ""))
        if key:
            keys.add(key)
    return keys


def _run_hierarchy_on_candidates(
    *,
    candidates: list[dict[str, Any]],
    skeleton: SectionSkeleton,
    scan_end_page: int,
    model_name: str | None,
    max_tokens: int,
    max_depth: int,
    trace_recorder: Any | None,
) -> list[SectionSkeleton] | None:
    """Run the page-memory hierarchy prompt and rebuild a nested skeleton tree.

    The LLM assigns *relative* levels (starting at 1) within this leaf.  We
    reconstruct parent/child nesting from those levels with a stack, so the
    fine structure (e.g. L1→L2→L3 inside the leaf) is preserved instead of
    being flattened, then offset every level by ``skeleton.level`` to make it
    absolute under the coarse leaf.

    ``scan_end_page`` is the last page scanned for candidates under
    ``skeleton``. A fine section with no later same-or-shallower fine section
    ends there, not at ``skeleton.end_page``, which runs past any coarse
    sections starting inside the skeleton.
    """
    if not candidates:
        return None

    coarse_context: str = (
        f"title={skeleton.title}\n"
        f"path={skeleton.section_path}\n"
        f"pages={skeleton.start_page}-{skeleton.end_page}"
    )
    resolved_model: str | None = model_name or os.environ.get(
        "HIERARCHY_LLM_MODEL", os.environ.get("NORMOL_MODEL"),
    )
    client, resolved_model = get_text_client(requested_model=resolved_model)
    resolver: PageHierarchyLevelResolver = PageHierarchyLevelResolver(
        client=client, model=resolved_model, max_tokens=max_tokens,
        max_depth=max_depth, coarse_context=coarse_context,
    )
    levels_by_id: dict[int, int] = resolver.resolve_levels(candidates)

    # Keep candidate order (== id order == the sequence fed to the LLM).
    ordered: list[dict[str, Any]] = []
    candidate_by_id = {int(c["id"]): c for c in candidates}
    for row_id in sorted(levels_by_id):
        cand = candidate_by_id.get(row_id)
        if cand is None:
            continue
        rel_level = levels_by_id[row_id]
        if rel_level <= 0:
            continue
        ordered.append({
            "id": row_id,
            "rel_level": rel_level,
            "heading": str(cand["heading"]),
            "page": int(cand.get("page") or skeleton.start_page),
        })
    ordered.sort(key=lambda item: item["id"])

    if not ordered:
        return None

    # Stack-based nesting: a node hangs under the nearest preceding node whose
    # relative level is shallower (smaller rel_level).
    nodes: list[dict[str, Any]] = []
    stack: list[tuple[int, int]] = []
    children: dict[int, list[int]] = {}
    for index, item in enumerate(ordered):
        level = item["rel_level"]
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1] if stack else -1
        children.setdefault(parent, []).append(index)
        stack.append((level, index))
        nodes.append({
            "parent": parent, "rel_level": level,
            "abs_level": skeleton.level + level, "title": item["heading"],
            "start_page": item["page"],
        })

    for parent, group in children.items():
        parent_path = nodes[parent]["section_path"] if parent >= 0 else skeleton.section_path
        inherited = nodes[parent]["overrides"] if parent >= 0 else skeleton.evidence.get("section_title_overrides", {})
        labels = sibling_labels([(nodes[i]["title"], nodes[i]["start_page"]) for i in group])
        for i, label in zip(group, labels, strict=True):
            current = nodes[i]
            current["parent_path"] = parent_path
            current["section_path"] = append_document_path(parent_path, label)
            current["overrides"] = dict(inherited)
            if label != current["title"]:
                current["overrides"][label] = current["title"]

    # end_page: a section runs until the next section at the same-or-shallower
    # relative level starts, else at the scanned span's end; descendants are
    # nested inside that span.
    deeper: list[SectionSkeleton] = []
    for idx, node in enumerate(nodes):
        end_page = scan_end_page
        for nxt in nodes[idx + 1:]:
            if nxt["rel_level"] <= node["rel_level"]:
                end_page = max(nxt["start_page"] - 1, node["start_page"])
                break
        deeper.append(SectionSkeleton(
            section_path=node["section_path"],
            level=node["abs_level"],
            start_page=node["start_page"],
            end_page=end_page,
            title=node["title"],
            parent_path=node["parent_path"],
            evidence={
                **({"section_title_overrides": node["overrides"]} if node["overrides"] else {}),
                "source": "fine_hierarchy_vlm",
                "observed_page": node["start_page"],
                "parent_skeleton": skeleton.section_path,
                "llm_relative_level": node["rel_level"],
            },
        ))

    _record_trace_hierarchy(
        trace_recorder=trace_recorder,
        skeleton=skeleton,
        candidates=candidates,
        ordered=ordered,
    )
    return deeper or None


def _exclusive_end(skeletons: list[SectionSkeleton], index: int) -> int:
    """Last page to *scan* for title candidates under ``skeletons[index]``.

    When later starts are visible in ``skeletons``, the span stops before the
    next start (``next.start - 1``). For a single-leaf scope list the closed
    ``end_page`` is returned, which may be the shared boundary page with the
    next coarse leaf — that page is scanned here; candidate ownership on it is
    decided later by ``_trim_by_coarse_anchors`` via the global next-title
    anchor (not by this helper).

    Distinct from ``node_assembler._exclusive_end``, which decides body-text
    ownership / summary slices at assembly time.
    """
    skeleton = skeletons[index]
    later_starts = [
        skel.start_page
        for skel in skeletons
        if skel.start_page > skeleton.start_page and not is_toc_node(skel)
    ]
    if not later_starts:
        return skeleton.end_page
    return min(skeleton.end_page, min(later_starts) - 1)


def _title_key(title: str | None) -> str:
    normalized = normalize_match_text(str(title or ""))
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "", normalized)
    return normalized


def _record_trace_hierarchy(
    *,
    trace_recorder: Any | None,
    skeleton: SectionSkeleton,
    candidates: list[dict[str, Any]],
    ordered: list[dict[str, Any]],
) -> None:
    if trace_recorder is None or not hasattr(trace_recorder, "record_stage"):
        return
    try:
        trace_recorder.record_stage(
            "C4b.fine_hierarchy.scope",
            page_info=page_scope_info(
                int(item.get("page") or 0) for item in candidates if item.get("page")
            ),
            variables={
                "parent": skeleton.to_dict(),
                "candidate_count": len(candidates),
                "candidates": candidates,
                "hierarchy": ordered,
            },
        )
    except Exception as exc:
        logger.debug(
            "[page_memory.fine_hierarchy] failed to record trace hierarchy: {}",
            exc,
        )
