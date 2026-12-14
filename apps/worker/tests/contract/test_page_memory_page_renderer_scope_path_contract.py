"""Contract: page_memory renders into per-scope paths with page-{n}.png names."""

from __future__ import annotations

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.document_agent.visual as visual
import app.services.page_memory.page_renderer as page_renderer


def test_render_document_pages_requires_scope_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scope_id"):
        page_renderer.render_document_pages(
            pdf_path=str(tmp_path / "missing.pdf"),
            page_count=1,
            output_dir=str(tmp_path),
            scope_id="  ",
            pages=[1],
        )


def test_render_document_pages_writes_under_scope_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def _fake_render_pages(ctx, pages, **kwargs):
        captured["folder_name"] = kwargs.get("folder_name")
        captured["prefix"] = kwargs.get("prefix")
        captured["output_dir"] = ctx.output_dir
        folder = Path(ctx.output_dir) / str(kwargs["folder_name"])
        folder.mkdir(parents=True, exist_ok=True)
        results = []
        for page in pages:
            png_path = folder / f"page-{page}.png"
            png_path.write_bytes(b"png")
            results.append({"page": page, "png_path": str(png_path)})
        return results

    monkeypatch.setattr(page_renderer, "render_pages", _fake_render_pages)

    results = page_renderer.render_document_pages(
        pdf_path=str(tmp_path / "doc.pdf"),
        page_count=78,
        output_dir=str(tmp_path),
        scope_id="p58-60",
        pages=[60],
    )

    assert captured["folder_name"] == "pages/p58-60"
    assert captured["prefix"] == ""
    assert len(results) == 1
    assert Path(results[0].image_path) == tmp_path / "pages" / "p58-60" / "page-60.png"
    assert Path(results[0].image_path).is_file()


def test_render_document_pages_batches_pages_under_one_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[int], int, float | None]] = []

    def render_batch(
        worker,
        pdf_path: str,
        pages: list[int],
        output_dir: str,
        dpi: int,
        prefix: str,
        *,
        timeout: int,
        deadline: float | None = None,
    ) -> dict[str, list[dict[str, int | str]]]:
        assert worker is visual._render_pages_worker
        assert pdf_path == str(tmp_path / "doc.pdf")
        assert Path(output_dir) == tmp_path / "pages" / "m0"
        assert dpi == 144
        assert prefix == ""
        assert len(pages) <= 100
        calls.append((pages, timeout, deadline))
        return {
            "results": [
                {"page": page, "png_path": f"{output_dir}/page-{page}.png"}
                for page in pages
            ]
        }

    monkeypatch.setattr(visual, "run_in_child_process", render_batch)
    monkeypatch.setattr(page_renderer, "time", SimpleNamespace(monotonic=lambda: 50.0))
    results = page_renderer.render_document_pages(
        pdf_path=str(tmp_path / "doc.pdf"),
        page_count=201,
        output_dir=str(tmp_path),
        scope_id="m0",
        pages=[*range(201, 0, -1), 0, 201, 202],
        page_texts={101: "body text"},
        dpi=144,
        timeout=900,
    )

    assert calls == [
        (list(range(1, 101)), 300, 1850.0),
        (list(range(101, 201)), 300, 1850.0),
        ([201], 300, 1850.0),
    ]
    assert [page.page_index for page in results] == list(range(1, 202))
    assert results[100].raw_text == "body text"
    assert Path(results[-1].image_path).name == "page-201.png"


def test_render_document_pages_aborts_after_a_batch_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempted: list[int] = []

    def render_batch(worker, pdf_path, pages, output_dir, dpi, prefix, **kwargs):
        attempted.append(pages[0])
        if pages[0] >= 101:
            raise TimeoutError("render batch timed out")
        return {"results": []}

    monkeypatch.setattr(visual, "run_in_child_process", render_batch)

    with pytest.raises(TimeoutError, match="render batch timed out"):
        page_renderer.render_document_pages(
            pdf_path=str(tmp_path / "doc.pdf"),
            page_count=201,
            output_dir=str(tmp_path),
            scope_id="m0",
        )

    assert attempted == [1, 101]
