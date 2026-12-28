from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import fitz
import pandas as pd
import pytest
from app.local_parse import baseline, directory, page_vectors, refine, stage
from app.local_parse.errors import LocalParseError
from app.local_parse.folders import work_folder
from app.local_parse.page import run_page
from app.local_parse.progress import LocalProgress
from app.local_parse.published import (
    load_published,
    publish_revision,
    publish_scope,
    save_published,
)
from app.local_parse.result_folder import read_progress, source_digest, write_progress
from app.services.connect_builder.summary_builder import ensure_doc_nav_json
from app.services.document_ingestion.scope_refinement import ScopeRefinementOutput
from app.services.page_memory.directory_tree import DirectorySection
from app.services.page_memory.scope_enrichment_service import DocumentDirectoryBuild

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import LLMServiceException
from shared.models.schemas.job import JobCreateV2
from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.services.ai.local_agent import port
from shared.services.jobs.progressive_ingestion import initialize_baseline_state

NAME = "deck.pdf"


def _page_row(page: int, **metadata: Any) -> dict[str, Any]:
    """A page row as the baseline publishes it (``build_coarse_text_dataframe``)."""
    return _page(
        f"page-{page}",
        page,
        f"{NAME}/p{page}",
        scope_id=f"p{page}-{page}",
        enrichment_state="text",
        page_assets=[{"page_num": page, "artifact_ref": f"page_citation_assets/p{page}.png"}],
        **metadata,
    )


def _page(chunk_id: str, page: int, path: str, **metadata: Any) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "type": "page",
        "content": f"text of page {page}",
        "path": path,
        "metadata": {"page_nums": [page], **metadata},
    }


def _job_metadata() -> dict[str, Any]:
    metadata: dict[str, Any] = JobMetadataHelper.create_from_request(
        JobCreateV2.model_validate(
            {"source_type": "file", "file_name": NAME, "ingestion_mode": "progressive"}
        ),
        api_version="v2",
        parse_track="page_memory",
        ingestion_mode="progressive",
        model_executor="local_agent",
    )
    return metadata


def _page_memory_result(tmp_path: Path, *, pages: int = 2) -> tuple[Path, Path]:
    """A PDF's baseline as the baseline stage leaves it: a row per page, a vector for page 1 only."""
    source = tmp_path / NAME
    pdf = fitz.open()
    for _ in range(pages):
        pdf.new_page()
    pdf.save(source)
    result = tmp_path / "result"
    (result / "phase_b").mkdir(parents=True)
    (result / "source.pdf").symlink_to(source)
    (result / "phase_b" / "blackboard.json").write_text("{}")
    document = publish_revision(
        source_file_name=NAME,
        job_metadata=_job_metadata(),
        chunks=[
            _page_row(1, _page_embeddings={"1": [1.0, 0.0]}),
            *(_page_row(page) for page in range(2, pages + 1)),
        ],
        section_summaries={},
        top_summary="Top.",
    )
    save_published(result, document)
    write_progress(
        result,
        LocalProgress(
            track="page_memory",
            source_sha256=source_digest(source),
            progressive=initialize_baseline_state(
                snapshot=None, missing_pages=list(range(2, pages + 1)), page_vectors="every_page"
            ),
        ).with_levels(),
    )
    return source, result


_REFS = ["source.pdf", "phase_b/blackboard.json", "phase_b/manifest.json"]


def _section(title: str, start: int | None = None, end: int | None = None) -> DirectorySection:
    return DirectorySection(
        path=f"{NAME}/{title}", title=title, level=1, page_start=start, page_end=end
    )


def _one_chapter(*, add_dir: str, target: Any, visual_page_query: Any) -> DocumentDirectoryBuild:
    """A tree that names its pages, as slides and bookmarks do: one chapter over both pages."""
    (Path(add_dir) / "phase_b" / "manifest.json").write_text('{"scopes": ["p1-2"]}')
    return DocumentDirectoryBuild(
        phase_b_refs=_REFS,
        sections=[_section("Chapter A", 1, 2)],
        scopes={"p1-2": (1, 2)},
        section_scopes={f"{NAME}/Chapter A": "p1-2"},
        unlocated_titles=0,
    )


