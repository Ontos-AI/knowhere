from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import fitz
import pytest
from app.local_parse import __main__ as entry
from app.local_parse import baseline
from app.local_parse.errors import LocalParseError
from app.local_parse.progress import PROGRESS_FILE_NAME, LocalProgress
from app.local_parse.published import load_published
from app.local_parse.folders import work_folder
from app.local_parse.result_folder import (
    commit_folder,
    link_copies_of_source,
    source_digest,
    start_work,
    without_page_assets,
    write_package,
    write_progress,
)

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import (
    LibreOfficeServiceException,
    ValidationException,
)
from shared.models.database.document import SCOPE_KIND_SHEET_GROUP
from shared.services.jobs.progressive_ingestion import initialize_baseline_state
from shared.services.storage.zip_package_writer import ZipPackageWriteRequest


def _refusal(source: Path) -> LocalParseError:
    with pytest.raises(LocalParseError) as caught:
        baseline._admitted_track(source, source.suffix.lower())
    return caught.value


def test_audio_video_and_formats_without_a_progressive_track_are_refused(tmp_path: Path) -> None:
    for name in ("talk.mp4", "page.html"):
        source = tmp_path / name
        source.write_bytes(b"x")
        assert _refusal(source).code == "refused"

    for name, track in (("a.pdf", "page_memory"), ("b.xlsx", "sheet"), ("c.docx", "chunk"), ("d.md", "chunk")):
        source = tmp_path / name
        source.write_bytes(b"x")
        assert baseline._admitted_track(source, source.suffix) == track


def test_a_file_over_the_cloud_size_limit_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "big.md"
    source.write_bytes(b"x" * 2048)
    monkeypatch.setattr(settings, "MAX_FILE_SIZE", 1024)
    assert _refusal(source).code == "too_large"


def test_a_missing_file_is_reported_and_no_result_is_written(tmp_path: Path) -> None:
    result = tmp_path / "result"
    with pytest.raises(LocalParseError) as caught:
        baseline.run_baseline(source=tmp_path / "gone.md", result=result, name=None)
    assert caught.value.code == "file_missing"
    assert not result.exists() and not work_folder(result).exists()


def test_a_new_result_replaces_the_previous_one_whole(tmp_path: Path) -> None:
    result = tmp_path / "result"
    result.mkdir()
    (result / "old.json").write_text("{}")

    work = start_work(result)
    new_result = work / "result"
    new_result.mkdir()
    (new_result / "new.json").write_text("{}")
    commit_folder(new_result, result)

    assert [path.name for path in result.iterdir()] == ["new.json"]
    assert not work.exists()


def test_a_run_killed_while_swapping_puts_the_previous_result_back(tmp_path: Path) -> None:
    result = tmp_path / "result"
    work = work_folder(result)
    (work / "previous").mkdir(parents=True)
    (work / "previous" / "chunks.json").write_text("{}")
    (work / "half-written").write_text("")

    start_work(result)

    assert (result / "chunks.json").is_file()
    assert list(work.iterdir()) == []


def test_byte_copies_of_the_source_become_links(tmp_path: Path) -> None:
    source = tmp_path / "original.pdf"
    source.write_bytes(b"%PDF same bytes")
    folder = tmp_path / "result"
    (folder / "phase_b").mkdir(parents=True)
    (folder / "source.pdf").write_bytes(b"%PDF same bytes")
    (folder / "phase_b" / "other.pdf").write_bytes(b"%PDF diff bytes")

    link_copies_of_source(folder, source)

    assert (folder / "source.pdf").is_symlink()
    assert (folder / "source.pdf").resolve() == source.resolve()
    assert not (folder / "phase_b" / "other.pdf").is_symlink()


def test_package_chunks_name_no_page_images() -> None:
    chunks = [
        {"chunk_id": "c1", "metadata": {"page_nums": [1], "page_assets": [{"page_num": 1}]}},
        {"chunk_id": "c2", "metadata": {"page_nums": [2]}},
    ]
    assert [chunk["metadata"] for chunk in without_page_assets(chunks)] == [
        {"page_nums": [1]},
        {"page_nums": [2]},
    ]


def test_the_package_keeps_the_working_files(tmp_path: Path) -> None:
    add_dir = tmp_path / "output"
    (add_dir / "phase_b").mkdir(parents=True)
    (add_dir / "phase_b" / "blackboard.json").write_text("{}")
    request = ZipPackageWriteRequest(
        job_id="job",
        add_dir=str(add_dir),
        formatted_chunks=[{"chunk_id": "c1", "metadata": {"page_nums": [1]}}],
        image_files=(),
        table_files=(),
        page_citation_files=(),
        doc_nav=None,
        manifest={"files": []},
        temp_dir=None,
    )
    destination = tmp_path / "result"
    destination.mkdir()

    write_package(request, destination, working_refs=["phase_b/blackboard.json"])

    assert (destination / "chunks.json").is_file()
    assert (destination / "phase_b" / "blackboard.json").is_file()
    assert (destination / "manifest.json").is_file()


