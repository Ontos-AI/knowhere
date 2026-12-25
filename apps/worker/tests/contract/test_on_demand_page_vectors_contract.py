"""Electronic PDFs keep no page vectors; title locating embeds pages on demand."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import gevent  # noqa: E402

from app.services.document_agent import visual  # noqa: E402
from app.services.document_agent.manifest import (  # noqa: E402
    PAGE_VECTORS_ON_DEMAND_SETTING,
    VISUAL_PAGE_QUERY_SETTING,
    DocumentProfile,
    PageLabel,
    ToolContext,
)
from app.services.document_agent.tools import find_toc_anchor_pages as toc_anchor_tool  # noqa: E402
from app.services.document_ingestion.success_finalization import (  # noqa: E402
    _collect_missing_page_embeddings,
    _page_vector_plan,
)
from app.services.page_memory.phase_a import build_coarse_text_dataframe  # noqa: E402

# Page p's image vector points at angle p; the query "near p" points there too.
_UNIT = {page: [float(page == axis) for axis in range(1, 9)] for page in range(1, 9)}


def _on_demand_query(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    embedded: list[list[int]],
    failing: frozenset[int] = frozenset(),
    loaded: list[int] | None = None,
    pause: float = 0.0,
):
    from app.services.page_memory import memory_service, page_vector_query

    def fake_embed(*, image_path_by_page, pages, filename):
        assert filename == "digital.pdf"
        embedded.append(list(pages))
        if pause:
            gevent.sleep(pause)
        return {
            page: _UNIT[page]
            for page in pages
            if page in image_path_by_page and page not in failing
        }

    def load_image(page: int) -> str:
        if loaded is not None:
            loaded.append(page)
        return f"/tmp/page-{page}.png"

    monkeypatch.setattr(memory_service, "embed_rendered_pages", fake_embed)
    monkeypatch.setattr(
        page_vector_query,
        "embed_query",
        lambda text, **_kw: _UNIT[int(text.split()[-1])],
    )
    return page_vector_query.on_demand_visual_page_query(
        image_pages=[1, 2, 3, 4, 5, 6, 7, 8],
        load_image=load_image,
        filename="digital.pdf",
        vectors_path=tmp_path / "phase_b" / "title_page_vectors.npz",
    )


def test_on_demand_query_embeds_only_the_asked_range_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    embedded: list[list[int]] = []
    loaded: list[int] = []
    query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded, loaded=loaded)

    assert 2 in query(["near 2"], start_page=1, end_page=3)
    assert embedded == [[1, 2, 3]]
    assert query(["near 3"], start_page=2, end_page=5) >= {3}
    assert embedded == [[1, 2, 3], [4, 5]], "pages 2-3 are reused"
    assert query(["near 1"], start_page=1, end_page=5) >= {1}
    assert embedded == [[1, 2, 3], [4, 5]]
    assert loaded == [1, 2, 3, 4, 5], "each page image is downloaded once"


def test_on_demand_query_without_queries_embeds_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    embedded: list[list[int]] = []
    query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded)

    assert query([], start_page=1, end_page=8) == set()
    assert query(["near 2"], start_page=9) == set()
    assert embedded == []


def test_on_demand_query_remembers_a_failed_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    embedded: list[list[int]] = []
    query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded, failing=frozenset({2}))

    assert 2 not in query(["near 2"], start_page=2, end_page=4)
    assert 2 not in query(["near 2"], start_page=1, end_page=4)
    assert embedded == [[2, 3, 4], [1]], "a failed page is not embedded again"
    assert query(["near 2"], start_page=2, end_page=2) == set()


def test_concurrent_searches_embed_each_page_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    embedded: list[list[int]] = []
    query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded, pause=0.01)

    first = gevent.spawn(query, ["near 2"], start_page=1, end_page=4)
    second = gevent.spawn(query, ["near 5"], start_page=3, end_page=6)
    gevent.joinall([first, second], raise_error=True)

    assert 2 in first.value and 5 in second.value
    assert sorted(page for batch in embedded for page in batch) == [1, 2, 3, 4, 5, 6]
    assert embedded == [[1, 2, 3, 4], [5, 6]]


def test_on_demand_query_download_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.services.page_memory import page_vector_query

    embedded: list[list[int]] = []
    query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded)

    def broken_load(_page: int) -> str:
        raise OSError("storage down")

    broken = page_vector_query.on_demand_visual_page_query(
        image_pages=[1, 2],
        load_image=broken_load,
        filename="digital.pdf",
        vectors_path=tmp_path / "phase_b" / "title_page_vectors.npz",
    )
    with pytest.raises(OSError):
        broken(["near 1"], start_page=1, end_page=2)
    assert query(["near 1"], start_page=1, end_page=1) == {1}


def test_the_next_run_embeds_only_pages_no_earlier_run_embedded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from shared.services.ai.embedding import multimodal_client

    monkeypatch.setattr(multimodal_client.settings, "EMBEDDING_DIM", len(_UNIT[1]))
    embedded: list[list[int]] = []

    def ask(*, failing: frozenset[int] = frozenset(), end_page: int = 4) -> set[int]:
        query = _on_demand_query(monkeypatch, tmp_path, embedded=embedded, failing=failing)
        return query(["near 2"], start_page=1, end_page=end_page)

    assert 2 in ask(failing=frozenset({3}))
    assert 2 in ask()
    assert 2 in ask(end_page=5)
    # The page that failed is tried again; the others are not.
    assert embedded == [[1, 2, 3, 4], [3], [5]]

    # Vectors of another model are not compared with this one's.
    monkeypatch.setattr(multimodal_client.settings, "EMBEDDING_MODEL", "another/model")
    ask()
    assert embedded[3:] == [[1, 2, 3, 4]]

    (tmp_path / "phase_b" / "title_page_vectors.npz").write_bytes(b"damaged")
    assert 2 in ask()
    assert embedded[4:] == [[1, 2, 3, 4]]


# ── TOC anchor search: the front window only ─────────────────────────────────


@pytest.mark.parametrize(
    ("page_count", "end_page"),
    [(20, 30), (55, 30), (300, 30), (301, 31), (1000, 100)],
)
def test_toc_visual_end_page(page_count: int, end_page: int) -> None:
    assert toc_anchor_tool.toc_visual_end_page(page_count) == end_page


@pytest.mark.parametrize(
    ("on_demand", "expected_end"),
    [(True, 40), (False, None)],
)
def test_toc_anchor_search_limits_on_demand_vectors_to_the_front(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    on_demand: bool,
    expected_end: int | None,
) -> None:
    from app.services.document_agent.pdf_text import LineDraft, build_page_text_bands
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard(page_count=400)
    blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"],
        category_label="Book",
        routing_category="generic",
    )
    blackboard.page_labels = [
        PageLabel(page=page, kind="portrait") for page in range(1, 401)
    ]
    blackboard.page_full_text_cache = {
        3: build_page_text_bands((LineDraft(text="CONTENTS"),)),
    }
    ranges: list[tuple[int | None, int | None]] = []

    def visual_query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        ranges.append((start_page, end_page))
        return {3}

    settings: dict[str, object] = {VISUAL_PAGE_QUERY_SETTING: visual_query}
    if on_demand:
        settings[PAGE_VECTORS_ON_DEMAND_SETTING] = True
    ctx = ToolContext(
        pdf_path=str(tmp_path / "book.pdf"),
        job_id="job-front-window",
        blackboard=blackboard,
        trace=None,
        output_dir=str(tmp_path / "out"),
        settings=settings,
    )

    def fake_render(_worker, _pdf_path, pages, output_dir, _dpi, _prefix, **_kwargs):
        results = []
        for page in pages:
            png = Path(output_dir) / f"toc_anchor_page_{page}.png"
            png.write_bytes(b"png")
            results.append({"page": page, "png_path": str(png)})
        return {"ok": True, "results": results}

    monkeypatch.setattr(visual, "run_in_child_process", fake_render)
    toc_anchor_tool.find_toc_anchor_pages(ctx, {})

    assert ranges == [(None, expected_end)]


# ── The plan travels from the M0 rows to the revision ────────────────────────


def _m0_rows(page_vectors) -> list[dict[str, object]]:
    from shared.services.chunks.dataframe_chunk_converter import dataframe_to_chunks

    dataframe = build_coarse_text_dataframe(
        page_texts={1: "one", 2: "two"},
        body_text_by_page={1: "one", 2: "two"},
        page_count=2,
        filename="digital.pdf",
        image_path_by_page={},
        embeddings_by_page=None,
        page_vectors=page_vectors,
    )
    return list(dataframe_to_chunks(dataframe))


def test_on_demand_rows_mark_the_plan_and_leave_nothing_to_repair() -> None:
    rows = _m0_rows("on_demand")

    assert {row["metadata"]["embedding_status"] for row in rows} == {"on_demand"}
    assert _page_vector_plan(rows) == "on_demand"
    assert _collect_missing_page_embeddings(rows) == []


def test_every_page_rows_stay_pending_for_the_structure_stage() -> None:
    rows = _m0_rows("every_page")

    assert {row["metadata"]["embedding_status"] for row in rows} == {"pending"}
    assert _page_vector_plan(rows) == "every_page"
    assert _collect_missing_page_embeddings(rows) == [1, 2]