def _find_directory(
    monkeypatch: pytest.MonkeyPatch,
    rendered: list[list[int]],
    *,
    key: str = "test-key",
    build: Any = _one_chapter,
) -> None:
    """The cloud's directory computation replaced by ``build``.

    ``key`` is the embedding key; without one there is no page-image search.
    """

    def find(*, add_dir: str, target: Any, visual_page_query: Any) -> DocumentDirectoryBuild:
        assert target.page_vectors == "every_page"
        assert (visual_page_query is not None) == bool(key)
        return build(add_dir=add_dir, target=target, visual_page_query=visual_page_query)

    def embed(*, image_path_by_page: dict[int, str], pages: list[int], filename: str | None) -> dict[int, list[float]]:
        rendered.append(sorted(image_path_by_page))
        assert all(Path(path).is_file() for path in image_path_by_page.values())
        return {page: [0.0, 1.0] for page in image_path_by_page}

    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    from shared.services.ai.embedding import multimodal_client

    # The client keeps the settings it was imported with.
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", key)
    monkeypatch.setattr(directory, "build_document_directory", find)
    monkeypatch.setattr(page_vectors, "embed_rendered_pages", embed)


def test_the_directory_keeps_the_page_rows_and_records_the_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rendered: list[list[int]] = []
    _find_directory(monkeypatch, rendered)
    source, result = _page_memory_result(tmp_path)

    directory.run_directory(source=source, result=result)

    assert not work_folder(result).exists()
    # Only the page without a vector is rendered and embedded.
    assert rendered == [[2]]
    progress = read_progress(result)
    assert [section.model_dump() for section in progress.directory] == [
        {
            "path": f"{NAME}/Chapter A",
            "title": "Chapter A",
            "level": 1,
            "page_start": 1,
            "page_end": 2,
            "searched_out": False,
            "scope_id": "p1-2",
        }
    ]
    assert [(s.scope_id, s.state, s.page_start, s.page_end) for s in progress.scopes] == [
        ("p1-2", "coarse", 1, 2)
    ]
    stages = progress.progressive.stages
    assert (stages["structure"]["status"], stages["structure"]["unlocated_titles"]) == ("complete", 0)
    assert stages["vector_repair"]["status"] == "complete"
    assert stages["vector_repair"]["pending_pages"] == []
    assert progress.progressive.levels is not None
    assert progress.progressive.levels.coarse == "ready"
    document = load_published(result)
    assert [row["chunk_id"] for row in document.rows] == ["page-1", "page-2"]
    assert sorted(document.page_vectors) == [1, 2]
    package = json.loads((result / "chunks.json").read_text())["chunks"]
    assert [chunk["path"] for chunk in package] == [f"{NAME}/p1", f"{NAME}/p2"]
    assert "page_assets" not in package[0]["metadata"]
    assert (result / "phase_b" / "manifest.json").read_text() == '{"scopes": ["p1-2"]}'
    assert (result / "source.pdf").is_symlink()

    with pytest.raises(LocalParseError) as caught:
        directory.run_directory(source=source, result=result)
    assert caught.value.code == "not_allowed"
    # Every title has its page: nothing is left to locate.
    with pytest.raises(LocalParseError) as caught:
        directory.run_locate(source=source, result=result, section_paths=[])
    assert caught.value.code == "not_allowed"


