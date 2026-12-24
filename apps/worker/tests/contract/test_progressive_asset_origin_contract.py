"""Progressive publication serves immutable assets and transfers only resume inputs."""

from __future__ import annotations

import hashlib
import asyncio
import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("S3_BUCKET_NAME", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")


class MemoryObjects:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.uploaded: list[str] = []

    def upload_file(
        self, local_path: str, key: str, bucket: str | None = None
    ) -> dict[str, str]:
        self.objects[key] = Path(local_path).read_bytes()
        self.uploaded.append(key)
        return {"key": key}

    def download_file(
        self, key: str, local_path: str, bucket: str | None = None
    ) -> str:
        Path(local_path).write_bytes(self.objects[key])
        return local_path

    def generate_presigned_url(self, key: str, **kwargs: object) -> str:
        assert key in self.objects
        return f"https://storage.invalid/{key}"


def test_baseline_images_are_put_once_and_result_writer_selects_serving_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.document_ingestion import success_finalization as finalization
    from app.services.document_ingestion.parse_result_package import (
        GeneratedResultPackage,
        ParseArtifact,
        ParseResultPackage,
    )
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.services.jobs.lifecycle.result_writer import SyncJobResultWriter
    from shared.services.storage.result_storage import JobResultStorage

    root: Path = tmp_path / "document"
    files: dict[str, bytes] = {
        "page_citation_assets/page-1.jpg": b"baseline image",
        "source.pdf": b"%PDF-original",
        "phase_b/blackboard.json": b"{}",
        "phase_b/page_full_text_cache.json": b'{"1":"text"}',
    }
    for relative, content in files.items():
        path: Path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    archive: Path = tmp_path / "baseline.zip"
    with ZipFile(archive, "w") as package:
        for name in ("manifest.json", "chunks.json", "doc_nav.json"):
            package.writestr(name, "{}")
        for relative, content in files.items():
            if not relative.startswith("phase_b/"):
                package.writestr(relative, content)
    metadata: dict[str, object] = {
        "parse_track": "page_memory",
        "ingestion_mode": "progressive",
        "is_scanned": False,
    }

    def persist(**kwargs: object) -> None:
        metadata.update(kwargs["metadata_updates"])

    monkeypatch.setattr(finalization, "persist_job_metadata_updates", persist)
    objects: MemoryObjects = MemoryObjects()
    storage: JobResultStorage = JobResultStorage(
        results_bucket="test", storage_adapter=objects
    )
    chunks: list[dict[str, object]] = [
        {
            "chunk_id": "page",
            "type": "page",
            "content": "text",
            "metadata": {
                "page_nums": [1],
                "page_assets": [{"artifact_ref": "page_citation_assets/page-1.jpg"}],
            },
        }
    ]
    finalization._upload_result_package(
        result_package=ParseResultPackage(
            ParseArtifact(str(root), pd.DataFrame()), chunks
        ),
        generated_package=GeneratedResultPackage(
            str(archive), "a" * 64, {}, archive.stat().st_size
        ),
        job_id="job",
        result_storage_factory=lambda: storage,
        job_context=SimpleNamespace(job_metadata=metadata),
    )
    image_puts: list[str] = [
        key for key in objects.uploaded if key.endswith("page-1.jpg")
    ]
    assert len(image_puts) == 1, image_puts
    serving_prefix: str = str(metadata["result_serving_raw_prefix"])
    assert "/snapshots/" in serving_prefix
    assert metadata["result_raw_prefix"] == "results/job/"
    assert metadata["page_memory_working_raw_prefix"] == "results/job/"
    assert {
        key
        for key in objects.uploaded
        if key.startswith("results/job/") and "/snapshots/" not in key
    } == {
        f"results/job/{relative}"
        for relative in files
        if not relative.startswith("page_citation_assets/")
    }
    assert (
        objects.objects[f"{serving_prefix}page_citation_assets/page-1.jpg"]
        == files["page_citation_assets/page-1.jpg"]
    )
    engine = create_engine("sqlite://")
    Job.__table__.create(engine)
    JobResult.__table__.create(engine)
    with Session(engine) as database:
        database.add(
            Job(
                job_id="job",
                user_id="owner",
                job_type="document_ingestion",
                source_type="direct_upload",
                job_metadata=metadata,
            )
        )
        database.flush()
        result = SyncJobResultWriter().upsert_job_result(database, "job", "url")
        assert result.document_metadata["result_raw_prefix"] == serving_prefix
    from shared.services.retrieval.hydration import assets, evidence_compose
    from shared.services.retrieval.agent_tools.tools.read import _page_image_urls

    monkeypatch.setattr(assets, "get_result_storage", lambda: storage)
    monkeypatch.setattr(evidence_compose, "get_result_storage", lambda: storage)
    row: dict[str, object] = {
        "job_id": "job",
        "chunk_type": "page",
        "result_raw_prefix": serving_prefix,
        "chunk_metadata": {
            "enrichment_state": "text",
            "page_nums": [1],
            "page_assets": [
                {"page_num": 1, "artifact_ref": "page_citation_assets/page-1.jpg"}
            ],
        },
    }
    hydrated_assets = asyncio.run(
        assets._enrich_page_assets(row=row, log_context="contract")
    )
    assets._attach_enriched_page_assets(row=row, page_assets=hydrated_assets)
    assert str(_page_image_urls(row)[1]).endswith(
        f"{serving_prefix}page_citation_assets/page-1.jpg"
    )
    image = evidence_compose._try_read_image_artifact(
        row, "page_citation_assets/page-1.jpg", media_type="image/jpeg"
    )
    assert image is not None
    assert base64.b64decode(image["data"]) == b"baseline image"


def test_snapshot_bootstrap_objects_match_archive_bytes_without_internal_inputs(
    tmp_path: Path,
) -> None:
    from shared.services.storage.result_storage import JobResultStorage

    root: Path = tmp_path / "document"
    (root / "images").mkdir(parents=True)
    (root / "images/page.jpg").write_bytes(b"image")
    (root / "source.pdf").write_bytes(b"%PDF-source")
    (root / "phase_b").mkdir()
    (root / "phase_b/blackboard.json").write_text("private")
    archive: Path = tmp_path / "snapshot.zip"
    archive_objects: dict[str, bytes] = {
        "manifest.json": b'{"version":"2.0"}',
        "chunks.json": b'{"chunks":[]}',
        "doc_nav.json": b'{"sections":[]}',
        "source.pdf": b"%PDF-source",
        "images/page.jpg": b"image",
    }
    with ZipFile(archive, "w") as package:
        for relative, content in archive_objects.items():
            package.writestr(relative, content)
    objects: MemoryObjects = MemoryObjects()
    storage: JobResultStorage = JobResultStorage(
        results_bucket="test", storage_adapter=objects
    )
    bundle = storage.upload(
        job_id="job",
        snapshot_id="baseline",
        result_dir=str(root),
        zip_file_path=str(archive),
        artifact_refs={"images/page.jpg", "phase_b/blackboard.json"},
    )
    for relative, content in archive_objects.items():
        assert objects.objects.get(f"{bundle.raw_prefix}{relative}") == content
    inventory = json.loads(objects.objects[f"{bundle.raw_prefix}snapshot-objects.json"])
    assert {entry["path"] for entry in inventory["objects"]} == set(archive_objects)
    for entry in inventory["objects"]:
        content: bytes = archive_objects[entry["path"]]
        assert entry["size_bytes"] == len(content)
        assert entry["checksum_sha256"] == hashlib.sha256(content).hexdigest()
        assert entry["kind"] == (
            "image" if entry["path"].startswith("images/") else "essential"
        )
    with ZipFile(archive, "w") as package:
        for relative, content in archive_objects.items():
            package.writestr(relative, content)
    repeated = storage.upload(
        job_id="job",
        snapshot_id="final",
        result_dir=str(root),
        zip_file_path=str(archive),
    )
    repeated_inventory = json.loads(
        objects.objects[f"{repeated.raw_prefix}snapshot-objects.json"]
    )
    assert {entry["path"] for entry in repeated_inventory["objects"]} == set(
        archive_objects
    )
    assert objects.uploaded.count(f"{repeated.raw_prefix}snapshot-objects.json") == 1


@pytest.mark.parametrize("has_immutable_origin", [True, False])
def test_another_worker_packages_inherited_baseline_assets_with_published_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_immutable_origin: bool
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from app.services.document_ingestion import scope_refinement as refinement
    from shared.services.storage.result_storage import JobResultStorage

    objects: MemoryObjects = MemoryObjects()
    baseline_prefix: str = (
        "results/job/snapshots/baseline/" if has_immutable_origin else "results/job/"
    )
    objects.objects = {
        f"{baseline_prefix}page_citation_assets/page-1.jpg": b"baseline image",
        f"{baseline_prefix}source.pdf": b"%PDF-original",
        "results/job/images/claim-new-figure.jpg": b"fine image",
    }
    target = SimpleNamespace(
        source_file_name="document.pdf",
        job_id="job",
        document_id="document",
        raw_prefix="results/job/",
        serving_raw_prefix=baseline_prefix,
        job_metadata={
            "ingestion_mode": "progressive",
            "parse_track": "page_memory",
            **(
                {
                    "page_memory_baseline_artifact_refs": [
                        "page_citation_assets/page-1.jpg",
                        "source.pdf",
                    ]
                }
                if has_immutable_origin
                else {}
            ),
        },
    )
    monkeypatch.setattr(refinement, "enrich_doc_nav_summaries", lambda *args, **kwargs: {})
    published_chunks: list[dict[str, object]] = [
        {
            "chunk_id": "page",
            "type": "page",
            "content": "text",
            "path": "document.pdf/Root",
            "metadata": {
                "page_nums": [1],
                "page_assets": [{"artifact_ref": "page_citation_assets/page-1.jpg"}],
            },
        },
        {
            "chunk_id": "image",
            "type": "image",
            "content": "figure",
            "path": "images/claim-new-figure.jpg",
            "metadata": {"file_path": "images/claim-new-figure.jpg"},
        },
    ]
    monkeypatch.setattr(
        refinement, "load_published_package_chunks", lambda **kwargs: published_chunks
    )
    snapshot, _size = refinement.regenerate_and_upload_full_package(
        job_result_id="result",
        target=target,
        storage=JobResultStorage(results_bucket="test", storage_adapter=objects),
        workspace_dir=str(tmp_path),
        snapshot_id="final",
        package_refs=service._page_package_refs(target),
    )
    assert snapshot is not None
    final_prefix: str = "results/job/snapshots/final/"
    assert (
        objects.objects[f"{final_prefix}page_citation_assets/page-1.jpg"]
        == b"baseline image"
    )
    assert (
        objects.objects[f"{final_prefix}images/claim-new-figure.jpg"] == b"fine image"
    )
    assert (
        objects.objects[f"{baseline_prefix}page_citation_assets/page-1.jpg"]
        == b"baseline image"
    )
    if has_immutable_origin:
        assert "results/job/page_citation_assets/page-1.jpg" not in objects.objects
        del objects.objects[f"{baseline_prefix}page_citation_assets/page-1.jpg"]
        objects.objects["results/job/page_citation_assets/page-1.jpg"] = (
            b"wrong working revision"
        )
        from shared.core.exceptions.domain_exceptions import StorageServiceException

        with pytest.raises(StorageServiceException):
            refinement.regenerate_and_upload_full_package(
                job_result_id="result",
                target=target,
                storage=JobResultStorage(
                    results_bucket="test", storage_adapter=objects
                ),
                workspace_dir=str(tmp_path / "another-worker"),
                package_refs=service._page_package_refs(target),
                snapshot_id="final-retry",
            )
        assert not any("final-retry" in key for key in objects.uploaded)


@pytest.mark.parametrize(
    ("image_name", "original_name_bytes"),
    [
        pytest.param("figure.png", 10, id="short-name"),
        pytest.param(
            "image-[23] ab" + "\u6587" * 67 + ".png", 218, id="268-byte-target"
        ),
        pytest.param(
            "image-[23] " + "\u6587" * 65 + ".png", 210, id="260-byte-target"
        ),
    ],
)
def test_partial_fine_assets_are_readable_without_mutating_baseline_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_name: str,
    original_name_bytes: int,
) -> None:
    from app.services.document_parser.support.filename_limits import (
        MAX_INTERNAL_FILENAME_BYTES,
    )
    from app.services.page_memory import scope_enrichment_service as service
    from shared.services.retrieval.hydration import assets, evidence_compose, table_grid
    from shared.services.storage.result_storage import JobResultStorage

    root: Path = tmp_path / "document"
    (root / "images").mkdir(parents=True)
    (root / "tables").mkdir()
    image_reference: str = f"images/{image_name}"
    image_token: str = f"[{image_reference}]"
    table_reference: str = "tables/table.html"
    claim_generation: str = "a7a98975-dff6-479d-aeb3-fd85858c0341"
    assert len(image_name.encode("utf-8")) == original_name_bytes
    (root / image_reference).write_bytes(b"fine image")
    (root / table_reference).write_text(
        f'<table><tr><td>Fine<img src="../{image_reference}"></td></tr></table>',
        encoding="utf-8",
    )
    chunks: list[dict[str, object]] = [
        {
            "chunk_id": "figure",
            "type": "image",
            "metadata": {"file_path": image_reference},
        },
        {
            "chunk_id": "table",
            "type": "table",
            "content": f"Before {image_token} after",
            "metadata": {
                "file_path": table_reference,
                "connect_to": [
                    {
                        "ref": image_token,
                        "position": {"start": 7, "end": 7 + len(image_token)},
                    }
                ],
            },
        },
    ]
    output = service.freeze_scope_artifacts(
        output=service.ScopeRefinementOutput(
            scope_id="scope",
            dataframe=pd.DataFrame(),
            chunks=chunks,
            section_summaries={},
            artifact_refs={image_reference, table_reference},
        ),
        workspace_dir=str(tmp_path),
        claim_generation=claim_generation,
        raw_prefix="results/job/",
        serving_raw_prefix="results/job/snapshots/baseline/",
    )
    image_chunk, table_chunk = output.chunks
    published_image: str = image_chunk["metadata"]["file_path"]
    published_name: str = Path(published_image).name
    reference_hash: str = hashlib.sha256(image_reference.encode("utf-8")).hexdigest()[:12]
    assert published_name.startswith(f"{claim_generation}-{reference_hash}-")
    assert Path(published_name).suffix == ".png"
    assert len(published_name.encode("utf-8")) <= MAX_INTERNAL_FILENAME_BYTES
    assert published_image in output.artifact_refs
    connection = table_chunk["metadata"]["connect_to"][0]
    position = connection["position"]
    assert (
        table_chunk["content"][position["start"] : position["end"]]
        == connection["ref"]
        == f"[{published_image}]"
    )
    baseline_prefix: str = "results/job/snapshots/baseline/"
    objects: MemoryObjects = MemoryObjects()
    objects.objects = {
        f"{baseline_prefix}page_citation_assets/page-1.jpg": b"baseline image",
        f"{baseline_prefix}chunks.json": b"immutable baseline",
    }
    baseline_objects: dict[str, bytes] = dict(objects.objects)
    storage: JobResultStorage = JobResultStorage(
        results_bucket="test", storage_adapter=objects
    )
    service.upload_scope_artifacts(
        storage=storage,
        job_id="job",
        raw_prefix="results/job/",
        workspace_dir=str(tmp_path),
        artifact_refs=output.artifact_refs,
    )
    monkeypatch.setattr(assets, "get_result_storage", lambda: storage)
    monkeypatch.setattr(evidence_compose, "get_result_storage", lambda: storage)
    monkeypatch.setattr(table_grid, "get_result_storage", lambda: storage)
    image_row: dict[str, object] = {
        "job_id": "job",
        "chunk_type": "image",
        "result_raw_prefix": baseline_prefix,
        "file_path": image_chunk["metadata"]["file_path"],
        "chunk_metadata": image_chunk["metadata"],
    }
    image = evidence_compose._try_read_image_artifact(
        image_row, str(image_row["file_path"]), media_type="image/png"
    )
    assert image is not None
    assert base64.b64decode(image["data"]) == b"fine image"
    assert asyncio.run(
        assets._generate_retrieval_asset_url(row=image_row, log_context="contract")
    )
    published_table: str = table_grid.load_table_html(
        {
            "job_id": "job",
            "chunk_type": "table",
            "result_raw_prefix": baseline_prefix,
            "file_path": table_chunk["metadata"]["file_path"],
            "chunk_metadata": table_chunk["metadata"],
        }
    )
    assert "Fine" in published_table
    assert f"../{published_image}" in published_table
    page_row: dict[str, object] = {
        "job_id": "job",
        "chunk_type": "page",
        "result_raw_prefix": baseline_prefix,
        "chunk_metadata": {
            "page_nums": [1],
            "page_assets": [
                {"page_num": 1, "artifact_ref": "page_citation_assets/page-1.jpg"}
            ],
        },
    }
    assert asyncio.run(
        assets._enrich_page_assets(row=page_row, log_context="contract")
    )[0]["asset_url"].endswith(f"{baseline_prefix}page_citation_assets/page-1.jpg")
    assert {
        key: value
        for key, value in objects.objects.items()
        if key.startswith(baseline_prefix)
    } == baseline_objects
    final_prefix: str = "results/job/snapshots/final/"
    objects.objects[f"{final_prefix}{image_row['file_path']}"] = b"final image"
    image_row["result_raw_prefix"] = final_prefix
    final_image = evidence_compose._try_read_image_artifact(
        image_row, str(image_row["file_path"]), media_type="image/png"
    )
    assert final_image is not None
    assert base64.b64decode(final_image["data"]) == b"final image"


