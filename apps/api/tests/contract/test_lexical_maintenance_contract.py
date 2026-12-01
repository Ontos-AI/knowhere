"""Owned PostgreSQL checks for non-gating copy and input retention."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import json
from pathlib import Path
import runpy
import sys
from uuid import uuid4
from typing import TypeVar
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import (
    PostgreSQLProcess, clear_application_modules, configure_contract_environment,
    get_contract_database_url, prepare_contract_storage,
)


_Model = TypeVar("_Model")


def requireRow(db: Session, model: type[_Model], identity: str | int) -> _Model:
    row: _Model | None = db.get(model, identity)
    assert row is not None
    return row


@pytest.fixture
def publishedInput(monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess) -> Iterator[tuple[Engine, str, str, str]]:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setenv("KNOWHERE_LEXICAL_BACKEND", "opensearch")
    clear_application_modules()
    asyncio.run(prepare_contract_storage())
    from shared.core.celery_app import celery_app
    for taskName in ("maintainLexical", "cleanBuild", "cleanArchivedDocument", "cleanFailedAttempt"):
        celery_app.tasks.pop(f"shared.services.retrieval.lexical.maintenance.{taskName}", None)
    from shared.models.database.user import User
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.document import Document, DocumentMapUnit, DocumentMapUnitIndex
    from shared.models.database.indexing import IndexingAttempt
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer
    from shared.services.retrieval.lexical.input import LexicalInput
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.storage import LexicalInputStorage
    from shared.services.retrieval.lexical.unit import LexicalUnit
    from shared.services.retrieval.serving_generation import lock_namespace_generation

    engine: Engine = create_engine(make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2"))
    jobId: str = f"job-{uuid4().hex[:20]}"
    documentId: str = f"doc-{uuid4().hex[:20]}"
    namespace: str = f"maintenance-{uuid4().hex}"
    buildId: str = str(uuid4())
    try:
        with Session(engine) as db:
            db.add(User(id="maintenance-user", name="Maintenance", email="maintenance@example.invalid"))
            db.flush()
            db.add(Job(job_id=jobId, user_id="maintenance-user", job_type="document_ingestion", source_type="file", status="running", job_metadata={"document_id": documentId, "namespace": namespace, "source_file_name": "report.pdf"}))
            db.commit()
            finalized = SyncJobSuccessFinalizer().finalize(db, job_id=jobId, result_s3_key="results/maintenance.zip", checksum="checksum", zip_size=100, chunks=[{"chunk_id": "chunk", "type": "text", "content": "retained source", "path": "report.pdf/A", "metadata": {}}], stored_count=1, delivery_mode="url", section_summaries=None)
            assert finalized.response.should_commit()
            db.commit()
            result: JobResult = db.scalars(select(JobResult).where(JobResult.job_id == jobId)).one()
            attempt: IndexingAttempt = db.scalars(select(IndexingAttempt).where(IndexingAttempt.jobId == jobId)).one()
            scope: LexicalScope = LexicalScope(ownerId="maintenance-user", namespace=namespace)
            registry: LexicalNamespaceIndex = LexicalNamespaceIndex(id=scope.fingerprint, ownerId=scope.ownerId, namespace=namespace, corpusKind="private", indexName=f"knowhere-test-{scope.fingerprint[:48]}", indexUuid="test-index", state="open")
            db.add(registry)
            db.flush()
            db.add(LexicalBuild(id=buildId, attemptId=attempt.id, namespaceIndexId=scope.fingerprint, documentId=documentId, revisionId=result.id, ownerToken=str(uuid4()), state="published", legacyCopyState="pending", cleanupState="not_started"))
            db.flush()
            document: Document = db.scalars(select(Document).where(Document.document_id == documentId)).one()
            document.current_job_result_id = result.id
            document.current_indexing_build_id = buildId
            attempt.currentBuildId = buildId
            attempt.state = "succeeded"
            job: Job = db.scalars(select(Job).where(Job.job_id == jobId)).one()
            job.status = "done"
            job.indexing_status = "completed"
            payload: LexicalInput = LexicalInput(compilerFingerprint="test", units=(LexicalUnit(documentId=documentId, revisionId=result.id, unitId="unit", sectionId="section", pathTokens="path", contentTokens="one two"),))
            key, checksum = LexicalInputStorage().save(jobId=jobId, revisionId=result.id, payload=payload)
            result.indexing_input_key = key
            result.indexing_input_checksum = checksum
            db.add(DocumentMapUnit(id="map-unit", document_id=documentId, job_result_id=result.id, unit_id="unit", section_id="section", unit_kind="leaf", path_token_count=1, content_token_count=2))
            db.add(DocumentMapUnitIndex(id="map-index", document_id=documentId, job_result_id=result.id, format_version=1, unit_count=1, token_count=0))
            lock_namespace_generation(db, user_id="maintenance-user", namespace=namespace)
            db.commit()
            revisionId: str = result.id
        yield engine, buildId, namespace, revisionId
    finally:
        engine.dispose()


def test_pg_copy_does_not_hold_namespace_publication_lock(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.services.retrieval.lexical import legacy
    from shared.services.retrieval.serving_generation import lock_namespace_generation

    engine, buildId, namespace, _ = publishedInput
    from shared.services.retrieval.corpus_storage import CorpusStorage
    from shared.services.retrieval.publication_token_copy import TokenCopyRow
    from shared.models.database.lexicalbuild import LexicalBuild
    copyTokens = legacy.insert_token_records_with_copy
    progressed: list[bool] = []

    def assertPublicationCanProgress(db: Session, rows: list[TokenCopyRow], *, corpus_storage: CorpusStorage) -> None:
        with Session(engine) as concurrent:
            concurrent.execute(text("SET LOCAL lock_timeout='100ms'"))
            lock_namespace_generation(concurrent, user_id="maintenance-user", namespace=namespace)
            concurrent.scalars(select(LexicalBuild).where(LexicalBuild.id == buildId).with_for_update()).one()
            concurrent.commit()
            progressed.append(True)
        copyTokens(db, rows, corpus_storage=corpus_storage)

    monkeypatch.setattr(legacy, "insert_token_records_with_copy", assertPublicationCanProgress)
    assert legacy.LegacyLexicalCopy(sessionFactory=sessionmaker(engine, expire_on_commit=False)).run(buildId)
    assert progressed == [True]


def test_pg_copy_repair_remains_available_while_publication_is_gated(publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.services.retrieval.lexical.legacy import LegacyLexicalCopy

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        control: LexicalBackendControl | None = db.get(LexicalBackendControl, 1)
        if control is None:
            control = LexicalBackendControl(id=1, backend="opensearch", mode="rollback", epoch=1)
            db.add(control)
        else:
            control.mode = "rollback"
        db.commit()
    assert LegacyLexicalCopy(sessionFactory=sessionmaker(engine, expire_on_commit=False)).run(buildId)


def test_completed_pg_copy_keeps_published_input_until_retirement(
    publishedInput: tuple[Engine, str, str, str],
) -> None:
    from shared.core.config.storage import get_cached_storage_adapter
    from shared.models.database.document import Document
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector
    from shared.services.retrieval.lexical.storage import LexicalInputStorage

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_key is not None
        key: str = result.indexing_input_key
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        documentId: str = build.documentId
        build.legacyCopyState = "completed"
        # A later admission can change accepted-job state while the old revision serves.
        requireRow(db, Document, documentId).accepted_job_id = None
        # The published result has the canonical binding even if the job hint is stale.
        result.document_id = documentId
        job: Job = requireRow(db, Job, result.job_id)
        job.job_metadata = {**(job.job_metadata or {}), "document_id": "stale-document-hint"}
        db.commit()

    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    bucket: str = LexicalInputStorage().bucket
    adapter = get_cached_storage_adapter()
    assert not collector.collectAssigned(revisionId)
    with Session(engine) as db:
        result = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_gc_state == "retained"
        assert result.indexing_input_gc_attempts == 0
        requireRow(db, Document, documentId).status = "archived"
        db.commit()
    assert adapter.exists(key, bucket=bucket)

    assert collector.collectAssigned(revisionId)
    with Session(engine) as db:
        result = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_gc_state == "deleted"
        assert result.result_s3_key == "results/maintenance.zip"
    assert not adapter.exists(key, bucket=bucket)


def test_pending_copy_preserves_input(publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.document import Document
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector
    from shared.core.config.storage import get_cached_storage_adapter
    from shared.services.retrieval.lexical.storage import LexicalInputStorage

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        requireRow(db, Document, build.documentId).status = "archived"
        db.commit()
    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    assert not collector.collectAssigned(revisionId)
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_gc_state == "retained"
        assert result.indexing_input_key is not None
        assert get_cached_storage_adapter().exists(result.indexing_input_key, bucket=LexicalInputStorage().bucket)


def test_old_eligible_failed_candidate_keeps_assigned_input(publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import datetime
    from shared.models.database.document import Document
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.indexing import IndexingAttempt
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        result.created_at = datetime(1990, 1, 1)
        job: Job = requireRow(db, Job, result.job_id)
        job.status = "failed"
        job.indexing_status = "failed"
        job.failure_stage = "indexing"
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.legacyCopyState = "not_started"
        build.state = "failed"
        requireRow(db, Document, build.documentId).current_job_result_id = None
        requireRow(db, IndexingAttempt, str(job.current_indexing_attempt_id)).state = "failed"
        db.commit()
    assert not LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False)).collectAssigned(revisionId)
    with Session(engine) as db:
        assert requireRow(db, JobResult, revisionId).indexing_input_gc_state == "retained"


def test_failed_deletion_is_durable_and_fences_late_assignment(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.document import Document
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector
    from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
    from shared.core.config.storage import get_cached_storage_adapter

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.legacyCopyState = "completed"
        requireRow(db, Document, build.documentId).status = "archived"
        db.commit()
    adapter = get_cached_storage_adapter()
    deleteObject = adapter.delete_object
    monkeypatch.setattr(adapter, "delete_object", lambda *arguments, **keywords: False)
    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    assert not collector.collectAssigned(revisionId)
    with Session(engine) as db:
        result: JobResult = db.scalars(select(JobResult).where(JobResult.id == revisionId).with_for_update(of=JobResult)).one()
        assert result.indexing_input_gc_state == "deleting"
        assert result.indexing_input_gc_error == "LexicalIndexError"
        assert result.indexing_input_gc_attempts == 1
        with pytest.raises(LexicalIndexError):
            LexicalInputRetention.assertRetained(db, result, key=result.indexing_input_key)
    monkeypatch.setattr(adapter, "delete_object", deleteObject)
    assert collector.collectAssigned(revisionId)
    with Session(engine) as db:
        assert requireRow(db, JobResult, revisionId).indexing_input_gc_state == "deleted"
        assert requireRow(db, JobResult, revisionId).indexing_input_gc_attempts == 2


def test_orphan_inventory_keeps_winner_and_live_preparation_then_reclaims(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import timedelta
    from io import BytesIO
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalinputinventory import LexicalInputInventory
    from shared.models.database.indexing import IndexingAttempt
    from shared.models.database.job import Job
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector
    from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
    from shared.services.retrieval.lexical.storage import LexicalInputStorage
    from shared.core.config.storage import get_cached_storage_adapter

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_key is not None
        winner: str = result.indexing_input_key
        jobId: str = result.job_id
        requireRow(db, LexicalBuild, buildId).legacyCopyState = "completed"
        job: Job = requireRow(db, Job, jobId)
        assert job.current_indexing_attempt_id is not None
        attemptId: str = job.current_indexing_attempt_id
        requireRow(db, IndexingAttempt, attemptId).state = "running"
        db.commit()
    orphan: str = f"indexing-input/v1/{jobId}/{revisionId}/{'a' * 64}-{uuid4().hex}.json.zlib"
    adapter = get_cached_storage_adapter()
    bucket: str = LexicalInputStorage().bucket
    adapter.upload_fileobj(BytesIO(b"orphan"), orphan, bucket=bucket)
    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    page = collector.discover()
    assert page is not None and len(page.objects) == 2
    assert not collector.collectOrphan(winner)
    assert not collector.collectOrphan(orphan)
    assert collector.findCandidates() == ((), ())
    identity: str = LexicalInputRetention.getIdentity(bucket=bucket, key=orphan)
    with Session(engine) as db:
        requireRow(db, LexicalInputInventory, identity).firstSeenAt -= timedelta(days=1)
        requireRow(db, LexicalInputInventory, identity).nextScanAt -= timedelta(days=1)
        db.commit()
    assert not collector.collectOrphan(orphan)  # Even expired but unsettled work retains it.
    assert collector.findCandidates() == ((), ())
    with Session(engine) as db:
        requireRow(db, IndexingAttempt, attemptId).state = "succeeded"
        db.commit()
    assert collector.findCandidates() == ((), (orphan,))
    with Session(engine) as db:
        requireRow(db, JobResult, revisionId).indexing_input_key = orphan
        db.commit()
    assert not collector.collectOrphan(orphan)
    assert adapter.exists(orphan, bucket=bucket)
    with Session(engine) as db:
        requireRow(db, JobResult, revisionId).indexing_input_key = winner
        db.commit()
    assert collector.collectOrphan(orphan)
    assert not adapter.exists(orphan, bucket=bucket)
    assert adapter.exists(winner, bucket=bucket)


@pytest.mark.parametrize("controlState", [
    None, ("postgresql", "serving"), ("postgresql", "gated"), ("opensearch", "gated"), ("opensearch", "serving"),
])
def test_worker_maintenance_does_not_collect_indexing_inputs(
    monkeypatch: pytest.MonkeyPatch,
    publishedInput: tuple[Engine, str, str, str],
    controlState: tuple[str, str] | None,
) -> None:
    from shared.core.config.storage import get_cached_storage_adapter
    from shared.models.database.document import Document
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.services.retrieval.lexical import maintenance
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup
    from shared.services.retrieval.lexical.storage import LexicalInputStorage

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.legacyCopyState = "completed"
        requireRow(db, Document, build.documentId).status = "archived"
        control: LexicalBackendControl = requireRow(db, LexicalBackendControl, 1)
        if controlState is None:
            db.delete(control)
        else:
            control.backend, control.mode = controlState
        db.commit()
    monkeypatch.setattr(
        maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False),
    )
    monkeypatch.setattr(LexicalCleanup, "closeEmptyNamespaces", lambda self: 0)
    monkeypatch.setattr(maintenance, "turnOverIndexes", lambda: 0)

    assert maintenance.sweepLexical() == 0
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_gc_state == "retained"
        assert result.indexing_input_gc_attempts == 0
        assert result.indexing_input_key is not None
        assert get_cached_storage_adapter().exists(result.indexing_input_key, bucket=LexicalInputStorage().bucket)
        if controlState is None:
            assert db.get(LexicalBackendControl, 1) is None


def test_indexing_input_script_dry_run_and_apply_recheck_current_revision(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    publishedInput: tuple[Engine, str, str, str],
) -> None:
    from shared.core.config.storage import get_cached_storage_adapter
    from shared.models.database.document import Document
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical import input_collector, maintenance
    from shared.services.retrieval.lexical.additivecleanup import AdditiveCleanup
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup
    from shared.services.retrieval.lexical.coordination import LexicalCoordination

    engine, buildId, _, revisionId = publishedInput
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.legacyCopyState = "completed"
        documentId: str = build.documentId
        document: Document = requireRow(db, Document, documentId)
        document.status = "archived"
        document.index_cleanup_after = LexicalCoordination.getDatabaseTime(db)
        key: str | None = requireRow(db, JobResult, revisionId).indexing_input_key
        assert key is not None

    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessions)
    monkeypatch.setattr(AdditiveCleanup, "collectDocument", lambda self, identity: True)
    monkeypatch.setattr(LexicalCleanup, "closeEmptyNamespace", lambda self, identity: False)
    assert maintenance.cleanArchivedDocument.run(documentId) == "completed"

    script: Path = Path(__file__).resolve().parents[4] / "scripts" / "collect-indexing-inputs.py"
    collector = input_collector.LexicalInputCollector(sessionFactory=sessions)
    monkeypatch.setattr(input_collector, "get_sync_session_factory", lambda: sessions)
    monkeypatch.setattr(sys, "argv", [str(script)])
    with pytest.raises(SystemExit) as dryRun:
        runpy.run_path(str(script), run_name="__main__")
    assert dryRun.value.code == 0
    assert json.loads(capsys.readouterr().out) == {
        "mode": "dry-run", "candidates": 1, "assigned_candidates": 1, "orphan_candidates": 0,
    }
    with sessions() as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_next_scan_at is None
        assert result.indexing_input_gc_attempts == 0
    adapter = get_cached_storage_adapter()
    assert adapter.exists(key, bucket=collector.bucket)

    findCandidates = input_collector.LexicalInputCollector.findCandidates

    def restoreReferenceDuringApply(
        service: input_collector.LexicalInputCollector,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        candidates: tuple[tuple[str, ...], tuple[str, ...]] = findCandidates(service)
        with sessions.begin() as db:
            requireRow(db, Document, documentId).status = "active"
        return candidates

    monkeypatch.setattr(sys, "argv", [str(script), "--apply"])
    with monkeypatch.context() as duringApply:
        duringApply.setattr(input_collector.LexicalInputCollector, "findCandidates", restoreReferenceDuringApply)
        with pytest.raises(SystemExit) as skipped:
            runpy.run_path(str(script), run_name="__main__")
    assert skipped.value.code == 1
    assert json.loads(capsys.readouterr().out)["not_collected"] == 1
    assert adapter.exists(key, bucket=collector.bucket)

    with sessions.begin() as db:
        requireRow(db, Document, documentId).status = "archived"
        requireRow(db, JobResult, revisionId).indexing_input_next_scan_at = None
    with pytest.raises(SystemExit) as applied:
        runpy.run_path(str(script), run_name="__main__")
    assert applied.value.code == 0
    assert json.loads(capsys.readouterr().out)["collected"] == 1
    assert not adapter.exists(key, bucket=collector.bucket)


def test_maintenance_visits_later_pending_builds_when_old_work_stays_blocked(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import timedelta
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical import copy_dispatch, maintenance
    from shared.services.retrieval.lexical.legacy import LegacyLexicalCopy
    from shared.services.retrieval.lexical.coordination import LexicalCoordination

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        original: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        now = LexicalCoordination.getDatabaseTime(db)
        for number in range(21):
            db.add(LexicalBuild(id=f"fair-{number:02}", attemptId=original.attemptId,
                namespaceIndexId=original.namespaceIndexId, documentId=original.documentId,
                revisionId=original.revisionId, ownerToken=str(uuid4()), state="retired",
                legacyCopyState="pending", cleanupState="not_started", createdAt=now + timedelta(seconds=number)))
        original.legacyCopyState = "completed"
        db.commit()
    visited: list[str] = []
    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(LegacyLexicalCopy, "run", lambda self, identity: visited.append(identity) or False)
    monkeypatch.setattr(copy_dispatch, "_COPY_POOL", SimpleNamespace(trySubmit=lambda operation: operation() or True))
    maintenance.sweepLexical()
    monkeypatch.setattr(LexicalCoordination, "getDatabaseTime", lambda db: now + timedelta(minutes=10))
    maintenance.sweepLexical()
    assert "fair-20" in visited


def test_copy_failure_does_not_skip_same_build_cleanup(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical import copy_dispatch, maintenance
    from shared.services.retrieval.lexical.legacy import LegacyLexicalCopy
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        requireRow(db, LexicalBuild, buildId).cleanupState = "pending"
        db.commit()
    cleaned: list[str] = []
    def failCopy(self: object, identity: str) -> bool:
        raise RuntimeError("copy unavailable")
    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(LegacyLexicalCopy, "run", failCopy)
    monkeypatch.setattr(copy_dispatch, "_COPY_POOL", SimpleNamespace(trySubmit=lambda operation: operation() or True))
    monkeypatch.setattr(LexicalCleanup, "collect", lambda self, identity: cleaned.append(identity) or True)
    maintenance.sweepLexical()
    assert cleaned == [buildId]


def test_empty_index_closes_and_reopens_same_identity_without_deletion(publishedInput: tuple[Engine, str, str, str]) -> None:
    from typing import cast
    from shared.models.database.document import Document
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, buildId, namespace, _ = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        document: Document = requireRow(db, Document, build.documentId)
        document.status = "archived"
        build.state = "retired"
        build.cleanupState = "completed"
        build.legacyCopyState = "completed"
        registry: LexicalNamespaceIndex = requireRow(db, LexicalNamespaceIndex, build.namespaceIndexId)
        indexName: str = registry.indexName
        db.commit()
    class EmptyNative:
        def __init__(self) -> None:
            self.indexName: str = indexName
            self.isOpen: bool = True
            self.actions: list[bool] = []
        def getLifecycleSnapshot(self, **arguments: object) -> NativeLifecycleSnapshot:
            return NativeLifecycleSnapshot.model_validate({"cluster_uuid": "cluster", "nodes": {"node": {"ephemeral_id": "incarnation"}},
                "metadata": {"indices": {indexName: {"state": "open" if self.isOpen else "close", "settings": {"index": {"uuid": "test-index"}}}}},
                "routing_table": {"indices": {indexName: {"shards": {"0": [{"primary": True, "state": "STARTED"}]}}}},
                "blocks": {"indices": {} if self.isOpen else {indexName: {"4": {"levels": ["read", "write"]}}}}})
        def forScope(self, scope: LexicalScope) -> EmptyNative:
            return self
        def setIndexOpen(self, *, isOpen: bool, **arguments: object) -> None:
            self.isOpen = isOpen
            self.actions.append(isOpen)
        def close(self) -> None:
            pass
        def createIndex(self, **arguments: object) -> None:
            raise AssertionError("existing empty index must not be recreated")
    native: EmptyNative = EmptyNative()
    scope: LexicalScope = LexicalScope(ownerId="maintenance-user", namespace=namespace)
    coordination: LexicalCoordination = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    assert coordination.closeEmpty(scope=scope, native=cast(OpenSearchLexicalIndex, native))
    with Session(engine) as db:
        registry = requireRow(db, LexicalNamespaceIndex, scope.fingerprint)
        assert registry.state == "closed"
        assert registry.indexUuid == "test-index"
    assert coordination.ensureIndex(scope=scope, native=cast(OpenSearchLexicalIndex, native))[0] == "test-index"
    assert native.actions == [False, True]


def test_closed_retired_build_reopens_for_exact_cleanup(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.document import Document
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical import cleanup
    from shared.services.retrieval.lexical.coordination import LexicalCoordination

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        registryId: str = build.namespaceIndexId
        requireRow(db, LexicalNamespaceIndex, registryId).state = "closed"
        document: Document = requireRow(db, Document, build.documentId)
        document.current_indexing_build_id = None
        document.current_job_result_id = None
        document.status = "archived"
        build.state = "retired"
        build.cleanupState = "pending"
        build.legacyCopyState = "completed"
        db.commit()
    actions: list[str] = []
    def reopen(self: LexicalCoordination, **arguments: object) -> tuple[str, int]:
        with Session(engine) as db:
            requireRow(db, LexicalNamespaceIndex, registryId).state = "open"
            db.commit()
        actions.append("open")
        return "test-index", 1
    class Native:
        def __init__(self, **arguments: object) -> None:
            pass
        def getClusterUuid(self) -> None:
            return None
        def getIndexUuid(self) -> str:
            return "test-index"
        def deleteBuild(self, identity: str) -> bool:
            assert identity == buildId
            actions.append("delete_build")
            return True
        def close(self) -> None:
            pass
    monkeypatch.setattr(LexicalCoordination, "ensureIndex", reopen)
    monkeypatch.setattr(cleanup, "OpenSearchLexicalIndex", Native)
    assert cleanup.LexicalCleanup(sessionFactory=sessionmaker(engine, expire_on_commit=False)).collect(buildId)
    assert actions == ["open", "delete_build"]


def retireCurrentBuild(db: Session, buildId: str, *, state: str) -> str:
    """Make the fixture build a non-current cleanup candidate and return its namespace index id."""
    from shared.models.database.document import Document
    from shared.models.database.lexicalbuild import LexicalBuild

    build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
    document: Document = requireRow(db, Document, build.documentId)
    document.current_indexing_build_id = None
    build.state = state
    build.cleanupState = "pending"
    build.legacyCopyState = "completed"
    return build.namespaceIndexId


def test_cleanup_releases_its_lease_when_delete_outcome_is_unknown(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicallease import LexicalLease
    from shared.services.retrieval.lexical import cleanup
    from shared.services.retrieval.lexical.error import LexicalIndexError

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        registryId: str = retireCurrentBuild(db, buildId, state="retired")
        db.commit()
    class Native:
        def __init__(self, **arguments: object) -> None:
            pass
        def getClusterUuid(self) -> None:
            return None
        def getIndexUuid(self) -> str:
            return "test-index"
        def deleteBuild(self, identity: str) -> bool:
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True, hasUnknownOutcome=True)
        def close(self) -> None:
            pass
    monkeypatch.setattr(cleanup, "OpenSearchLexicalIndex", Native)

    with pytest.raises(LexicalIndexError):
        cleanup.LexicalCleanup(sessionFactory=sessionmaker(engine, expire_on_commit=False)).collect(buildId)

    with Session(engine) as db:
        states: list[str] = list(db.scalars(select(LexicalLease.state).where(LexicalLease.namespaceIndexId == registryId)))
        assert states == ["released"]
        assert requireRow(db, LexicalBuild, buildId).cleanupState == "pending"


def test_sweep_releases_settled_uncertain_writer_lease_and_completes_its_build(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import timedelta
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicallease import LexicalLease
    from shared.services.retrieval.lexical import cleanup, maintenance
    from shared.services.retrieval.lexical.coordination import LexicalCoordination

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        registryId: str = retireCurrentBuild(db, buildId, state="failed")
        now = LexicalCoordination.getDatabaseTime(db)
        settled: LexicalLease = LexicalLease(namespaceIndexId=registryId, kind="index_use", ownerToken=str(uuid4()),
            backendEpoch=1, buildId=buildId, state="uncertain", expiresAt=now - timedelta(minutes=16))
        recent: LexicalLease = LexicalLease(namespaceIndexId=registryId, kind="index_use", ownerToken=str(uuid4()),
            backendEpoch=1, state="uncertain", expiresAt=now - timedelta(minutes=1))
        db.add_all([settled, recent])
        db.commit()
        settledId, recentId = settled.id, recent.id
    deleted: list[str] = []
    class Native:
        def __init__(self, **arguments: object) -> None:
            pass
        def getClusterUuid(self) -> None:
            return None
        def getIndexUuid(self) -> str:
            return "test-index"
        def deleteBuild(self, identity: str) -> bool:
            deleted.append(identity)
            return True
        def close(self) -> None:
            pass
    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(cleanup, "OpenSearchLexicalIndex", Native)
    monkeypatch.setattr(cleanup.LexicalCleanup, "closeEmptyNamespaces", lambda self: 0)
    monkeypatch.setattr(maintenance, "turnOverIndexes", lambda: 0)

    maintenance.sweepLexical()

    assert deleted == [buildId]
    with Session(engine) as db:
        assert requireRow(db, LexicalLease, settledId).state == "released"
        assert requireRow(db, LexicalLease, recentId).state == "uncertain"
        assert requireRow(db, LexicalBuild, buildId).cleanupState == "completed"


@pytest.mark.parametrize("retirement", ["archived", "superseded", "canonical_removed"])
def test_ineligible_failed_candidate_reclaims_only_working_input(publishedInput: tuple[Engine, str, str, str], retirement: str) -> None:
    from shared.models.database.document import Document
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.indexing import IndexingAttempt
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector

    engine, buildId, _, revisionId = publishedInput
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        job: Job = requireRow(db, Job, result.job_id)
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        document: Document = requireRow(db, Document, build.documentId)
        job.status = "failed"
        job.indexing_status = "failed"
        job.failure_stage = "indexing"
        build.state = "failed"
        build.legacyCopyState = "not_started"
        requireRow(db, IndexingAttempt, str(job.current_indexing_attempt_id)).state = "failed"
        document.current_job_result_id = None
        if retirement == "archived":
            document.status = "archived"
        elif retirement == "superseded":
            document.accepted_job_id = None
        else:
            result.result_s3_key = None
            result.inline_payload = None
        db.commit()
    assert LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False)).collectAssigned(revisionId)
    with Session(engine) as db:
        result = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_gc_state == "deleted"
        assert result.result_s3_key == (None if retirement == "canonical_removed" else "results/maintenance.zip")


def test_orphan_survives_inventory_failure_and_canonical_result_removal(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import timedelta
    from sqlalchemy import delete
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalinputinventory import LexicalInputInventory
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector
    from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
    from shared.services.retrieval.lexical.storage import LexicalInputStorage
    from shared.core.config.storage import get_cached_storage_adapter

    engine, _, _, revisionId = publishedInput
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        assert result.indexing_input_key is not None
        key: str = result.indexing_input_key
    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    adapter = get_cached_storage_adapter()
    listPage = adapter.list_object_page
    def failInventory(**arguments: object) -> None:
        raise OSError("inventory unavailable")
    monkeypatch.setattr(adapter, "list_object_page", failInventory)
    with pytest.raises(OSError):
        collector.discover()
    bucket: str = LexicalInputStorage().bucket
    with Session(engine) as db:
        cursor: LexicalInputInventory = db.scalars(select(LexicalInputInventory).where(LexicalInputInventory.state == "cursor")).one()
        assert cursor.lastError == "OSError"
        assert cursor.scanAfter is None
        cursor.nextScanAt -= timedelta(days=1)
        db.commit()
    monkeypatch.setattr(adapter, "list_object_page", listPage)
    page = collector.discover()
    assert page is not None and len(page.objects) == 1
    with Session(engine) as db:
        identity: str = LexicalInputRetention.getIdentity(bucket=bucket, key=key)
        requireRow(db, LexicalInputInventory, identity).firstSeenAt -= timedelta(days=1)
        db.execute(delete(JobResult).where(JobResult.id == revisionId))
        db.commit()
    assert collector.collectOrphan(key)
    assert not adapter.exists(key, bucket=bucket)


@pytest.fixture
def dispatchedMaintenance(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, tuple[object, ...], float]]]:
    """Capture maintenance tasks sent after commit; the sweep owns anything not captured."""
    from shared.core.celery_app import celery_app
    from shared.services.retrieval.lexical.maintenance_signals import LexicalMaintenanceSignals

    sent: list[tuple[str, tuple[object, ...], float]] = []

    def captureTask(name: str, args: tuple[object, ...] = (), countdown: float = 0, **options: object) -> None:
        sent.append((name, tuple(args), countdown))

    monkeypatch.setattr(celery_app, "send_task", captureTask)
    monkeypatch.setattr(LexicalMaintenanceSignals, "_dispatchPool",
        SimpleNamespace(trySubmit=lambda operation: operation() or True, close=lambda: None))
    LexicalMaintenanceSignals.install()
    try:
        yield sent
    finally:
        LexicalMaintenanceSignals.uninstall()


def test_committed_pending_cleanup_dispatches_once_and_rollback_dispatches_nothing(
    publishedInput: tuple[Engine, str, str, str],
    dispatchedMaintenance: list[tuple[str, tuple[object, ...], float]],
) -> None:
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.maintenance_signals import CLEAN_BUILD_TASK

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        requireRow(db, LexicalBuild, buildId).cleanupState = "pending"
        db.flush()
        assert dispatchedMaintenance == []
        db.rollback()
    assert dispatchedMaintenance == []
    with Session(engine) as db:
        requireRow(db, LexicalBuild, buildId).cleanupState = "pending"
        db.commit()
    assert [(name, args) for name, args, _ in dispatchedMaintenance] == [(CLEAN_BUILD_TASK, (buildId,))]
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.cleanupState = "pending"
        build.nextMaintenanceAt = None
        db.commit()
    assert len(dispatchedMaintenance) == 1


def test_new_candidate_build_with_pending_cleanup_is_dispatched(
    publishedInput: tuple[Engine, str, str, str],
    dispatchedMaintenance: list[tuple[str, tuple[object, ...], float]],
) -> None:
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.maintenance_signals import CLEAN_BUILD_TASK

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        original: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        candidate: LexicalBuild = LexicalBuild(attemptId=original.attemptId,
            namespaceIndexId=original.namespaceIndexId, documentId=original.documentId,
            revisionId=original.revisionId, ownerToken=str(uuid4()), cleanupState="pending")
        db.add(candidate)
        db.commit()
        candidateId: str = candidate.id
    assert [(name, args) for name, args, _ in dispatchedMaintenance] == [(CLEAN_BUILD_TASK, (candidateId,))]


def test_archived_document_and_failed_attempt_cleanup_are_dispatched(
    publishedInput: tuple[Engine, str, str, str],
    dispatchedMaintenance: list[tuple[str, tuple[object, ...], float]],
) -> None:
    from shared.models.database.document import Document
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.maintenance_signals import CLEAN_ARCHIVED_DOCUMENT_TASK

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        documentId: str = requireRow(db, LexicalBuild, buildId).documentId
        document: Document = requireRow(db, Document, documentId)
        document.status = "archived"
        document.index_cleanup_after = LexicalCoordination.getDatabaseTime(db)
        db.commit()
    assert [(name, args) for name, args, _ in dispatchedMaintenance] == [(CLEAN_ARCHIVED_DOCUMENT_TASK, (documentId,))]


def test_clean_build_defers_until_due_then_collects(
    monkeypatch: pytest.MonkeyPatch,
    publishedInput: tuple[Engine, str, str, str],
    dispatchedMaintenance: list[tuple[str, tuple[object, ...], float]],
) -> None:
    from datetime import timedelta
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical import maintenance
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.maintenance_signals import CLEAN_BUILD_TASK

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.state = "retired"
        build.cleanupState = "pending"
        build.nextMaintenanceAt = LexicalCoordination.getDatabaseTime(db) + timedelta(minutes=10)
        db.commit()
    dispatchedMaintenance.clear()
    collected: list[str] = []

    def completeCollection(self: LexicalCleanup, identity: str) -> bool:
        collected.append(identity)
        with Session(engine) as db:
            requireRow(db, LexicalBuild, identity).cleanupState = "completed"
            db.commit()
        return True

    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(LexicalCleanup, "collect", completeCollection)
    monkeypatch.setattr(LexicalCleanup, "closeEmptyNamespace", lambda self, identity: False)

    assert maintenance.cleanBuild.run(buildId) == "deferred"
    assert collected == []
    assert [(name, args[0]) for name, args, _ in dispatchedMaintenance] == [(CLEAN_BUILD_TASK, buildId)]
    assert 590 <= dispatchedMaintenance[0][2] <= 610

    with Session(engine) as db:
        requireRow(db, LexicalBuild, buildId).nextMaintenanceAt = None
        db.commit()
    assert maintenance.cleanBuild.run(buildId) == "completed"
    assert collected == [buildId]
    assert maintenance.cleanBuild.run(buildId) == "skipped"


def test_sweep_drains_every_due_build_in_one_run(monkeypatch: pytest.MonkeyPatch, publishedInput: tuple[Engine, str, str, str]) -> None:
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.lexical import maintenance
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup

    engine, buildId, _, _ = publishedInput
    with Session(engine) as db:
        original: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        original.legacyCopyState = "completed"
        for _ in range(45):
            db.add(LexicalBuild(attemptId=original.attemptId, namespaceIndexId=original.namespaceIndexId,
                documentId=original.documentId, revisionId=original.revisionId, ownerToken=str(uuid4()),
                state="failed", legacyCopyState="skipped", cleanupState="pending"))
        db.commit()
    collected: list[str] = []
    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(LexicalCleanup, "collect", lambda self, identity: collected.append(identity) or False)
    monkeypatch.setattr(LexicalCleanup, "closeEmptyNamespaces", lambda self: 0)
    monkeypatch.setattr(maintenance, "turnOverIndexes", lambda: 0)
    maintenance.sweepLexical()
    assert len(collected) == 45


def test_current_revision_input_is_rechecked_daily(publishedInput: tuple[Engine, str, str, str]) -> None:
    from datetime import timedelta
    from shared.models.database.job_result import JobResult
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.input_collector import LexicalInputCollector

    engine, _, _, revisionId = publishedInput
    collector = LexicalInputCollector(sessionFactory=sessionmaker(engine, expire_on_commit=False))
    assert not collector.collectAssigned(revisionId)
    with Session(engine) as db:
        result: JobResult = requireRow(db, JobResult, revisionId)
        now = LexicalCoordination.getDatabaseTime(db)
        assert result.indexing_input_gc_state == "retained"
        assert result.indexing_input_next_scan_at is not None
        assert result.indexing_input_next_scan_at >= now + timedelta(hours=23)
