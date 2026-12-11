"""Full-page structural probing: text and image-coverage pass, then asset pass.

Text metrics count **visible** extractable characters only. PDF text drawn with
rendering mode ``3 Tr`` (MuPDF texttrace ``type == 3``) is recorded separately as
``invisible_text_length`` and does not feed density / blank / extrema gates.
"""

from __future__ import annotations

import gc
import math
import time
from collections import defaultdict
from typing import Any

from app.services.document_agent.manifest import PageFeature, ToolContext, ToolResult
from app.services.document_parser.formats.pdf.pymupdf_subprocess import (
    PDF_STAGE_TIMEOUT_SECONDS,
    run_in_child_process,
    run_pdf_page_batches,
    worker,
)
from loguru import logger

# Cluster nearby drawing strokes into one figure region (PDF points).
_FIGURE_CLUSTER_GAP = 18.0
# Drop clusters smaller than this many strokes (noise).
_FIGURE_CLUSTER_MIN_PATHS = 3
# Drop aggregated figures smaller than this area (PDF pt²); catches most logos.
_FIGURE_MIN_AREA = 5000.0
# Near-full-page sparse stroke frames are treated as borders, not figures.
_FIGURE_FULLPAGE_AREA_RATIO = 0.92
_FIGURE_FULLPAGE_MAX_PATHS = 25
# Skip find_tables + drawing clustering on vector/image-dense pages.
# Clustering ~1e5 strokes is quadratic in a crowded grid cell and exceeds
# the 300s probe child timeout (EAS lipoprotein consensus PDF page 2).
_DENSE_DRAWING_LIMIT = 5000
_DENSE_IMAGE_LIMIT = 200
# MuPDF ``page.get_texttrace()`` type matching PDF text rendering mode ``3 Tr``.
_INVISIBLE_TEXT_TRACE_TYPE = 3
_TEXT_PROBE_BATCH_PAGES: int = 100
_TEXT_PROBE_BATCH_TIMEOUT_SECONDS: int = 300
_TEXT_PROBE_TOTAL_TIMEOUT_SECONDS: int = 1800


def _trace_ucs_char(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, int) and value > 0:
        try:
            return chr(value)
        except ValueError:
            return ""
    return ""


def _text_lengths_from_trace(page: Any) -> tuple[int, int]:
    """Return ``(visible_len, invisible_len)`` from MuPDF texttrace.

    Invisible spans use texttrace ``type == 3`` (PDF ``3 Tr``: neither fill nor
    stroke). Probe metrics must use the visible length only so CAD/OCR ink that
    is present in the content stream but not painted cannot dominate extrema.
    """
    visible_parts: list[str] = []
    invisible_parts: list[str] = []
    try:
        items = page.get_texttrace() or []
    except Exception:
        items = []
    for item in items:
        chars = item.get("chars") or []
        chunk = "".join(
            _trace_ucs_char(ch[0])
            for ch in chars
            if isinstance(ch, (list, tuple)) and ch
        )
        if not chunk:
            continue
        if int(item.get("type") or 0) == _INVISIBLE_TEXT_TRACE_TYPE:
            invisible_parts.append(chunk)
        else:
            visible_parts.append(chunk)
    return len("".join(visible_parts).strip()), len("".join(invisible_parts).strip())


def _probe_text_lengths(page: Any) -> tuple[int, int]:
    """Visible/invisible text lengths for one page.

    Prefers texttrace so ``3 Tr`` ink can be excluded from ``raw_text_length``.
    If the trace is empty, falls back to ``get_text()`` as visible-only so
    environments without usable texttrace still probe native text.
    """
    visible_len, invisible_len = _text_lengths_from_trace(page)
    if visible_len == 0 and invisible_len == 0:
        fallback = (page.get_text() or "").strip()
        return len(fallback), 0
    return visible_len, invisible_len


def _rect_area(rect: Any) -> float:
    width = max(float(getattr(rect, "width", 0.0) or 0.0), 0.0)
    height = max(float(getattr(rect, "height", 0.0) or 0.0), 0.0)
    return width * height