def test_a_chapter_is_located_on_request_and_owns_the_page_rows_it_replaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A printed TOC: no title has a page until it is asked for, and a shared page stays with the earlier chapter."""

    def unlocated(*, add_dir: str, target: Any, visual_page_query: Any) -> DocumentDirectoryBuild:
        return DocumentDirectoryBuild(
            phase_b_refs=_REFS[:2],
            sections=[
                _section("One"),
                _section("Two"),
                replace(_section("Three"), searched_out=True),
            ],
            scopes={},
            section_scopes={},
            unlocated_titles=3,
        )

    asked: list[list[str] | None] = []

    def locate(
        *, add_dir: str, target: Any, visual_page_query: Any, section_paths: list[str] | None
    ) -> DocumentDirectoryBuild:
        asked.append(section_paths)
        if section_paths is not None:
            # "Two" and the title after it.
            return DocumentDirectoryBuild(
                phase_b_refs=_REFS[:2],
                sections=[_section("One"), _section("Two", 2, 4), _section("Three", 4)],
                scopes={"p2-4": (2, 4)},
                section_scopes={f"{NAME}/Two": "p2-4"},
                unlocated_titles=1,
            )
        return DocumentDirectoryBuild(
            phase_b_refs=_REFS[:2],
            sections=[_section("One", 1, 2), _section("Two", 2, 4), _section("Three", 4, 5)],
            scopes={"p1-2": (1, 2), "p2-4": (2, 4), "p4-5": (4, 5)},
            section_scopes={
                f"{NAME}/One": "p1-2",
                f"{NAME}/Two": "p2-4",
                f"{NAME}/Three": "p4-5",
            },
            unlocated_titles=0,
        )

    def refine_chapter(*, add_dir: str, target: Any, scope_id: str) -> ScopeRefinementOutput:
        return ScopeRefinementOutput(
            scope_id=scope_id,
            dataframe=pd.DataFrame(),
            chunks=[_page("two", 2, f"{NAME}/Two")],
            section_summaries={},
            artifact_refs=set(),
            # Page 2 is the end of "One", which is before it.
            replaced_text_pages=frozenset({3, 4}),
        )

    _find_directory(monkeypatch, [], build=unlocated)
    monkeypatch.setattr(directory, "locate_directory_pages", locate)
    monkeypatch.setattr(refine, "refine_scope_from_phase_b", refine_chapter)
    final_packages: list[str] = []
    monkeypatch.setattr(
        stage, "write_full_package_doc_nav", lambda **_: final_packages.append(NAME)
    )
    source, result = _page_memory_result(tmp_path, pages=5)

    with pytest.raises(LocalParseError) as caught:
        directory.run_locate(source=source, result=result, section_paths=[])
    assert caught.value.code == "not_allowed"

    directory.run_directory(source=source, result=result)
    progress = read_progress(result)
    assert [(s.title, s.page_start, s.scope_id) for s in progress.directory] == [
        ("One", None, None),
        ("Two", None, None),
        ("Three", None, None),
    ]
    assert [s.searched_out for s in progress.directory] == [False, False, True]
    assert progress.scopes == []
    assert progress.progressive.stages["structure"]["unlocated_titles"] == 3
    levels = progress.progressive.levels
    assert levels is not None and (levels.coarse, levels.complete) == ("not_applicable", False)

    with pytest.raises(LocalParseError) as caught:
        directory.run_locate(source=source, result=result, section_paths=[f"{NAME}/Four"])
    assert caught.value.code == "not_allowed"

    directory.run_locate(source=source, result=result, section_paths=[f"{NAME}/Two"])
    progress = read_progress(result)
    assert [(s.title, s.page_start, s.page_end, s.scope_id) for s in progress.directory] == [
        ("One", None, None, None),
        ("Two", 2, 4, "p2-4"),
        ("Three", 4, None, None),
    ]
    assert [(s.scope_id, s.state) for s in progress.scopes] == [("p2-4", "coarse")]
    assert progress.progressive.stages["structure"]["unlocated_titles"] == 1

    refine.run_refine(source=source, result=result, scope_id="p2-4")
    document = load_published(result)
    assert [row["chunk_id"] for row in document.rows] == ["page-1", "page-2", "two", "page-5"]
    progress = read_progress(result)
    # Its only chapter is refined, but a title still has no page.
    assert progress.progressive.stages["finalization"]["status"] == "pending"
    assert progress.progressive.levels is not None and not progress.progressive.levels.complete
    assert final_packages == []

    directory.run_locate(source=source, result=result, section_paths=[])
    assert asked == [[f"{NAME}/Two"], None]
    progress = read_progress(result)
    # The refined chapter keeps its record; the newly settled ones join it.
    assert [(s.scope_id, s.state) for s in progress.scopes] == [
        ("p2-4", "refined"),
        ("p1-2", "coarse"),
        ("p4-5", "coarse"),
    ]
    assert progress.progressive.stages["structure"]["unlocated_titles"] == 0
    assert progress.progressive.levels is not None
    assert progress.progressive.levels.coarse == "ready"
    assert [row["chunk_id"] for row in load_published(result).rows] == [
        "page-1", "page-2", "two", "page-5",
    ]


def test_vectors_a_locate_embedded_serve_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.services.page_memory import memory_service, page_vector_query
    from app.services.page_memory.phase_a import existing_phase_b_input_refs

    from shared.services.ai.embedding import multimodal_client

    source, result = _page_memory_result(tmp_path, pages=4)
    progress = read_progress(result)
    progress.progressive.page_vectors = "on_demand"
    progress.progressive.stages["structure"]["status"] = "complete"
    progress = progress.model_copy(
        update={
            "directory": [
                directory.LocalDirectorySection(path=f"{NAME}/One", title="One", level=1)
            ]
        }
    )
    write_progress(result, progress.with_levels())

    embedded: list[list[int]] = []

    def embed(
        *, image_path_by_page: dict[int, str], pages: list[int], filename: str | None
    ) -> dict[int, list[float]]:
        embedded.append(pages)
        return {page: [float(page), 1.0] for page in pages}

    def locate(
        *, add_dir: str, target: Any, visual_page_query: Any, section_paths: list[str] | None
    ) -> DocumentDirectoryBuild:
        assert visual_page_query(["One"], start_page=2, end_page=3)
        return DocumentDirectoryBuild(
            phase_b_refs=existing_phase_b_input_refs(add_dir),
            sections=[_section("One")],
            scopes={},
            section_scopes={},
            unlocated_titles=1,
        )

    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", "test-key")
    monkeypatch.setattr(multimodal_client.settings, "EMBEDDING_DIM", 2)
    monkeypatch.setattr(memory_service, "embed_rendered_pages", embed)
    monkeypatch.setattr(page_vector_query, "embed_query", lambda text, **_kw: [1.0, 1.0])
    monkeypatch.setattr(directory, "locate_directory_pages", locate)

    for _ in range(2):
        directory.run_locate(source=source, result=result, section_paths=[f"{NAME}/One"])

    assert embedded == [[2, 3]]
    # The document itself still has no vector of these pages.
    assert set(load_published(result).page_vectors) == {1}


@pytest.mark.parametrize("refined_first", [False, True])
def test_a_title_located_inside_a_chapter_divides_it_unless_it_is_refined(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refined_first: bool
) -> None:
    def sub(title: str, start: int | None = None, end: int | None = None) -> DirectorySection:
        return DirectorySection(
            path=f"{NAME}/One/{title}", title=title, level=2, page_start=start, page_end=end
        )

    def whole(*, add_dir: str, target: Any, visual_page_query: Any) -> DocumentDirectoryBuild:
        """Bookmarks for the chapters only: "One" is one unit with its subsections."""
        return DocumentDirectoryBuild(
            phase_b_refs=_REFS[:2],
            sections=[_section("One", 1, 4), sub("A"), sub("B"), _section("Two", 4, 5)],
            scopes={"p1-4": (1, 4), "p4-5": (4, 5)},
            section_scopes={
                f"{NAME}/One": "p1-4",
                f"{NAME}/One/A": "p1-4",
                f"{NAME}/One/B": "p1-4",
                f"{NAME}/Two": "p4-5",
            },
            unlocated_titles=0,
        )

    def divided(
        *, add_dir: str, target: Any, visual_page_query: Any, section_paths: list[str] | None
    ) -> DocumentDirectoryBuild:
        return DocumentDirectoryBuild(
            phase_b_refs=_REFS[:2],
            sections=[_section("One", 1, 4), sub("A"), sub("B", 3, 4), _section("Two", 4, 5)],
            scopes={"p1-3": (1, 3), "p3-4": (3, 4), "p4-5": (4, 5)},
            section_scopes={
                f"{NAME}/One": "p1-3",
                f"{NAME}/One/A": "p1-3",
                f"{NAME}/One/B": "p3-4",
                f"{NAME}/Two": "p4-5",
            },
            unlocated_titles=0,
        )

    def refine_chapter(*, add_dir: str, target: Any, scope_id: str) -> ScopeRefinementOutput:
        return ScopeRefinementOutput(
            scope_id=scope_id,
            dataframe=pd.DataFrame(),
            chunks=[_page("one", 1, f"{NAME}/One")],
            section_summaries={},
            artifact_refs=set(),
            replaced_text_pages=frozenset({1, 2, 3, 4}),
        )

    _find_directory(monkeypatch, [], build=whole)
    monkeypatch.setattr(directory, "locate_directory_pages", divided)
    monkeypatch.setattr(refine, "refine_scope_from_phase_b", refine_chapter)
    source, result = _page_memory_result(tmp_path, pages=5)
    directory.run_directory(source=source, result=result)
    if refined_first:
        refine.run_refine(source=source, result=result, scope_id="p1-4")

    # A subsection without a page can still be asked for.
    directory.run_locate(source=source, result=result, section_paths=[f"{NAME}/One/B"])

    progress = read_progress(result)
    units = [(s.scope_id, s.state) for s in progress.scopes]
    sections = [(s.title, s.page_start, s.scope_id) for s in progress.directory]
    if refined_first:
        # Its pages are refined already: the subsection gains its page and no unit.
        assert units == [("p1-4", "refined"), ("p4-5", "coarse")]
        assert sections == [("One", 1, "p1-4"), ("A", None, "p1-4"), ("B", 3, "p1-4"), ("Two", 4, "p4-5")]
    else:
        assert units == [("p1-3", "coarse"), ("p3-4", "coarse"), ("p4-5", "coarse")]
        assert sections == [("One", 1, "p1-3"), ("A", None, "p1-3"), ("B", 3, "p3-4"), ("Two", 4, "p4-5")]


@pytest.mark.parametrize("key", ["test-key", ""])
def test_refining_the_last_chapter_builds_the_final_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    """Without an embedding key no page is embedded and the final package still comes."""
    rendered: list[list[int]] = []
    _find_directory(monkeypatch, rendered, key=key)
    source, result = _page_memory_result(tmp_path)
    directory.run_directory(source=source, result=result)
    assert rendered == ([[2]] if key else [])
    repair = read_progress(result).progressive.stages["vector_repair"]
    assert (repair["status"], repair["pending_pages"]) == ("complete", [])

    def refine_chapter(*, add_dir: str, target: Any, scope_id: str) -> ScopeRefinementOutput:
        (Path(add_dir) / "images").mkdir()
        (Path(add_dir) / "images" / "fig.png").write_bytes(fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2, 2)).tobytes())
        chunks = [
            _page("intro", 1, f"{NAME}/Chapter A/Intro"),
            _page("details", 2, f"{NAME}/Chapter A/Details"),
            {
                "chunk_id": "fig",
                "type": "image",
                "content": "a figure",
                "path": "images/fig.png",
                "metadata": {"page_nums": [2], "file_path": "images/fig.png"},
            },
        ]
        return ScopeRefinementOutput(
            scope_id=scope_id,
            dataframe=pd.DataFrame(),
            chunks=chunks,
            section_summaries={"Chapter A / Intro": "The intro."},
            artifact_refs={"images/fig.png"},
            replaced_text_pages=frozenset({1, 2}),
        )

    def final_doc_nav(*, package_dir: str, chunks: list[dict[str, Any]], source_file_name: str, job_metadata: Any) -> None:
        ensure_doc_nav_json(package_dir, chunks, source_file_name=source_file_name, overwrite=True)

    monkeypatch.setattr(refine, "refine_scope_from_phase_b", refine_chapter)
    monkeypatch.setattr(stage, "write_full_package_doc_nav", final_doc_nav)

    refine.run_refine(source=source, result=result, scope_id="p1-2")

    progress = read_progress(result)
    assert [scope.state for scope in progress.scopes] == ["refined"]
    assert progress.progressive.stages["finalization"]["status"] == "complete"
    assert progress.progressive.enhancement.status == "complete"
    assert progress.progressive.levels is not None and progress.progressive.levels.complete is True
    document = load_published(result)
    assert [row["chunk_id"] for row in document.rows] == ["intro", "details", "fig"]
    assert {row["metadata"]["scope_id"] for row in document.rows} == {"p1-2"}
    frozen = document.rows[2]["metadata"]["file_path"]
    assert frozen != "images/fig.png" and frozen.endswith("-fig.png")
    assert [path.name for path in (result / "images").iterdir()] == [Path(frozen).name]
    # The page rows went, so the sections are the refined ones.
    assert document.sections["Chapter A / Intro"] == "The intro."
    # Page 1 kept its baseline vector; page 2 got one only with a key.
    assert sorted(document.page_vectors) == ([1, 2] if key else [1])

    with pytest.raises(LocalParseError) as caught:
        refine.run_refine(source=source, result=result, scope_id="p1-2")
    assert caught.value.code == "not_allowed"


def test_pages_left_without_a_vector_are_embedded_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The final package waits for the vectors stage when an embedding failed; a failed run can repeat."""
    _find_directory(monkeypatch, [])
    embed = page_vectors.embed_rendered_pages
    monkeypatch.setattr(page_vectors, "embed_rendered_pages", lambda **_: {})
    monkeypatch.setattr(
        refine,
        "refine_scope_from_phase_b",
        lambda *, scope_id, **_: ScopeRefinementOutput(
            scope_id=scope_id,
            dataframe=pd.DataFrame(),
            chunks=[_page("intro", 1, f"{NAME}/Chapter A/Intro"), _page("rest", 2, f"{NAME}/Chapter A/Rest")],
            section_summaries={},
            artifact_refs=set(),
            replaced_text_pages=frozenset({1, 2}),
        ),
    )
    final_packages: list[str] = []

    def final_doc_nav(*, package_dir: str, chunks: list[dict[str, Any]], source_file_name: str, job_metadata: Any) -> None:
        final_packages.append(source_file_name)
        ensure_doc_nav_json(package_dir, chunks, source_file_name=source_file_name, overwrite=True)

    monkeypatch.setattr(stage, "write_full_package_doc_nav", final_doc_nav)
    source, result = _page_memory_result(tmp_path)

    with pytest.raises(LocalParseError) as caught:
        page_vectors.run_vectors(source=source, result=result)
    assert caught.value.code == "not_allowed"

    directory.run_directory(source=source, result=result)
    refine.run_refine(source=source, result=result, scope_id="p1-2")
    repair = read_progress(result).progressive.stages["vector_repair"]
    assert (repair["status"], repair["pending_pages"]) == ("pending", [2])

    page_vectors.run_vectors(source=source, result=result)
    repair = read_progress(result).progressive.stages["vector_repair"]
    assert (repair["status"], repair["attempts"], repair["pending_pages"]) == ("failed", 1, [2])
    assert final_packages == []

    monkeypatch.setattr(page_vectors, "embed_rendered_pages", embed)
    page_vectors.run_vectors(source=source, result=result)

    progress = read_progress(result).progressive
    repair = progress.stages["vector_repair"]
    assert (repair["status"], repair["attempts"], repair["pending_pages"]) == ("complete", 2, [])
    assert repair["error"] is None
    assert progress.enhancement.status == "complete"
    assert progress.levels is not None and progress.levels.complete
    assert final_packages == [NAME]
    assert sorted(load_published(result).page_vectors) == [1, 2]
    assert not work_folder(result).exists()

    with pytest.raises(LocalParseError) as caught:
        page_vectors.run_vectors(source=source, result=result)
    assert caught.value.code == "not_allowed"


