"""Exercise the worker's result path against disposable LocalStack storage.

Run inside an isolated progressive-e2e worker with the worker and shared packages
on PYTHONPATH. The input is a deterministic incompressible binary fixture. This
measures scheduling gaps and archive integrity, not PDF parsing or lease renewal.
"""

# ruff: noqa: E402
from gevent import monkey

monkey.patch_all()

import argparse
import json
import time
from hashlib import sha256, shake_256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import boto3
import gevent
from botocore.config import Config
from app.core.event_loop_monitor import EventLoopMonitor
from app.services.document_ingestion.parse_result_package import generate_package
from shared.services.storage.adapters.s3_adapter import S3StorageAdapter
from shared.services.storage.result_storage import JobResultStorage

_BLOCK = 1024 * 1024


def run_replay(size_mib: int) -> None:
    # No externally supplied URL, input file or authentication material.
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        endpoint_url="http://storage:4566",
        # LocalStack 3.8 rejects SDK-added CRC32 on parts when initiation
        # omitted an algorithm. The replay compares the downloaded SHA-256.
        config=Config(request_checksum_calculation="when_required"),
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    bucket: str = f"knowhere-replay-{uuid4().hex}"
    storage = JobResultStorage(
        storage_adapter=S3StorageAdapter(client, bucket), results_bucket=bucket
    )
    client.create_bucket(Bucket=bucket)
    EventLoopMonitor.install()
    try:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "output"
            root.mkdir()
            with (root / "source.pdf").open("wb") as output:
                block = shake_256(b"Knowhere archive replay").digest(_BLOCK)
                for _ in range(size_mib):
                    output.write(block)
            gaps: list[float] = []
            active_parts = 0
            peak_parts = 0

            def start_part(**kwargs: object) -> None:
                nonlocal active_parts, peak_parts
                active_parts += 1
                peak_parts = max(peak_parts, active_parts)

            def end_part(**kwargs: object) -> None:
                nonlocal active_parts
                active_parts -= 1

            def observe() -> None:
                last = time.monotonic()
                while True:
                    gevent.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now

            probe = gevent.spawn(observe)
            gevent.sleep(0.02)
            try:
                package = generate_package(
                    storage=storage,
                    storage_id="job_test",
                    snapshot_id="snapshot_test",
                    job_id="job_test",
                    chunks=[],
                    add_dir=str(root),
                    source_file_name="sample.pdf",
                    data_id=None,
                    job_metadata={
                        "ingestion_mode": "progressive",
                        "parse_track": "page_memory",
                    },
                    temp_dir=directory,
                )
                gevent.sleep(0.02)
                archive_gap = max(gaps)
                if package.streamed is None or list(Path(directory).rglob("*.zip")):
                    raise RuntimeError("Expected a streamed archive")
                # Only source.pdf exceeds the multipart threshold in this fixture.
                client.meta.events.register("before-call.s3.UploadPart", start_part)
                client.meta.events.register("after-call.s3.UploadPart", end_part)
                bundle = package.upload(
                    storage,
                    job_id="job_test",
                    result_dir=str(root),
                    artifact_refs={"source.pdf"},
                    snapshot_id="snapshot_test",
                )
                gevent.sleep(0.02)
            finally:
                probe.kill()
            digest = sha256()
            downloaded = 0
            for offset in range(0, package.zip_size, 8 * _BLOCK):
                end = min(offset + 8 * _BLOCK, package.zip_size) - 1
                response = client.get_object(
                    Bucket=bucket, Key=bundle.zip_key, Range=f"bytes={offset}-{end}"
                )
                for chunk in response["Body"].iter_chunks(_BLOCK):
                    downloaded += len(chunk)
                    digest.update(chunk)
            inventory = json.loads(
                client.get_object(
                    Bucket=bucket, Key=bundle.raw_prefix + "snapshot-objects.json"
                )["Body"].read()
            )
            if downloaded != package.zip_size or not (
                inventory["archive_checksum_sha256"]
                == package.checksum_value
                == digest.hexdigest()
            ):
                raise RuntimeError("Downloaded ZIP size or digest mismatch")
            if not {"source.pdf", "chunks.json", "manifest.json", "doc_nav.json"} <= {
                item["path"] for item in inventory["objects"]
            }:
                raise RuntimeError("Incomplete snapshot inventory")
            print(
                json.dumps(
                    {
                        "stream": package.streamed is not None,
                        "bytes": downloaded,
                        "archive_gap_s": archive_gap,
                        "max_gap_s": max(gaps),
                        "peak_attachment_parts": peak_parts,
                        "digest_verified": True,
                    }
                ),
                flush=True,
            )
            if max(gaps) >= 2:
                raise RuntimeError("Exceeded the two-second scheduling limit")
            if peak_parts != 1:
                raise RuntimeError("Expected one in-flight part per attachment")
    finally:
        EventLoopMonitor.stop()
        for upload in client.list_multipart_uploads(Bucket=bucket).get("Uploads", []):
            client.abort_multipart_upload(
                Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"]
            )
        for item in client.list_objects_v2(Bucket=bucket).get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])
        client.delete_bucket(Bucket=bucket)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--size-mib", type=int, default=96, choices=(96, 1612))
    run_replay(parser.parse_args().size_mib)