def _clip_bbox(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    clip: Any,
) -> list[float]:
    return [
        round(max(x0, float(clip.x0)), 2),
        round(max(y0, float(clip.y0)), 2),
        round(min(x1, float(clip.x1)), 2),
        round(min(y1, float(clip.y1)), 2),
    ]


def _valid_bbox(box: list[float]) -> bool:
    return len(box) == 4 and box[2] > box[0] and box[3] > box[1]


def _outside_content_band(
    y0: float,
    y1: float,
    *,
    page_h: float,
    header_y: float | None,
    footer_y: float | None,
) -> bool:
    """True if any vertical edge of an aggregated figure leaves the content band.

    ``header_y`` / ``footer_y`` are fractions of page height (top origin, y down).
    """
    if header_y is not None and y0 < header_y * page_h:
        return True
    if footer_y is not None and y1 > footer_y * page_h:
        return True
    return False


def _rects_near(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    gap: float,
) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (
        ax1 + gap < bx0
        or bx1 + gap < ax0
        or ay1 + gap < by0
        or by1 + gap < ay0
    )


def _cluster_indices(rects: list[tuple[float, float, float, float]], gap: float) -> list[list[int]]:
    """Union-find cluster of nearby AABBs via spatial grid (avg ~O(n))."""
    n = len(rects)
    if n == 0:
        return []
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    cell = max(gap, 1.0)
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)

    def cell_range(
        x0: float, y0: float, x1: float, y1: float
    ) -> tuple[int, int, int, int]:
        return (
            math.floor(x0 / cell),
            math.floor(y0 / cell),
            math.floor(x1 / cell),
            math.floor(y1 / cell),
        )

    for i, (x0, y0, x1, y1) in enumerate(rects):
        ix0, iy0, ix1, iy1 = cell_range(x0, y0, x1, y1)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                grid[(ix, iy)].append(i)

    for i, (x0, y0, x1, y1) in enumerate(rects):
        ix0, iy0, ix1, iy1 = cell_range(x0 - gap, y0 - gap, x1 + gap, y1 + gap)
        seen: set[int] = set()
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for j in grid.get((ix, iy), ()):
                    if j <= i or j in seen:
                        continue
                    seen.add(j)
                    if _rects_near(rects[i], rects[j], gap):
                        union(i, j)

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    return list(groups.values())

def _figure_bboxes_from_drawings(
    drawings: list[Any],
    *,
    page_rect: Any,
    page_area: float,
    header_y: float | None,
    footer_y: float | None,
) -> list[dict[str, Any]]:
    """Cluster drawing strokes, then filter aggregated figure bboxes only."""
    page_h = float(getattr(page_rect, "height", 0.0) or 0.0)
    kept_rects: list[tuple[float, float, float, float]] = []
    for drawing in drawings:
        if not isinstance(drawing, dict):
            continue
        rect = drawing.get("rect")
        if rect is None:
            continue
        x0 = float(getattr(rect, "x0", 0.0) or 0.0)
        y0 = float(getattr(rect, "y0", 0.0) or 0.0)
        x1 = float(getattr(rect, "x1", 0.0) or 0.0)
        y1 = float(getattr(rect, "y1", 0.0) or 0.0)
        if x1 <= x0 or y1 <= y0:
            continue
        kept_rects.append((x0, y0, x1, y1))

    if not kept_rects:
        return []

    figures: list[dict[str, Any]] = []
    for idxs in _cluster_indices(kept_rects, _FIGURE_CLUSTER_GAP):
        if len(idxs) < _FIGURE_CLUSTER_MIN_PATHS:
            continue
        xs0 = [kept_rects[i][0] for i in idxs]
        ys0 = [kept_rects[i][1] for i in idxs]
        xs1 = [kept_rects[i][2] for i in idxs]
        ys1 = [kept_rects[i][3] for i in idxs]
        box = _clip_bbox(min(xs0), min(ys0), max(xs1), max(ys1), clip=page_rect)
        if not _valid_bbox(box):
            continue
        area = max(box[2] - box[0], 0.0) * max(box[3] - box[1], 0.0)
        if area < _FIGURE_MIN_AREA:
            continue
        if _outside_content_band(
            box[1], box[3], page_h=page_h, header_y=header_y, footer_y=footer_y
        ):
            continue
        area_ratio = area / max(page_area, 1.0)
        if (
            area_ratio > _FIGURE_FULLPAGE_AREA_RATIO
            and len(idxs) < _FIGURE_FULLPAGE_MAX_PATHS
        ):
            continue
        figures.append({"kind": "figure", "bbox": box})
    return figures