def test_a_scope_replacement_moves_linked_images_to_their_peer_scope() -> None:
    document = publish_revision(
        source_file_name=NAME,
        job_metadata={},
        chunks=[
            _page("a", 1, f"{NAME}/A", scope_id="p1-1", connect_to=[{"target": "img", "relation": "embeds"}]),
            _page("b", 2, f"{NAME}/B", scope_id="p2-2", connect_to=[{"target": "img", "relation": "embeds"}]),
            {
                "chunk_id": "img",
                "type": "image",
                "content": "",
                "path": "images/x.png",
                "metadata": {"scope_id": "p1-1", "file_path": "images/x.png"},
            },
        ],
        section_summaries={},
        top_summary="",
    )

    replaced = publish_scope(
        document,
        scope_id="p1-1",
        chunks=[_page("a2", 1, f"{NAME}/A/One")],
        section_summaries={},
    )

    by_id = {row["chunk_id"]: row for row in replaced.rows}
    assert set(by_id) == {"a2", "b", "img"}
    assert by_id["img"]["metadata"]["scope_id"] == "p2-2"
    assert by_id["a2"]["metadata"]["scope_id"] == "p1-1"
    assert by_id["a2"]["metadata"]["enrichment_state"] == "refined"
    # Chapters in page order, then the rest.
    assert [row["chunk_id"] for row in replaced.rows] == ["a2", "b", "img"]


