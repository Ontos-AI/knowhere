"""Authorized reads of the published directory without loading document bodies."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, noload

from shared.models.database.document import Document
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.core.exceptions.domain_exceptions import ConflictException, ValidationException
from shared.models.schemas.document_directory import (
    DocumentDirectoryLocateResponse,
    DocumentDirectoryResponse,
)
from shared.services.jobs.lifecycle.directory_ready import capture_initial_directory
from shared.services.jobs.lifecycle.directory_titles import (
    directory_locate_running,
    read_directory_title_records,
    release_directory_locate_claim,
    take_directory_locate_claim,
)
from shared.services.jobs.lifecycle.scope_enrichments import (
    WHOLE_FILE_FINAL_PARSE_TRACKS,
    enqueue_directory_locate,
)
from shared.services.jobs.progressive_ingestion import read_progressive_state
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.utils.utc_now import utc_now_naive


class DocumentDirectoryService:
    async def get_structure(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str | None = None,
        namespace: str | None = None,
    ) -> DocumentDirectoryResponse | None:
        # A single statement observes identity and outline in one committed view.
        # Deliberately select scalar metadata, avoiding JobResult's body relations.
        statement = (
            select(
                Document.document_id,
                Document.namespace,
                JobResult.id,
                JobResult.job_id,
                func.coalesce(
                    JobResult.document_metadata["latest_directory"],
                    JobResult.document_metadata["initial_directory"],
                ),
            )
            .join(JobResult, JobResult.id == Document.current_job_result_id)
            .join(Job, Job.job_id == JobResult.job_id)
            .where(
                Document.document_id == document_id,
                Document.user_id == user_id,
                Document.status == "active",
                JobResult.document_id == Document.document_id,
                Job.user_id == user_id,
            )
        )
        if job_result_id is not None:
            statement = statement.where(JobResult.id == job_result_id)
        if namespace is not None:
            statement = statement.where(Document.namespace == namespace)
        row = (await db.execute(statement)).one_or_none()
        if row is None:
            return None
        current_document_id, current_namespace, revision_id, job_id, raw_directory = row
        if raw_directory is None:
            directory: DocumentDirectoryResponse | None = await db.run_sync(
                self._freeze_historical_structure,
                user_id=user_id,
                document_id=current_document_id,
                job_result_id=revision_id,
                namespace=current_namespace,
            )
            await db.commit()
            return directory
        directory = DocumentDirectoryResponse.model_validate(raw_directory)
        if (
            directory.document_id != current_document_id
            or directory.namespace != current_namespace
            or directory.job_result_id != revision_id
            or directory.job_id != job_id
        ):
            return None
        return directory

    def _freeze_historical_structure(
        self,
        db: Session,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str,
        namespace: str,
    ) -> DocumentDirectoryResponse | None:
        # Match publication's lock order. A legacy outline is captured once;
        # concurrent Fine or a repeated Refresh cannot change its version later.
        document: Document | None = db.scalar(
            select(Document)
            .where(
                Document.document_id == document_id,
                Document.user_id == user_id,
                Document.status == "active",
                Document.namespace == namespace,
                Document.current_job_result_id == job_result_id,
            )
            .with_for_update()
        )
        if document is None:
            return None
        result: JobResult | None = db.scalar(
            select(JobResult)
            .options(noload("*"))
            .where(
                JobResult.id == job_result_id,
                JobResult.document_id == document_id,
            )
            .with_for_update(of=JobResult)
        )
        if result is None:
            return None
        metadata = dict(result.document_metadata or {})
        saved = metadata.get("latest_directory") or metadata.get("initial_directory")
        if saved is not None:
            return DocumentDirectoryResponse.model_validate(
                saved
            )
        state = read_progressive_state(metadata)
        if metadata.get("enrichment_status") not in {"coarse", "complete"} and (
            state is None
            or state.stages.get("structure", {}).get("status") != "complete"
        ):
            return DocumentDirectoryResponse(
                document_id=document_id,
                namespace=namespace,
                job_result_id=job_result_id,
                job_id=result.job_id,
                directory_version=0,
                directory_committed_at=None,
            )
        directory: DocumentDirectoryResponse = capture_initial_directory(
            db,
            scope=DocumentPublicationScope(
                user_id=user_id,
                namespace=namespace,
                document_id=document_id,
                job_result_id=job_result_id,
                source_file_name=document.source_file_name,
            ),
            job_id=result.job_id,
            # Whole-file retries retain failed bodies alongside the published one.
            published_only=(
                metadata.get("ingestion_mode") == "progressive"
                and metadata.get("parse_track") in WHOLE_FILE_FINAL_PARSE_TRACKS
                and CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
            ),
        )
        result.document_metadata = {
            **metadata,
            "initial_directory": directory.model_dump(mode="json"),
        }
        return directory

    async def request_locate(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        section_ids: list[str] | None,
    ) -> DocumentDirectoryLocateResponse | None:
        """Start locating the pages of the named chapters; of every chapter without a page when None.

        One locate runs on a document at a time, and its result is the next
        version of the directory. None when the caller has no such document.
        """
        revision = await db.run_sync(
            self._read_locate_revision, user_id=user_id, document_id=document_id
        )
        if revision is None:
            return None
        scope, metadata = revision
        state = read_progressive_state(metadata)
        if state is None or state.stages.get("structure", {}).get("status") != "complete":
            raise ConflictException(
                user_message="The directory of this document is not found yet.",
                reason="ABORTED",
                resource="Document directory",
                resource_id=document_id,
            )
        titles = await db.run_sync(
            lambda session: read_directory_title_records(
                session, scope=scope, section_ids=section_ids
            )
        )
        if section_ids is not None and len(titles) != len(set(section_ids)):
            raise ValidationException(
                user_message="Some sections are not chapters of this document's directory.",
                violations=[
                    {
                        "field": "section_ids",
                        "description": "Each id must name a chapter of the directory.",
                    }
                ],
            )
        if section_ids is None and all(
            title.get("page_start") is not None for title in titles
        ):
            raise ConflictException(
                user_message="Every chapter of this document already has its page.",
                reason="ABORTED",
                resource="Document directory",
                resource_id=document_id,
            )
        # The request holds the locate from here, so a second request is
        # refused and the status reads running before the task starts.
        claim_generation: str | None = await db.run_sync(
            lambda session: take_directory_locate_claim(
                session, job_result_id=scope.job_result_id, now=utc_now_naive()
            )
        )
        if claim_generation is None:
            raise ConflictException(
                user_message="The chapters of this document are being located.",
                reason="ABORTED",
                resource="Document directory",
                resource_id=document_id,
            )
        await db.commit()
        try:
            enqueue_directory_locate(scope.job_result_id, section_ids, claim_generation)
        except Exception:
            await db.run_sync(
                lambda session: release_directory_locate_claim(
                    session,
                    job_result_id=scope.job_result_id,
                    claim_generation=claim_generation,
                )
            )
            await db.commit()
            raise
        return DocumentDirectoryLocateResponse(
            document_id=document_id, job_result_id=scope.job_result_id, status="running"
        )

    async def get_locate_status(
        self, db: AsyncSession, *, user_id: str, document_id: str
    ) -> DocumentDirectoryLocateResponse | None:
        """Whether the pages of the document's chapters are being located."""
        revision = await db.run_sync(
            self._read_locate_revision, user_id=user_id, document_id=document_id
        )
        if revision is None:
            return None
        scope, metadata = revision
        return DocumentDirectoryLocateResponse(
            document_id=document_id,
            job_result_id=scope.job_result_id,
            status="running"
            if directory_locate_running(metadata, now=utc_now_naive())
            else "idle",
        )

    def _read_locate_revision(
        self, db: Session, *, user_id: str, document_id: str
    ) -> tuple[DocumentPublicationScope, dict[str, object]] | None:
        """The current revision of the caller's document and its metadata."""
        row = db.execute(
            select(
                Document.namespace,
                Document.source_file_name,
                JobResult.id,
                JobResult.document_metadata,
            )
            .join(JobResult, JobResult.id == Document.current_job_result_id)
            .join(Job, Job.job_id == JobResult.job_id)
            .where(
                Document.document_id == document_id,
                Document.user_id == user_id,
                Document.status == "active",
                JobResult.document_id == Document.document_id,
                Job.user_id == user_id,
            )
        ).one_or_none()
        if row is None:
            return None
        namespace, source_file_name, job_result_id, metadata = row
        return (
            DocumentPublicationScope(
                user_id=user_id,
                namespace=namespace,
                document_id=document_id,
                job_result_id=job_result_id,
                source_file_name=source_file_name,
            ),
            dict(metadata or {}),
        )
