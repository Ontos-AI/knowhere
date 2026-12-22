"""Exercise legacy retained inputs, native verification and the release journal."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, CreateTable, DropSchema

from shared.core.config import settings
from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepcheckpoint import GrepReleaseCheckpoint
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalinputinventory import LexicalInputInventory
from shared.models.database.lexicallease import LexicalLease
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.lexical import storage
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepbackfill import GrepBackfill
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.version import GrepRowVersion
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.grepstaging import GrepStaging
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.storage.adapters.filesystem_adapter import FileSystemStorageAdapter

_SCOPE: LexicalScope = LexicalScope(ownerId="test-backfill", namespace="test-backfill")


@dataclass(frozen=True)
class _Fixture:
    engine: Engine
    index: OpenSearchLexicalIndex

    def seed(self, document: str) -> None:
        revision: str = f"revision-{document}"
        baseline: str = f"baseline-{document}"
        job: str = f"job-{document}"
        payload: LexicalInput = LexicalInput(
            compilerFingerprint="test", units=(LexicalUnit(
                documentId=document, revisionId=revision, unitId="unit",
                sectionId="section", contentTokens="legacy",
            ),),
        )
        key, checksum = LexicalInputStorage().save(jobId=job, revisionId=revision, payload=payload)
        with Session(self.engine) as db, db.begin():
            db.add(Document(document_id=document, user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace,
                            current_job_result_id=revision, current_indexing_build_id=baseline))
            db.add(JobResult(id=revision, job_id=job, delivery_mode="inline", document_id=document,
                             indexing_input_key=key, indexing_input_checksum=checksum, indexing_input_compiler="test"))
            db.add(LexicalBuild(id=baseline, namespaceIndexId=_SCOPE.fingerprint, documentId=document,
                                attemptId=f"attempt-{document}", revisionId=revision, state="published",
                                unitCount=1, ownerToken="legacy"))
            db.add(DocumentChunk(id=f"row-{document}", chunk_id="chunk", document_id=document,
                                 user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, job_result_id=revision,
                                 content="legacy", term_search_text="legacy"))
        self.index.writeBuild(buildId=baseline, units=payload.units)

    def receipts(self) -> dict[str, str]:
        with Session(self.engine) as db:
            return dict(db.execute(select(GrepBuildReceipt.documentId, GrepBuildReceipt.id)
                                   .where(GrepBuildReceipt.state == "published")).tuples().all())

    def run(self, mode: str, limit: int | None = None) -> GrepReleaseCheckpoint:
        return GrepBackfill(self.engine).run(releaseId="first", mode=mode, limit=limit, intervalSeconds=0)


@pytest.fixture
def legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Fixture]:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    database: str | None = os.environ.get("KNOWHERE_TEST_POSTGRESQL_URL")
    if not endpoint or not database:
        pytest.skip("Set KNOWHERE_TEST_OPENSEARCH_URL and KNOWHERE_TEST_POSTGRESQL_URL to isolated services")
    suffix: str = uuid4().hex[:10]
    schema: str = "backfill_" + suffix
    prefix: str = "testadapter-" + suffix
    engine: Engine = create_engine(make_url(database).set(drivername="postgresql+psycopg2"),
                                   connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_URL", endpoint)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", prefix)
    adapter: FileSystemStorageAdapter = FileSystemStorageAdapter(str(tmp_path), "test")
    monkeypatch.setattr(storage, "get_cached_storage_adapter", lambda: adapter)
    native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(endpoint=endpoint, indexPrefix=prefix, scope=_SCOPE)
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))
        for model in (Document, DocumentChunk, DocumentSection, JobResult, DocumentEnrichmentPublication,
                      LexicalBuild, LexicalInputInventory, LexicalNamespaceIndex, LexicalBackendControl,
                      LexicalLease, GrepNamespaceIndex, GrepBuildReceipt, GrepLease, GrepReleaseCheckpoint):
            connection.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))
    try:
        LexicalCoordination(GrepBackfill(engine).sessions).ensureIndex(scope=_SCOPE, native=native)
        yield _Fixture(engine, native)
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        engine.dispose()
        for index in (native.indexName, native.forGrep(_SCOPE).indexName):
            native._request("DELETE", f"/{index}?ignore_unavailable=true")
        native.close()


def test_backfills_2000_pages_in_bounded_reads_and_writes(legacy: _Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy.seed("long")
    text: str = "Annual Report 数据分析 2026. " * 48
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentChunk).values(chunk_type="page", term_search_text=text))
        db.add_all(DocumentChunk(
            id=f"row-{i:04}", chunk_id=f"page-{i}", document_id="long", job_result_id="revision-long",
            user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, chunk_type="page", sort_order=i,
            content=text, term_search_text=f"{text} page {i}",
        ) for i in range(2, 2001))

    limit: int = 256 * 1024
    reads: list[int] = []
    writes: list[bool] = []
    read = GrepSource.readBatch
    write = GrepWriter.writeBuild

    def observeRead(db: Session, batch: dict[str, tuple[GrepSource, GrepRowVersion]]) -> tuple[tuple[GrepSource, GrepRow], ...]:
        loadedBytes: int = sum(version.textBytes for _, version in batch.values())
        # The first batch is byte-limited. SQL now returns the original text once.
        if not reads:
            assert loadedBytes > limit // 2
        assert loadedBytes <= limit
        reads.append(len(batch))
        return read(db, batch)

    def observeWrite(writer: GrepWriter, build: GrepBuild, *, beforeBatch: Callable[[], None]) -> None:
        def countBatch() -> None:
            beforeBatch()
            writes.append(True)

        write(writer, build, beforeBatch=countBatch)

    with monkeypatch.context() as patch:
        patch.setattr(settings, "KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES", limit)
        patch.setattr(GrepSource, "readBatch", staticmethod(observeRead))
        patch.setattr(GrepWriter, "writeBuild", observeWrite)
        assert legacy.run("prebuild").writtenCount == 1
    assert sum(reads) == 2000 and len(reads) > 1
    assert len(writes) > 1
    # Recompute with the default batch size and verify every stored digest and row ID.
    assert legacy.run("verify").checkedCount == 1
    with Session(legacy.engine) as db:
        assert db.scalar(select(GrepBuildReceipt.expectedCount)) == 2000


@pytest.mark.parametrize("replacement", ["LEGACY", "larger" * 1000])
def test_rejects_changed_text_between_snapshot_and_read(legacy: _Fixture, replacement: str) -> None:
    legacy.seed("a")
    source: GrepSource = GrepSource(_SCOPE, "a", "revision-a", "baseline-a")
    sessions = GrepBackfill(legacy.engine).sessions
    with sessions.begin() as db:
        versions = GrepSource.capture(db, (source,))
        db.execute(update(DocumentChunk).values(term_search_text=replacement))
    with pytest.raises(LexicalIndexError) as failure:
        with GrepStaging(versions, {source: ()}).prepare(sessions.begin):
            pytest.fail("A changed row must not reach native publication")
    assert failure.value.isRetryable


def test_rejects_an_impossible_single_record_before_loading_text(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    source: GrepSource = GrepSource(_SCOPE, "a", "revision-a", "baseline-a")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentChunk).values(term_search_text="x" * 4097))
        versions = GrepSource.capture(db, (source,))
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES", 1024)
    with pytest.raises(LexicalIndexError) as failure:
        with GrepStaging(versions, {source: ()}).prepare(lambda: pytest.fail("Unexpected database read")):
            pytest.fail("An impossible record must not reach native publication")
    assert failure.value.isSizeLimit


def test_resumes_reuses_and_reconciles_earlier_keys_and_archives(legacy: _Fixture) -> None:
    legacy.seed("b")
    legacy.seed("c")
    progress: GrepReleaseCheckpoint = legacy.run("prebuild", limit=1)
    assert progress.cursor == "b"
    original: str = legacy.receipts()["b"]
    legacy.seed("a")
    assert legacy.run("prebuild").checkedCount == 2
    assert legacy.receipts().keys() == {"b", "c"}
    with pytest.raises(LexicalIndexError):
        legacy.run("verify")
    assert legacy.run("reconcile").writtenCount == 1
    assert legacy.receipts()["b"] == original
    assert legacy.run("verify").checkedCount == 3
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentChunk).where(DocumentChunk.document_id == "b").values(sort_order=2))
        db.execute(update(Document).where(Document.document_id == "c")
                   .values(status="archived", current_indexing_build_id=None))
        db.execute(update(LexicalBuild).where(LexicalBuild.documentId == "c").values(state="retired"))
    with pytest.raises(LexicalIndexError):
        legacy.run("verify")
    legacy.run("reconcile")
    assert legacy.receipts().keys() == {"a", "b"}
    assert legacy.receipts()["b"] != original
    assert legacy.run("verify").checkedCount == 2
    assert legacy.index.countBuild("baseline-b") == 1


@pytest.mark.parametrize("change", ["earlier-key", "text", "order", "refinement", "archive", "receipt", "digest"])
def test_verify_rejects_late_changes_after_the_last_page(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    legacy.seed("b")
    legacy.run("prebuild")
    requireSettled = GrepBackfill._requireSettled

    def race(backfill: GrepBackfill) -> AbstractContextManager[Session]:
        if change == "earlier-key":
            legacy.seed("a")
        else:
            with Session(legacy.engine) as db, db.begin():
                if change == "text":
                    db.execute(update(DocumentChunk).values(term_search_text="LEGACY"))
                elif change == "order":
                    db.execute(update(DocumentChunk).values(sort_order=17))
                elif change == "refinement":
                    db.add(DocumentEnrichmentPublication(
                        id="refinement", document_id="b", job_result_id="revision-b",
                        user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, scope_id="pages:1",
                        state="published", index_uuid=db.scalar(select(LexicalNamespaceIndex.indexUuid)),
                        expected_index_count=0,
                    ))
                elif change == "archive":
                    db.execute(update(Document).values(status="archived", current_indexing_build_id=None))
                    db.execute(update(LexicalBuild).values(state="retired"))
                elif change == "receipt":
                    db.execute(update(GrepBuildReceipt).values(id=str(uuid4())))
                else:
                    db.execute(update(GrepBuildReceipt).values(sourceHash="0" * 64))
        return requireSettled(backfill)

    with monkeypatch.context() as patch:
        patch.setattr(GrepBackfill, "_requireSettled", race)
        with pytest.raises(LexicalIndexError, match="inventory changed"):
            legacy.run("verify")
    with Session(legacy.engine) as db:
        journal: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, "first")
        assert journal and journal.state == "verify" and journal.cursor == "b"
    if change in ("earlier-key", "text", "order"):
        assert legacy.run("reconcile").writtenCount == 1
        assert legacy.run("verify").state == "verify-complete"


def test_racing_change_cannot_commit_a_stale_binding(legacy: _Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy.seed("a")
    write = GrepWriter.writeBuild

    def race(writer: GrepWriter, build: GrepBuild, **options: object) -> None:
        write(writer, build, **options)
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentChunk).values(term_search_text="changed"))

    with monkeypatch.context() as patch:
        patch.setattr(GrepWriter, "writeBuild", race)
        with pytest.raises(LexicalIndexError):
            legacy.run("prebuild")
    assert legacy.receipts() == {}
    with Session(legacy.engine) as db:
        journal: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, "first")
        assert journal and journal.cursor is None and journal.failedDocumentId == "a"
        interrupted: GrepBuildReceipt = db.scalars(select(GrepBuildReceipt)).one()
        assert interrupted.state == "writing" and interrupted.cleanupAfter is not None
    legacy.run("prebuild")
    assert legacy.receipts().keys() == {"a"}
    assert legacy.run("verify").state == "verify-complete"
    with Session(legacy.engine) as db:
        retired: GrepBuildReceipt | None = db.get(GrepBuildReceipt, interrupted.id)
        assert retired and retired.state == "retired" and retired.cleanupAfter == interrupted.cleanupAfter


def test_recovery_fences_only_the_abandoned_operator(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    backfill: GrepBackfill = GrepBackfill(legacy.engine)
    lifecycle: GrepLifecycle = GrepLifecycle(backfill.sessions)
    source: GrepSource = GrepSource(_SCOPE, "a", "revision-a", "baseline-a")
    with (
        lifecycle.acquire(scope=_SCOPE, kind="backfill", native=legacy.index) as interrupted,
        lifecycle.acquire(scope=_SCOPE, kind="write", native=legacy.index) as live,
    ):
        liveOwner: str = str(uuid4())
        for lease, token in ((interrupted, "bf:" + UUID(interrupted.id).hex), (live, liveOwner)):
            GrepPublication.reserve(
                backfill.sessions, lease=lease, candidates=(GrepCandidate.compile(source, (), ()),),
                ownerToken=token, bm25IndexUuid=legacy.index.getIndexUuid(),
            )
        assert legacy.run("reconcile").writtenCount == 0
        with backfill.sessions.begin() as db:
            GrepLifecycle.requireLease(db, live)
            with pytest.raises(LexicalIndexError):
                GrepLifecycle.requireLease(db, interrupted)
            pending: GrepBuildReceipt = db.scalars(select(GrepBuildReceipt).where(
                GrepBuildReceipt.state == "writing",
            )).one()
            assert pending.ownerToken == liveOwner
            pending.cleanupAfter = db.scalar(select(func.clock_timestamp()))
        legacy.run("reconcile")
        with pytest.raises(LexicalIndexError, match="Unresolved writers"):
            legacy.run("verify")
    # A new upgrade must not rely on a grep cleanup worker running during rollback.
    legacy.run("prebuild")
    with pytest.raises(LexicalIndexError, match="Unresolved writers"):
        legacy.run("verify")
    assert legacy.run("reconcile").writtenCount == 0
    assert legacy.run("verify").state == "verify-complete"
    with backfill.sessions.begin() as db:
        assert db.scalar(select(GrepBuildReceipt.state).where(GrepBuildReceipt.ownerToken == liveOwner)) == "retired"


def test_missing_bm25_is_quarantined_without_modifying_the_index(legacy: _Fixture) -> None:
    legacy.seed("a")
    assert legacy.index.deleteBuild("baseline-a")
    with pytest.raises(LexicalIndexError):
        legacy.run("prebuild")
    assert legacy.receipts() == {}
    assert legacy.index.countBuild("baseline-a") == 0


def test_repair_replaces_an_incomplete_grep_build_and_reuses_healthy_receipts(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    original: str = legacy.receipts()["a"]
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        assert GrepWriter(native, indexUuid=native.getIndexUuid()).deleteBuild(original)
        with pytest.raises(LexicalIndexError):
            legacy.run("verify")
        assert legacy.receipts()["a"] == original
        assert legacy.run("reconcile").writtenCount == 1
        assert legacy.receipts()["a"] != original
        assert legacy.run("reconcile").writtenCount == 0
        assert legacy.run("verify").checkedCount == 1
    finally:
        native.close()


def test_a_stale_last_binding_cannot_pass_an_empty_inventory(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(Document).values(status="archived", current_indexing_build_id=None))
    with pytest.raises(LexicalIndexError):
        legacy.run("verify")
    assert legacy.run("reconcile").writtenCount == 1
    assert not legacy.receipts()
    with pytest.raises(LexicalIndexError):
        legacy.run("verify")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(LexicalBuild).values(state="retired"))
    assert legacy.run("verify").checkedCount == 0
