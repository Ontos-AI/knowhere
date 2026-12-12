"""Stream ZIP64 output into a bounded S3 upload with no local archive."""

from __future__ import annotations

import json
import time
from collections.abc import Generator, Iterator
from contextlib import closing, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO, cast
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError, ReadTimeoutError, ResponseStreamingError
from gevent import get_hub
from gevent.lock import BoundedSemaphore
from loguru import logger

from shared.services.jobs.parse_checkpoint import check_parse_ownership
from shared.services.storage.zip_package_writer import ZipPackageWriteRequest, _compact_trace_payload

_BLOCK = 1024 * 1024
_PART = 8 * _BLOCK
# One active part and one immutable SDK request body per producer, at most 64 MiB.
_uploads = BoundedSemaphore(4)
_compression = BoundedSemaphore(1)


@dataclass(frozen=True)
class StreamedArchive:
    key: str
    digest: str
    size: int
    names: frozenset[str]


class _Output:
    """Non-seekable sink. ZipFile writes data descriptors after each member."""

    def __init__(self) -> None:
        self.pending = bytearray()

    def write(self, data: bytes) -> int:
        self.pending.extend(data)
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        block = bytes(self.pending)
        self.pending.clear()
        return block


def _encode(payload: object) -> Iterator[bytes]:
    pending = bytearray()
    deadline = time.monotonic() + 0.05
    for token in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(payload):
        for offset in range(0, len(token), _BLOCK // 4):
            pending.extend(token[offset:offset + _BLOCK // 4].encode("utf-8"))
            if len(pending) >= _BLOCK or time.monotonic() >= deadline:
                yield bytes(pending)
                pending.clear()
                deadline = time.monotonic() + 0.05
    if pending:
        yield bytes(pending)


def _entries(request: ZipPackageWriteRequest) -> Iterator[tuple[str, object]]:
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
            yield resource["zip_path"], Path(resource["source_path"])
    if request.doc_nav is not None:
        yield "doc_nav.json", request.doc_nav
    yield "manifest.json", request.manifest


def _compress(request: ZipPackageWriteRequest, names: set[str]) -> Generator[bytes, None, None]:
    output = _Output()
    with ZipFile(cast(BinaryIO, output), "w", ZIP_DEFLATED, allowZip64=True) as archive:
        for name, value in _entries(request):
            names.add(name)
            with archive.open(name, "w", force_zip64=True) as member:
                if isinstance(value, Path):
                    with value.open("rb") as source:
                        while block := source.read(_BLOCK):
                            member.write(block)
                            yield output.take()
                else:
                    # Snapshot readers consume these exact bytes independently of the ZIP.
                    sidecar = (Path(request.add_dir) / name).open("wb") if (
                        request.include_source_pdf and name in {"chunks.json", "manifest.json", "doc_nav.json"}
                    ) else nullcontext()
                    with sidecar as file:
                        for block in _encode(value):
                            member.write(block)
                            if file is not None:
                                file.write(block)
                            yield output.take()
            yield output.take()
    yield output.take()


def _next_block(blocks: Iterator[bytes]) -> bytes | None:
    return next(blocks, None)


def _matches(client: BaseClient, bucket: str, artifact: StreamedArchive, token: str) -> bool:
    # A successful complete can lose its reply. Read only this attempt and
    # resume at the last verified range if a response body is interrupted.
    head = client.head_object(Bucket=bucket, Key=artifact.key)
    if head["Metadata"].get("attempt") != token or head["ContentLength"] != artifact.size:
        return False
    checksum = sha256()
    for offset in range(0, artifact.size, _PART):
        end = min(artifact.size, offset + _PART)
        for attempt in range(2):
            check_parse_ownership()
            candidate = checksum.copy()
            received = 0
            response = client.get_object(
                Bucket=bucket, Key=artifact.key, IfMatch=head["ETag"], Range=f"bytes={offset}-{end - 1}"
            )
            try:
                with closing(response["Body"]) as body:
                    if response["ContentRange"] != f"bytes {offset}-{end - 1}/{artifact.size}":
                        return False
                    while block := body.read(_BLOCK):
                        check_parse_ownership()
                        received += len(block)
                        candidate.update(block)
            except (ResponseStreamingError, ReadTimeoutError):
                if attempt:
                    raise
                continue
            if received != end - offset:
                return False
            checksum = candidate
            break
    return checksum.hexdigest() == artifact.digest


def upload_archive(request: ZipPackageWriteRequest, client: BaseClient, bucket: str, key: str) -> StreamedArchive:
    started = time.monotonic()
    with _uploads:
        admitted = time.monotonic()
        names: set[str] = set()
        with closing(_compress(request, names)) as blocks:
            token = uuid4().hex
            checksum = sha256()
            pending = bytearray()
            size = 0
            peak_buffer_bytes = 0
            parts: list[dict[str, object]] = []
            upload_id: str | None = None
            compression_seconds = wait_seconds = upload_seconds = 0.0
            try:
                while True:
                    check_parse_ownership()
                    queued = time.monotonic()
                    with _compression:
                        before = time.monotonic()
                        wait_seconds += before - queued
                        block = get_hub().threadpool.apply(_next_block, (blocks,))
                        compression_seconds += time.monotonic() - before
                    check_parse_ownership()
                    if block is not None:
                        checksum.update(block)
                        size += len(block)
                        pending.extend(block)
                        peak_buffer_bytes = max(peak_buffer_bytes, len(pending))
                    while len(pending) >= _PART or (block is None and upload_id and pending):
                        check_parse_ownership()
                        before = time.monotonic()
                        if upload_id is None:
                            upload_id = client.create_multipart_upload(
                                Bucket=bucket, Key=key, ContentType="application/zip", Metadata={"attempt": token}
                            )["UploadId"]
                        check_parse_ownership()
                        number = len(parts) + 1
                        if number > 10000:
                            raise ValueError("Archive exceeds the S3 multipart part count limit")
                        # The shared botocore client retries individual calls with bounded
                        # standard backoff. A slow upload pauses compression at this point.
                        response = client.upload_part(
                            Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number,
                            Body=bytes(memoryview(pending)[:_PART]),
                        )
                        del pending[:_PART]
                        parts.append({"PartNumber": number, "ETag": response["ETag"]})
                        upload_seconds += time.monotonic() - before
                    if block is None:
                        break
                artifact = StreamedArchive(key, checksum.hexdigest(), size, frozenset(names))
                check_parse_ownership()
                completion_started = time.monotonic()
                try:
                    if upload_id is None:
                        client.put_object(Bucket=bucket, Key=key, Body=bytes(pending),
                                          ContentType="application/zip", Metadata={"attempt": token})
                    else:
                        client.complete_multipart_upload(
                            Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
                        )
                except (BotoCoreError, ClientError):
                    if not _matches(client, bucket, artifact, token):
                        raise
                upload_id = None
                logger.bind(job_id=request.job_id, archive_bytes=size, part_count=len(parts),
                            compression_seconds=compression_seconds, compression_wait_seconds=wait_seconds,
                            admission_seconds=admitted - started, upload_seconds=upload_seconds,
                            peak_buffer_bytes=peak_buffer_bytes,
                            completion_seconds=time.monotonic() - completion_started).info("ZIP stored")
                return artifact
            finally:
                if upload_id is not None:
                    try:
                        client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
                    except (BotoCoreError, ClientError) as error:
                        if not isinstance(error, ClientError) or error.response["Error"]["Code"] != "NoSuchUpload":
                            logger.error("Could not abort multipart ZIP for {} ({})", request.job_id, type(error).__name__)