def test_a_page_memory_baseline_waits_for_structure_and_its_vector_repair() -> None:
    chunks: list[dict[str, Any]] = [
        {"type": "text", "content": "page one", "metadata": {"page_nums": [1]}},
    ]
    progress = baseline._baseline_progress("page_memory", chunks, source_sha256="d")
    assert set(progress.progressive.stages) == {"structure", "vector_repair", "finalization"}
    assert progress.progressive.levels is not None
    assert progress.progressive.levels.text == "ready"
    assert progress.progressive.levels.coarse == "pending"
    assert progress.progressive.levels.complete is False


def test_a_sheet_baseline_lists_its_sheet_groups_as_coarse_scopes() -> None:
    chunks: list[dict[str, Any]] = [
        {
            "type": "table",
            "content": "a",
            "metadata": {"scope_kind": SCOPE_KIND_SHEET_GROUP, "scope_id": "g1", "sheet_names": ["S1", "S2"]},
        },
        {
            "type": "table",
            "content": "b",
            "metadata": {"scope_kind": SCOPE_KIND_SHEET_GROUP, "scope_id": "g1", "sheet_names": ["S1", "S2"]},
        },
        {"type": "text", "content": "c", "metadata": {}},
    ]
    progress = baseline._baseline_progress("sheet", chunks, source_sha256="d")
    assert [(scope.scope_id, scope.sheet_names, scope.state) for scope in progress.scopes] == [
        ("g1", ["S1", "S2"], "coarse")
    ]
    assert progress.progressive.levels is not None
    assert progress.progressive.levels.fine.total_units == 2
    assert progress.progressive.levels.fine.refined_units == 0


def test_a_chunk_baseline_without_text_starts_its_final_at_once() -> None:
    progress = baseline._baseline_progress("chunk", [{"type": "image", "content": "", "metadata": {}}], source_sha256="d")
    assert progress.progressive.stages["finalization"]["status"] == "running"
    with_text = baseline._baseline_progress("chunk", [{"type": "text", "content": "words", "metadata": {}}], source_sha256="d")
    assert with_text.progressive.stages["finalization"]["status"] == "pending"


def test_a_markdown_baseline_writes_its_result_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The navigation summary is a model call; it is the cloud's step and is not exercised here.
    monkeypatch.setattr(baseline, "_enrich_document_navigation", lambda **_kwargs: ("Top.", {}))
    source = tmp_path / "notes.md"
    source.write_text("# Notes\n\nFirst paragraph.\n\n## Part\n\nSecond paragraph.\n", encoding="utf-8")
    result = tmp_path / "library-results" / "record" / "digest"
    result.parent.mkdir(parents=True)

    baseline.run_baseline(source=source, result=result, name="My notes.md")

    assert not work_folder(result).exists()
    assert (result / "chunks.json").is_file() and (result / "manifest.json").is_file()
    linked = [path for path in result.rglob("*") if path.is_symlink()]
    assert [path.resolve() for path in linked] == [source.resolve()]
    progress = json.loads((result / PROGRESS_FILE_NAME).read_text())
    assert progress["track"] == "chunk"
    assert progress["progressive"]["levels"]["text"] == "ready"
    assert progress["progressive"]["levels"]["fine"]["unit"] == "file"
    published = load_published(result)
    assert published.source_file_name == "My notes.md" and published.top_summary == "Top."
    assert [row["order"] for row in published.rows] == list(range(len(published.rows)))


def test_failures_are_reported_as_one_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("KNOWHERE_RUNTIME", "TMP_PATH", "S3_TEMP_PATH"):
        monkeypatch.setenv(name, "unchanged")
    source = tmp_path / "talk.mp3"
    source.write_bytes(b"x")

    status = entry.main(["baseline", "--source", str(source), "--result", str(tmp_path / "result")])

    assert status == 1
    line = json.loads(capsys.readouterr().out.strip())
    assert line["code"] == "refused"


def test_the_page_stage_runs_as_a_process_with_no_settings_given(tmp_path: Path) -> None:
    source = tmp_path / "deck.pdf"
    pdf = fitz.open()
    pdf.new_page()
    pdf.save(source)
    result = tmp_path / "result"
    result.mkdir()
    (result / "source.pdf").symlink_to(source)
    write_progress(
        result,
        LocalProgress(
            track="page_memory",
            source_sha256=source_digest(source),
            progressive=initialize_baseline_state(snapshot=None, missing_pages=[]),
        ),
    )
    out = tmp_path / "view" / "page.png"
    environment = {
        name: value for name, value in os.environ.items() if name not in ("TMP_PATH", "S3_TEMP_PATH")
    }

    run = subprocess.run(
        [sys.executable, "-m", "app.local_parse", "page", "--source", str(source),
         "--result", str(result), "--page", "1", "--out", str(out)],
        env={**environment, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert out.read_bytes().startswith(b"\x89PNG")


def test_unexpected_failures_are_named_by_their_known_cause() -> None:
    missing = LibreOfficeServiceException(internal_message="not found", operation="resolve_binary")
    try:
        try:
            raise missing
        except LibreOfficeServiceException as error:
            raise RuntimeError("conversion failed") from error
    except RuntimeError as wrapped:
        assert entry._describe(wrapped).code == "libreoffice_missing"

    refused = ValidationException(user_message="Too many pages.", violations=[])
    assert entry._describe(refused).as_line() == {"code": "refused", "message": "Too many pages."}
    assert entry._describe(ValueError("boom")).code == "parse_failed"