def _is_dense_visual_page(*, image_count: int, drawings_count: int) -> bool:
    return image_count > _DENSE_IMAGE_LIMIT or drawings_count > _DENSE_DRAWING_LIMIT


def _image_boxes(page: Any) -> list[list[float]]:
    """Distinct on-page image placements, clipped to the page, from one content pass.

    Uses ``get_image_info`` rather than per-image ``get_image_rects``: the
    latter re-reads the page content once per image and dominates the probe
    on documents with hundreds of full-page scans.
    """
    boxes: list[list[float]] = []
    seen: set[tuple[float, float, float, float]] = set()
    for info in page.get_image_info() or []:
        x0, y0, x1, y1 = (float(value) for value in info["bbox"])
        box = _clip_bbox(x0, y0, x1, y1, clip=page.rect)
        if not _valid_bbox(box):
            continue
        key = (box[0], box[1], box[2], box[3])
        if key in seen:
            continue
        seen.add(key)
        boxes.append(box)
    return boxes


def _image_coverage(boxes: list[list[float]], page_area: float) -> float:
    """Share of the page area covered by the given image boxes."""
    image_area = sum(
        max(box[2] - box[0], 0.0) * max(box[3] - box[1], 0.0) for box in boxes
    )
    coverage = min(image_area / page_area, 1.0) if page_area > 0 else 0.0
    return round(coverage, 4)


def _probe_visual_assets(
    page: Any,
    page_area: float,
    *,
    header_y: float | None,
    footer_y: float | None,
) -> dict[str, Any]:
    """Collect counts + has_asset gate from images / tables / drawings."""
    page_rect = page.rect
    image_count = len(page.get_images(full=True) or [])
    image_boxes = _image_boxes(page)
    bboxes: list[dict[str, Any]] = [
        {"kind": "image", "bbox": box} for box in image_boxes
    ]

    try:
        drawings = page.get_drawings() or []
    except Exception:
        drawings = []
    drawings_count = len(drawings)
    dense_visual = _is_dense_visual_page(
        image_count=image_count, drawings_count=drawings_count
    )

    # Only the has_asset gate reads this geometry. Once one asset is found, the
    # table search and drawing clustering (most of the probe's CPU) cannot
    # change the result, so they are skipped and table_count stays 0, as on
    # dense pages.
    table_count = 0
    if not dense_visual and not bboxes:
        try:
            finder = page.find_tables()
            tables = getattr(finder, "tables", []) or []
            table_count = len(tables)
            for table in tables:
                raw = getattr(table, "bbox", None)
                if raw is None:
                    continue
                box = _clip_bbox(
                    float(raw[0]),
                    float(raw[1]),
                    float(raw[2]),
                    float(raw[3]),
                    clip=page_rect,
                )
                if _valid_bbox(box):
                    bboxes.append({"kind": "table", "bbox": box})
        except Exception:
            table_count = 0
        if not bboxes:
            bboxes.extend(
                _figure_bboxes_from_drawings(
                    drawings,
                    page_rect=page_rect,
                    page_area=page_area,
                    header_y=header_y,
                    footer_y=footer_y,
                )
            )

    return {
        "image_coverage": _image_coverage(image_boxes, page_area),
        "image_count": image_count,
        "table_count": table_count,
        "drawings_count": drawings_count,
        # Geometry is only used to derive the gate; do not persist bboxes.
        "has_asset": bool(bboxes) or dense_visual,
    }


