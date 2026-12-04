"""Dense PDF pages must skip table/figure extraction instead of hanging."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.services.document_agent.tools import probe_page_features
from app.services.document_agent.tools.probe_page_features import (
    _DENSE_DRAWING_LIMIT,
    _DENSE_IMAGE_LIMIT,
    _probe_visual_assets,
    _rect_area,
)


class _FakeRect:
    def __init__(self, x0: float, y0: float, x1: float, y1: float) -> None:
        self.x0 = x0
        self.y0 = y0
        self.x1 = x1
        self.y1 = y1
        self.width = x1 - x0
        self.height = y1 - y0


class _FakePage:
    def __init__(
        self,
        *,
        image_count: int = 0,
        drawings_count: int = 0,
        image_rects: list[_FakeRect] | None = None,
        table_boxes: list[tuple[float, float, float, float]] | None = None,
    ) -> None:
        self.rect = _FakeRect(0, 0, 600, 800)
        self._image_rects = image_rects or []
        self._tables = [SimpleNamespace(bbox=box) for box in table_boxes or []]
        self._images = [(index, 0, 0, 0, 0, 0, 0, 0) for index in range(image_count)]
        self._drawings = [
            {"rect": _FakeRect(10, 10, 20, 20)} for _ in range(drawings_count)
        ]
        self.find_tables_calls = 0
        self.get_drawings_calls = 0

    def get_images(self, full: bool = True) -> list[tuple[int, ...]]:
        return self._images

    def get_image_info(self) -> list[dict[str, tuple[float, ...]]]:
        return [
            {"bbox": (rect.x0, rect.y0, rect.x1, rect.y1)} for rect in self._image_rects
        ]

    def find_tables(self) -> SimpleNamespace:
        self.find_tables_calls += 1
        return SimpleNamespace(tables=self._tables)

    def get_drawings(self) -> list[dict[str, _FakeRect]]:
        self.get_drawings_calls += 1
        return self._drawings


def test_dense_drawings_skip_tables_and_still_flag_asset() -> None:
    page = _FakePage(drawings_count=_DENSE_DRAWING_LIMIT + 1)
    result = _probe_visual_assets(
        page, _rect_area(page.rect), header_y=None, footer_y=None
    )

    assert page.find_tables_calls == 0
    assert result["drawings_count"] == _DENSE_DRAWING_LIMIT + 1
    assert result["table_count"] == 0
    assert result["has_asset"] is True


def test_dense_images_skip_tables() -> None:
    page = _FakePage(image_count=_DENSE_IMAGE_LIMIT + 1)
    result = _probe_visual_assets(
        page, _rect_area(page.rect), header_y=None, footer_y=None
    )

    assert page.find_tables_calls == 0
    assert result["image_count"] == _DENSE_IMAGE_LIMIT + 1
    assert result["table_count"] == 0
    assert result["has_asset"] is True


def test_normal_page_still_runs_table_finder() -> None:
    page = _FakePage(image_count=2, drawings_count=8)
    result = _probe_visual_assets(
        page, _rect_area(page.rect), header_y=None, footer_y=None
    )

    assert page.find_tables_calls == 1
    assert result["image_count"] == 2
    assert result["drawings_count"] == 8
    assert result["has_asset"] is False


def _fail_clustering(*_args: object, **_kwargs: object) -> list[object]:
    raise AssertionError("drawing clustering must not run once an asset is found")


def test_page_with_an_image_skips_table_search_and_clustering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe_page_features, "_figure_bboxes_from_drawings", _fail_clustering)
    page = _FakePage(
        image_count=1, drawings_count=8, image_rects=[_FakeRect(50, 50, 300, 300)]
    )
    result = _probe_visual_assets(
        page, _rect_area(page.rect), header_y=None, footer_y=None
    )

    assert page.find_tables_calls == 0
    assert result["drawings_count"] == 8
    assert result["table_count"] == 0
    assert result["has_asset"] is True


def test_page_with_a_table_skips_clustering(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_page_features, "_figure_bboxes_from_drawings", _fail_clustering)
    page = _FakePage(drawings_count=8, table_boxes=[(40, 100, 500, 400)])
    result = _probe_visual_assets(
        page, _rect_area(page.rect), header_y=None, footer_y=None
    )

    assert page.find_tables_calls == 1
    assert result["table_count"] == 1
    assert result["has_asset"] is True