def test_a_one_page_chapter_leaves_the_page_row_it_does_not_own() -> None:
    """A chapter on one page has the scope id of that page's row; the row goes only with the page's owner."""
    document = publish_revision(
        source_file_name=NAME,
        job_metadata={},
        chunks=[_page_row(1), _page_row(2)],
        section_summaries={},
        top_summary="",
    )

    refined = publish_scope(
        document,
        scope_id="p2-2",
        chunks=[_page("short", 2, f"{NAME}/Short")],
        section_summaries={},
        replaced_text_pages=frozenset(),
    )
    assert {row["chunk_id"] for row in refined.rows} == {"page-1", "page-2", "short"}

    # Refined again, its own earlier rows go and the page row still stays.
    again = publish_scope(
        refined,
        scope_id="p2-2",
        chunks=[_page("short-2", 2, f"{NAME}/Short")],
        section_summaries={},
        replaced_text_pages=frozenset(),
    )
    assert {row["chunk_id"] for row in again.rows} == {"page-1", "page-2", "short-2"}

    owner = publish_scope(
        again,
        scope_id="p1-2",
        chunks=[_page("long", 1, f"{NAME}/Long")],
        section_summaries={},
        replaced_text_pages=frozenset({1, 2}),
    )
    assert [row["chunk_id"] for row in owner.rows] == ["long", "short-2"]