def _probe_text_one(page: Any, page_number: int) -> dict[str, Any]:
    rect = page.rect
    area = max(_rect_area(rect), 1.0)
    raw_text_length, invisible_text_length = _probe_text_lengths(page)
    orientation = "landscape" if float(rect.width) > float(rect.height) else "portrait"
    return {
        "page": page_number,
        "raw_text_length": raw_text_length,
        "invisible_text_length": invisible_text_length,
        "text_density": round(raw_text_length / area * 10000, 4),
        "image_coverage": _image_coverage(_image_boxes(page), area),
        "image_count": len(page.get_images(full=True) or []),
        "orientation": orientation,
        "width": round(float(rect.width), 2),
        "height": round(float(rect.height), 2),
        "is_blank_like": raw_text_length < 50,
    }


@worker
def _probe_text_worker(queue, pdf_path: str, first_page: int, last_page: int) -> None:
    import pymupdf  # type: ignore[import]

    features: list[dict[str, Any]] = []
    page_count = 0
    try:
        doc = pymupdf.open(pdf_path)
        page_count = int(doc.page_count)
        for idx in range(first_page - 1, min(last_page, page_count)):
            features.append(_probe_text_one(doc[idx], idx + 1))
    finally:
        try:
            doc.close()
        except Exception:
            pass
        gc.collect()
    queue.put({"ok": True, "page_count": page_count, "features": features})


@worker
def _probe_assets_worker(
    queue,
    pdf_path: str,
    pages: list[int],
    header_y: float | None,
    footer_y: float | None,
) -> None:
    import pymupdf  # type: ignore[import]

    assets: list[dict[str, Any]] = []
    try:
        doc = pymupdf.open(pdf_path)
        for page_number in pages:
            page = doc[page_number - 1]
            area = max(_rect_area(page.rect), 1.0)
            visual = _probe_visual_assets(
                page, area, header_y=header_y, footer_y=footer_y
            )
            assets.append({"page": page_number, **visual})
    finally:
        try:
            doc.close()
        except Exception as exc:
            logger.warning("[document_agent] failed to close PDF document in assets probe worker: {}", exc)
        gc.collect()
    queue.put({"ok": True, "assets": assets})


def _probe_text_in_batches(
    ctx: ToolContext, deadline: float
) -> tuple[int, list[dict[str, Any]]]:
    page_count: int | None = None
    first_page: int = 1
    features: list[dict[str, Any]] = []
    while page_count is None or first_page <= page_count:
        last_page: int = first_page + _TEXT_PROBE_BATCH_PAGES - 1
        if page_count is not None:
            last_page = min(last_page, page_count)
        with logger.contextualize(
            job_id=ctx.job_id,
            text_probe_first_page=first_page,
            text_probe_last_page=last_page,
        ):
            try:
                result: dict[str, Any] = run_in_child_process(
                    _probe_text_worker,
                    ctx.pdf_path,
                    first_page,
                    last_page,
                    timeout=_TEXT_PROBE_BATCH_TIMEOUT_SECONDS,
                    deadline=deadline,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"PDF text probe failed on pages {first_page}-{last_page}: {exc}"
                ) from exc

        observed_page_count: int = int(result["page_count"])
        if page_count is None:
            page_count = observed_page_count
        batch_features: list[dict[str, Any]] = result["features"]
        expected_count: int = max(0, min(last_page, page_count) - first_page + 1)
        if observed_page_count != page_count or len(batch_features) != expected_count:
            raise RuntimeError(
                f"PDF text probe returned inconsistent results for pages {first_page}-{last_page}"
            )
        features.extend(batch_features)
        first_page = last_page + 1

    return page_count or 0, features


