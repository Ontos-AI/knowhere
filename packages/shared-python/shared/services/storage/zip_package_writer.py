"""Physical ZIP writing for Knowhere result packages."""

from __future__ import annotations

import json
import os
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gevent import sleep
from gevent.monkey import is_module_patched
from loguru import logger

from shared.services.storage.file_checksum import calculate_file_checksum

from shared.services.storage.zip_result_resources import ZipResourceFileInfo


@dataclass(frozen=True)
class ZipPackageWriteRequest:
    job_id: str
    add_dir: str
    formatted_chunks: list[dict[str, Any]]
    image_files: tuple[ZipResourceFileInfo, ...]
    table_files: tuple[ZipResourceFileInfo, ...]
    page_citation_files: tuple[ZipResourceFileInfo, ...]
    doc_nav: dict[str, Any] | None
    manifest: dict[str, Any]
    temp_dir: str | None
    # Legacy chunk/docx/md packages may ship toc_hierarchies.json; page_memory
    # keeps human TOC as debug-root toc_hierarchy.json and omits the list dump.
    include_toc_hierarchies: bool = True
    include_source_pdf: bool = False


@dataclass(frozen=True)
class ZipPackageArtifact:
    zip_file_path: str
    checksum: dict[str, str]
    zip_size: int


def iter_package_entries(request: ZipPackageWriteRequest) -> Iterator[tuple[str, object]]:
    root = Path(request.add_dir)
    if request.include_source_pdf:
        yield "source.pdf", root / "source.pdf"
    yield "chunks.json", {"chunks": request.formatted_chunks}
    for name in ("full.md", "toc_hierarchies.json"):
        if name == "toc_hierarchies.json" and not request.include_toc_hierarchies:
            continue
        if (root / name).is_file():
            yield name, root / name
    for name in ("trace.json", "anatomy_map.json"):
        source = root / "_doc_agent" / name
        if source.is_file():
            try:
                payload = json.loads(source.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                logger.warning("Skipping invalid optional debug file {}", name)
                continue
            yield "debug/" + name, _compact_trace_payload(payload) if name == "trace.json" else payload
    for group in (request.image_files, request.table_files, request.page_citation_files):
        for resource in group:
            path = Path(resource["source_path"])
            if not path.is_file():
                logger.warning("Skipping missing optional ZIP resource {}", resource["zip_path"])
                continue
            yield resource["zip_path"], path
    if request.doc_nav is not None:
        yield "doc_nav.json", request.doc_nav
    yield "manifest.json", request.manifest


class ZipPackageWriter:
    """Write a prepared result package to a ZIP file."""

    def write(self, request: ZipPackageWriteRequest) -> ZipPackageArtifact:
        effective_temp_dir = request.temp_dir or tempfile.gettempdir()
        os.makedirs(effective_temp_dir, exist_ok=True)
        zip_file_path = os.path.join(effective_temp_dir, f"result_{request.job_id}.zip")

        with zipfile.ZipFile(zip_file_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
            cooperative = is_module_patched("threading")
            for name, value in iter_package_entries(request):
                if cooperative:
                    sleep(0)
                if isinstance(value, Path):
                    zip_file.write(value, name)
                else:
                    zip_file.writestr(name, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))

        checksum_value = calculate_file_checksum(zip_file_path)
        zip_size = os.path.getsize(zip_file_path)
        return ZipPackageArtifact(
            zip_file_path=zip_file_path,
            checksum={"algorithm": "sha256", "value": checksum_value},
            zip_size=zip_size,
        )


def _compact_trace_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    compacted = dict(payload)
    steps: list[Any] = []
    for step in compacted.get("steps") or []:
        if not isinstance(step, dict):
            steps.append(step)
            continue
        item = dict(step)
        observation = item.get("observation")
        if isinstance(observation, dict):
            compact_observation = dict(observation)
            compact_observation.pop("payload", None)
            item["observation"] = compact_observation
        steps.append(item)
    compacted["steps"] = steps
    return compacted
