from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd
from app.services.document_parser.orchestration.parse_output import ParseOutput
from loguru import logger

from shared.core.exceptions.domain_exceptions import WorkerHandlingException
from shared.services.chunks.dataframe_chunk_converter import dataframe_to_chunks
from shared.services.storage.result_storage import JobResultStorage, ResultStorage, UploadedResultBundle
from shared.services.storage.streaming_archive import StreamedArchive
from shared.services.storage.zip_result_service import ZipResultService


@dataclass(frozen=True)
class ParseArtifact:
    add_dir: str
    dataframe: pd.DataFrame

    @property
    def contents_count(self) -> int:
        return len(self.dataframe)


@dataclass(frozen=True)
class ParseResultPackage:
    artifact: ParseArtifact
    chunks: list[dict[str, Any]]


@dataclass(frozen=True)
class GeneratedResultPackage:
    zip_file_path: str | None
    checksum_value: str
    statistics: dict[str, Any]
    zip_size: int
    streamed: StreamedArchive | None = None

    def upload(self, storage: ResultStorage, *, job_id: str, result_dir: str,
               artifact_refs: set[str], snapshot_id: str | None) -> UploadedResultBundle:
        if self.streamed is not None and isinstance(storage, JobResultStorage):
            return storage.upload(job_id=job_id, result_dir=result_dir, zip_file_path=self.streamed,
                                  artifact_refs=artifact_refs, snapshot_id=snapshot_id)
        if self.zip_file_path is None:
            raise ValueError("Missing local result archive")
        options = {"snapshot_id": snapshot_id} if snapshot_id else {}
        return storage.upload(job_id=job_id, result_dir=result_dir, zip_file_path=self.zip_file_path,
                              artifact_refs=artifact_refs, **options)


def generate_package(
    *, storage: ResultStorage, storage_id: str, snapshot_id: str | None,
    job_id: str, chunks: list[dict[str, Any]], add_dir: str, source_file_name: str,
    data_id: str | None, job_metadata: dict[str, Any], temp_dir: str,
) -> GeneratedResultPackage:
    service = ZipResultService()
    if isinstance(storage, JobResultStorage) and storage.can_stream_archive():
        request, statistics = service.prepare(
            job_id=job_id, chunks=chunks, add_dir=add_dir, source_file_name=source_file_name,
            data_id=data_id, job_metadata=job_metadata, temp_dir=temp_dir,
        )
        identity = f"{job_id}/snapshots/{snapshot_id}" if snapshot_id else storage_id
        archive = storage.stream_archive(request, storage_id=identity)
        return GeneratedResultPackage(None, archive.digest, statistics, archive.size, archive)
    return build_generated_result_package(*service.generate_zip_package(
        job_id=job_id, chunks=chunks, add_dir=add_dir, source_file_name=source_file_name,
        data_id=data_id, job_metadata=job_metadata, temp_dir=temp_dir,
    ))


def build_parse_result_package(
    *,
    job_id: str,
    filename: str,
    parse_output: ParseOutput,
) -> ParseResultPackage:
    artifact = _build_parse_artifact(
        job_id=job_id,
        filename=filename,
        parse_output=parse_output,
    )
    chunks = dataframe_to_chunks(artifact.dataframe)
    return ParseResultPackage(artifact=artifact, chunks=chunks)


def build_generated_result_package(
    zip_file_path: str,
    checksum: dict[str, Any] | str | None,
    statistics: dict[str, Any],
    zip_size: int,
) -> GeneratedResultPackage:
    checksum_value = (
        str(checksum.get("value", ""))
        if isinstance(checksum, dict)
        else str(checksum or "")
    )
    return GeneratedResultPackage(
        zip_file_path=zip_file_path,
        checksum_value=checksum_value,
        statistics=statistics,
        zip_size=zip_size,
    )


def _build_parse_artifact(
    *,
    job_id: str,
    filename: str,
    parse_output: ParseOutput,
) -> ParseArtifact:
    parsed_contents_df = parse_output.parsed_df
    if parsed_contents_df is None:
        raise WorkerHandlingException(
            user_message="We could not extract content from your file",
            internal_message="File parsing failed, no content returned from parser",
        )

    if parsed_contents_df.empty:
        logger.warning(
            f"No content returned from file parsing: job_id={job_id}, filename={filename}"
        )

    return ParseArtifact(add_dir=parse_output.output_dir, dataframe=parsed_contents_df)
