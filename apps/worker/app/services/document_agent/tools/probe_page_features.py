"""Full-page structural probing: text and image coverage.

Text metrics count **visible** extractable characters only. PDF text drawn with
rendering mode ``3 Tr`` (MuPDF texttrace ``type == 3``) is recorded separately as
``invisible_text_length`` and does not feed density / extrema gates.
"""

from __future__ import annotations

import gc
import time
from typing import Any

from app.services.document_agent.manifest import PageFeature, ToolContext, ToolResult
from app.services.document_parser.formats.pdf.pymupdf_subprocess import (
    run_in_child_process,
    worker,
)
from loguru import logger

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
                orientation=str(item.get("orientation") or "portrait"),  # type: ignore[arg-type]
                width=float(item.get("width") or 0.0),
                height=float(item.get("height") or 0.0),
                invisible_text_length=int(item.get("invisible_text_length") or 0),
            )
            for item in text_features
        ]
        features.sort(key=lambda feature: feature.page)
        if time.monotonic() >= deadline:
            raise TimeoutError("PDF text probe exceeded its total time budget")
        ctx.blackboard.page_features = features
        ctx.blackboard.page_count = page_count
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
