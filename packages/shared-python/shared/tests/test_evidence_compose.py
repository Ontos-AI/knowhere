from __future__ import annotations

import asyncio
import base64
import os
import threading
from collections.abc import Iterator

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from pathlib import Path

import pytest

from shared.services.retrieval.hydration import evidence_compose
from shared.services.retrieval.hydration.evidence_compose import (
    compose_evidence_parts,
    group_evidence_units,
)
from shared.services.retrieval.hydration.result_assembly import assemble_retrieval_results
from shared.services.retrieval.hydration.table_grid import load_table_html


@pytest.mark.parametrize("include_images", [False, True])
def test_missing_chapter_images_report_one_warning_and_keep_text(
    monkeypatch: pytest.MonkeyPatch, include_images: bool,
) -> None:
    warnings: list[str] = []

    def record_warning(message: str, *args: object) -> None:
        warnings.append(message.format(*args))

    monkeypatch.setattr(evidence_compose.logger, "warning", record_warning)
    row = {
        "chunk_id": "chapter",
        "chunk_type": "page",
        "content": "Original evidence",
        "chunk_metadata": {"enrichment_state": "coarse", "page_nums": list(range(1, 311))},
    }
    assert compose_evidence_parts(row, {}, include_images=include_images) == [
        {"type": "text", "text": "Original evidence"}
    ]
    assert len(warnings) == 1
    assert "missing page image" in warnings[0]
    assert "310" in warnings[0]


def test_page_parts_are_summary_then_page_image(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": media_type,
            "data": base64.b64encode(b"page").decode("ascii"),
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "chunk_metadata": {
                "summary": "制度摘要",
                "page_nums": [4],
                "page_assets": [
                    {
                        "page_num": 4,
                        "artifact_ref": "page_citation_assets/page-4.png",
                        "content_type": "image/png",
                    }
                ],
            },
        },
        {},
    )
    assert parts[0] == {"type": "text", "text": "制度摘要"}
    assert parts[1]["type"] == "image"
    assert parts[1]["media_type"] == "image/png"


def test_unrefined_page_parts_include_raw_text_and_page_image(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": media_type,
            "data": base64.b64encode(b"page").decode("ascii"),
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "M0 born-digital text",
            "chunk_metadata": {
                "enrichment_state": "text",
                "page_nums": [1],
                "page_assets": [
                    {
                        "page_num": 1,
                        "artifact_ref": "page_citation_assets/page-1.png",
                        "content_type": "image/png",
                    }
                ],
            },
        },
        {},
    )
    assert parts[0] == {"type": "text", "text": "M0 born-digital text"}
    assert parts[1]["type"] == "image"
    assert parts[1]["media_type"] == "image/png"


def test_refined_page_parts_include_content_and_inline_connected_charts() -> None:
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "见表 [tables/a.html] 结束",
            "chunk_metadata": {
                "summary": "节点摘要",
                "enrichment_state": "refined",
                "connect_to": [
                    {
                        "target": "table-1",
                        "relation": "embeds",
                        "ref": "[tables/a.html]",
                    }
                ],
            },
        },
        {
            "table-1": {
                "chunk_type": "table",
                "content": "<table><tr><td>Q4</td></tr></table>",
            }
        },
    )
    assert parts[0] == {"type": "text", "text": "节点摘要"}
    composed_text = "".join(
        part["text"] for part in parts if part["type"] == "text"
    )
    assert "<table><tr><td>Q4</td></tr></table>" in composed_text
    assert "[tables/" not in composed_text


