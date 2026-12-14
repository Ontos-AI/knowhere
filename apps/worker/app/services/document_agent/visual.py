"""Shared page rendering helpers for document profile visual reasoning."""

from __future__ import annotations

import gc
import os
import shutil
import time
from pathlib import Path
from typing import Any

from loguru import logger

from app.services.document_agent.manifest import ToolContext
from app.services.document_parser.formats.pdf.pymupdf_subprocess import (
    PDF_BATCH_PAGES,
    PDF_BATCH_TIMEOUT_SECONDS,
    PDF_STAGE_TIMEOUT_SECONDS,
    run_in_child_process,
    worker,
)


_DEBUG_VISUAL_DIRS = {
    "coarse_profile_pages",
    "calibration_verify",
    "calibration_scan",
    "toc_pages",
    "inspect_pages",
    "profile_visuals",
    "page_screen",
    "slide_structure",
    # Legacy artifact dirs from older runs; keep listed so purge still cleans them.
    "ocr_pages",
    "agent_visuals",
    "planner_pages",
    "page_locate_pages",
    "verify_pages",
    "calibration_inspect",
}
_PAGE_MEMORY_VISUAL_DIRS = {"pages", "asset_annotate"}


def visual_debug_enabled() -> bool:
    return os.environ.get("DOC_PROFILE_KEEP_PAGE_VISUALS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def purge_debug_visual_dirs(output_dir: str | None) -> None:
    if not output_dir:
        return
    root = Path(output_dir)
    candidates = [root / "_doc_agent" / name for name in _DEBUG_VISUAL_DIRS]
    candidates.extend(root / name for name in _PAGE_MEMORY_VISUAL_DIRS)
    if root.name == "_doc_agent":
        candidates.extend(root / name for name in _DEBUG_VISUAL_DIRS)

    for path in candidates:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)


@worker
def _render_pages_worker(
    queue,
    pdf_path: str,
    pages: list[int],
    output_dir: str,
    dpi: int,
    prefix: str,
) -> None:
    import pymupdf  # type: ignore[import]

    results: list[dict[str, Any]] = []
    try:
        doc = pymupdf.open(pdf_path)
        for page_num in pages:
            idx = page_num - 1
            if 0 <= idx < doc.page_count:
                page = doc[idx]
                mat = pymupdf.Matrix(dpi / 72.0, dpi / 72.0)
                pix = page.get_pixmap(matrix=mat)
                # Empty prefix → page_memory style ``page-{n}.png``.
                # Non-empty keeps legacy ``{prefix}_page_{n}.png`` for PROFILE tools.
                png_name = (
                    f"page-{page_num}.png"
                    if not prefix
                    else f"{prefix}_page_{page_num}.png"
                )
                png_path = os.path.join(output_dir, png_name)
                pix.save(png_path)
                results.append({"page": page_num, "png_path": png_path})
    finally:
        try:
            doc.close()
        except Exception:
            pass
        gc.collect()
    queue.put({"ok": True, "results": results})


def visual_output_dir(ctx: ToolContext, folder_name: str = "profile_visuals") -> str:
    output_dir = str(
        Path(ctx.output_dir or os.path.expanduser("~/.knowhere/_debug_profile"))
        / folder_name
    )
    os.makedirs(output_dir, exist_ok=True)
    return output_dir


def render_pages(
    ctx: ToolContext,
    pages: list[int],
    *,
    folder_name: str = "profile_visuals",
    prefix: str = "visual",
    dpi: int | None = None,
    timeout: int = 120,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Render sorted pages in batches under a shared monotonic deadline."""
    if not pages:
        return []
    page_count = max(int(ctx.blackboard.page_count or 0), 0)
    bounded_pages = sorted({page for page in pages if 1 <= page <= page_count})
    if not bounded_pages:
        return []
    if deadline is None:
        deadline = time.monotonic() + PDF_STAGE_TIMEOUT_SECONDS
    output_dir = visual_output_dir(ctx, folder_name=folder_name)
    effective_dpi = dpi or int(ctx.settings.get("profile_png_dpi", "144"))
    batch_timeout: int = min(timeout, PDF_BATCH_TIMEOUT_SECONDS)
    results: list[dict[str, Any]] = []
    for offset in range(0, len(bounded_pages), PDF_BATCH_PAGES):
        batch_pages: list[int] = bounded_pages[offset : offset + PDF_BATCH_PAGES]
        with logger.contextualize(
            render_first_page=batch_pages[0],
            render_last_page=batch_pages[-1],
        ):
            result: dict[str, Any] = run_in_child_process(
                _render_pages_worker,
                ctx.pdf_path,
                batch_pages,
                output_dir,
                effective_dpi,
                prefix,
                timeout=batch_timeout,
                deadline=deadline,
            )
        results.extend(result.get("results") or [])
    return results
