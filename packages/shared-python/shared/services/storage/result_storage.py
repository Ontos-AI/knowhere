from __future__ import annotations

import os
import json
import re
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from zipfile import ZipFile, is_zipfile

import logfire

from loguru import logger

from shared.core.config import settings
from shared.services.chunks.asset_descriptor import embedded_media_path
from shared.services.storage.file_checksum import calculate_file_checksum
from shared.services.storage.job_file_storage import JobFileStorage
from shared.services.storage.storage_adapter import StorageAdapter
from shared.services.storage.adapters.s3_adapter import S3StorageAdapter
from shared.services.storage.streaming_archive import StreamedArchive, upload_archive
from shared.services.storage.zip_package_writer import ZipPackageWriteRequest
from shared.services.jobs.parse_checkpoint import check_parse_ownership

_EXCLUDED_FILE_NAMES = {".DS_Store", "Thumbs.db"}
_EXCLUDED_DIR_NAMES = {"tmp", "temp", "__pycache__"}
_CLIENT_ARTIFACT_DIRS = {"images", "tables", "page_pdfs", "page_citation_assets"}
_INTERNAL_RAW_FILES = {"source.pdf"}
_INTERNAL_RAW_PREFIXES = {"phase_b"}
_SNAPSHOT_CORE_FILES: frozenset[str] = frozenset(
    {"manifest.json", "chunks.json", "doc_nav.json"}
)
_SNAPSHOT_READING_FILES: frozenset[str] = _SNAPSHOT_CORE_FILES | {
    "full.md",
    "toc_hierarchies.json",
}
_MAX_RESULT_UPLOAD_CONCURRENCY = 64
_upload_executor_lock = threading.Lock()
_upload_executors: dict[int, ThreadPoolExecutor] = {}


@dataclass(frozen=True)
class UploadedResultBundle:
    zip_key: str
    raw_prefix: str
    raw_files: dict[str, str]


class ResultStorage(Protocol):
    def upload(
        self,
        *,
        job_id: str,
        result_dir: str,
        zip_file_path: str,
        artifact_refs: set[str] | None = None,
        snapshot_id: str | None = None,
    ) -> UploadedResultBundle:
        raise NotImplementedError

    def build_raw_key(
        self, *, job_id: str, relative_path: str, raw_prefix: str | None = None
    ) -> str: ...

    def generate_artifact_url(
        self,
        *,
        job_id: str,
        artifact_ref: str,
        raw_prefix: str | None = None,
        expires_in: int = 3600,
    ) -> str | None:
        raise NotImplementedError

    def generate_embedded_media_url(
        self,
        *,
        job_id: str,
        media_path: str,
        expires_in: int = 3600,
    ) -> str | None:
        raise NotImplementedError

    def generate_raw_file_url(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        expires_in: int = 3600,
    ) -> str | None:
        raise NotImplementedError

    def verify_raw_exists(
        self, *, job_id: str, relative_path: str, raw_prefix: str | None = None
    ) -> bool:
        raise NotImplementedError

    def upload_raw_file(
        self,
        *,
        job_id: str,
        relative_path: str,
        local_file_path: str,
        raw_prefix: str | None = None,
    ) -> None:
        raise NotImplementedError

    def normalize_artifact_ref(self, artifact_ref: str | None) -> str | None:
        raise NotImplementedError

    def download_raw_to_temp(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        suffix: str,
        temp_dir: str,
    ) -> str:
        raise NotImplementedError