def test_refined_page_skips_duplicate_page_png_when_drawing_asset_already_embedded(
    monkeypatch,
) -> None:
    payload = base64.b64encode(b"same-png").decode("ascii")

    def _read(row, artifact, media_type):  # noqa: ANN001
        del row, artifact
        return {
            "type": "image",
            "media_type": media_type or "image/png",
            "data": payload,
        }

    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        _read,
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "",
            "job_id": "job-1",
            "chunk_metadata": {
                "summary": "图纸",
                "enrichment_state": "refined",
                "page_nums": [2],
                "page_assets": [
                    {
                        "page_num": 2,
                        "artifact_ref": "pages/page-2.png",
                        "content_type": "image/png",
                    }
                ],
                "connect_to": [
                    {
                        "target": "img-1",
                        "relation": "embeds",
                        "ref": "[images/image-[2-1] A-01.png]",
                    }
                ],
            },
        },
        {
            "img-1": {
                "chunk_type": "image",
                "file_path": "images/image-[2-1] A-01.png",
                "job_id": "job-1",
            }
        },
    )
    images = [part for part in parts if part.get("type") == "image"]
    assert len(images) == 1
    assert images[0]["data"] == payload


def test_unrefined_page_parts_use_matched_pages_only(monkeypatch) -> None:
    seen: list[str] = []

    def _read(row, artifact, media_type):  # noqa: ANN001
        seen.append(artifact)
        return {
            "type": "image",
            "media_type": media_type,
            "data": base64.b64encode(artifact.encode()).decode("ascii"),
        }

    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        _read,
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "MIX chapter",
            "matched_page_nums": [141],
            "chunk_metadata": {
                "enrichment_state": "coarse",
                "page_nums": [139, 140, 141],
                "page_assets": [
                    {
                        "page_num": 139,
                        "artifact_ref": "page_citation_assets/page-139.png",
                        "content_type": "image/png",
                    },
                    {
                        "page_num": 141,
                        "artifact_ref": "page_citation_assets/page-141.png",
                        "content_type": "image/png",
                    },
                ],
            },
        },
        {},
    )
    assert parts[0] == {"type": "text", "text": "MIX chapter"}
    assert [part["type"] for part in parts[1:]] == ["image"]
    assert seen == ["page_citation_assets/page-141.png"]


@pytest.mark.asyncio
async def test_assemble_coarse_page_shrinks_to_matched_pages() -> None:
    assembled = await assemble_retrieval_results(
        rows=[
            {
                "chunk_id": "c1",
                "chunk_type": "page",
                "content": "coarse text",
                "matched_page_nums": [141],
                "chunk_metadata": {
                    "enrichment_state": "coarse",
                    "page_nums": [139, 140, 141],
                    "page_assets": [
                        {"page_num": 139, "artifact_ref": "p139.png"},
                        {"page_num": 141, "artifact_ref": "p141.png"},
                    ],
                },
            }
        ],
        exclude_document_ids=[],
        exclude_sections=[],
    )
    assert assembled[0]["page_nums"] == [141]
    assert assembled[0]["content"] == "coarse text"
    assert assembled[0]["content_source"] == "raw"
    assert [item["page_num"] for item in assembled[0]["chunk_metadata"]["page_assets"]] == [
        141
    ]


@pytest.mark.asyncio
async def test_assemble_downloads_evidence_without_blocking_the_event_loop(
    monkeypatch,
) -> None:
    # A download only finishes once the event loop runs the releaser, so it
    # times out if assembly downloads on the loop itself.
    download_started = threading.Event()
    release = threading.Event()
    released: list[bool] = []

    def blocking_read(row, artifact, media_type):
        download_started.set()
        released.append(release.wait(timeout=5))
        return {"type": "image", "media_type": media_type, "data": artifact}

    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        blocking_read,
    )

    async def release_after_first_download() -> None:
        await asyncio.to_thread(download_started.wait, 5)
        release.set()

    def page_row(chunk_id: str, page: int) -> dict:
        return {
            "chunk_id": chunk_id,
            "chunk_type": "page",
            "content": f"page {page}",
            "chunk_metadata": {
                "enrichment_state": "refined",
                "page_nums": [page],
                "page_assets": [{"page_num": page, "artifact_ref": f"p{page}.png"}],
            },
        }

    assembled, _ = await asyncio.gather(
        assemble_retrieval_results(
            rows=[page_row("c1", 1), page_row("c2", 2)],
            exclude_document_ids=[],
            exclude_sections=[],
        ),
        release_after_first_download(),
    )

    assert released == [True, True]
    assert [row["chunk_id"] for row in assembled] == ["c1", "c2"]
    assert [
        [part["data"] for part in row["composed"] if part["type"] == "image"]
        for row in assembled
    ] == [["p1.png"], ["p2.png"]]


