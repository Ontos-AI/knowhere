from __future__ import annotations

import io
import os
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest
from botocore.exceptions import ReadTimeoutError


class Store:
    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.metadata: dict[str, str] = {}
        self.completed = False
        self.aborted = False
        self.fail = False
        self.ranges: list[str] = []
        self.lose_reply = False

    def put_object(self, *, Body: bytes, **kwargs: object) -> None:
        self.parts.append(Body)
        self.completed = True

    def create_multipart_upload(self, *, Metadata: dict[str, str], **kwargs: object) -> dict[str, str]:
        self.metadata = Metadata
        return {"UploadId": "upload"}

    def upload_part(self, *, Body: bytes, PartNumber: int, **kwargs: object) -> dict[str, str]:
        assert PartNumber == len(self.parts) + 1
        if self.fail:
            raise RuntimeError("part failed")
        self.parts.append(Body)
        return {"ETag": str(PartNumber)}

    def complete_multipart_upload(self, *, MultipartUpload: dict, **kwargs: object) -> None:
        assert MultipartUpload["Parts"] == [
            {"PartNumber": i, "ETag": str(i)} for i in range(1, len(self.parts) + 1)
        ]
        self.completed = True
        if self.lose_reply:
            raise ReadTimeoutError(endpoint_url="https://example.invalid")

    def head_object(self, **kwargs: object) -> dict:
        return {"Metadata": self.metadata, "ContentLength": sum(map(len, self.parts)), "ETag": "version"}

    def get_object(self, *, Range: str, IfMatch: str, **kwargs: object) -> dict:
        assert IfMatch == "version"
        self.ranges.append(Range)
        first, last = map(int, Range.removeprefix("bytes=").split("-"))
        data = b"".join(self.parts)

        class InterruptedBody(io.BytesIO):
            def read(self, *args: object) -> bytes:
                raise ReadTimeoutError(endpoint_url="https://example.invalid")

        stream = InterruptedBody if len(self.ranges) == 2 else io.BytesIO
        return {
            "ContentRange": f"bytes {first}-{last}/{len(data)}",
            "Body": stream(data[first:last+1]),
        }

    def abort_multipart_upload(self, **kwargs: object) -> None:
        self.aborted = True


@pytest.mark.parametrize("snapshot_id", [None, "snapshot_test"])
@pytest.mark.parametrize("use_s3", [True, False])
def test_package_uses_storage_backend_for_archive_delivery(
    tmp_path: Path, snapshot_id: str | None, use_s3: bool,
) -> None:
    from unittest.mock import Mock

    from app.services.document_ingestion.parse_result_package import generate_package
    from shared.services.storage.adapters.filesystem_adapter import FileSystemStorageAdapter
    from shared.services.storage.adapters.s3_adapter import S3StorageAdapter
    from shared.services.storage.result_storage import JobResultStorage

    client = Mock()
    storage = JobResultStorage(
        storage_adapter=(
            S3StorageAdapter(client, "results") if use_s3
            else FileSystemStorageAdapter(str(tmp_path / "storage"), "results")
        ),
        results_bucket="results",
    )
    output = tmp_path / "output"
    output.mkdir()
    package = generate_package(
        storage=storage, storage_id="attempt", snapshot_id=snapshot_id, job_id="job_test",
        chunks=[], add_dir=str(output), source_file_name="sample.pdf", data_id=None,
        job_metadata={"ingestion_mode": "progressive" if snapshot_id else "full"},
        temp_dir=str(tmp_path),
    )
    if use_s3:
        assert package.streamed is not None and package.zip_file_path is None
        assert not list(tmp_path.rglob("*.zip"))
        client.put_object.assert_called_once()
        identity = f"job_test/snapshots/{snapshot_id}" if snapshot_id else "attempt"
        assert client.put_object.call_args.kwargs["Key"] == storage.build_zip_key(job_id=identity)
        archive = client.put_object.call_args.kwargs["Body"]
    else:
        assert package.streamed is None and package.zip_file_path is not None
        archive = Path(package.zip_file_path).read_bytes()
    assert package.zip_size == len(archive)
    assert package.checksum_value == sha256(archive).hexdigest()
    with ZipFile(io.BytesIO(archive)) as result:
        assert {"chunks.json", "manifest.json"} <= set(result.namelist())


@pytest.mark.parametrize("large", [False, True])
def test_stream_preserves_archive_and_progressive_files(tmp_path: Path, large: bool) -> None:
    from shared.services.storage.streaming_archive import upload_archive
    from shared.services.storage.zip_package_writer import ZipPackageWriteRequest, ZipPackageWriter

    source = os.urandom(9 * 1024**2 if large else 256)
    (tmp_path / "source.pdf").write_bytes(source)
    (tmp_path / "full.md").write_text("text")
    request = ZipPackageWriteRequest(
        "test", str(tmp_path), [{"text": "λ"}], (), (), (), {"sections": []},
        {"id": 1}, str(tmp_path), include_source_pdf=True,
    )
    store = Store()
    store.lose_reply = large
    artifact = upload_archive(request, store, "test", "key")
    assert store.completed and not store.aborted
    assert len(store.parts) == (2 if large else 1)
    if large:
        assert len(store.ranges) == 3 and store.ranges[1] == store.ranges[2]
    assert not list(tmp_path.glob("*.zip"))
    data = b"".join(store.parts)
    assert artifact.size == len(data)
    assert artifact.digest == sha256(data).hexdigest()
    with ZipFile(io.BytesIO(data)) as actual, ZipFile(ZipPackageWriter().write(request).zip_file_path) as expected:
        assert actual.namelist() == expected.namelist()
        for name in actual.namelist():
            assert actual.read(name) == expected.read(name) == (tmp_path / name).read_bytes()


def test_failed_part_aborts_without_publication(tmp_path: Path) -> None:
    from shared.services.storage.streaming_archive import upload_archive
    from shared.services.storage.zip_package_writer import ZipPackageWriteRequest

    store = Store()
    store.fail = True
    (tmp_path / "source.pdf").write_bytes(os.urandom(9 * 1024**2))
    request = ZipPackageWriteRequest("test", str(tmp_path), [], (), (), (), {}, {}, None, include_source_pdf=True)
    with pytest.raises(RuntimeError, match="part failed"):
        upload_archive(request, store, "test", "key")
    assert store.aborted and not store.completed


def test_lost_lease_stops_before_next_part(tmp_path: Path) -> None:
    from gevent.event import Event
    from shared.services.jobs.parse_checkpoint import lost_parse_ownership
    from shared.services.jobs.parsing_error import ParsingOwnerError
    from shared.services.storage.streaming_archive import upload_archive
    from shared.services.storage.zip_package_writer import ZipPackageWriteRequest

    lease = Event()

    class InterruptedStore(Store):
        def upload_part(self, **kwargs: object) -> dict[str, str]:
            lease.set()
            return super().upload_part(**kwargs)

    store = InterruptedStore()
    (tmp_path / "source.pdf").write_bytes(os.urandom(9 * 1024**2))
    request = ZipPackageWriteRequest("test", str(tmp_path), [], (), (), (), {}, {}, None, include_source_pdf=True)
    previous = lost_parse_ownership.set(lease)
    try:
        with pytest.raises(ParsingOwnerError):
            upload_archive(request, store, "test", "key")
        assert len(store.parts) == 1
        assert store.aborted and not store.completed
    finally:
        lost_parse_ownership.reset(previous)
