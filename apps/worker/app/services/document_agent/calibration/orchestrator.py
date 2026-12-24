"""Calibration orchestration across Phase-1 and structure Phase-2."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.services.document_agent.calibration.procedure import (
    finalize_calibration_result,
    flat_toc_entries,
    unfound_probe_paths,
)
from app.services.document_agent.calibration import service
from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.structure.hierarchy_locator import TitleNode
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    anchor_hierarchy_from_offset,
)


def anchor_hierarchy(
    *,
    nodes: list[TitleNode],
    toc_hierarchies: list[dict[str, Any]] | None,
    page_texts: dict[int, str],
    body_pages: list[int],
    page_count: int,
    ctx: ToolContext | None,
    locate_body_pages: list[int] | None = None,
) -> tuple[list[TitleNode], SkeletonAnchor]:
    """Run calibration Phase-1 and the production Phase-2 completion.

    Phase-1 finds each numbering regime's offset from ``toc_hierarchies`` over
    ``body_pages``. Phase-2 anchors ``nodes``, which may be only part of that
    TOC's tree, and searches ``locate_body_pages`` when given.
    """
    phase2_body_pages = body_pages if locate_body_pages is None else locate_body_pages
    phase1 = service.calibrate_offset(
        toc_hierarchies=toc_hierarchies,
        ctx=ctx,
        page_texts=page_texts,
        body_pages=body_pages,
        page_count=page_count,
    )
    if phase1.status == "failed" and not phase1.regimes:
        # TODO(uncalibrated-toc): With no offset, every page-numbered TOC node is
        # pruned and the skeleton usually falls back to Root; a pending TOC that
        # fails calibration is skipped (``_calibrate_one_pending_toc``). In both
        # cases the TOC titles/levels are lost. Discuss keeping them as a
        # degraded hierarchy hint (e.g. fine-stage level-resolver context)
        # without moving section starts or fixing offsets.
        working, anchor = anchor_hierarchy_from_offset(
            nodes=nodes,
            offset_hint=None,
            calibration_overrides={},
            page_texts=page_texts,
            body_pages=phase2_body_pages,
            page_count=page_count,
            ctx=ctx,
        )
        return working, replace(
            anchor, searched_titles=unfound_probe_paths(result=phase1, nodes=nodes)
        )
    working, anchor, _finalized = finalize_calibration_result(
        result=phase1,
        entries=flat_toc_entries(toc_hierarchies),
        toc_hierarchies=list(toc_hierarchies or []),
        ctx=ctx,
        page_count=page_count,
        page_texts=page_texts,
        body_pages=phase2_body_pages,
        nodes=nodes,
    )
    return working, anchor