class _TempFileStorage:
    """Writes each download to a file in the caller's temp directory."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.paths: list[Path] = []

    def normalize_artifact_ref(self, artifact_ref: str | None) -> str | None:
        return artifact_ref

    def download_raw_to_temp(self, *, suffix: str, temp_dir: str, **_: object) -> str:
        path = Path(temp_dir) / f"download{suffix}"
        path.write_bytes(self.body)
        self.paths.append(path)
        return str(path)


@pytest.mark.asyncio
async def test_large_results_share_an_inline_image_budget_across_rows(monkeypatch) -> None:
    storage = _TempFileStorage(b"page image")
    monkeypatch.setattr(evidence_compose, "get_result_storage", lambda: storage)
    monkeypatch.setattr(evidence_compose, "_MAX_INLINE_BASE64_BYTES", 16, raising=False)
    rows = [
        {
            "chunk_id": f"chunk-{start}",
            "chunk_type": "page",
            "job_id": "job-1",
            "content": "Section text",
            "chunk_metadata": {
                "enrichment_state": "coarse",
                "page_nums": [start, start + 1],
                "page_assets": [
                    {"page_num": page, "artifact_ref": f"p{page}.png"}
                    for page in (start, start + 1)
                ],
            },
        }
        for start in (1, 3)
    ]
    for _ in range(2):
        result = await assemble_retrieval_results(
            rows=rows, exclude_document_ids=[], exclude_sections=[]
        )
        parts = [part for row in result for part in row["composed"]]
        assert sum(len(part.get("data", "")) for part in parts) == 16
        assert sum(part.get("text", "").startswith("[Page image: p") for part in parts) == 3
        assert all(row["content"] == "Section text" for row in result)
    assert all(not path.parent.exists() for path in storage.paths)


def test_image_download_leaves_no_temp_file(monkeypatch) -> None:
    storage = _TempFileStorage(b"page image")
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose.get_result_storage",
        lambda: storage,
    )
    image = evidence_compose._try_read_image_artifact(
        {"job_id": "job-1"}, "page-1.png", media_type="image/png"
    )
    assert image is not None
    assert base64.b64decode(image["data"]) == b"page image"
    assert len(storage.paths) == 1
    assert not storage.paths[0].parent.exists()


def test_table_download_leaves_no_temp_file(monkeypatch) -> None:
    storage = _TempFileStorage(b"<table><tr><td>1</td></tr></table>")
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.table_grid.get_result_storage",
        lambda: storage,
    )
    html = load_table_html({"job_id": "job-1", "file_path": "tables/t1.html"})
    assert html == "<table><tr><td>1</td></tr></table>"
    assert len(storage.paths) == 1
    assert not storage.paths[0].parent.exists()


@pytest.mark.asyncio
async def test_assemble_refined_page_keeps_full_content() -> None:
    assembled = await assemble_retrieval_results(
        rows=[
            {
                "chunk_id": "c1",
                "chunk_type": "page",
                "content": "verbatim body",
                "chunk_metadata": {
                    "enrichment_state": "refined",
                    "summary": "short",
                    "page_nums": [10, 11],
                },
            }
        ],
        exclude_document_ids=[],
        exclude_sections=[],
    )
    assert assembled[0]["content"] == "verbatim body"
    assert assembled[0]["content_source"] == "content"
    assert assembled[0]["page_nums"] == [10, 11]


def test_standalone_table_uses_html() -> None:
    parts = compose_evidence_parts(
        {
            "chunk_type": "table",
            "content": "<table><tr><td>Q4</td></tr></table>",
            "file_path": "tables/a.html",
        },
        {},
    )
    assert parts[0]["type"] == "text"
    assert "<table><tr><td>Q4</td></tr></table>" in parts[0]["text"]


def test_standalone_table_uses_queried_html() -> None:
    parts = compose_evidence_parts(
        {
            "document_id": "doc_a",
            "chunk_id": "table-1",
            "chunk_type": "table",
            "content": "<table><tr><td>FULL TABLE SHOULD NOT APPEAR</td></tr></table>",
        },
        {},
        queried_tables={
            ("doc_a", "table-1"): "<table><tr><th>Unit</th></tr><tr><td>tablet</td></tr></table>"
        },
    )
    assert parts[0]["type"] == "text"
    assert "tablet" in parts[0]["text"]
    assert "FULL TABLE SHOULD NOT APPEAR" not in parts[0]["text"]


def test_embedded_table_uses_queried_html() -> None:
    parts = compose_evidence_parts(
        {
            "document_id": "doc_a",
            "chunk_id": "text-1",
            "chunk_type": "text",
            "content": "见表 [tables/a.html] 结束",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "table-1",
                        "relation": "embeds",
                        "ref": "[tables/a.html]",
                    }
                ]
            },
        },
        {
            "table-1": {
                "document_id": "doc_a",
                "chunk_id": "table-1",
                "chunk_type": "table",
                "content": "<table><tr><td>FULL TABLE SHOULD NOT APPEAR</td></tr></table>",
            }
        },
        queried_tables={
            ("doc_a", "table-1"): "<table><tr><th>Unit</th></tr><tr><td>tablet</td></tr></table>"
        },
    )
    composed_text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert "tablet" in composed_text
    assert "FULL TABLE SHOULD NOT APPEAR" not in composed_text
    assert "[tables/" not in composed_text


def test_standalone_image_is_bytes(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": "image/jpeg",
            "data": "Zm9v",
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "image",
            "content": "chart caption",
            "file_path": "images/a.jpg",
            "job_id": "job-1",
        },
        {},
    )
    assert parts[0] == {"type": "text", "text": "chart caption"}
    assert parts[1] == {"type": "image", "media_type": "image/jpeg", "data": "Zm9v"}


@pytest.mark.asyncio
async def test_text_result_keeps_placeholders_and_composes_assets(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": "image/png",
            "data": "aW1n",
        },
    )
    assembled = await assemble_retrieval_results(
        rows=[
            {
                "chunk_id": "text-1",
                "chunk_type": "text",
                "content": "见表 [tables/a.html] 再看 [images/a.png] 结束",
                "chunk_metadata": {
                    "connect_to": [
                        {
                            "target": "table-1",
                            "relation": "embeds",
                            "ref": "[tables/a.html]",
                        },
                        {
                            "target": "image-1",
                            "relation": "embeds",
                            "ref": "[images/a.png]",
                        },
                    ]
                },
            },
            {
                "chunk_id": "table-1",
                "chunk_type": "table",
                "content": "<table><tr><td>Q4</td></tr></table>",
                "file_path": "tables/a.html",
            },
            {
                "chunk_id": "image-1",
                "chunk_type": "image",
                "file_path": "images/a.png",
                "job_id": "job-1",
            },
        ],
        exclude_document_ids=[],
        exclude_sections=[],
    )
    assert assembled[0]["content"] == "见表 [tables/a.html] 再看 [images/a.png] 结束"
    types = [part["type"] for part in assembled[0]["composed"]]
    assert "image" in types
    composed_text = "".join(
        part["text"] for part in assembled[0]["composed"] if part["type"] == "text"
    )
    assert "<table><tr><td>Q4</td></tr></table>" in composed_text
    assert "[tables/" not in composed_text
    assert "[images/" not in composed_text


@pytest.mark.asyncio
async def test_assemble_uses_queried_subtable_and_keeps_full_without_map() -> None:
    full_html = "<table><tr><td>FULL TABLE SHOULD NOT APPEAR</td></tr></table>"
    sub_html = "<table><tr><th>Unit</th></tr><tr><td>tablet</td></tr></table>"
    rows = [
        {
            "document_id": "doc_a",
            "chunk_id": "table-1",
            "chunk_type": "table",
            "content": full_html,
            "sort_order": 1,
        }
    ]
    queried = await assemble_retrieval_results(
        rows=rows,
        exclude_document_ids=[],
        exclude_sections=[],
        queried_tables={("doc_a", "table-1"): sub_html},
    )
    queried_text = "".join(
        part["text"] for part in queried[0]["composed"] if part["type"] == "text"
    )
    assert "tablet" in queried_text
    assert "FULL TABLE SHOULD NOT APPEAR" not in queried_text

    classic = await assemble_retrieval_results(
        rows=rows,
        exclude_document_ids=[],
        exclude_sections=[],
    )
    classic_text = "".join(
        part["text"] for part in classic[0]["composed"] if part["type"] == "text"
    )
    assert "FULL TABLE SHOULD NOT APPEAR" in classic_text
    assert "tablet" not in classic_text


def test_text_image_keeps_newlines_around_image(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": "image/png",
            "data": "aW1n",
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "text",
            "content": "前 [images/a.png] 后",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "image-1",
                        "relation": "embeds",
                        "ref": "[images/a.png]",
                    }
                ]
            },
        },
        {
            "image-1": {
                "chunk_type": "image",
                "file_path": "images/a.png",
                "job_id": "job-1",
            }
        },
    )
    assert parts[0] == {"type": "text", "text": "前 \n"}
    assert parts[1] == {"type": "image", "media_type": "image/png", "data": "aW1n"}
    assert parts[2] == {"type": "text", "text": "\n"}
    assert parts[3] == {"type": "text", "text": " 后"}


def test_image_placeholder_with_inner_bracket_is_fully_removed(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: None,
    )
    placeholder = (
        "[images/image-3-适应证_(1)二级预防_患者 $^{[99]}$ (I,A)。(2)一级.jpg]"
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "text",
            "content": f"前 {placeholder} 后",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "image-1",
                        "relation": "embeds",
                        "ref": "[images/image-3-适应证_(1)二级预防_患者 $^{[99]",
                    }
                ]
            },
        },
        {
            "image-1": {
                "chunk_type": "image",
                "file_path": "images/image-3-适应证_(1)二级预防_患者 $^{[99]}$ (I,A)。(2)一级.jpg",
                "job_id": "job-1",
            }
        },
    )
    composed_text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert composed_text == "前  后"
    assert "一级.jpg" not in composed_text
    assert all(part["type"] != "image" for part in parts)


def test_unreachable_assets_clear_placeholders(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: None,
    )
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_table_html",
        lambda row, queried_tables=None: None,
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "text",
            "content": "见表 [tables/a.html] 再看 [images/a.png] 结束",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "table-1",
                        "relation": "embeds",
                        "ref": "[tables/a.html]",
                    },
                    {
                        "target": "image-1",
                        "relation": "embeds",
                        "ref": "[images/a.png]",
                    },
                ]
            },
        },
        {
            "table-1": {"chunk_type": "table", "file_path": "tables/a.html"},
            "image-1": {
                "chunk_type": "image",
                "file_path": "images/a.png",
                "job_id": "job-1",
            },
        },
    )
    composed_text = "".join(part["text"] for part in parts if part["type"] == "text")
    assert composed_text == "见表  再看  结束"
    assert all(part["type"] != "image" for part in parts)


def test_missing_placeholder_does_not_append_asset(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": "image/png",
            "data": "aW1n",
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "text",
            "content": "没有占位符",
            "chunk_metadata": {
                "connect_to": [
                    {
                        "target": "image-1",
                        "relation": "embeds",
                        "ref": "[images/a.png]",
                    }
                ]
            },
        },
        {
            "image-1": {
                "chunk_type": "image",
                "file_path": "images/a.png",
                "job_id": "job-1",
            }
        },
    )
    assert parts == [{"type": "text", "text": "没有占位符"}]


def test_page_evidence_reads_assets_once_and_keeps_first_match_in_page_order() -> None:
    class PageAssets(list[dict[str, object]]):
        scans: int = 0

        def __iter__(self) -> Iterator[dict[str, object]]:
            self.scans += 1
            return super().__iter__()

    assets = PageAssets([
        {"page_num": "2", "artifact_ref": "second.png"},
        {"page_num": 1, "artifact_ref": "first.png"},
        {"page_num": 2, "artifact_ref": "duplicate.png"},
        {"page_num": "invalid", "artifact_ref": "invalid.png"},
        {"page_num": 3, "asset_url": "third.png"},
    ])
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "chunk_metadata": {"page_nums": [3, 1, 4, 2, 1], "page_assets": assets},
        },
        {},
        include_images=False,
    )
    assert [part["text"] for part in parts] == [
        "[Page image: third.png]", "[Page image: first.png]", "[Page image: second.png]",
    ]
    assert assets.scans == 1


def test_page_image_requires_matching_page_num(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": media_type,
            "data": "cGFnZQ==",
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "chunk_metadata": {
                "summary": "只要摘要",
                "page_nums": [4],
                "page_assets": [
                    {
                        "page_num": 9,
                        "artifact_ref": "page_citation_assets/page-9.png",
                        "content_type": "image/png",
                    }
                ],
            },
        },
        {},
    )
    assert parts == [
        {"type": "text", "text": "只要摘要"},
        {
            "type": "text",
            "text": "Page image unavailable: page image does not match this page",
        },
    ]


@pytest.mark.parametrize("matched_pages", [[], [1]])
def test_page_image_missing_page_number_does_not_use_first_asset(
    monkeypatch, matched_pages: list[int]
) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.hydration.evidence_compose._try_read_image_artifact",
        lambda row, artifact, media_type: {
            "type": "image",
            "media_type": media_type,
            "data": "cGFnZQ==",
        },
    )
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "matched_page_nums": matched_pages,
            "chunk_metadata": {
                "summary": "只要摘要",
                "page_assets": [
                    {
                        "page_num": 1,
                        "artifact_ref": "page_citation_assets/page-1.png",
                        "content_type": "image/png",
                    }
                ],
            },
        },
        {},
    )
    assert parts == [
        {"type": "text", "text": "只要摘要"},
        {
            "type": "text",
            "text": "Page image unavailable: missing page number",
        },
    ]


def test_group_merges_same_parent_and_splits_different_parents() -> None:
    image = {"type": "image", "media_type": "image/jpeg", "data": "abc"}
    evidence = group_evidence_units(
        [
            {
                "document_id": "doc_a",
                "source_file_name": "心衰指南.pdf",
                "section_path": "3 诊断 / 3.1",
                "kind": "read",
                "sort_order": 10,
                "parts": [
                    {"type": "text", "text": "...3.1 body..."},
                    image,
                ],
            },
            {
                "document_id": "doc_a",
                "source_file_name": "心衰指南.pdf",
                "section_path": "3 诊断 / 3.2",
                "kind": "read",
                "sort_order": 20,
                "parts": [{"type": "text", "text": "...3.2 body..."}],
            },
            {
                "document_id": "doc_a",
                "source_file_name": "心衰指南.pdf",
                "section_path": "5 治疗 / 5.1",
                "kind": "read",
                "sort_order": 30,
                "parts": [{"type": "text", "text": "...5.1 body..."}],
            },
        ]
    )
    assert evidence == [
        {"type": "text", "text": "[E1] [§ 心衰指南.pdf / 3 诊断]"},
        {"type": "text", "text": "  ...3.1 body..."},
        image,
        {"type": "text", "text": "  ...3.2 body..."},
        {"type": "text", "text": "\n"},
        {"type": "text", "text": "[E2] [§ 心衰指南.pdf / 5 治疗]"},
        {"type": "text", "text": "  ...5.1 body..."},
    ]


def test_group_keeps_single_segment_path() -> None:
    evidence = group_evidence_units(
        [
            {
                "document_id": "doc_a",
                "source_file_name": "guide.pdf",
                "section_path": "3 诊断",
                "kind": "read",
                "sort_order": 1,
                "parts": [{"type": "text", "text": "body"}],
            }
        ]
    )
    assert evidence[0] == {"type": "text", "text": "[E1] [§ guide.pdf / 3 诊断]"}
    assert evidence[1] == {"type": "text", "text": "  body"}


def test_group_orders_by_sort_order_not_input_order() -> None:
    evidence = group_evidence_units(
        [
            {
                "document_id": "doc_a",
                "source_file_name": "guide.pdf",
                "section_path": "5 治疗 / 5.1",
                "kind": "read",
                "sort_order": 30,
                "parts": [{"type": "text", "text": "later"}],
            },
            {
                "document_id": "doc_a",
                "source_file_name": "guide.pdf",
                "section_path": "3 诊断 / 3.1",
                "kind": "read",
                "sort_order": 10,
                "parts": [{"type": "text", "text": "earlier"}],
            },
        ]
    )
    assert [part["text"] for part in evidence if part["type"] == "text"] == [
        "[E1] [§ guide.pdf / 3 诊断]",
        "  earlier",
        "\n",
        "[E2] [§ guide.pdf / 5 治疗]",
        "  later",
    ]


def test_group_merges_page_chunks_under_root() -> None:
    evidence = group_evidence_units(
        [
            {
                "document_id": "doc_a",
                "source_file_name": "slides.pptx",
                "section_path": "Root / Overview (2 of 3)",
                "kind": "read",
                "sort_order": 2,
                "parts": [{"type": "text", "text": "page 2"}],
            },
            {
                "document_id": "doc_a",
                "source_file_name": "slides.pptx",
                "section_path": "Root / Overview (1 of 3)",
                "kind": "read",
                "sort_order": 1,
                "parts": [{"type": "text", "text": "page 1"}],
            },
        ]
    )
    assert evidence == [
        {"type": "text", "text": "[E1] [§ slides.pptx]"},
        {"type": "text", "text": "  page 1"},
        {"type": "text", "text": "  page 2"},
    ]


def test_group_titles_a_page_with_its_chapter_and_page() -> None:
    def unit(section_path: str, sort_order: int, page_location: str | None = None) -> dict[str, object]:
        return {
            "document_id": "doc_a",
            "source_file_name": "guide.pdf",
            "section_path": section_path,
            "page_location": page_location,
            "kind": "read",
            "sort_order": sort_order,
            "parts": [{"type": "text", "text": "body"}],
        }

    evidence = group_evidence_units(
        [
            unit("TOC", 1),
            unit("p11", 11, "page 11"),
            unit("p12", 12, "3 诊断 / 3.1 · page 12"),
            unit("p13", 13, "3 诊断 / 3.1 · page 13"),
        ]
    )
    assert [part["text"] for part in evidence if part["text"].startswith("[E")] == [
        "[E1] [§ guide.pdf]",
        "[E2] [§ guide.pdf / page 11]",
        "[E3] [§ guide.pdf / 3 诊断 / 3.1 · page 12]",
        "[E4] [§ guide.pdf / 3 诊断 / 3.1 · page 13]",
    ]


def test_group_places_outline_before_document_groups() -> None:
    evidence = group_evidence_units(
        [
            {
                "document_id": "doc_b",
                "source_file_name": "other.pdf",
                "section_path": "1 Start / body",
                "sort_order": 1,
                "parts": [{"type": "text", "text": "other body"}],
                "kind": "read",
            },
            {
                "document_id": "doc_a",
                "source_file_name": "guide.pdf",
                "section_path": "",
                "sort_order": None,
                "parts": [{"type": "text", "text": "  [O1] guide.pdf\n  1 Overview"}],
                "kind": "outline",
            },
            {
                "document_id": "doc_a",
                "source_file_name": "guide.pdf",
                "section_path": "2 Treatment",
                "sort_order": 4,
                "parts": [{"type": "text", "text": "treatment body"}],
                "kind": "read",
            },
        ]
    )
    assert evidence == [
        {"type": "text", "text": "[E1] [§ other.pdf / 1 Start]"},
        {"type": "text", "text": "  other body"},
        {"type": "text", "text": "\n"},
        {"type": "text", "text": "[E2] [§ guide.pdf]"},
        {"type": "text", "text": "    [O1] guide.pdf\n    1 Overview"},
        {"type": "text", "text": "\n"},
        {"type": "text", "text": "[E3] [§ guide.pdf / 2 Treatment]"},
        {"type": "text", "text": "  treatment body"},
    ]


class _NoDownloadStorage:
    def download_raw_to_temp(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("retrieval without images must not download")


def _forbid_downloads(monkeypatch) -> None:
    monkeypatch.setattr(evidence_compose, "get_result_storage", lambda: _NoDownloadStorage())


def test_without_images_unrefined_scanned_page_names_its_page_image(monkeypatch) -> None:
    _forbid_downloads(monkeypatch)
    row = {
        "chunk_type": "page",
        "job_result_id": "revision",
        "content": "",
        "matched_page_nums": [7],
        "chunk_metadata": {
            "enrichment_state": "coarse",
            "page_nums": [7],
            "page_assets": [{"page_num": 7, "artifact_ref": "page_citation_assets/page-7.png"}],
        },
    }
    parts = compose_evidence_parts(row, {}, include_images=False)
    assert parts == [{"type": "text", "text": "[Page image: page_citation_assets/page-7.png]"}]

    from shared.services.jobs.lifecycle.scope_enrichments import _row_returned_revision_content

    assert _row_returned_revision_content({**row, "composed": parts})


def test_without_images_page_without_page_image_keeps_its_reason(monkeypatch) -> None:
    _forbid_downloads(monkeypatch)
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "",
            "matched_page_nums": [2],
            "chunk_metadata": {"enrichment_state": "coarse", "page_nums": [2]},
        },
        {},
        include_images=False,
    )
    assert len(parts) == 1 and parts[0]["text"].startswith("Page image unavailable: ")


def test_without_images_refined_page_keeps_text_and_names_page_image(monkeypatch) -> None:
    _forbid_downloads(monkeypatch)
    parts = compose_evidence_parts(
        {
            "chunk_type": "page",
            "content": "正文",
            "chunk_metadata": {
                "summary": "摘要",
                "enrichment_state": "refined",
                "page_nums": [4],
                "page_assets": [
                    {"page_num": 4, "artifact_ref": "p4.png", "asset_url": "https://cdn/p4.png"}
                ],
            },
        },
        {},
        include_images=False,
    )
    assert parts == [
        {"type": "text", "text": "摘要"},
        {"type": "text", "text": "正文"},
        {"type": "text", "text": "[Page image: https://cdn/p4.png]"},
    ]


def test_without_images_text_and_standalone_images_become_references(monkeypatch) -> None:
    _forbid_downloads(monkeypatch)
    image_row = {"chunk_type": "image", "content": "图注", "file_path": "images/a.png"}
    text_parts = compose_evidence_parts(
        {
            "chunk_type": "text",
            "content": "见图 [images/a.png] 结束",
            "chunk_metadata": {
                "connect_to": [{"target": "img-1", "relation": "embeds", "ref": "[images/a.png]"}]
            },
        },
        {"img-1": image_row},
        include_images=False,
    )
    assert all(part["type"] == "text" for part in text_parts)
    assert "[Image: images/a.png]" in "".join(part["text"] for part in text_parts)
    assert compose_evidence_parts(image_row, {}, include_images=False) == [
        {"type": "text", "text": "图注"},
        {"type": "text", "text": "[Image: images/a.png]"},
    ]