def test_stages_refuse_what_the_track_does_not_have(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(baseline, "_enrich_document_navigation", lambda **_kwargs: ("", {}))
    source = tmp_path / "notes.md"
    source.write_text("# Notes\n\nText.\n", encoding="utf-8")
    result = tmp_path / "result"
    baseline.run_baseline(source=source, result=result, name=None)

    for run in (
        lambda: directory.run_directory(source=source, result=result),
        lambda: directory.run_locate(source=source, result=result, section_paths=[]),
        lambda: refine.run_refine(source=source, result=result, scope_id="p1-2"),
        lambda: run_page(source=source, result=result, page=1, out=tmp_path / "p.png"),
    ):
        with pytest.raises(LocalParseError) as caught:
            run()
        assert caught.value.code == "not_allowed"

    source.unlink()
    with pytest.raises(LocalParseError) as caught:
        refine.run_refine(source=source, result=result, scope_id="*")
    assert caught.value.code == "file_missing"


def test_the_whole_file_final_replaces_a_markdown_baseline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A call the agent fails is done without, as in the cloud: the stage still completes."""

    def fail_call(request: Any, job: Any) -> Any:
        raise LLMServiceException(internal_message="one bad reply", provider="local_agent")

    monkeypatch.setattr(port, "call_local_agent", fail_call)
    monkeypatch.setattr(baseline, "_enrich_document_navigation", lambda **_kwargs: ("", {}))

    def summaries(*, add_dir: str, chunks: list[dict[str, Any]], source_file_name: str, job_metadata: Any) -> dict[str, str]:
        ensure_doc_nav_json(add_dir, chunks, source_file_name=source_file_name, overwrite=True)
        return {}

    monkeypatch.setattr(refine, "_build_section_summaries", summaries)
    source = tmp_path / "notes.md"
    source.write_text("# Notes\n\nFirst.\n\n## Part\n\nSecond.\n", encoding="utf-8")
    result = tmp_path / "result"
    baseline.run_baseline(source=source, result=result, name=None)

    refine.run_refine(source=source, result=result, scope_id="*")

    progress = read_progress(result)
    assert progress.progressive.stages["finalization"]["status"] == "complete"
    assert progress.progressive.levels is not None and progress.progressive.levels.complete is True
    assert load_published(result).rows
    assert (result / "chunks.json").is_file() and (result / "doc_nav.json").is_file()
    assert source.read_text(encoding="utf-8").startswith("# Notes")

    with pytest.raises(LocalParseError) as caught:
        refine.run_refine(source=source, result=result, scope_id="*")
    assert caught.value.code == "not_allowed"


def test_page_renders_one_page_from_the_source(tmp_path: Path) -> None:
    source, result = _page_memory_result(tmp_path)
    out = tmp_path / "view" / "page.png"

    run_page(source=source, result=result, page=2, out=out)

    assert out.read_bytes().startswith(b"\x89PNG")
    assert sorted(path.name for path in out.parent.iterdir()) == ["page.png"]
    with pytest.raises(LocalParseError) as caught:
        run_page(source=source, result=result, page=0, out=out)
    assert caught.value.code == "not_allowed"

    source.unlink()
    with pytest.raises(LocalParseError) as caught:
        run_page(source=source, result=result, page=1, out=out)
    assert caught.value.code == "file_missing"


def test_a_moved_source_is_linked_again_and_a_changed_one_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _find_directory(monkeypatch, [])
    source, result = _page_memory_result(tmp_path)
    moved = tmp_path / "elsewhere" / "renamed.pdf"
    moved.parent.mkdir()
    source.rename(moved)

    run_page(source=moved, result=result, page=1, out=tmp_path / "page.png")
    directory.run_directory(source=moved, result=result)

    assert (tmp_path / "page.png").is_file()
    assert (result / "source.pdf").resolve() == moved.resolve()

    moved.write_bytes(moved.read_bytes() + b"\n% edited")
    for run in (
        lambda: run_page(source=moved, result=result, page=1, out=tmp_path / "page.png"),
        lambda: refine.run_refine(source=moved, result=result, scope_id="p1-2"),
    ):
        with pytest.raises(LocalParseError) as caught:
            run()
        assert caught.value.code == "file_changed"


def test_a_stage_without_an_agent_fails_and_can_run_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The parse swallows its failed model calls, as for a cloud call; the stage must not pass for refined."""
    monkeypatch.setattr(settings, "AGENT_TASKS_DESCRIPTOR", None)
    source = tmp_path / "notes.md"
    paragraph = "A sentence about the part. " * 60
    source.write_text(f"# Notes\n\n{paragraph}\n\n## Part\n\n{paragraph}\n", encoding="utf-8")
    result = tmp_path / "result"
    baseline.run_baseline(source=source, result=result, name=None)
    before = (result / "chunks.json").read_text()

    for _ in range(2):
        with pytest.raises(LocalParseError) as caught:
            refine.run_refine(source=source, result=result, scope_id="*")
        assert caught.value.code == "agent_unavailable"

    assert (result / "chunks.json").read_text() == before
    assert read_progress(result).progressive.stages["finalization"]["status"] == "pending"
