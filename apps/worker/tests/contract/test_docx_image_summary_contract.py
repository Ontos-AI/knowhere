from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import gevent  # noqa: E402
from docx import Document  # noqa: E402
from PIL import Image  # noqa: E402
from pytest import MonkeyPatch, mark  # noqa: E402

from app.services.document_parser.formats.docx.asset_store import (  # noqa: E402
    DocxAssetStore,
)
from app.services.document_parser.formats.docx.image_summary_scheduler import (  # noqa: E402
    DocxImageSummaryScheduler,
)
from app.services.document_parser.formats.docx.parser import (  # noqa: E402
    handle_image,
    handle_table,
)
from app.services.document_parser.support.filename_limits import (  # noqa: E402
    MAX_INTERNAL_FILENAME_BYTES,
)
from app.services.document_parser.support.parser_rows import (  # noqa: E402
    COL_ASSET_TITLE,
    COL_SUMMARY,
)
from shared.core.config import settings  # noqa: E402
from shared.services.ai.summary.model import AssetSummary  # noqa: E402


def test_docx_inline_image_summaries_are_bounded(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    active_calls = 0
    max_active_calls = 0
    call_paths: list[str] = []

    def fake_summarize(**kwargs: Any) -> AssetSummary:
        nonlocal active_calls, max_active_calls
        active_calls += 1
        max_active_calls = max(max_active_calls, active_calls)
        call_paths.append(kwargs["image_paths"][0])
        gevent.sleep(0.01)
        active_calls -= 1
        return AssetSummary(summary=f"summary {len(call_paths)}", title="title")

    monkeypatch.setattr(settings, "DOCX_IMAGE_SUMMARY_MAX_CONCURRENT", 4)
    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=True)

    for image_index in range(8):
        _, rows, is_new_image = handle_image(
            rows,
            _create_image_meta(image_index),
            asset_store,
            headings_stack,
            "Heading",
            image_index,
            smart_summary=True,
            seen_images=seen_images,
            image_summary_scheduler=scheduler,
        )
        assert is_new_image is True

    scheduler.run_all()

    assert len(call_paths) == 8
    assert max_active_calls <= 4
    assert all("summary" in str(row[0]) for row in rows)


def test_docx_inline_image_title_remains_in_searchable_path(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    def fake_summarize(**_: Any) -> AssetSummary:
        return AssetSummary(summary="revenue chart summary", title="Revenue Chart")

    monkeypatch.setattr(settings, "DOCX_IMAGE_SUMMARY_MAX_CONCURRENT", 4)
    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=True)

    _, rows, is_new_image = handle_image(
        rows,
        _create_image_meta(1),
        asset_store,
        headings_stack,
        "Heading",
        0,
        smart_summary=True,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )
    scheduler.run_all()

    relative_path = str(rows[0][1])
    assert is_new_image is True
    assert relative_path == "images/image-[1] Revenue Chart.png"
    assert "Revenue Chart" in str(rows[0][0])
    assert rows[0][COL_ASSET_TITLE] == "Revenue Chart"
    assert (tmp_path / relative_path).exists()


