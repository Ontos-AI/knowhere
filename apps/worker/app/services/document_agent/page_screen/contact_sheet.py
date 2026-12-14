"""Render pages and tile them into grids, each cell tagged with its page number.

Tiling and PNG encoding run in a spawned child, as page rendering does. On a
long document they cost tens of CPU seconds; run on the gevent worker thread,
that time blocks every greenlet in the process, parse lease renewal included.
"""

from __future__ import annotations

import base64
import math
import os
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app.services.document_agent.page_screen.config import GridLayout
from app.services.document_agent.visual import render_pages, visual_output_dir
from app.services.document_parser.formats.pdf.pymupdf_subprocess import (
    PDF_BATCH_PAGES,
    PDF_BATCH_TIMEOUT_SECONDS,
    PDF_STAGE_TIMEOUT_SECONDS,
    run_in_child_process,
    worker,
)

# Grid drawing. The prompts refer to the red number tag at each cell's top-left.
_CELL_GAP_PX = 8
_TAG_FONT_MIN_PX = 14
_TAG_FONT_WIDTH_DIVISOR = 14
_TAG_PADDING_PX = (4, 2)
_TAG_FILL = "#d00"
_CELL_OUTLINE = "#888"
# Child budget: 90 grids of an 804-page PDF took about 31 CPU seconds locally.
_TILE_TIMEOUT_MIN_SECONDS = 120
_TILE_TIMEOUT_PER_GRID_SECONDS = 2

# One grid: the pages it shows, each with its rendered thumbnail source path.
GridCells = list[tuple[int, str]]


class ContactSheets:
    """Renders each page once per thumbnail width and tiles pages into grids.

    Grids and renders are saved under ``folder_name`` in the visual output dir.
    """

    def __init__(self, ctx: Any, *, folder_name: str) -> None:
        self._ctx = ctx
        self._width_by_page = {
            int(feature.page): float(feature.width)
            for feature in ctx.blackboard.page_features
        }
        self._paths: dict[tuple[int, int], str] = {}
        self._folder_name = folder_name
        self._out_dir = visual_output_dir(ctx, folder_name=folder_name)

    def grids(self, pages: list[int], layout: GridLayout, *, name: str) -> list[str]:
        """Tile ``pages`` into as many grids as needed; return base64 PNGs."""
        deadline: float = time.monotonic() + PDF_STAGE_TIMEOUT_SECONDS
        self._render(pages, layout.thumb_width, deadline=deadline)
        sheets: list[GridCells] = [
            [
                (page, self._paths[(layout.thumb_width, page)])
                for page in pages[start : start + layout.cells]
            ]
            for start in range(0, len(pages), layout.cells)
        ]
        grids_per_batch: int = max(1, PDF_BATCH_PAGES // layout.cells)
        images: list[str] = []
        for offset in range(0, len(sheets), grids_per_batch):
            batch: list[GridCells] = sheets[offset : offset + grids_per_batch]
            timeout: int = min(
                PDF_BATCH_TIMEOUT_SECONDS,
                max(_TILE_TIMEOUT_MIN_SECONDS, _TILE_TIMEOUT_PER_GRID_SECONDS * len(batch)),
            )
            result: dict[str, Any] = run_in_child_process(
                _tile_grids_worker,
                batch,
                layout.cols,
                layout.thumb_width,
                self._out_dir,
                name,
                offset + 1,
                timeout=timeout,
                deadline=deadline,
            )
            images.extend(_file_base64(path) for path in result["paths"])
        if time.monotonic() >= deadline:
            raise TimeoutError("PDF contact sheet rendering exceeded its total time budget")
        return images

    def _render(self, pages: list[int], width: int, *, deadline: float) -> None:
        missing = [page for page in pages if (width, page) not in self._paths]
        if not missing:
            return
        widest = max(self._width_by_page[page] for page in missing)
        dpi = math.ceil(width * 72 / widest)
        for item in render_pages(
            self._ctx,
            missing,
            folder_name=self._folder_name,
            prefix=f"w{width}",
            dpi=dpi,
            deadline=deadline,
        ):
            self._paths[(width, int(item["page"]))] = str(item["png_path"])


@worker
def _tile_grids_worker(
    queue,
    sheets: list[GridCells],
    cols: int,
    width: int,
    out_dir: str,
    name: str,
    first_grid: int,
) -> None:
    """Tile and save each grid once; the parent reads the saved PNG bytes."""
    paths: list[str] = []
    for index, cells in enumerate(sheets, start=first_grid):
        path = os.path.join(out_dir, f"{name}_{index:02d}.png")
        _tile(cells, cols, width).save(path)
        paths.append(path)
    queue.put({"ok": True, "paths": paths})


def _thumb(path: str, width: int) -> Image.Image:
    with Image.open(path) as image:
        rgb = image.convert("RGB")
    height = round(rgb.height * width / rgb.width)
    return rgb.resize((width, height))


def _tile(cells: GridCells, layout_cols: int, width: int) -> Image.Image:
    thumbs = [_thumb(path, width) for _page, path in cells]
    cell_height = max(thumb.height for thumb in thumbs)
    cols = min(layout_cols, len(cells))
    rows = math.ceil(len(cells) / cols)
    grid = Image.new(
        "RGB",
        (
            cols * (width + _CELL_GAP_PX) + _CELL_GAP_PX,
            rows * (cell_height + _CELL_GAP_PX) + _CELL_GAP_PX,
        ),
        "white",
    )
    draw = ImageDraw.Draw(grid)
    font = ImageFont.load_default(
        size=max(_TAG_FONT_MIN_PX, width // _TAG_FONT_WIDTH_DIVISOR)
    )
    pad_x, pad_y = _TAG_PADDING_PX
    for position, ((page, _path), thumb) in enumerate(zip(cells, thumbs)):
        x = _CELL_GAP_PX + (position % cols) * (width + _CELL_GAP_PX)
        y = _CELL_GAP_PX + (position // cols) * (cell_height + _CELL_GAP_PX)
        grid.paste(thumb, (x, y))
        draw.rectangle(
            [x, y, x + width - 1, y + thumb.height - 1], outline=_CELL_OUTLINE
        )
        label = str(page)
        _left, _top, right, bottom = draw.textbbox((0, 0), label, font=font)
        draw.rectangle(
            [x, y, x + right + 2 * pad_x, y + bottom + 2 * pad_y], fill=_TAG_FILL
        )
        draw.text((x + pad_x, y + pad_y), label, fill="white", font=font)
    return grid


def _file_base64(path: str) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode()
