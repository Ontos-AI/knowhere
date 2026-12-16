"""Page vectors reach TOC profiling that runs before publication."""

from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pymupdf
import pytest
from PIL import Image


def _write_pdf(path: Path, *, native_text: bool, page_count: int = 3) -> None:
    image_bytes: BytesIO = BytesIO()
    Image.new("RGB", (32, 32), "gray").save(image_bytes, format="PNG")
    with pymupdf.open() as document:
        for page_number in range(1, page_count + 1):
            page = document.new_page(width=600, height=800)
            if native_text:
                page.insert_text((40, 100), f"Native body text of page {page_number}.")
            else:
                page.insert_image(pymupdf.Rect(0, 0, 600, 800), stream=image_bytes.getvalue())
        document.save(path)


def _profile_pdf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    embeddings_by_page: dict[int, list[float]],
    scanned: bool = True,
) -> tuple[object, dict[str, object]]:
    from app.services.document_agent import coordinator as coordinator_module
    from app.services.document_agent.coordinator import ProfileCoordinator
    from app.services.document_agent.manifest import (
        VISUAL_PAGE_QUERY_SETTING,
        DocumentProfile,
        TocResult,
        ToolResult,
    )
    from app.services.document_parser.profiling.doc_profiler import profile_document
    from app.services.page_memory import memory_service, page_vector_query

    source: Path = tmp_path / "document.pdf"
    _write_pdf(source, native_text=not scanned)
    classification = DocumentProfile(
        is_scanned=scanned,
        category=["04000000"],
        category_label="Scanned contract book",
        routing_category="generic",
        language="en",
    )
    monkeypatch.setattr(
        coordinator_module.CoarseProfiler,
        "classify",
        lambda _profiler: (classification, ToolResult(status="ok", payload={})),
    )
    monkeypatch.setattr(
        memory_service,
        "embed_rendered_pages",
        lambda *, image_path_by_page, pages, filename: {
            page: vector
            for page, vector in embeddings_by_page.items()
            if page in image_path_by_page
        },
    )
    monkeypatch.setattr(page_vector_query, "embed_query", lambda text, **_: [1.0, 0.0])

    seen: dict[str, object] = {}

    def toc_pipeline(coordinator: ProfileCoordinator) -> None:
        query = coordinator.ctx.settings.get(VISUAL_PAGE_QUERY_SETTING)
        seen["toc_pages"] = query(["contents"]) if query is not None else None
        coordinator.blackboard.toc_result = TocResult(method="none")

    monkeypatch.setattr(ProfileCoordinator, "_run_toc_extraction_pipeline", toc_pipeline)
    output_dir: Path = tmp_path / "out"
    output_dir.mkdir()
    builder = memory_service._PageVectorsBeforeToc(
        pdf_path=str(source),
        filename="document.pdf",
        output_dir=str(output_dir),
    )
    profile_document(
        str(source),
        output_dir=str(output_dir),
        visual_page_query_builder=builder,
    )
    return builder, seen


def test_scanned_toc_searches_page_vectors_embedded_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder, seen = _profile_pdf(
        tmp_path,
        monkeypatch,
        embeddings_by_page={1: [0.0, 1.0], 2: [1.0, 0.0], 3: [0.7, 0.7]},
    )

    assert seen["toc_pages"] == {1, 2, 3}
    assert builder.embedded is True
    assert set(builder.embeddings_by_page) == {1, 2, 3}
    # The profile purges only its own debug visuals; the baseline reuses these.
    assert set(builder.image_path_by_page) == {1, 2, 3}
    assert all(Path(path).is_file() for path in builder.image_path_by_page.values())


def test_toc_without_page_vectors_skips_the_visual_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder, seen = _profile_pdf(tmp_path, monkeypatch, embeddings_by_page={})

    assert seen["toc_pages"] is None
    assert builder.embedded is True
    assert builder.embeddings_by_page == {}


def test_native_toc_keeps_text_first_without_embedding_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder, seen = _profile_pdf(
        tmp_path,
        monkeypatch,
        embeddings_by_page={1: [1.0, 0.0]},
        scanned=False,
    )

    assert seen["toc_pages"] is None
    assert builder.embedded is False
    assert builder.image_path_by_page == {}


def test_in_memory_query_keeps_nearest_pages_per_keyword_within_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import page_vector_query

    vectors: dict[str, list[float]] = {"chapter": [1.0, 0.0], "index": [0.0, 1.0]}
    monkeypatch.setattr(page_vector_query, "embed_query", lambda text, **_: vectors[text])
    query = page_vector_query.in_memory_visual_page_query(
        {
            1: [1.0, 0.0],
            2: [0.9, 0.1],
            3: [0.8, 0.2],
            4: [0.1, 0.9],
            5: [0.0, 1.0],
        }
    )

    assert query(["chapter"]) == {1, 2, 3}
    assert query(["chapter"], start_page=3, end_page=5) == {3, 4, 5}
    assert query(["chapter", "index"]) == {1, 2, 3, 4, 5}
    assert query(["chapter"], start_page=6) == set()
    assert query([]) == set()


def test_progressive_baseline_reuses_pages_embedded_before_toc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.page_memory import memory_service, page_renderer

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pages embedded before TOC must not be rendered or embedded again")

    monkeypatch.setattr(page_renderer, "render_document_pages", fail)
    monkeypatch.setattr(memory_service, "embed_rendered_pages", fail)
    images: dict[int, str] = {1: str(tmp_path / "page-1.png"), 2: str(tmp_path / "page-2.png")}
    builder = memory_service._PageVectorsBeforeToc(
        pdf_path=str(tmp_path / "source.pdf"),
        filename="native.pdf",
        output_dir=str(tmp_path),
        image_path_by_page=images,
        embeddings_by_page={1: [1.0, 0.0]},
        embedded=True,
    )
    profile = SimpleNamespace(
        page_full_text_cache={1: "Native page one", 2: "Native page two"},
        page_body_text_cache={1: "Native page one", 2: "Native page two"},
        is_scanned=False,
    )

    pages = memory_service._prepare_progressive_pages(
        pdf_path=builder.pdf_path,
        filename="native.pdf",
        output_dir=str(tmp_path),
        page_count=2,
        profile=profile,  # type: ignore[arg-type]
        include_page_assets=True,
        page_vectors=builder,
    )

    assert pages.image_path_by_page == images
    assert pages.embeddings_by_page == {1: [1.0, 0.0]}