@mark.parametrize("has_long_heading", [False, True])
def test_docx_long_image_names_keep_their_number_and_title(
    tmp_path: Path, monkeypatch: MonkeyPatch, has_long_heading: bool
) -> None:
    descriptor: str = "\u6587" * 12 + "\U0001f680" * 80
    title: str = f"Asset {descriptor}"
    heading: str = f"Heading {descriptor}" if has_long_heading else "Heading"

    def fake_summarize(**_: Any) -> AssetSummary:
        return AssetSummary(summary="Image summary", title=title)

    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)
    asset_store: DocxAssetStore = _create_asset_store(tmp_path)
    headings_stack: list[dict[str, Any]] = _create_headings_stack()
    seen_images: dict[str, dict[str, str]] = {}
    rows: list[list[object]] = []
    scheduler: DocxImageSummaryScheduler = DocxImageSummaryScheduler(
        should_summarize=True
    )
    initial_paths: list[Path] = []
    for image_count in (99, 100):
        _, rows, is_new_image = handle_image(
            rows,
            _create_image_meta(image_count),
            asset_store,
            headings_stack,
            heading,
            image_count,
            smart_summary=True,
            seen_images=seen_images,
            image_summary_scheduler=scheduler,
        )
        assert is_new_image
        initial_path: Path = tmp_path / str(rows[-1][1])
        assert initial_path.is_file()
        assert len(initial_path.name.encode("utf-8")) <= MAX_INTERNAL_FILENAME_BYTES
        assert initial_path.name.startswith(f"image-[{image_count + 1}] Heading")
        initial_paths.append(initial_path)

    scheduler.run_all()

    for image_number, row, initial_path in zip(
        (100, 101), rows, initial_paths, strict=True
    ):
        renamed_path: Path = tmp_path / str(row[1])
        assert renamed_path.is_file()
        assert not initial_path.exists()
        assert len(renamed_path.name.encode("utf-8")) <= MAX_INTERNAL_FILENAME_BYTES
        assert renamed_path.name.startswith(f"image-[{image_number}] Asset")
        assert renamed_path.suffix == ".png"
        assert str(row[1]) in str(row[0])
        assert row[COL_SUMMARY] == f"image-[{image_number}]\nImage summary"
        assert row[COL_ASSET_TITLE] == title


def test_docx_duplicate_images_share_one_summary_call(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    call_paths: list[str] = []

    def fake_summarize(**kwargs: Any) -> AssetSummary:
        call_paths.append(kwargs["image_paths"][0])
        return AssetSummary(summary="shared duplicate summary", title="shared title")

    monkeypatch.setattr(settings, "DOCX_IMAGE_SUMMARY_MAX_CONCURRENT", 4)
    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=True)
    image_meta = _create_image_meta(1)

    _, rows, first_is_new = handle_image(
        rows,
        image_meta,
        asset_store,
        headings_stack,
        "Heading",
        0,
        smart_summary=True,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )
    _, rows, second_is_new = handle_image(
        rows,
        image_meta,
        asset_store,
        headings_stack,
        "Heading",
        1,
        smart_summary=True,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )

    scheduler.run_all()

    assert first_is_new is True
    assert second_is_new is False
    assert len(call_paths) == 1
    assert len(rows) == 2
    assert all("shared duplicate summary" in str(row[0]) for row in rows)
    assert all("shared title" in str(row[1]) for row in rows)
    assert all("shared duplicate summary" in str(item) for item in headings_stack[-1]["content"][1:])


def test_docx_summary_image_false_makes_no_image_summary_calls(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_summarize(**kwargs: Any) -> AssetSummary:
        calls.append(kwargs["image_paths"][0])
        return AssetSummary(summary="unexpected")

    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=False)

    _, rows, is_new_image = handle_image(
        rows,
        _create_image_meta(1),
        asset_store,
        headings_stack,
        "Heading",
        0,
        smart_summary=False,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )
    scheduler.run_all()

    assert is_new_image is True
    assert calls == []
    assert rows[0][COL_SUMMARY] == "image-[1]"
    assert "unexpected" not in str(rows[0][0])


def test_docx_table_image_summary_is_applied_before_html_render(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_summarize(**kwargs: Any) -> AssetSummary:
        calls.append(kwargs["usage_task"])
        return AssetSummary(summary="table cell summary", title="table image title")

    monkeypatch.setattr(settings, "DOCX_IMAGE_SUMMARY_MAX_CONCURRENT", 4)
    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=True)
    table = _create_docx_table()

    _, rows, next_image_count = handle_table(
        rows,
        table,
        asset_store,
        headings_stack,
        "Heading",
        0,
        summary_table=False,
        summary_image=True,
        cell_images={(0, 1): [_create_image_meta(1)]},
        img_count=0,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )

    assert calls == ["parser.docx.table_image"]
    assert next_image_count == 1
    assert rows[0][2] == "image"
    assert str(rows[0][1]) == "images/table-[1]-image-[1] Heading.png"
    assert rows[0][COL_SUMMARY] == "image-[1]\ntable cell summary"
    assert rows[0][COL_ASSET_TITLE] == "table image title"
    assert "table image title" not in str(rows[0][1])
    assert rows[1][2] == "table"

    table_path = tmp_path / str(rows[1][1])
    table_html = table_path.read_text(encoding="utf-8")
    assert "<td>first</td><td>second<br/><em>[table cell summary]</em></td>" in table_html


