"""The result folder of a local document and how a stage replaces it.

A stage works in ``<result>.work``. The baseline builds the whole folder
there and swaps it in; a stage killed midway leaves the previous result and
a ``.work`` folder the next run removes. The folder holds the files of the
cloud's result package, the working files later stages read, and
``progress.json``, written last. It keeps no page images, and a file that is
a byte copy of the source is a link to it instead.
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from shared.services.storage.zip_package_writer import (
    ZipPackageWriteRequest,
    iter_package_entries,
)

from app.local_parse.errors import LocalParseError
from app.local_parse.folders import work_folder
from app.local_parse.progress import PROGRESS_FILE_NAME, LocalProgress

_PREVIOUS_RESULT = "previous"


def start_work(result: Path) -> Path:
    """An empty work folder beside ``result``; what an interrupted run left is removed.

    A run killed while swapping folders (``commit_folder``) leaves the
    previous result in the work folder; it is put back first.
    """
    work = work_folder(result)
    previous = work / _PREVIOUS_RESULT
    if not result.exists() and previous.is_dir():
        os.replace(previous, result)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    return work


def write_package(
    request: ZipPackageWriteRequest,
    destination: Path,
    *,
    working_refs: Iterable[str],
) -> None:
    """Write the cloud's package entries and the working files into ``destination``."""
    for name, value in iter_package_entries(request):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, Path):
            os.replace(value, target)
        else:
            write_json(target, value)
    source_dir = Path(request.add_dir)
    for relative in working_refs:
        target = destination / relative
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source_dir / relative, target)


def copy_result(result: Path, destination: Path) -> None:
    """A copy of ``result`` a stage may change; links stay links."""
    shutil.copytree(result, destination, symlinks=True)


def copy_files(source_dir: Path, destination: Path, relatives: Iterable[str]) -> None:
    """Copy the files ``relatives`` of ``source_dir`` over those of ``destination``; links stay links."""
    for relative in relatives:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.copy2(source_dir / relative, target, follow_symlinks=False)


def link_copies_of_source(folder: Path, source: Path) -> None:
    """Replace every file of ``folder`` whose bytes are the source's by a link to it."""
    size = source.stat().st_size
    for path in folder.rglob("*"):
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            continue
        if filecmp.cmp(path, source, shallow=False):
            path.unlink()
            path.symlink_to(source)


def relink_source(folder: Path, source: Path) -> None:
    """Point the links of ``folder`` at ``source``: the file may have moved since they were made.

    A result's only links are those to its source (``link_copies_of_source``).
    """
    for path in folder.rglob("*"):
        if path.is_symlink():
            path.unlink()
            path.symlink_to(source)


def source_digest(source: Path) -> str:
    with source.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def open_result(*, source: Path, result: Path) -> LocalProgress:
    """The progress of ``result``, once ``source`` is known to be the file it was parsed from."""
    if not source.is_file():
        raise LocalParseError("file_missing", f"The file {source} does not exist.")
    if not (result / PROGRESS_FILE_NAME).is_file():
        raise LocalParseError("not_allowed", "This file has no parse result yet.")
    progress = read_progress(result)
    if source_digest(source) != progress.source_sha256:
        raise LocalParseError("file_changed", "This file has changed since it was parsed.")
    return progress


def read_progress(folder: Path) -> LocalProgress:
    return LocalProgress.model_validate_json((folder / PROGRESS_FILE_NAME).read_text(encoding="utf-8"))


def write_progress(folder: Path, progress: LocalProgress) -> None:
    write_json(folder / PROGRESS_FILE_NAME, progress.model_dump(mode="json"))


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def commit_folder(new_result: Path, result: Path) -> None:
    """Swap ``new_result`` in for ``result``; the previous folder goes with the work folder."""
    work = work_folder(result)
    if result.exists():
        os.replace(result, work / _PREVIOUS_RESULT)
    os.replace(new_result, result)
    shutil.rmtree(work)


def without_page_assets(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The chunks of a local package: page images are not kept (L4), so chunks name none."""
    return [_without_page_assets(chunk) for chunk in chunks]


def _without_page_assets(chunk: dict[str, Any]) -> dict[str, Any]:
    metadata = chunk.get("metadata")
    if not isinstance(metadata, dict) or "page_assets" not in metadata:
        return chunk
    return {**chunk, "metadata": {key: value for key, value in metadata.items() if key != "page_assets"}}