@pytest.mark.parametrize(
    "origin", ["results/another-job/", "results/job/../another-job/", "results/job"]
)
def test_partial_asset_origin_cannot_read_another_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    from shared.services.retrieval.hydration import evidence_compose
    from shared.services.storage.result_storage import JobResultStorage

    objects: MemoryObjects = MemoryObjects()
    objects.objects[f"{origin}images/figure.jpg"] = b"unrelated bytes"
    storage: JobResultStorage = JobResultStorage(
        results_bucket="test", storage_adapter=objects
    )
    monkeypatch.setattr(evidence_compose, "get_result_storage", lambda: storage)
    image = evidence_compose._try_read_image_artifact(
        {
            "job_id": "job",
            "result_raw_prefix": "results/job/snapshots/baseline/",
            "chunk_metadata": {"artifact_origins": {"images/figure.jpg": origin}},
        },
        "images/figure.jpg",
        media_type="image/jpeg",
    )
    assert image is None


def test_final_commit_moves_serving_origin_and_retains_baseline_identity() -> None:
    from shared.models.database.job_result import JobResult
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.services.jobs.progressive_completion import commit_final_completion

    baseline = StoredSnapshot(
        snapshot_id="baseline",
        stage="baseline",
        job_id="job",
        job_result_id="result",
        document_id="document",
        checksum="a" * 64,
        archive_key="results/job/snapshots/baseline.zip",
    )
    final = StoredSnapshot(
        snapshot_id="final",
        stage="final",
        job_id="job",
        job_result_id="result",
        document_id="document",
        checksum="b" * 64,
        archive_key="results/job/snapshots/final.zip",
    )
    result = JobResult(
        id="result",
        job_id="job",
        document_id="document",
        delivery_mode="url",
        document_metadata={
            "result_raw_prefix": "results/job/snapshots/baseline/",
            "progressive": {
                "snapshots": [baseline.model_dump()],
                "current_snapshot_id": "baseline",
            },
        },
    )
    engine = create_engine("sqlite://")
    with Session(engine) as database:
        commit_final_completion(
            database,
            job_id="job",
            job_result=result,
            snapshot=final,
            outbox=SimpleNamespace(create_event=lambda *args, **kwargs: None),
        )
    assert (
        result.document_metadata["result_raw_prefix"] == "results/job/snapshots/final/"
    )
    assert (
        result.document_metadata["progressive"]["snapshots"][0]["archive_key"]
        == baseline.archive_key
    )