class JobResultStorage:
    def __init__(
        self,
        *,
        results_bucket: str | None = None,
        storage_adapter: StorageAdapter | None = None,
        upload_concurrency: int | None = None,
    ) -> None:
        self._job_file_storage = JobFileStorage(
            storage_adapter=storage_adapter,
            results_bucket=results_bucket,
        )
        self.results_bucket = self._job_file_storage.results_bucket
        self._staged_keys: set[str] | None = None
        configured_concurrency = getattr(settings, "RESULT_UPLOAD_CONCURRENCY", 20)
        self.upload_concurrency = self._validate_upload_concurrency(
            configured_concurrency if upload_concurrency is None else upload_concurrency
        )

    def build_zip_key(self, *, job_id: str) -> str:
        return self._job_file_storage.build_result_zip_key(job_id=job_id)

    def build_raw_prefix(self, *, job_id: str) -> str:
        return self._job_file_storage.build_result_raw_prefix(job_id=job_id)

    def build_raw_key(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
    ) -> str:
        normalized = self._normalize_raw_relative_path(relative_path)
        if not normalized:
            raise ValueError(f"Invalid result raw artifact path: {relative_path}")
        prefix = self._normalize_raw_prefix(raw_prefix)
        if prefix is None:
            prefix = self.build_raw_prefix(job_id=job_id)
        return f"{prefix}{normalized}"

    def normalize_artifact_ref(self, artifact_ref: str | None) -> str | None:
        normalized = self._normalize_raw_relative_path(artifact_ref)
        if not normalized:
            return None
        parts = normalized.split("/")
        if len(parts) < 2 or parts[0] not in _CLIENT_ARTIFACT_DIRS:
            return None
        return normalized

    def can_stream_archive(self) -> bool:
        return isinstance(self._job_file_storage.storage_adapter, S3StorageAdapter)

    def stream_archive(self, request: ZipPackageWriteRequest, *, storage_id: str) -> StreamedArchive:
        adapter = self._job_file_storage.storage_adapter
        if not isinstance(adapter, S3StorageAdapter):
            raise TypeError("Streaming archives require S3 storage")
        key = self.build_zip_key(job_id=storage_id)
        self._track_upload(key)
        return upload_archive(request, adapter.s3_client, self.results_bucket, key)

    def _track_upload(self, key: str) -> None:
        if self._staged_keys is not None:
            self._staged_keys.add(key)

    def stage(self, keys: set[str]) -> JobResultStorage:
        # Keep the journal isolated even when callers reuse a storage adapter.
        staged = JobResultStorage(
            results_bucket=self.results_bucket,
            storage_adapter=self._job_file_storage.storage_adapter,
            upload_concurrency=self.upload_concurrency,
        )
        staged._staged_keys = keys
        return staged

    def discard_unpublished(self, job_id: str) -> None:
        # Never list or delete by job prefix. Only new, attempt-specific keys
        # submitted by this writer are eligible, even after a lost PUT reply.
        owned = re.compile(
            rf"results/{re.escape(job_id)}/(?:parsing/[0-9a-f]{{32}}|snapshots/snapshot_[0-9a-f]{{32}})(?:\.zip|/.+)"
        )
        failed = 0
        for key in self._staged_keys or ():
            if not owned.fullmatch(key):
                continue
            try:
                if not self._job_file_storage.delete_object(key, bucket=self.results_bucket):
                    failed += 1
            except Exception:
                failed += 1
        if failed:
            logger.bind(job_id=job_id, failed_deletions=failed).error("Unpublished result cleanup incomplete")

    def upload(
        self,
        *,
        job_id: str,
        result_dir: str,
        zip_file_path: str | StreamedArchive,
        artifact_refs: set[str] | None = None,
        snapshot_id: str | None = None,
    ) -> UploadedResultBundle:
        result_path = Path(result_dir)
        if not result_path.is_dir():
            raise ValueError(f"Result directory does not exist: {result_dir}")

        streamed = zip_file_path if isinstance(zip_file_path, StreamedArchive) else None
        zip_path = Path(zip_file_path) if isinstance(zip_file_path, str) else None
        if zip_path is not None and not zip_path.is_file():
            raise ValueError(f"Result ZIP file does not exist: {zip_file_path}")
        artifact_ref_filter = self._normalize_artifact_refs(artifact_refs)
        if snapshot_id and artifact_ref_filter is not None:
            missing_refs: list[str] = sorted(
                ref for ref in artifact_ref_filter if not (result_path / ref).is_file()
            )
            if missing_refs:
                raise ValueError(
                    f"Snapshot is missing required result assets: {', '.join(missing_refs)}"
                )
        storage_job_id = f"{job_id}/snapshots/{snapshot_id}" if snapshot_id else job_id
        zip_key = self.build_zip_key(job_id=storage_job_id)
        snapshot_reading_files: set[str] = set()
        check_parse_ownership()
        if streamed is not None:
            if streamed.key != zip_key:
                raise ValueError("Archive does not belong to this execution")
            archive_size = streamed.size
            archive_checksum = streamed.digest
            if snapshot_id and _SNAPSHOT_CORE_FILES | {"source.pdf"} <= streamed.names:
                snapshot_reading_files = set(_SNAPSHOT_READING_FILES & streamed.names) | {"source.pdf"}
        else:
            assert zip_path is not None
            if snapshot_id:
                snapshot_reading_files = self._prepare_snapshot_reading_files(result_path=result_path, zip_path=zip_path)
            archive_size = zip_path.stat().st_size
            archive_checksum = calculate_file_checksum(zip_path) if snapshot_reading_files else ""
            self._job_file_storage.upload_local_file(str(zip_path), zip_key, bucket=self.results_bucket)
        if artifact_ref_filter is not None:
            artifact_ref_filter.update(snapshot_reading_files)
        upload_items = [
            (
                file_path,
                file_path.relative_to(result_path).as_posix(),
            )
            for file_path in self._iter_raw_files(result_path)
            if artifact_ref_filter is None
            or file_path.relative_to(result_path).as_posix() in artifact_ref_filter
        ]
        executor = self._get_upload_executor()
        raw_files: dict[str, str] = {}
        for offset in range(0, len(upload_items), self.upload_concurrency):
            check_parse_ownership()
            batch = upload_items[offset:offset + self.upload_concurrency]
            futures = [
                executor.submit(self._upload_raw_file, job_id=storage_job_id,
                                file_path=file_path, relative_path=relative_path)
                for file_path, relative_path in batch
            ]
            try:
                raw_files.update(future.result() for future in futures)
            except BaseException:
                for future in futures:
                    future.cancel()
                # A running transfer cannot be cancelled. Drain it before
                # cleanup so it cannot recreate a key we just deleted.
                for future in futures:
                    if not future.cancelled():
                        future.exception()
                raise

        check_parse_ownership()
        inventory_bytes: int = (
            self._upload_snapshot_inventory(
                job_id=storage_job_id,
                result_path=result_path,
                archive_checksum=archive_checksum,
                upload_items=upload_items,
            )
            if snapshot_reading_files
            else 0
        )
        logfire.info(
            "Result snapshot transfer completed",
            job_id=job_id,
            is_snapshot=bool(snapshot_id),
            object_count=len(upload_items) + 1 + int(bool(snapshot_reading_files)),
            raw_bytes=sum(path.stat().st_size for path, _relative in upload_items),
            archive_bytes=archive_size,
            inventory_bytes=inventory_bytes,
        )
        if zip_path is not None:
            self._cleanup_file(zip_path)

        return UploadedResultBundle(
            zip_key=zip_key,
            raw_prefix=self.build_raw_prefix(job_id=storage_job_id),
            raw_files=raw_files,
        )

    @staticmethod
    def _prepare_snapshot_reading_files(
        *, result_path: Path, zip_path: Path
    ) -> set[str]:
        if not is_zipfile(zip_path):
            return set()
        with ZipFile(zip_path) as archive:
            archive_names: set[str] = set(archive.namelist())
            if not _SNAPSHOT_CORE_FILES | {"source.pdf"} <= archive_names:
                return set()
            reading_files: set[str] = set(_SNAPSHOT_READING_FILES & archive_names) | {"source.pdf"}
            for relative_path in reading_files:
                if relative_path == "source.pdf" and (result_path / relative_path).is_file():
                    continue
                (result_path / relative_path).write_bytes(archive.read(relative_path))
        return reading_files

    def _upload_snapshot_inventory(
        self,
        *,
        job_id: str,
        result_path: Path,
        archive_checksum: str,
        upload_items: list[tuple[Path, str]],
    ) -> int:
        objects: list[dict[str, object]] = []
        for file_path, relative_path in upload_items:
            if (
                relative_path not in _SNAPSHOT_READING_FILES | {"source.pdf"}
                and relative_path.split("/", 1)[0] not in _CLIENT_ARTIFACT_DIRS
            ):
                continue
            content_type: str = JobFileStorage.get_content_type(file_path.suffix)
            objects.append(
                {
                    "path": relative_path,
                    "size_bytes": file_path.stat().st_size,
                    "checksum_sha256": calculate_file_checksum(file_path),
                    "content_type": content_type,
                    "kind": "image"
                    if content_type.startswith("image/")
                    else "essential",
                }
            )
        inventory_path: Path = result_path / "snapshot-objects.json"
        inventory_path.write_text(
            json.dumps(
                {
                    "version": "1.0",
                    "archive_checksum_sha256": archive_checksum,
                    "objects": sorted(objects, key=lambda item: str(item["path"])),
                }
            ),
            encoding="utf-8",
        )
        self._upload_raw_file(
            job_id=job_id,
            file_path=inventory_path,
            relative_path="snapshot-objects.json",
        )
        return inventory_path.stat().st_size

    def _upload_raw_file(
        self,
        *,
        job_id: str,
        file_path: Path,
        relative_path: str,
    ) -> tuple[str, str]:
        raw_key = self.build_raw_key(job_id=job_id, relative_path=relative_path)
        self._track_upload(raw_key)
        self._job_file_storage.upload_local_file(
            str(file_path),
            raw_key,
            bucket=self.results_bucket,
        )
        return relative_path, raw_key

    def _validate_upload_concurrency(self, upload_concurrency: int) -> int:
        if not 1 <= upload_concurrency <= _MAX_RESULT_UPLOAD_CONCURRENCY:
            raise ValueError(
                "upload_concurrency must be between 1 and "
                f"{_MAX_RESULT_UPLOAD_CONCURRENCY}"
            )
        return upload_concurrency

    def _get_upload_executor(self) -> ThreadPoolExecutor:
        with _upload_executor_lock:
            executor = _upload_executors.get(self.upload_concurrency)
            if executor is None:
                executor = ThreadPoolExecutor(
                    max_workers=self.upload_concurrency,
                    thread_name_prefix="result-upload",
                )
                _upload_executors[self.upload_concurrency] = executor
            return executor

    def generate_url(self, *, storage_key: str, expires_in: int = 3600) -> str | None:
        return self._job_file_storage.generate_download_url(
            storage_key,
            bucket=self.results_bucket,
            expires_in=expires_in,
        )["download_url"]

    def verify_raw_exists(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
    ) -> bool:
        key = self.build_raw_key(
            job_id=job_id,
            relative_path=relative_path,
            raw_prefix=raw_prefix,
        )
        result = self._job_file_storage.verify_exists(key, bucket=self.results_bucket)
        return bool(result.get("exists"))

    def generate_raw_file_url(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        expires_in: int = 3600,
    ) -> str | None:
        return self.generate_url(
            storage_key=self.build_raw_key(
                job_id=job_id,
                relative_path=relative_path,
                raw_prefix=raw_prefix,
            ),
            expires_in=expires_in,
        )

    def upload_raw_file(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        local_file_path: str,
    ) -> None:
        key = self.build_raw_key(job_id=job_id, relative_path=relative_path, raw_prefix=raw_prefix)
        self._track_upload(key)
        self._job_file_storage.upload_local_file(
            local_file_path,
            key,
            bucket=self.results_bucket,
        )

    def download_raw_to_temp(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        suffix: str,
        temp_dir: str,
    ) -> str:
        return self._job_file_storage.download_to_temp(
            self.build_raw_key(
                job_id=job_id,
                relative_path=relative_path,
                raw_prefix=raw_prefix,
            ),
            suffix=suffix,
            temp_dir=temp_dir,
            bucket=self.results_bucket,
        )

    def generate_artifact_url(
        self,
        *,
        job_id: str,
        artifact_ref: str,
        raw_prefix: str | None = None,
        expires_in: int = 3600,
    ) -> str | None:
        normalized_ref = self.normalize_artifact_ref(artifact_ref)
        if not normalized_ref:
            return None
        return self.generate_url(
            storage_key=self.build_raw_key(
                job_id=job_id,
                relative_path=normalized_ref,
                raw_prefix=raw_prefix,
            ),
            expires_in=expires_in,
        )

    def generate_embedded_media_url(
        self,
        *,
        job_id: str,
        media_path: str,
        expires_in: int = 3600,
    ) -> str | None:
        """Sign media separated from the job's source, stored outside any snapshot."""
        normalized_path = embedded_media_path(media_path)
        if not normalized_path:
            return None
        return self.generate_url(
            storage_key=f"{self.build_raw_prefix(job_id=job_id)}{normalized_path}",
            expires_in=expires_in,
        )

    def _iter_raw_files(self, result_dir: Path) -> Iterator[Path]:
        for root, dir_names, file_names in os.walk(result_dir):
            dir_names[:] = [
                dir_name
                for dir_name in dir_names
                if not self._is_excluded_dir(dir_name)
            ]
            for file_name in file_names:
                if self._is_excluded_file(file_name) or file_name == "snapshot-objects.json":
                    continue
                yield Path(root) / file_name

    def _normalize_raw_relative_path(self, relative_path: str | None) -> str | None:
        if not relative_path:
            return None
        normalized = str(relative_path).strip().replace("\\", "/").lstrip("/")
        parts = [
            part for part in normalized.split("/") if part and part not in {".", ".."}
        ]
        if not parts:
            return None
        if any(self._is_excluded_dir(part) for part in parts[:-1]):
            return None
        if self._is_excluded_file(parts[-1]):
            return None
        return "/".join(parts)

    def _normalize_raw_prefix(self, raw_prefix: str | None) -> str | None:
        if raw_prefix is None:
            return None
        normalized = str(raw_prefix).strip().replace("\\", "/").lstrip("/")
        if not normalized:
            raise ValueError("Result raw prefix must not be empty")
        if not normalized.startswith("results/"):
            raise ValueError("Result raw prefix must be under results/")
        parts = normalized.rstrip("/").split("/")
        if not parts or any(not part or part in {".", ".."} for part in parts):
            raise ValueError("Result raw prefix contains an invalid path component")
        if any(self._is_excluded_dir(part) for part in parts):
            raise ValueError("Result raw prefix contains an excluded directory")
        return "/".join(parts) + "/"

    def _normalize_artifact_refs(
        self, artifact_refs: set[str] | None
    ) -> set[str] | None:
        if artifact_refs is None:
            return None
        normalized_refs = {
            normalized
            for ref in artifact_refs
            if (normalized := self._normalize_upload_artifact_ref(ref)) is not None
        }
        return normalized_refs

    def _normalize_upload_artifact_ref(self, artifact_ref: str | None) -> str | None:
        normalized = self._normalize_raw_relative_path(artifact_ref)
        if not normalized:
            return None
        if normalized in _INTERNAL_RAW_FILES:
            return normalized
        if normalized.split("/", 1)[0] in _INTERNAL_RAW_PREFIXES:
            return normalized
        return self.normalize_artifact_ref(normalized)

    def _is_excluded_file(self, file_name: str) -> bool:
        return file_name in _EXCLUDED_FILE_NAMES or file_name.startswith(".")

    def _is_excluded_dir(self, dir_name: str) -> bool:
        return dir_name in _EXCLUDED_DIR_NAMES or dir_name.startswith(".")

    def _cleanup_file(self, file_path: Path) -> None:
        try:
            file_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug(f"Failed to clean up result file {file_path}: {exc}")


def media_asset_url(
    ref: dict[str, str],
    *,
    job_id: str | None,
    storage: ResultStorage | None,
    expires_in: int = 3600,
) -> str | None:
    """Where a video/audio descriptor's media plays: its link, or the job's separated copy."""
    if ref["kind"] == "external":
        return ref["url"]
    if not job_id or storage is None:
        return None
    return storage.generate_embedded_media_url(
        job_id=job_id, media_path=ref["path"], expires_in=expires_in
    )


@dataclass
class StagedResult:
    storage: ResultStorage
    _is_retained: bool = False

    def keep(self) -> None:
        self._is_retained = True


@contextmanager
def stage_result_uploads(storage: ResultStorage, job_id: str) -> Iterator[StagedResult]:
    """Discard abandoned uploads until publication can have committed."""
    if not isinstance(storage, JobResultStorage) or not storage.can_stream_archive():
        yield StagedResult(storage)
        return
    staged = storage.stage(set())
    attempt = StagedResult(staged)
    try:
        yield attempt
    finally:
        if not attempt._is_retained:
            staged.discard_unpublished(job_id)


def get_result_storage() -> ResultStorage:
    return JobResultStorage()
