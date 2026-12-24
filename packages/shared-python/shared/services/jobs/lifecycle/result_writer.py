from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from shared.models.database.job import Job
from shared.models.database.job_result import JobChunk, JobResult
from shared.utils.json_utils import remove_nul_characters


_TRANSIENT_PAGE_EMBEDDINGS: frozenset[str] = frozenset(
    {"_page_embedding", "_page_embeddings"}
)


class SyncJobResultWriter:
    """Persist terminal Job Result artifacts inside an existing transaction."""

    def upsert_job_result(
        self,
        db: Session,
        job_id: str,
        delivery_mode: str,
        *,
        inline_payload: dict[str, Any] | None = None,
        result_s3_key: str | None = None,
        result_size: int | None = None,
    ) -> JobResult:
        result = db.execute(select(JobResult).where(JobResult.job_id == job_id))
        existing = result.scalar_one_or_none()

        job = db.execute(select(Job).where(Job.job_id == job_id)).scalar_one_or_none()
        metadata = job.job_metadata or {} if job is not None else {}
        if metadata.get("corpus_target") == "DEMO":
            doc_metadata = {
                key: metadata[key]
                for key in (
                    "source_size_bytes",
                    "demo_asset_manifest",
                    "result_raw_prefix",
                    "parsing_execution_id",
                    "parse_track",
                    "ingestion_mode",
                    "enrichment_status",
                    "is_scanned",
                )
                if key in metadata
            }
        else:
            doc_metadata = {
                key: metadata[key]
                for key in (
                    "result_raw_prefix",
                    "parsing_execution_id",
                    "parse_track",
                    "ingestion_mode",
                    "enrichment_status",
                    "is_scanned",
                )
                if key in metadata
            }
        serving_raw_prefix: object = metadata.get("result_serving_raw_prefix")
        if isinstance(serving_raw_prefix, str) and serving_raw_prefix:
            doc_metadata["result_raw_prefix"] = serving_raw_prefix

        if existing:
            existing.delivery_mode = delivery_mode
            existing.inline_payload = inline_payload
            existing.result_s3_key = result_s3_key
            existing.result_size = result_size
            existing.document_metadata = {
                **dict(existing.document_metadata or {}),
                **doc_metadata,
            }
            db.flush()
            return existing

        job_result = JobResult(
            job_id=job_id,
            delivery_mode=delivery_mode,
            document_metadata=doc_metadata,
            inline_payload=inline_payload,
            result_s3_key=result_s3_key,
            result_size=result_size,
        )
        db.add(job_result)
        db.flush()
        return job_result

    def replace_chunks(
        self,
        db: Session,
        job_result_id: str,
        chunks: list[dict[str, Any]],
    ) -> None:
        db.execute(delete(JobChunk).where(JobChunk.job_result_id == job_result_id))

        if not chunks:
            db.flush()
            return

        chunk_rows: list[dict[str, Any]] = []
        for index, chunk in enumerate(chunks):
            safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
            chunk_identifier = safe_chunk.get("chunk_id") or str(uuid4())
            raw_metadata = safe_chunk.get("metadata")
            metadata = (
                {
                    key: value
                    for key, value in raw_metadata.items()
                    if key not in _TRANSIENT_PAGE_EMBEDDINGS
                }
                if isinstance(raw_metadata, dict)
                and not _TRANSIENT_PAGE_EMBEDDINGS.isdisjoint(raw_metadata)
                else raw_metadata
            )
            chunk_text = safe_chunk.get("text") or safe_chunk.get("content")
            chunk_path = (
                metadata.get("path")
                if isinstance(metadata, dict) and metadata.get("path")
                else safe_chunk.get("path")
            )
            chunk_rows.append(
                {
                    "id": str(uuid4()),
                    "job_result_id": job_result_id,
                    "chunk_id": str(chunk_identifier),
                    "chunk_type": str(safe_chunk.get("type", "paragraph")),
                    "text": str(chunk_text) if chunk_text is not None else None,
                    "path": str(chunk_path) if chunk_path is not None else None,
                    "chunk_metadata": metadata,
                    "sort_order": safe_chunk.get("order", index),
                }
            )
        db.execute(insert(JobChunk), chunk_rows)
        db.flush()