def probe_page_features(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    """Text and image-coverage page probe used before coarse VLM classification."""
    start: float = time.monotonic()
    deadline: float = start + _TEXT_PROBE_TOTAL_TIMEOUT_SECONDS
    try:
        page_count, text_features = _probe_text_in_batches(ctx, deadline)
        features: list[PageFeature] = [
            PageFeature(
                page=int(item["page"]),
                raw_text_length=int(item.get("raw_text_length") or 0),
                text_density=float(item.get("text_density") or 0.0),
                image_coverage=float(item.get("image_coverage") or 0.0),
                image_count=int(item.get("image_count") or 0),
                table_count=None,
                drawings_count=None,
                orientation=str(item.get("orientation") or "portrait"),  # type: ignore[arg-type]
                width=float(item.get("width") or 0.0),
                height=float(item.get("height") or 0.0),
                has_asset=None,
                is_blank_like=bool(item.get("is_blank_like")),
                invisible_text_length=int(item.get("invisible_text_length") or 0),
            )
            for item in text_features
        ]
        features.sort(key=lambda feature: feature.page)
        if time.monotonic() >= deadline:
            raise TimeoutError("PDF text probe exceeded its total time budget")
        ctx.blackboard.page_features = features
        ctx.blackboard.page_count = page_count
        ctx.blackboard.global_signals["assets_probed"] = False
        logger.info("[document_agent] probed text on {} pages", ctx.blackboard.page_count)
        return ToolResult(
            status="ok",
            payload={"page_count": ctx.blackboard.page_count},
            latency_ms=int((time.monotonic() - start) * 1000),
        )
    except Exception as exc:
        return ToolResult(
            status="error",
            error=str(exc),
            latency_ms=int((time.monotonic() - start) * 1000),
        )


def probe_page_assets(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    """Asset coarse extraction after coarse VLM; drawings honor margin band."""
    start = time.monotonic()
    if not ctx.blackboard.page_features:
        return ToolResult(
            status="error",
            error="page_features missing; run text probe first",
            latency_ms=int((time.monotonic() - start) * 1000),
        )
    profile = ctx.blackboard.document_profile
    header_y = getattr(profile, "header_y", None) if profile else None
    footer_y = getattr(profile, "footer_y", None) if profile else None
    try:
        pages: list[int] = [feature.page for feature in ctx.blackboard.page_features]
        results = run_pdf_page_batches(
            _probe_assets_worker,
            ctx.pdf_path,
            pages,
            header_y,
            footer_y,
            deadline=start + PDF_STAGE_TIMEOUT_SECONDS,
        )
        by_page = {
            int(item["page"]): item
            for result in results
            for item in result["assets"]
        }
        if set(by_page) != set(pages):
            raise RuntimeError("PDF resource probe returned incomplete page results")
        updated: list[PageFeature] = []
        for feature in ctx.blackboard.page_features:
            visual = by_page[feature.page]
            has_asset = bool(visual.get("has_asset"))
            updated.append(
                PageFeature(
                    page=feature.page,
                    raw_text_length=feature.raw_text_length,
                    text_density=feature.text_density,
                    image_coverage=float(visual.get("image_coverage") or 0.0),
                    image_count=int(visual.get("image_count") or 0),
                    table_count=int(visual.get("table_count") or 0),
                    drawings_count=int(visual.get("drawings_count") or 0),
                    orientation=feature.orientation,
                    width=feature.width,
                    height=feature.height,
                    has_asset=has_asset,
                    is_blank_like=feature.raw_text_length < 50 and not has_asset,
                    invisible_text_length=feature.invisible_text_length,
                )
            )
        ctx.blackboard.page_features = sorted(updated, key=lambda f: f.page)
        ctx.blackboard.global_signals["assets_probed"] = True
        ctx.blackboard.global_signals["content_margins"] = {
            "header_y": header_y,
            "footer_y": footer_y,
        }
        logger.info(
            "[document_agent] probed assets on {} pages (header_y={}, footer_y={})",
            ctx.blackboard.page_count,
            header_y,
            footer_y,
        )
        return ToolResult(
            status="ok",
            payload={
                "page_count": ctx.blackboard.page_count,
                "header_y": header_y,
                "footer_y": footer_y,
            },
            latency_ms=int((time.monotonic() - start) * 1000),
        )
    except Exception as exc:
        return ToolResult(
            status="error",
            error=str(exc),
            latency_ms=int((time.monotonic() - start) * 1000),
        )