def test_docx_long_table_names_keep_written_asset_references(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    descriptor: str = "\u6587" * 12 + "\U0001f680" * 80
    title: str = f"Table {descriptor}"

    def fake_summarize(**_: Any) -> AssetSummary:
        return AssetSummary(summary="Table summary", title=title)

    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)
    asset_store: DocxAssetStore = _create_asset_store(tmp_path)
    headings_stack: list[dict[str, Any]] = _create_headings_stack()
    table: Any = _create_docx_table()

    _, rows, _ = handle_table(
        [],
        table,
        asset_store,
        headings_stack,
        f"Heading {descriptor}",
        0,
        summary_table=True,
        summary_image=False,
        cell_images={(0, 1): [_create_image_meta(1)]},
        img_count=0,
        seen_images={},
    )

    image_row, table_row = rows
    image_path: Path = tmp_path / str(image_row[1])
    table_path: Path = tmp_path / str(table_row[1])
    assert len(image_path.name.encode("utf-8")) <= MAX_INTERNAL_FILENAME_BYTES
    assert len(table_path.name.encode("utf-8")) <= MAX_INTERNAL_FILENAME_BYTES
    assert image_path.name.startswith("table-[1]-image-[1] Heading")
    assert table_path.name.startswith("table-[1] Table")
    assert image_path.suffix == ".png"
    assert table_path.suffix == ".html"
    assert image_path.read_bytes() == _create_image_bytes(1)
    assert "<td>second" in table_path.read_text(encoding="utf-8")
    assert str(image_row[1]) in str(image_row[0])
    assert f"[{table_row[1]}]" in headings_stack[-1]["content"][-1]
    assert table_row[COL_ASSET_TITLE] == title


def test_docx_image_summary_failure_keeps_fallback_reference(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    def fake_summarize(**_: Any) -> AssetSummary:
        raise RuntimeError("provider failed")

    monkeypatch.setattr(settings, "DOCX_IMAGE_SUMMARY_MAX_CONCURRENT", 4)
    monkeypatch.setattr("shared.services.ai.summary.engine.summarize", fake_summarize)

    asset_store = _create_asset_store(tmp_path)
    headings_stack = _create_headings_stack()
    rows: list[list[object]] = []
    seen_images: dict[str, dict[str, str]] = {}
    scheduler = DocxImageSummaryScheduler(should_summarize=True)

    _, rows, is_new_image = handle_image(
        rows,
        _create_image_meta(1),
        asset_store,
        headings_stack,
        "Heading",
        0,
        smart_summary=True,
        seen_images=seen_images,
        image_summary_scheduler=scheduler,
    )
    scheduler.run_all()

    assert is_new_image is True
    assert rows[0][COL_SUMMARY] == "image-[1]"
    assert rows[0][COL_ASSET_TITLE] == ""
    assert str(rows[0][0]).startswith("\n[images/")
    assert "provider failed" not in str(rows[0][0])


def _create_asset_store(tmp_path: Path) -> DocxAssetStore:
    asset_store = DocxAssetStore(str(tmp_path))
    asset_store.reset()
    return asset_store


def _create_headings_stack() -> list[dict[str, Any]]:
    return [{"level": 1, "heading": "Heading", "content": ["nearby context"]}]


def _create_image_meta(seed: int) -> dict[str, Any]:
    return {
        "image_name": f"image-{seed}.png",
        "data": _create_image_bytes(seed),
        "size": 12 * 1024,
    }


def _create_image_bytes(seed: int) -> bytes:
    image = Image.new(
        "RGB",
        (32, 32),
        (seed % 255, (seed * 23) % 255, (seed * 47) % 255),
    )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _create_docx_table() -> Any:
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "first"
    table.cell(0, 1).text = "second"
    return table
