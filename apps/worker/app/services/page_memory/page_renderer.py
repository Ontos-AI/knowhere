"""Page renderer: produce PNG and raw text for each page.

Wraps the existing ``document_agent/visual.render_pages`` utility,
adding dimensions and landscape detection from page_features.
Page text comes from the PROFILE scan cache passed in as ``page_texts``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from loguru import logger

from app.services.document_agent.manifest import PageFeature, ToolContext
from app.services.document_agent.visual import render_pages
from shared.core.constants.processing import ProcessingConstants


_RENDER_BATCH_TIMEOUT_SECONDS: int = 300
_RENDER_TOTAL_TIMEOUT_SECONDS: int = 1800


@dataclass(frozen=True)
class PageRenderResult:
    """Output of rendering a single page."""

    page_index: int
    """1-based page number."""

    image_path: str
    """Absolute path to full-resolution PNG (``pages/{scope_id}/page-{n}.png``)."""

    raw_text: str
    """PROFILE scan text for this page."""

    width: float
    """Page width in points."""

    height: float
    """Page height in points."""

    is_landscape: bool
    """``True`` when *width > height*."""


def render_document_pages(
    *,
    pdf_path: str,
    page_count: int,
    output_dir: str,
    scope_id: str,
    pages: list[int] | None = None,
    page_features: list[PageFeature] | None = None,
    page_texts: dict[int, str] | None = None,
    ctx: ToolContext | None = None,
    dpi: int = ProcessingConstants.PAGE_RENDER_DPI,
    timeout: int = _RENDER_BATCH_TIMEOUT_SECONDS,
) -> list[PageRenderResult]:
    """Render every page in *pdf_path* as PNG + raw text.

    Parameters
    ----------
    pdf_path:
        Local filesystem path to the PDF.
    page_count:
        Total page count (avoids re-opening the PDF).
    pages:
        Optional 1-based page subset to render. Defaults to every page.
    output_dir:
        Root output directory; pages are written to
        ``output_dir/pages/{scope_id}/page-{n}.png``.
    scope_id:
        Scope isolation key (e.g. ``p58-60``). Concurrent scopes must not
        share a write path for the same page index.
    page_features:
        If available, dimensions are read from here (avoiding a second
        PyMuPDF open).  Otherwise falls back to 0/0/False.
    page_texts:
        PROFILE scan cache ``{page_index: text}``. Missing pages yield
        empty ``raw_text``.
    ctx:
        An optional ``ToolContext`` forwarded to ``render_pages``.  If
        *None*, a lightweight context is constructed internally.
    dpi:
        Full-resolution DPI (default 144).
    timeout:
        PyMuPDF timeout per batch, capped at 300 seconds. All batches and
        their pool waits share one 30-minute budget.

    Returns
    -------
    list[PageRenderResult]
        One entry per page, ordered by page_index.
    """
    resolved_scope = str(scope_id or "").strip()
    if not resolved_scope:
        raise ValueError("render_document_pages requires a non-empty scope_id")

    requested_pages = (
        sorted({page for page in pages if 1 <= page <= page_count})
        if pages is not None
        else list(range(1, page_count + 1))
    )
    if not requested_pages:
        return []

    deadline: float = time.monotonic() + _RENDER_TOTAL_TIMEOUT_SECONDS
    texts = page_texts or {}
    folder_name = f"pages/{resolved_scope}"

    if ctx is None:
        from app.services.document_agent.state import ProfileBlackboard

        blackboard = ProfileBlackboard()
        blackboard.page_count = page_count
        ctx = ToolContext(
            pdf_path=pdf_path,
            job_id="page_renderer",
            blackboard=blackboard,
            trace=None,
            output_dir=output_dir,
            settings={"profile_png_dpi": str(dpi)},
        )
    pngs = render_pages(
        ctx,
        requested_pages,
        folder_name=folder_name,
        prefix="",
        dpi=dpi,
        timeout=min(timeout, _RENDER_BATCH_TIMEOUT_SECONDS),
        deadline=deadline,
    )

    png_map: dict[int, str] = {
        item["page"]: item["png_path"] for item in pngs if item.get("png_path")
    }

    # ── page dimensions from page_features ────────────────────────────
    feature_map: dict[int, PageFeature] = {}
    if page_features:
        for feat in page_features:
            feature_map[feat.page] = feat

    # ── assemble results ──────────────────────────────────────────────
    results: list[PageRenderResult] = []
    for page in requested_pages:
        feat = feature_map.get(page)
        results.append(
            PageRenderResult(
                page_index=page,
                image_path=png_map.get(page, ""),
                raw_text=texts.get(page, ""),
                width=feat.width if feat else 0.0,
                height=feat.height if feat else 0.0,
                is_landscape=(
                    feat.orientation == "landscape" if feat else False
                ),
            )
        )

    if time.monotonic() >= deadline:
        raise TimeoutError("PDF page rendering exceeded its total time budget")
    logger.info(
        "[page_renderer] rendered {} pages ({} PNGs)",
        len(results),
        len(png_map),
    )
    return results
