"""Phase A I/O: coarse rows, frozen manifest, and result-upload handoff."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_ingestion import (
    success_finalization as success_finalization_mod,
)  # noqa: E402
from app.services.document_ingestion.parse_result_package import (  # noqa: E402
    GeneratedResultPackage,
    ParseArtifact,
    ParseResultPackage,
)
from app.services.page_memory.phase_a import (  # noqa: E402
    PHASE_B_ANATOMY_REL,
    PHASE_B_BLACKBOARD_REL,
    PHASE_B_BODY_TEXT_REL,
    PHASE_B_FULL_TEXT_REL,
    PHASE_B_MANIFEST_REL,
    PHASE_B_SOURCE_PDF_REL,
    build_coarse_text_dataframe,
    build_phase_a,
    next_title_by_path_from_manifest,
    persist_phase_b_inputs,
    require_phase_a_manifest,
    scopes_from_phase_a_manifest,
)
from app.services.page_memory.skeleton_extractor import SectionSkeleton  # noqa: E402
from shared.models.schemas.page_memory_config import PageMemoryConfig  # noqa: E402
from shared.services.chunks.dataframe_chunk_converter import dataframe_to_chunks  # noqa: E402
from shared.services.storage.result_storage import JobResultStorage  # noqa: E402


def _anatomy(*, toc_pages: list[int] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        page_features=[],
        page_labels=[],
        toc_result=SimpleNamespace(toc_pages=toc_pages or []),
        to_dict=lambda: {"page_count": 4, "toc_pages": toc_pages or []},
    )


def _profile(
    *,
    skeletons: list[SectionSkeleton],
    page_texts: dict[int, str],
    body_texts: dict[int, str],
    toc_pages: list[int] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    from app.services.page_memory import skeleton_extractor

    monkeypatch.setattr(
        skeleton_extractor,
        "extract_section_skeletons",
        lambda **kwargs: skeletons,
    )
    return SimpleNamespace(
        page_count=4,
        is_scanned=False,
        anatomy=_anatomy(toc_pages=toc_pages),
        page_full_text_cache=page_texts,
        page_body_text_cache=body_texts,
    )


def test_phase_a_without_anatomy_falls_back_to_root_spanning_all_pages() -> None:
    profile = SimpleNamespace(
        page_count=5,
        anatomy=None,
        page_full_text_cache={page: f"text {page}" for page in range(1, 6)},
        page_body_text_cache={},
    )

    phase_a = build_phase_a(
        profile=profile,
        filename="atlas.pdf",
    )

    assert [(s.title, s.start_page, s.end_page) for s in phase_a.skeletons] == [
        ("Root", 1, 5)
    ]
    assert [scope.scope_id for scope in phase_a.coarse_scopes] == ["p1-5"]


def test_phase_a_writes_coarse_rows_and_frozen_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skeletons = [
        SectionSkeleton("doc.pdf/A", 1, 1, 2, "A", "doc.pdf"),
        SectionSkeleton("doc.pdf/B", 1, 3, 4, "B", "doc.pdf"),
    ]
    page_texts = {1: "page one", 2: "page two", 3: "page three", 4: "page four"}
    body_texts = {1: "one", 2: "two", 3: "three", 4: "four"}
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=body_texts,
        monkeypatch=monkeypatch,
    )

    phase_a = build_phase_a(
        profile=profile,
        filename="doc.pdf",
    )
    (tmp_path / PHASE_B_SOURCE_PDF_REL).write_bytes(b"%PDF")
    written = persist_phase_b_inputs(
        output_dir=str(tmp_path),
        profile=profile,
        manifest=phase_a.manifest,
    )

    assert [scope.scope_id for scope in phase_a.coarse_scopes] == ["p1-2", "p3-4"]
    assert list(phase_a.coarse_df["path"]) == ["doc.pdf/A", "doc.pdf/B"]
    assert list(phase_a.coarse_df["content"]) == [
        "page one\n\npage two",
        "page three\n\npage four",
    ]
    extra = list(phase_a.coarse_df["extra_metadata"])
    assert extra[0]["scope_id"] == "p1-2"
    assert extra[1]["scope_id"] == "p3-4"
    assert extra[0]["enrichment_state"] == "coarse"
    assert extra[0]["body_text_preview"] == "one two"
    assert extra[1]["body_text_preview"] == "three four"

    chunks = dataframe_to_chunks(phase_a.coarse_df)
    assert [chunk["metadata"]["scope_id"] for chunk in chunks] == ["p1-2", "p3-4"]
    assert {chunk["metadata"]["enrichment_state"] for chunk in chunks} == {"coarse"}
    assert chunks[0]["metadata"]["page_nums"] == [1, 2]
    assert chunks[0]["content"] == "page one\n\npage two"

    manifest_path = tmp_path / PHASE_B_MANIFEST_REL
    anatomy_path = tmp_path / PHASE_B_ANATOMY_REL
    full_text_path = tmp_path / PHASE_B_FULL_TEXT_REL
    body_text_path = tmp_path / PHASE_B_BODY_TEXT_REL
    assert manifest_path.is_file()
    assert anatomy_path.is_file()
    assert full_text_path.is_file()
    assert body_text_path.is_file()
    on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert on_disk == phase_a.manifest
    assert [entry["scope_id"] for entry in on_disk["scopes"]] == ["p1-2", "p3-4"]
    assert on_disk["scopes"][0]["next_title_slice"] == {"doc.pdf/A": "B"}
    assert on_disk["scopes"][0]["processing_pages"] == [1, 2]
    assert json.loads(full_text_path.read_text(encoding="utf-8"))["1"] == "page one"
    assert json.loads(body_text_path.read_text(encoding="utf-8"))["3"] == "three"
    assert set(written) == {
        PHASE_B_SOURCE_PDF_REL,
        PHASE_B_MANIFEST_REL,
        PHASE_B_ANATOMY_REL,
        PHASE_B_FULL_TEXT_REL,
        PHASE_B_BODY_TEXT_REL,
    }

    restored = scopes_from_phase_a_manifest(
        require_phase_a_manifest(
            {
                "scope_manifest": on_disk,
            }
        )
    )
    assert [scope["scope_id"] for scope in restored] == ["p1-2", "p3-4"]
    assert restored[0]["skeletons"][0].title == "A"
    assert next_title_by_path_from_manifest(on_disk)["doc.pdf/A"] == "B"


def test_coarse_rows_omit_excluded_toc_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    skeletons = [SectionSkeleton("doc.pdf/A", 1, 1, 4, "A", "doc.pdf")]
    page_texts = {1: "page one", 2: "toc text", 3: "page three", 4: "page four"}
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=page_texts,
        toc_pages=[2],
        monkeypatch=monkeypatch,
    )
    phase_a = build_phase_a(
        profile=profile,
        filename="doc.pdf",
    )
    chunks = dataframe_to_chunks(phase_a.coarse_df)
    assert len(chunks) == 1
    assert chunks[0]["metadata"]["page_nums"] == [1, 3, 4]
    assert chunks[0]["content"] == "page one\n\npage three\n\npage four"
    assert phase_a.manifest["scopes"][0]["processing_pages"] == [1, 3, 4]
    assert phase_a.manifest["scopes"][0]["excluded_toc_pages"] == [2]


def test_coarse_rows_keep_page_text_once_across_a_shared_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skeletons = [
        SectionSkeleton("doc.pdf/A", 1, 1, 2, "A", "doc.pdf"),
        SectionSkeleton("doc.pdf/B", 1, 2, 4, "B", "doc.pdf"),
    ]
    page_texts = {1: "page one", 2: "page two", 3: "page three", 4: "page four"}
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=page_texts,
        monkeypatch=monkeypatch,
    )
    chunks = dataframe_to_chunks(build_phase_a(profile=profile, filename="doc.pdf").coarse_df)
    by_path = {chunk["path"]: chunk for chunk in chunks}
    first, second = by_path["doc.pdf/A"], by_path["doc.pdf/B"]
    assert first["content"] == "page one\n\npage two"
    assert first["metadata"]["page_texts"] == [
        {"page_num": 1, "text": "page one"},
        {"page_num": 2, "text": "page two"},
    ]
    assert second["metadata"]["page_nums"] == [2, 3, 4]
    assert second["metadata"]["page_texts"] == [
        {"page_num": 2, "text": "[SAME-AS doc.pdf/A p2]"},
        {"page_num": 3, "text": "page three"},
        {"page_num": 4, "text": "page four"},
    ]
    assert second["content"] == "[SAME-AS doc.pdf/A p2]\n\npage three\n\npage four"


def test_progressive_run_returns_m0_text_baseline_without_toc_or_scope_vlm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.page_memory import memory_service, page_renderer, page_tagger
    from app.services.page_memory.memory_service import PageMemoryInput
    from shared.core.config import settings
    from shared.services.ai import embedding as embedding_pkg

    skeletons = [
        SectionSkeleton("doc.pdf/A", 1, 1, 2, "A", "doc.pdf"),
        SectionSkeleton("doc.pdf/B", 1, 3, 4, "B", "doc.pdf"),
    ]
    page_texts = {1: "one", 2: "two", 3: "three", 4: "four"}
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=page_texts,
        monkeypatch=monkeypatch,
    )
    profile.page_count = 4
    profile.blackboard = SimpleNamespace(
        page_count=4,
        document_profile=None,
        page_features=[],
        page_labels=[],
        doc_stats={},
        global_signals={"assets_probed": True},
        page_full_text_cache=page_texts,
    )

    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF")
    captured_stop_after: list[object] = []

    def fail_if_tagged(**kwargs: object) -> list[object]:
        raise AssertionError(f"M0 must not tag pages: {kwargs.keys()}")

    def fake_profile(*args: object, **kwargs: object) -> SimpleNamespace:
        del args
        captured_stop_after.append(kwargs.get("stop_after"))
        return profile

    def fake_render(**kwargs: object) -> list[SimpleNamespace]:
        out_dir = Path(str(kwargs["output_dir"])) / "pages" / "m0"
        out_dir.mkdir(parents=True, exist_ok=True)
        items: list[SimpleNamespace] = []
        for p in (1, 2, 3, 4):
            img_path = out_dir / f"page-{p}.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([p]))
            items.append(SimpleNamespace(page_index=p, image_path=str(img_path)))
        return items

    def fail_if_embedded(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError(
            f"Electronic PDF M0 must defer page embeddings: {args} {kwargs.keys()}"
        )

    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(
        memory_service,
        "normalize_to_pdf",
        lambda **kwargs: (str(source), "doc.pdf"),
    )
    monkeypatch.setattr(memory_service, "profile_document", fake_profile)
    monkeypatch.setattr(page_renderer, "render_document_pages", fake_render)
    monkeypatch.setattr(embedding_pkg, "embed_images", fail_if_embedded)
    monkeypatch.setattr(page_tagger, "tag_pages", fail_if_tagged)
    monkeypatch.setattr(page_tagger, "tag_page_titles", fail_if_tagged)

    output_dir, dataframe = memory_service.run(
        PageMemoryInput(
            file_path=str(source),
            filename="doc.pdf",
            output_dir=str(tmp_path / "out"),
            page_memory_config=PageMemoryConfig(asset_extraction_enabled=False),
            ingestion_mode="progressive",
        )
    )
    assert captured_stop_after == ["native_baseline"]
    chunks = dataframe_to_chunks(dataframe)
    assert [chunk["content"] for chunk in chunks] == ["one", "two", "three", "four"]
    assert [chunk["metadata"]["enrichment_state"] for chunk in chunks] == [
        "text",
        "text",
        "text",
        "text",
    ]
    assert [chunk["metadata"]["scope_id"] for chunk in chunks] == [
        "p1-1",
        "p2-2",
        "p3-3",
        "p4-4",
    ]
    assert [chunk["path"] for chunk in chunks] == [
        "doc.pdf/p1",
        "doc.pdf/p2",
        "doc.pdf/p3",
        "doc.pdf/p4",
    ]
    assert all("_page_embedding" not in chunk["metadata"] for chunk in chunks)
    assert [
        chunk["metadata"]["page_assets"][0]["artifact_ref"] for chunk in chunks
    ] == [
        "page_citation_assets/page-1.png",
        "page_citation_assets/page-2.png",
        "page_citation_assets/page-3.png",
        "page_citation_assets/page-4.png",
    ]
    assert (Path(output_dir) / PHASE_B_BLACKBOARD_REL).is_file()
    assert (Path(output_dir) / PHASE_B_FULL_TEXT_REL).is_file()
    assert (Path(output_dir) / PHASE_B_SOURCE_PDF_REL).is_file()
    assert not (Path(output_dir) / PHASE_B_MANIFEST_REL).exists()


def test_full_mode_run_invokes_full_page_dataframe_and_writes_no_phase_b_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.page_memory import memory_service
    from app.services.page_memory.memory_service import PageMemoryInput

    skeletons = [SectionSkeleton("doc.pdf/A", 1, 1, 8, "A", "doc.pdf")]
    page_texts = {i: f"p{i}" for i in range(1, 9)}
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=page_texts,
        monkeypatch=monkeypatch,
    )
    profile.page_count = 8

    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF")
    called_full: list[bool] = []
    captured_stop_after: list[object] = []

    def fake_profile(*args: object, **kwargs: object) -> SimpleNamespace:
        del args
        captured_stop_after.append(kwargs.get("stop_after"))
        return profile

    def fake_build_page_df(**kwargs: object) -> pd.DataFrame:
        del kwargs
        called_full.append(True)
        return build_coarse_text_dataframe(
            page_texts={1: "full row"},
            body_text_by_page={1: "full row"},
            page_count=1,
            filename="doc.pdf",
        )

    monkeypatch.setattr(
        memory_service,
        "normalize_to_pdf",
        lambda **kwargs: (str(source), "doc.pdf"),
    )
    monkeypatch.setattr(memory_service, "profile_document", fake_profile)
    monkeypatch.setattr(memory_service, "_build_page_dataframe", fake_build_page_df)

    output_dir, _df = memory_service.run(
        PageMemoryInput(
            file_path=str(source),
            filename="doc.pdf",
            output_dir=str(tmp_path / "out_full"),
            page_memory_config=PageMemoryConfig(asset_extraction_enabled=False),
            ingestion_mode="full",
        )
    )
    assert captured_stop_after == [None]
    assert called_full == [True]
    assert not (Path(output_dir) / PHASE_B_MANIFEST_REL).exists()
    assert not (Path(output_dir) / PHASE_B_BLACKBOARD_REL).exists()


@pytest.mark.parametrize("embedding_status", ["pending", "missing"])
def test_page_memory_upload_m0_marks_text_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedding_status: str
) -> None:
    result_dir = tmp_path / "result_m0"
    result_dir.mkdir()
    (result_dir / "phase_b").mkdir()
    (result_dir / PHASE_B_SOURCE_PDF_REL).write_bytes(b"%PDF")
    (result_dir / PHASE_B_BLACKBOARD_REL).write_text("{}", encoding="utf-8")
    (result_dir / PHASE_B_FULL_TEXT_REL).write_text("{}", encoding="utf-8")
    (result_dir / PHASE_B_BODY_TEXT_REL).write_text("{}", encoding="utf-8")
    zip_path = tmp_path / "result.zip"
    zip_path.write_bytes(b"zip")

    class FakeStorage:
        def upload_raw_file(self, **kwargs: object) -> None:
            assert kwargs["raw_prefix"] == "results/job-m0/"

        def upload(self, **kwargs: object) -> SimpleNamespace:
            refs = sorted(kwargs["artifact_refs"] or [])
            return SimpleNamespace(
                zip_key="results/job-m0/result.zip",
                raw_prefix="results/job-m0/",
                raw_files={ref: f"results/job-m0/{ref}" for ref in refs},
            )

    persisted: dict[str, object] = {}
    monkeypatch.setattr(
        success_finalization_mod,
        "persist_job_metadata_updates",
        lambda **kw: persisted.update(kw["metadata_updates"]),  # type: ignore[arg-type]
    )
    success_finalization_mod._upload_result_package(  # noqa: SLF001
        result_package=ParseResultPackage(
            artifact=ParseArtifact(add_dir=str(result_dir), dataframe=pd.DataFrame()),
            chunks=[{
                "chunk_id": "native-page", "type": "page", "content": "native body",
                "path": "native.pdf/p1",
                "metadata": {"embedding_status": embedding_status, "page_nums": [1]},
            }],
        ),
        generated_package=GeneratedResultPackage(
            zip_file_path=str(zip_path),
            checksum_value="abc",
            statistics={},
            zip_size=3,
        ),
        job_id="job-m0",
        result_storage_factory=FakeStorage,
        job_context=SimpleNamespace(
            job_metadata={
                "parse_track": "page_memory",
                "ingestion_mode": "progressive",
            }
        ),  # type: ignore[arg-type]
    )
    assert persisted["enrichment_status"] == "text"
    assert persisted["progressive_missing_embedding_pages"] == [1]
    assert persisted["page_memory_phase_b"] == [
        PHASE_B_SOURCE_PDF_REL,
        PHASE_B_BLACKBOARD_REL,
        PHASE_B_FULL_TEXT_REL,
        PHASE_B_BODY_TEXT_REL,
    ]


def test_page_memory_upload_without_manifest_does_not_mark_coarse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result_dir = tmp_path / "result"
    result_dir.mkdir()
    (result_dir / PHASE_B_SOURCE_PDF_REL).write_bytes(b"%PDF")
    zip_path = tmp_path / "result.zip"
    zip_path.write_bytes(b"zip")

    class FakeStorage:
        def upload(self, **kwargs: object) -> SimpleNamespace:
            del kwargs
            return SimpleNamespace(
                zip_key="results/job-1/result.zip",
                raw_prefix="results/job-1/",
                raw_files={"source.pdf": "results/job-1/source.pdf"},
            )

    persisted: dict[str, object] = {}

    def capture_metadata(**kwargs: object) -> None:
        persisted.update(kwargs["metadata_updates"])  # type: ignore[arg-type]

    monkeypatch.setattr(
        success_finalization_mod,
        "persist_job_metadata_updates",
        capture_metadata,
    )
    success_finalization_mod._upload_result_package(  # noqa: SLF001
        result_package=ParseResultPackage(
            artifact=ParseArtifact(add_dir=str(result_dir), dataframe=pd.DataFrame()),
            chunks=[],
        ),
        generated_package=GeneratedResultPackage(
            zip_file_path=str(zip_path),
            checksum_value="abc",
            statistics={},
            zip_size=3,
        ),
        job_id="job-1",
        result_storage_factory=FakeStorage,
        job_context=SimpleNamespace(job_metadata={"parse_track": "page_memory"}),  # type: ignore[arg-type]
    )
    assert persisted["result_raw_prefix"] == "results/job-1/"
    assert "enrichment_status" not in persisted
    assert "page_memory_phase_b" not in persisted


def test_result_storage_uploads_phase_b_internal_files(tmp_path: Path) -> None:
    class FakeStorageAdapter:
        def __init__(self) -> None:
            self.uploaded_keys: list[str] = []

        def upload_file(
            self, local_path: str, key: str, bucket: str | None = None
        ) -> dict[str, str]:
            del local_path, bucket
            self.uploaded_keys.append(key)
            return {"key": key}

        def generate_presigned_url(self, *args, **kwargs) -> str:
            del args, kwargs
            return "https://assets.example.test/file"

    result_dir = tmp_path / "result"
    (result_dir / "phase_b").mkdir(parents=True)
    (result_dir / "pages").mkdir()
    (result_dir / PHASE_B_SOURCE_PDF_REL).write_bytes(b"source")
    (result_dir / PHASE_B_MANIFEST_REL).write_text("{}", encoding="utf-8")
    (result_dir / "pages" / "page-1.png").write_bytes(b"skip")
    zip_path = tmp_path / "result.zip"
    zip_path.write_bytes(b"zip")

    adapter = FakeStorageAdapter()
    storage = JobResultStorage(
        results_bucket="test-results",
        storage_adapter=adapter,  # type: ignore[arg-type]
    )
    bundle = storage.upload(
        job_id="job-1",
        result_dir=str(result_dir),
        zip_file_path=str(zip_path),
        artifact_refs={
            PHASE_B_SOURCE_PDF_REL,
            PHASE_B_MANIFEST_REL,
            "pages/page-1.png",
        },
    )

    assert set(bundle.raw_files) == {PHASE_B_SOURCE_PDF_REL, PHASE_B_MANIFEST_REL}
    assert "results/job-1/phase_b/manifest.json" in adapter.uploaded_keys
    assert "results/job-1/pages/page-1.png" not in adapter.uploaded_keys


@pytest.mark.parametrize("key", ["test-key", ""])
@pytest.mark.parametrize("is_scanned", [True, False])
def test_scanned_progressive_m0_skips_ocr_and_builds_visual_page_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_scanned: bool, key: str
) -> None:
    """Page images are always kept; page vectors only when an embedding key is set."""
    from app.services.page_memory import memory_service, page_renderer
    from app.services.document_agent.coordinator import ProfileCoordinator
    from app.services.document_agent.manifest import DocumentProfile
    from app.services.document_agent.registry import REGISTRY
    from app.services.page_memory.memory_service import PageMemoryInput
    from shared.core.config import settings
    from shared.services.ai import embedding as embedding_pkg
    from shared.services.ai.embedding import DEFAULT_EMBEDDING_DIM

    ocr_called: list[bool] = []
    monkeypatch.setattr(
        REGISTRY,
        "dispatch",
        lambda name, ctx, args: (
            ocr_called.append(True)
            if name == "ocr.pages"
            else SimpleNamespace(status="ok", payload={}, output_summary={})
        ),
    )

    import pymupdf

    source = tmp_path / "scanned.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.new_page()
        document.save(source)
    coord = ProfileCoordinator(
        pdf_path=str(source),
        job_id="job-scan-m0",
        output_dir=str(tmp_path / "_agent"),
        db=None,
    )
    coord.blackboard.page_count = 2
    coord.blackboard.document_profile = DocumentProfile(
        is_scanned=is_scanned,
        category=["04000000"],
        category_label="Scanned Report",
        routing_category="scanned" if is_scanned else "generic",
        language="en",
    )
    coord._run_text_scan()  # noqa: SLF001
    assert ocr_called == []
    assert not any(
        bands.lines for bands in coord.blackboard.page_full_text_cache.values()
    )

    profile = _profile(
        skeletons=[],
        page_texts={},
        body_texts={},
        monkeypatch=monkeypatch,
    )
    profile.is_scanned = is_scanned
    profile.page_count = 2

    def fake_profile(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return profile

    def fake_render(**kwargs: object) -> list[SimpleNamespace]:
        out_dir = Path(str(kwargs["output_dir"])) / "pages" / "m0"
        out_dir.mkdir(parents=True, exist_ok=True)
        items: list[SimpleNamespace] = []
        for p in (1, 2):
            img_path = out_dir / f"page-{p}.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([p]))
            items.append(SimpleNamespace(page_index=p, image_path=str(img_path)))
        return items

    vec_p1 = [1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 1)
    vec_p2 = [0.0, 1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 2)

    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    from shared.services.ai.embedding import multimodal_client

    # The client keeps the settings it was imported with.
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", key)
    monkeypatch.setattr(
        memory_service,
        "normalize_to_pdf",
        lambda **kwargs: (str(source), "scanned.pdf"),
    )
    monkeypatch.setattr(memory_service, "profile_document", fake_profile)
    monkeypatch.setattr(page_renderer, "render_document_pages", fake_render)
    embed_calls: list[int] = []

    def fake_embed_images(inputs, **_kw):
        embed_calls.append(len(list(inputs)))
        return [vec_p1, vec_p2][: embed_calls[-1]]

    monkeypatch.setattr(embedding_pkg, "embed_images", fake_embed_images)

    output_dir, dataframe = memory_service.run(
        PageMemoryInput(
            file_path=str(source),
            filename="scanned.pdf",
            output_dir=str(tmp_path / "out_scan"),
            page_memory_config=PageMemoryConfig(asset_extraction_enabled=False),
            ingestion_mode="progressive",
        )
    )
    chunks = dataframe_to_chunks(dataframe)
    assert len(chunks) == 2
    assert [c["content"] for c in chunks] == ["", ""]
    assert [c["metadata"]["enrichment_state"] for c in chunks] == ["text", "text"]
    if key:
        assert chunks[0]["metadata"]["_page_embedding"][:2] == [1.0, 0.0]
        assert chunks[1]["metadata"]["_page_embedding"][:2] == [0.0, 1.0]
    else:
        assert embed_calls == []
        assert all("_page_embedding" not in c["metadata"] for c in chunks)
        assert [c["metadata"]["embedding_status"] for c in chunks] == ["pending", "pending"]
    assert "asset_title" not in chunks[0]["metadata"]
    assert "asset_title" not in chunks[1]["metadata"]
    assert (
        chunks[0]["metadata"]["page_assets"][0]["artifact_ref"]
        == "page_citation_assets/page-1.png"
    )
    assert (Path(output_dir) / "page_citation_assets" / "page-1.png").is_file()


def test_visual_baseline_records_missing_embedding_without_losing_page_row(
    tmp_path: Path,
) -> None:
    dataframe = build_coarse_text_dataframe(
        page_texts={},
        body_text_by_page={},
        page_count=2,
        filename="scan.pdf",
        image_path_by_page={},
        embeddings_by_page={1: [0.1]},
        output_dir=str(tmp_path),
    )
    metadata = list(dataframe["extra_metadata"])
    assert len(metadata) == 2
    assert metadata[0]["embedding_status"] == "complete"
    assert metadata[1]["embedding_status"] == "missing"


def test_native_baseline_defers_visual_vectors_without_losing_required_work(
    tmp_path: Path,
) -> None:
    from app.services.page_memory.phase_a import build_coarse_text_dataframe

    dataframe = build_coarse_text_dataframe(
        page_count=2, filename="native.pdf",
        page_texts={1: "native body", 2: "chart caption"}, body_text_by_page={},
        image_path_by_page={1: "page-1.png", 2: "page-2.png"},
        embeddings_by_page=None, output_dir=str(tmp_path),
    )
    chunks = dataframe_to_chunks(dataframe)
    assert [chunk["metadata"]["embedding_status"] for chunk in chunks] == ["pending", "pending"]
    assert all("_page_embedding" not in chunk["metadata"] for chunk in chunks)


@pytest.mark.parametrize("filename", ["doc.pdf", "deck.pptx"])
def test_additive_progressive_first_result_is_page_text_and_retains_reader_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    import pymupdf

    from app.services.page_memory import memory_service, page_tagger, presentation_media
    from shared.services.chunks.asset_descriptor import PageMedia
    from shared.services.retrieval.page_embedding_index import (
        extract_and_strip_page_embeddings,
    )
    from shared.services.storage.zip_result_service import ZipResultService

    source = tmp_path / "normalized.pdf"
    with pymupdf.open() as document:
        for page_text in (
            "First chapter",
            "Continuation",
            "Second chapter",
            "Last page",
        ):
            document.new_page().insert_text((20, 20), page_text)
        document.save(source)
    page_texts = {
        1: "First chapter",
        2: "Continuation",
        3: "Second chapter",
        4: "Last page",
    }
    skeletons = [
        SectionSkeleton(
            f"{filename}/First chapter", 1, 1, 2, "First chapter", filename
        ),
        SectionSkeleton(
            f"{filename}/Second chapter", 1, 3, 4, "Second chapter", filename
        ),
    ]
    profile = _profile(
        skeletons=skeletons,
        page_texts=page_texts,
        body_texts=page_texts,
        monkeypatch=monkeypatch,
    )
    is_presentation: bool = filename.endswith(".pptx")
    profile.is_scanned = not is_presentation
    profile.blackboard = SimpleNamespace(
        page_count=4,
        page_full_text_cache=page_texts,
    )
    profiling_calls: list[tuple[object, object]] = []

    def profile_document(*args: object, **kwargs: object) -> SimpleNamespace:
        del args
        profiling_calls.append(
            (kwargs.get("stop_after"), kwargs.get("presentation_source"))
        )
        return profile

    def prevent_fine(**kwargs: object) -> None:
        raise AssertionError(f"The first result must not run Fine: {kwargs.keys()}")

    asset = {
        "asset_id": "asset-video",
        "kind": "video",
        "origin": "embedded",
        "title": "Demo video",
        "page_nums": [3],
        "duration_ms": 5000,
        "ref": {"kind": "artifact", "path": "embedded_media/demo.mp4"},
    }
    if is_presentation:
        monkeypatch.setattr(
            memory_service,
            "separate_presentation_media",
            lambda **kwargs: presentation_media.PresentationMedia(
                conversion_path=kwargs["file_path"],
                page_media=PageMedia.from_descriptors([asset], []),
                media_rows=(presentation_media._media_row(asset, transcript="hello"),),
            ),
        )
    monkeypatch.setattr(memory_service, "profile_document", profile_document)
    monkeypatch.setattr(
        memory_service,
        "normalize_to_pdf",
        lambda **kwargs: (str(source), "normalized.pdf"),
    )
    monkeypatch.setattr(
        memory_service, "embed_rendered_pages", lambda **kwargs: {1: [1.0], 4: [4.0]}
    )
    monkeypatch.setattr(
        memory_service,
        "settings",
        SimpleNamespace(
            KNOWHERE_LEXICAL_BACKEND="opensearch", VISUAL_RETRIEVAL_ENABLED=True
        ),
    )
    from shared.services.ai.embedding import multimodal_client

    # The client keeps the settings it was imported with.
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", "test-key")
    monkeypatch.setattr(page_tagger, "tag_pages", prevent_fine)
    monkeypatch.setattr(page_tagger, "tag_page_titles", prevent_fine)
    output_dir, dataframe = memory_service.run(
        memory_service.PageMemoryInput(
            file_path=str(source),
            filename=filename,
            output_dir=str(tmp_path / "out"),
            page_memory_config=PageMemoryConfig(asset_extraction_enabled=False),
            ingestion_mode="progressive",
        )
    )
    # The OpenSearch backend publishes page text first, as PostgreSQL does;
    # the TOC and chapters run later in the structure stage.
    assert profiling_calls == [("native_baseline", is_presentation)]
    chunks = dataframe_to_chunks(dataframe)
    page_chunks = [chunk for chunk in chunks if chunk["type"] == "page"]
    assert [chunk["path"] for chunk in page_chunks] == [
        f"{filename}/p{page}" for page in range(1, 5)
    ]
    assert [chunk["metadata"]["scope_id"] for chunk in page_chunks] == [
        f"p{page}-{page}" for page in range(1, 5)
    ]
    assert {chunk["metadata"]["enrichment_state"] for chunk in page_chunks} == {"text"}
    assert [chunk["metadata"]["page_nums"] for chunk in page_chunks] == [[1], [2], [3], [4]]
    assert [
        [item["artifact_ref"] for item in chunk["metadata"]["page_assets"]]
        for chunk in page_chunks
    ] == [[f"page_citation_assets/page-{page}.png"] for page in range(1, 5)]
    assert [
        extract_and_strip_page_embeddings(dict(chunk["metadata"]))
        for chunk in page_chunks
    ] == ([{}, {}, {}, {}] if is_presentation else [{1: [1.0]}, {}, {}, {4: [4.0]}])
    if is_presentation:
        assert page_chunks[2]["metadata"]["assets"][0]["asset_id"] == "asset-video"
        assert page_chunks[2]["metadata"]["connect_to"][0]["target"] == "asset-video"
        assert [chunk["chunk_id"] for chunk in chunks if chunk["type"] == "video"] == [
            "asset-video"
        ]
    assert not (Path(output_dir) / PHASE_B_MANIFEST_REL).exists()
    for path in (
        PHASE_B_BLACKBOARD_REL,
        PHASE_B_FULL_TEXT_REL,
        PHASE_B_BODY_TEXT_REL,
    ):
        assert (Path(output_dir) / path).is_file()
    assert (
        Path(output_dir) / PHASE_B_SOURCE_PDF_REL
    ).read_bytes() == source.read_bytes()

    import zipfile

    zip_path, _, _, _ = ZipResultService().generate_zip_package(
        job_id="job-coarse",
        chunks=chunks,
        add_dir=output_dir,
        source_file_name=filename,
        data_id=None,
        job_metadata={"parse_track": "page_memory", "ingestion_mode": "progressive"},
        parsed_df=dataframe,
        temp_dir=str(tmp_path),
    )
    with zipfile.ZipFile(zip_path) as archive:
        assert set(archive.namelist()) >= {
            "source.pdf",
            "chunks.json",
            "doc_nav.json",
            *(f"page_citation_assets/page-{page}.png" for page in range(1, 5)),
        }
        entries = json.loads(archive.read("chunks.json"))["chunks"]
    assert [entry["path"] for entry in entries if entry["type"] == "page"] == [
        f"{filename}/p{page}" for page in range(1, 5)
    ]
    assert all("_page_embeddings" not in entry["metadata"] for entry in entries)


def test_uploaded_coarse_baseline_marks_only_unembedded_physical_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "phase_b").mkdir()
    for ref in (
        PHASE_B_SOURCE_PDF_REL,
        PHASE_B_BLACKBOARD_REL,
        PHASE_B_MANIFEST_REL,
        PHASE_B_FULL_TEXT_REL,
        PHASE_B_BODY_TEXT_REL,
    ):
        (tmp_path / ref).write_text("{}", encoding="utf-8")
    upload_refs: list[str] = []

    class Storage:
        def upload_raw_file(self, *, relative_path: str, **kwargs: object) -> None:
            assert kwargs["raw_prefix"] == "results/job-coarse/"
            upload_refs.append(relative_path)

        def upload(self, **kwargs: object) -> SimpleNamespace:
            assert kwargs["snapshot_id"]
            return SimpleNamespace(
                zip_key="snapshot.zip", raw_prefix="snapshot/", raw_files={}
            )

    persisted: dict[str, object] = {}
    monkeypatch.setattr(
        success_finalization_mod,
        "persist_job_metadata_updates",
        lambda **kwargs: persisted.update(kwargs["metadata_updates"]),
    )
    success_finalization_mod._upload_result_package(
        result_package=ParseResultPackage(
            artifact=ParseArtifact(add_dir=str(tmp_path), dataframe=pd.DataFrame()),
            chunks=[
                {
                    "type": "page",
                    "path": "doc.pdf/Chapter",
                    "metadata": {
                        "page_nums": [1, 2, 3],
                        "embedding_status": "missing",
                        "_page_embeddings": {"1": [1.0], "3": [3.0]},
                    },
                }
            ],
        ),
        generated_package=GeneratedResultPackage(
            zip_file_path=str(tmp_path / "result.zip"),
            checksum_value="checksum",
            statistics={},
            zip_size=1,
        ),
        job_id="job-coarse",
        result_storage_factory=Storage,
        job_context=SimpleNamespace(
            job_metadata={"parse_track": "page_memory", "ingestion_mode": "progressive"}
        ),
    )
    assert persisted["enrichment_status"] == "coarse"
    assert persisted["progressive_missing_embedding_pages"] == [2]
    assert persisted["page_memory_phase_b"] == upload_refs
    assert PHASE_B_MANIFEST_REL in upload_refs
