"""Exercise legacy retained inputs, native verification and the release journal."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
from threading import Barrier, Event
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from loguru import logger
from sqlalchemy import create_engine, event, func, select, update
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, CreateTable, DropSchema

from shared.core.config import settings
from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepcheckpoint import GrepReleaseCheckpoint
from shared.models.database.grepdocumentcheck import GrepDocumentCheck
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalinputinventory import LexicalInputInventory
from shared.models.database.lexicallease import LexicalLease
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.lexical import coordination, grepbackfill, grepstaging, maintenance, storage
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepbackfill import GrepBackfill
from shared.services.retrieval.lexical.grepcoverage import GrepCoverage, _Probe
from shared.services.retrieval.lexical.grepindex.bm25digest import Bm25Digest
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.version import GrepRowVersion
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.grepstaging import GrepStaging
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.resolution import LexicalIndexResolution
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.scoring.knowhere_hybrid import build_content_search_text, build_path_search_text
from shared.services.storage.adapters.filesystem_adapter import FileSystemStorageAdapter

_SCOPE: LexicalScope = LexicalScope(ownerId="test-backfill", namespace="test-backfill")


@dataclass(frozen=True)
class _Fixture:
    engine: Engine
    index: OpenSearchLexicalIndex

    def seed(self, document: str, scope: LexicalScope = _SCOPE) -> None:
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
            db.add(Document(document_id=document, user_id=scope.ownerId, namespace=scope.namespace,
                            current_job_result_id=revision, current_indexing_build_id=baseline))
            db.add(JobResult(id=revision, job_id=job, delivery_mode="inline", document_id=document,
                             indexing_input_key=key, indexing_input_checksum=checksum, indexing_input_compiler="test"))
            db.add(LexicalBuild(id=baseline, namespaceIndexId=scope.fingerprint, documentId=document,
                                attemptId=f"attempt-{document}", revisionId=revision, state="published",
                                unitCount=1, ownerToken="legacy"))
            db.add(DocumentChunk(id=f"row-{document}", chunk_id="chunk", document_id=document,
                                 user_id=scope.ownerId, namespace=scope.namespace, job_result_id=revision,
                                 content="legacy", term_search_text="legacy"))
        native: OpenSearchLexicalIndex = self.index if scope == _SCOPE else self._open(scope)
        try:
            LexicalCoordination(GrepBackfill(self.engine).sessions).ensureIndex(scope=scope, native=native)
            native.writeBuild(buildId=baseline, units=payload.units)
        finally:
            if native is not self.index:
                native.close()

    @staticmethod
    def _open(scope: LexicalScope) -> OpenSearchLexicalIndex:
        return OpenSearchLexicalIndex(endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=scope,
                                      indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX)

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
                      LexicalLease, GrepNamespaceIndex, GrepBuildReceipt, GrepLease, GrepReleaseCheckpoint, GrepDocumentCheck):
            connection.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))
    try:
        LexicalCoordination(GrepBackfill(engine).sessions).ensureIndex(scope=_SCOPE, native=native)
        yield _Fixture(engine, native)
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        engine.dispose()
        native._request("DELETE", f"/{prefix}*?expand_wildcards=all")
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
    monkeypatch.setattr(grepstaging, "MAXIMUM_RECORD_BYTES", 1024)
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
    assert legacy.run("prebuild").checkedCount == 3
    assert legacy.receipts().keys() == {"a", "b", "c"}
    assert legacy.run("prebuild").checkedCount == 0
    assert legacy.run("reconcile").writtenCount == 0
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

    def race(writer: GrepWriter, build: GrepBuild, *, beforeBatch: Callable[[], None] | None = None) -> None:
        write(writer, build, beforeBatch=beforeBatch)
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


@pytest.mark.parametrize("url", [
    "postgresql+psycopg2://ep-example-pooler.region.neon.tech/test",
    "postgresql+psycopg2:///test?host=ep-example-pooler.region.neon.tech",
    "postgresql+psycopg2:///test?host=direct&host=EP-EXAMPLE-POOLER.region.neon.tech:5432",
])
def test_backfill_refuses_transaction_pool_before_connecting(url: str) -> None:
    engine: Engine = create_engine(url)

    def unexpectedConnection(*args: object) -> None:
        raise AssertionError("Operator attempted to use a pooled session")

    event.listen(engine, "do_connect", unexpectedConnection)
    try:
        with pytest.raises(LexicalIndexError, match="direct"):
            GrepBackfill(engine).run(releaseId="operator", mode="verify")
    finally:
        engine.dispose()


def test_backfill_reports_lost_operator_lock(legacy: _Fixture) -> None:
    def loseLock(connection: Connection) -> None:
        connection.exec_driver_sql("SELECT pg_advisory_unlock_all()")

    event.listen(legacy.engine, "commit", loseLock, once=True)
    with pytest.raises(LexicalIndexError, match="operator lock"):
        legacy.run("prebuild")


def test_backlogged_sweeps_still_check_grep_rows(legacy: _Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    sessions = GrepBackfill(legacy.engine).sessions
    monkeypatch.setattr(maintenance, "get_sync_session_factory", lambda: sessions)
    monkeypatch.setattr(maintenance, "_releaseSettledLeases", lambda sessions: 0)
    monkeypatch.setattr(maintenance, "_claimPendingBuilds", lambda *args: None)
    maintenance.sweepLexical()
    with Session(legacy.engine) as db:
        checked: datetime | None = db.scalar(select(GrepNamespaceIndex.checkedAt))
        assert checked is not None
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        assert GrepWriter(native, indexUuid=native.getIndexUuid()).deleteBuild(legacy.receipts()["a"])
    finally:
        native.close()
    maintenance.sweepLexical()
    with Session(legacy.engine) as db:
        assert db.scalar(select(GrepNamespaceIndex.incompleteSince)) is not None
        repeated: datetime | None = db.scalar(select(GrepNamespaceIndex.checkedAt))
        assert repeated is not None and repeated > checked


def _setIndexedCharacters(native: OpenSearchLexicalIndex, identity: str, value: str) -> None:
    native._request("POST", f"/{native.indexName}/_update/{identity}?refresh=true",
                    payload={"doc": {"words": "legacy", "characters": value}})


@pytest.mark.parametrize("hasEmptyFirstBuild", [False, True])
def test_coverage_checks_a_known_match_before_releasing_quarantine(
    legacy: _Fixture, hasEmptyFirstBuild: bool,
) -> None:
    if hasEmptyFirstBuild:
        legacy.seed("a")
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-a").values(term_search_text=""))
    legacy.seed("b")
    legacy.run("prebuild")
    coverage: GrepCoverage = GrepCoverage(GrepBackfill(legacy.engine).sessions)
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        builds: dict[str, str] = legacy.receipts()
        if hasEmptyFirstBuild:
            assert native.countBuild(builds["a"]) == 1
        identity: str = GrepRecord.getIdentity(builds["b"], "row-b")

        assert coverage.checkNamespace(_SCOPE)
        # The mapping and number of rows remain correct even though the known literal no longer matches.
        _setIndexedCharacters(native, identity, "absent")
        assert native.countBuild(builds["b"]) == 1
        assert not coverage.checkNamespace(_SCOPE)
        assert not coverage.checkNamespace(_SCOPE)
        _setIndexedCharacters(native, identity, "legacy")
        assert coverage.checkNamespace(_SCOPE)
    finally:
        native.close()


def test_coverage_rechecks_a_missed_sample_retired_during_the_sweep(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.seed("b")
    legacy.run("prebuild")
    coverage: GrepCoverage = GrepCoverage(GrepBackfill(legacy.engine).sessions)
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    builds: dict[str, str] = legacy.receipts()
    countRows = coverage._countRows

    def archiveSample(lease: GrepIndexLease[OpenSearchLexicalIndex], probe: _Probe | None) -> dict[str, dict[str, int]]:
        counts = countRows(lease, probe)
        assert probe is not None
        document: str = next(key for key, value in builds.items() if value == probe.buildId)
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(Document).where(Document.document_id == document)
                       .values(status="archived", current_indexing_build_id=None))
            db.execute(update(LexicalBuild).where(LexicalBuild.documentId == document).values(state="retired"))
            db.execute(update(GrepBuildReceipt).where(GrepBuildReceipt.id == probe.buildId).values(state="retired"))
        monkeypatch.setattr(coverage, "_countRows", countRows)
        return counts

    identities: dict[str, str] = {
        document: GrepRecord.getIdentity(buildId, f"row-{document}") for document, buildId in builds.items()
    }
    try:
        for identity in identities.values():
            _setIndexedCharacters(native, identity, "absent")
        assert not coverage.checkNamespace(_SCOPE)
        monkeypatch.setattr(coverage, "_countRows", archiveSample)
        assert not coverage.checkNamespace(_SCOPE)
        remaining, = legacy.receipts()
        _setIndexedCharacters(native, identities[remaining], "legacy")
        assert coverage.checkNamespace(_SCOPE)
    finally:
        native.close()


def test_expired_coverage_reports_skips_and_age(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    coverage: GrepCoverage = GrepCoverage(GrepBackfill(legacy.engine).sessions)
    warnings: list[str] = []
    sink: int = logger.add(lambda message: warnings.append(str(message)), level="WARNING", format="{message}")
    try:
        assert coverage.checkIndexes(0) == 0
        assert coverage.checkNamespace(_SCOPE)
        assert coverage.checkIndexes(0) == 0
    finally:
        logger.remove(sink)
    skipped: list[str] = [line for line in warnings if "skipped=1" in line]
    assert len(skipped) == 2
    assert "never_checked=1" in skipped[0]
    assert "never_checked=0" in skipped[1] and "oldest_age_seconds=" in skipped[1]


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


_FIRST_BODY: str = "Alpha [SAME-AS Intro p1]\n[SAME-AS Intro p3]"


def _seedSharedPages(legacy: _Fixture, *, hasTitle: bool = True, chunkType: str = "page") -> tuple[LexicalUnit, ...]:
    legacy.seed("pages")
    scope = DocumentPublicationScope(_SCOPE.ownerId, _SCOPE.namespace, "pages", "revision-pages", None)
    texts: dict[str, str] = {"first": _FIRST_BODY, "second": "Beta [SAME-AS Appendix p2]"}
    with Session(legacy.engine) as db, db.begin():
        db.add(DocumentEnrichmentPublication(
            id="refinement", document_id=scope.document_id, job_result_id=scope.job_result_id,
            user_id=scope.user_id, namespace=scope.namespace, scope_id="pages:1", state="published",
            index_uuid=legacy.index.getIndexUuid(), expected_index_count=len(texts),
        ))
        for order, (section, content) in enumerate(texts.items()):
            db.add(DocumentSection(
                section_id=section, document_id=scope.document_id, job_result_id=scope.job_result_id,
                user_id=scope.user_id, namespace=scope.namespace, section_path=section,
                section_title=section if hasTitle else "", sort_order=order,
            ))
            db.add(DocumentChunk(
                id=f"row-{section}", chunk_id=f"chunk-{section}", section_id=section, chunk_type=chunkType,
                document_id=scope.document_id, job_result_id=scope.job_result_id, user_id=scope.user_id,
                namespace=scope.namespace, enrichment_attempt_id="refinement", content=content,
                term_search_text=content, sort_order=order,
            ))
    ((_, current),) = AdditivePublication.preparePublishedInputs(GrepBackfill(legacy.engine).sessions, scope=scope)
    assert {unit.sectionId: unit.contentTokens for unit in current} == {
        "first": build_content_search_text("Alpha"), "second": build_content_search_text("Beta"),
    }
    # Before 4c2c574e both page and text chunks retained their pointers.
    return tuple(unit.model_copy(update={"contentTokens": build_content_search_text(texts[unit.sectionId])})
                 for unit in current)


@pytest.mark.parametrize("chunkType", ["page", "text"])
@pytest.mark.parametrize("hasTitle", [True, False])
def test_backfills_historical_page_pointers_without_rewriting_bm25(
    legacy: _Fixture, hasTitle: bool, chunkType: str,
) -> None:
    published = _seedSharedPages(legacy, hasTitle=hasTitle, chunkType=chunkType)
    if not hasTitle:
        published = tuple(unit.model_copy(update={
            "pathTokens": build_path_search_text(section_title=text),
        }) for unit, text in zip(published, (_FIRST_BODY, "Beta [SAME-AS Appendix p2]"), strict=True))
    legacy.index.writeBuild(buildId="refinement", units=published)
    assert legacy.run("prebuild").writtenCount == 1
    assert legacy.run("reconcile").writtenCount == 0
    assert legacy.run("handover").writtenCount == 0
    assert legacy.run("verify").checkedCount == 1
    verifyBm25Build(legacy.index, buildId="refinement", units=published)
    with Session(legacy.engine) as db:
        assert db.scalar(select(GrepBuildReceipt.bm25Hash).where(
            GrepBuildReceipt.attemptId == "refinement", GrepBuildReceipt.state == "published",
        )) == Bm25Digest.hashUnits(published)


def _seedPointerParent(legacy: _Fixture, *, chunkType: str) -> tuple[LexicalUnit, ...]:
    _seedSharedPages(legacy, chunkType=chunkType)
    pointer: str = "[SAME-AS Intro p1]"
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentSection).where(DocumentSection.section_id == "second").values(
            parent_section_id="first", section_path="first / second",
        ))
        db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-first").values(
            content=pointer, term_search_text=pointer,
        ))
    scope = DocumentPublicationScope(_SCOPE.ownerId, _SCOPE.namespace, "pages", "revision-pages", None)
    ((_, current),) = AdditivePublication.preparePublishedInputs(GrepBackfill(legacy.engine).sessions, scope=scope)
    assert [unit.unitId for unit in current] == ["second"]
    leaf = current[0].model_copy(update={"contentTokens": build_content_search_text("Beta [SAME-AS Appendix p2]")})
    parent = LexicalUnit(
        documentId="pages", revisionId="revision-pages", unitId="first__self", sectionId="first",
        sectionPath="first", sortOrder=1, contentTokens=build_content_search_text(pointer),
        pathTokens=build_path_search_text(section_path="first", section_title="first"),
    )
    return leaf, parent


@pytest.mark.parametrize("chunkType", ["page", "text"])
def test_backfills_historical_pointer_only_parent_without_changing_live_units(legacy: _Fixture, chunkType: str) -> None:
    published = _seedPointerParent(legacy, chunkType=chunkType)
    legacy.index.writeBuild(buildId="refinement", units=published)
    assert legacy.run("prebuild").writtenCount == 1
    assert legacy.run("reconcile").writtenCount == 0
    assert legacy.run("handover").writtenCount == 0
    assert legacy.run("verify").checkedCount == 1
    verifyBm25Build(legacy.index, buildId="refinement", units=published)
    with Session(legacy.engine) as db:
        assert db.scalar(select(GrepBuildReceipt.bm25Hash).where(
            GrepBuildReceipt.attemptId == "refinement", GrepBuildReceipt.state == "published",
        )) == Bm25Digest.hashUnits(published)
    scope = DocumentPublicationScope(_SCOPE.ownerId, _SCOPE.namespace, "pages", "revision-pages", None)
    ((_, live),) = AdditivePublication.preparePublishedInputs(GrepBackfill(legacy.engine).sessions, scope=scope)
    assert [(unit.unitId, unit.contentTokens) for unit in live] == [("second", build_content_search_text("Beta"))]


@pytest.mark.parametrize("damage", [
    "missing-parent", "changed-parent", "wrong-count", "missing-leaf", "marked", "current-only", "real-text",
])
@pytest.mark.parametrize("chunkType", ["page", "text"])
def test_rejects_unverified_historical_parent(legacy: _Fixture, damage: str, chunkType: str) -> None:
    leaf, parent = _seedPointerParent(legacy, chunkType=chunkType)
    published: tuple[LexicalUnit, ...] = (leaf, parent)
    if damage == "missing-parent":
        published = (leaf,)
    elif damage == "current-only":
        # Even an exact native match for the shorter current build contradicts the published count.
        published = (leaf.model_copy(update={"contentTokens": build_content_search_text("Beta")}),)
    elif damage == "real-text":
        # Removing a pointer can also leave a body equal to the title. This is not pointer-only.
        body: str = "first [SAME-AS Intro p1]"
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-first").values(content=body))
        published = (leaf, parent.model_copy(update={"contentTokens": build_content_search_text(body)}))
    elif damage == "changed-parent":
        published = (leaf, parent.model_copy(update={"sectionId": "other"}))
    elif damage == "missing-leaf":
        published = (parent,)
    elif damage == "wrong-count":
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentEnrichmentPublication).where(
                DocumentEnrichmentPublication.id == "refinement",
            ).values(expected_index_count=3))
    elif damage == "marked":
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-first").values(
                content="[SAME-AS Intro p1]\n[PAGE 2]",
            ))
    legacy.index.writeBuild(buildId="refinement", units=published)
    with pytest.raises(BuildMismatch):
        legacy.run("prebuild")
    assert legacy.receipts() == {}
    with Session(legacy.engine) as db:
        assert db.get(GrepDocumentCheck, "pages") is None


def test_rejects_historical_pointer_in_table(legacy: _Fixture) -> None:
    published = _seedSharedPages(legacy, chunkType="text")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-first").values(chunk_type="table"))
    legacy.index.writeBuild(buildId="refinement", units=published)
    with pytest.raises(BuildMismatch, match="Marked pages"):
        legacy.run("prebuild")
    assert legacy.receipts() == {}


@pytest.mark.parametrize("damage", ["mixed", "mixed-fields", "missing", "tokens", "path", "marked"])
@pytest.mark.parametrize("chunkType", ["page", "text"])
def test_rejects_partial_or_unrelated_historical_matches(legacy: _Fixture, damage: str, chunkType: str) -> None:
    # An untitled leaf derives path tokens from its body. A historical body
    # paired with the current path must not be accepted as either full build.
    published = _seedSharedPages(legacy, hasTitle=damage != "mixed-fields", chunkType=chunkType)
    first, second = published
    if damage == "mixed":
        # Each row matches a known rule, but no single rule matches this build.
        published = (first, second.model_copy(update={"contentTokens": build_content_search_text("Beta")}))
    elif damage == "missing":
        published = (first,)
    elif damage == "tokens":
        published = (first, second.model_copy(update={"contentTokens": second.contentTokens + " extra"}))
    elif damage == "path":
        published = (first.model_copy(update={"pathTokens": "wrong"}), second)
    elif damage == "marked":
        marked: str = _FIRST_BODY + "\n[PAGE 2]"
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(DocumentChunk).where(DocumentChunk.id == "row-first").values(content=marked))
        published = (first.model_copy(update={"contentTokens": build_content_search_text(marked)}), second)
    legacy.index.writeBuild(buildId="refinement", units=published)
    with pytest.raises(BuildMismatch):
        legacy.run("prebuild")
    assert legacy.receipts() == {}
    with Session(legacy.engine) as db:
        assert db.get(GrepDocumentCheck, "pages") is None
        checkpoint = db.get(GrepReleaseCheckpoint, "first")
        assert checkpoint is not None and checkpoint.checkedCount == 0 and checkpoint.errorType == "BuildMismatch"


@pytest.mark.parametrize("chunkType", ["page", "text"])
def test_rejects_replacing_verified_current_tokens_with_historical_tokens(legacy: _Fixture, chunkType: str) -> None:
    historical = _seedSharedPages(legacy, chunkType=chunkType)
    scope = DocumentPublicationScope(_SCOPE.ownerId, _SCOPE.namespace, "pages", "revision-pages", None)
    ((_, current),) = AdditivePublication.preparePublishedInputs(GrepBackfill(legacy.engine).sessions, scope=scope)
    legacy.index.writeBuild(buildId="refinement", units=current)
    assert legacy.run("prebuild").writtenCount == 1
    assert legacy.index.deleteBuild("refinement")
    legacy.index.writeBuild(buildId="refinement", units=historical)
    with pytest.raises(BuildMismatch, match="verified receipt"):
        legacy.run("reconcile")
    with Session(legacy.engine) as db:
        assert db.scalar(select(GrepBuildReceipt.bm25Hash).where(
            GrepBuildReceipt.attemptId == "refinement", GrepBuildReceipt.state == "published",
        )) == Bm25Digest.hashUnits(current)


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


def test_reconcile_retires_multiple_previous_namespaces_in_one_update(legacy: _Fixture) -> None:
    for document in ("a", "b", "c"):
        legacy.seed(document, LexicalScope(ownerId=_SCOPE.ownerId, namespace=f"old-{document}"))
    legacy.run("prebuild")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(Document).values(status="archived", current_indexing_build_id=None))
        db.execute(update(LexicalBuild).values(state="retired"))
        db.execute(update(GrepBuildReceipt).values(documentId="a"))

    updates: list[str] = []

    def observe(connection: Connection, cursor: object, statement: str, *args: object) -> None:
        if statement.startswith("UPDATE grep_build_receipts") and "cleanup_after=" in statement:
            updates.append(statement)

    event.listen(legacy.engine, "before_cursor_execute", observe)
    try:
        assert legacy.run("reconcile").writtenCount == 1
        assert not legacy.receipts()
        assert len(updates) == 1
    finally:
        event.remove(legacy.engine, "before_cursor_execute", observe)


def _changeAfterPrebuild(legacy: _Fixture) -> None:
    for document in ("a", "b", "c", "d"):
        legacy.seed(document)
    assert legacy.run("prebuild").writtenCount == 4
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(DocumentChunk).where(DocumentChunk.document_id == "a").values(term_search_text="edited"))
        db.execute(update(Document).where(Document.document_id == "c")
                   .values(status="archived", current_indexing_build_id=None))
        db.execute(update(LexicalBuild).where(LexicalBuild.documentId == "c").values(state="retired"))
    legacy.seed("e")


def test_handover_verifies_all_documents_but_only_changes_stale_selections(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _changeAfterPrebuild(legacy)
    original: dict[str, str] = legacy.receipts()
    reads: set[str] = set()
    verify = GrepWriter.verifyBuild

    def observe(writer: GrepWriter, build: GrepBuild) -> None:
        verify(writer, build)
        reads.add(build.documentId)

    with monkeypatch.context() as patch:
        patch.setattr(GrepWriter, "verifyBuild", observe)
        handover: GrepReleaseCheckpoint = legacy.run("handover")
    assert (handover.state, handover.checkedCount, handover.writtenCount) == ("handover-complete", 5, 3)
    assert reads == {"a", "b", "d", "e"}
    current: dict[str, str] = legacy.receipts()
    assert current.keys() == {"a", "b", "d", "e"}
    assert current["a"] != original["a"] and current["b"] == original["b"]
    with Session(legacy.engine) as db:
        assert not db.scalars(select(GrepNamespaceIndex.incompleteSince)).one()
    assert legacy.run("verify").checkedCount == 4
    assert legacy.run("handover").checkedCount == 4


@pytest.mark.parametrize("change", ["text", "earlier-key", "archive", "receipt", "writer"])
def test_handover_rejects_a_write_during_the_freeze(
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
                elif change == "archive":
                    db.execute(update(Document).values(status="archived", current_indexing_build_id=None))
                    db.execute(update(LexicalBuild).values(state="retired"))
                elif change == "receipt":
                    db.execute(update(GrepBuildReceipt).values(sourceHash="0" * 64))
                else:
                    db.add(LexicalBuild(id="late", namespaceIndexId=_SCOPE.fingerprint, documentId="b",
                                        attemptId="late", revisionId="late", state="writing", unitCount=1,
                                        ownerToken="late"))
        return requireSettled(backfill)

    with monkeypatch.context() as patch:
        patch.setattr(GrepBackfill, "_requireSettled", race)
        with pytest.raises(LexicalIndexError):
            legacy.run("handover")
    if change == "writer":
        with Session(legacy.engine) as db, db.begin():
            db.execute(update(LexicalBuild).where(LexicalBuild.id == "late").values(state="retired"))
    assert legacy.run("handover").state == "handover-complete"
    assert legacy.run("verify").state == "verify-complete"


def test_handover_rejects_a_late_change_to_a_pending_document(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.seed("b")
    legacy.seed("c")
    write = GrepWriter.writeBuild
    writes: list[str] = []

    def writeThenEdit(writer: GrepWriter, build: GrepBuild, *, beforeBatch: Callable[[], None]) -> None:
        writes.append(build.documentId)
        write(writer, build, beforeBatch=beforeBatch)
        if len(writes) == 1:
            with Session(legacy.engine) as db, db.begin():
                db.execute(update(DocumentChunk).where(DocumentChunk.document_id == "b")
                           .values(term_search_text="late text"))

    with monkeypatch.context() as patch:
        patch.setattr(GrepWriter, "writeBuild", writeThenEdit)
        with pytest.raises(LexicalIndexError, match="changed during"):
            legacy.run("handover")
    assert writes == ["a"]
    assert set(legacy.receipts()) == {"a"}
    assert legacy.run("handover").state == "handover-complete"
    assert legacy.run("verify").checkedCount == 3


def test_parallel_handover_rereads_checked_builds_without_republishing(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for document in ("a", "b", "c"):
        legacy.seed(document)
    legacy.run("prebuild")
    receipts: dict[str, str] = legacy.receipts()
    pair: Barrier = Barrier(2, timeout=10)
    thirdStarted: Event = Event()
    reads: list[str] = []
    verify = GrepWriter.verifyBuild

    def observe(writer: GrepWriter, build: GrepBuild) -> None:
        reads.append(build.documentId)
        if build.documentId in ("a", "b"):
            pair.wait()
        if build.documentId == "b":
            # Completing a must free a slot even though b still holds its lease.
            assert thirdStarted.wait(timeout=10)
        if build.documentId == "c":
            thirdStarted.set()
        verify(writer, build)

    monkeypatch.setattr(GrepWriter, "verifyBuild", observe)
    result: GrepReleaseCheckpoint = GrepBackfill(legacy.engine).run(
        releaseId="parallel", mode="handover", intervalSeconds=0, handoverWorkers=2,
    )
    assert sorted(reads) == ["a", "b", "c"]
    assert (result.state, result.cursor, result.checkedCount, result.writtenCount) == ("handover-complete", "c", 3, 0)
    assert legacy.receipts() == receipts


@pytest.mark.parametrize("damage", ["bm25", "grep"])
def test_parallel_handover_blocks_on_missing_native_rows_before_a_repair(legacy: _Fixture, damage: str) -> None:
    for document in ("a", "b", "c"):
        legacy.seed(document)
    legacy.run("prebuild")
    receipts: dict[str, str] = legacy.receipts()
    legacy.seed("d")
    if damage == "bm25":
        assert legacy.index.deleteBuild("baseline-b")
    else:
        native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
        try:
            assert GrepWriter(native, indexUuid=native.getIndexUuid()).deleteBuild(receipts["b"])
        finally:
            native.close()

    with pytest.raises(LexicalIndexError):
        GrepBackfill(legacy.engine).run(releaseId="broken", mode="handover", intervalSeconds=0, handoverWorkers=3)
    assert legacy.receipts() == receipts
    with Session(legacy.engine) as db:
        checkpoint: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, "broken")
        assert checkpoint is not None and checkpoint.state == "handover"
        assert (checkpoint.cursor, checkpoint.checkedCount, checkpoint.failedDocumentId) == ("a", 1, "b")
        assert db.scalar(select(func.count()).select_from(GrepLease)) == 0


def test_parallel_handover_rejects_changed_source_and_restarts_at_first_document(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.seed("b")
    legacy.run("prebuild")
    receipts: dict[str, str] = legacy.receipts()
    reads: list[str] = []
    verify = GrepWriter.verifyBuild

    def editAfterRead(writer: GrepWriter, build: GrepBuild) -> None:
        verify(writer, build)
        reads.append(build.documentId)
        if build.documentId == "b" and reads.count("b") == 1:
            with Session(legacy.engine) as db, db.begin():
                db.execute(update(DocumentChunk).where(DocumentChunk.document_id == "b")
                           .values(term_search_text="concurrent edit"))

    monkeypatch.setattr(GrepWriter, "verifyBuild", editAfterRead)
    command: GrepBackfill = GrepBackfill(legacy.engine)
    with pytest.raises(LexicalIndexError):
        command.run(releaseId="first", mode="handover", intervalSeconds=0, handoverWorkers=2)
    assert legacy.receipts() == receipts
    result: GrepReleaseCheckpoint = command.run(releaseId="first", mode="handover", intervalSeconds=0, handoverWorkers=2)
    assert reads.count("a") == 2
    assert result.state == "handover-complete" and result.checkedCount == 2 and result.writtenCount == 1
    assert legacy.receipts()["a"] == receipts["a"]
    assert legacy.receipts()["b"] != receipts["b"]


@pytest.mark.parametrize(("mode", "workers", "interval"), [
    ("handover", 0, 0), ("handover", 9, 0), ("handover", 2, 0.1),
    ("prebuild", 2, 0), ("reconcile", 2, 0), ("verify", 2, 0),
])
def test_rejects_unsafe_handover_concurrency_before_changing_the_journal(
    legacy: _Fixture, mode: str, workers: int, interval: float,
) -> None:
    with pytest.raises(ValueError):
        GrepBackfill(legacy.engine).run(
            releaseId="invalid", mode=mode, intervalSeconds=interval, handoverWorkers=workers,
        )
    with Session(legacy.engine) as db:
        assert db.get(GrepReleaseCheckpoint, "invalid") is None


def test_parallel_handover_checks_open_pairs_before_reopening_an_idle_namespace(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for document in ("a", "b", "c"):
        legacy.seed(document)
    warm: LexicalScope = LexicalScope(ownerId=_SCOPE.ownerId, namespace="warm")
    legacy.seed("d", warm)
    legacy.run("prebuild")
    receipts: dict[str, str] = legacy.receipts()
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(LexicalNamespaceIndex).where(LexicalNamespaceIndex.id == _SCOPE.fingerprint)
                   .values(lastUsedAt=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    with monkeypatch.context() as patch:
        patch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 4)
        patch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 3)
        GrepBackfill(legacy.engine)._maintainIndexes()
    with Session(legacy.engine) as db:
        assert db.scalar(select(LexicalNamespaceIndex.state).where(
            LexicalNamespaceIndex.id == _SCOPE.fingerprint)) == "closed"

    reads: list[str] = []
    verify = GrepWriter.verifyBuild
    ready: Event = Event()
    load = LexicalInputStorage.load

    def read(storage: LexicalInputStorage, *, key: str, checksum: str) -> LexicalInput:
        payload: LexicalInput = load(storage, key=key, checksum=checksum)
        if payload.units[0].documentId in ("b", "c"):
            assert ready.is_set()
        return payload

    def observe(writer: GrepWriter, build: GrepBuild) -> None:
        verify(writer, build)
        reads.append(build.documentId)
        if build.documentId == "a":
            ready.set()

    monkeypatch.setattr(LexicalInputStorage, "load", read)
    monkeypatch.setattr(GrepWriter, "verifyBuild", observe)
    journal: GrepReleaseCheckpoint = GrepBackfill(legacy.engine).run(
        releaseId="parallel", mode="handover", intervalSeconds=0, handoverWorkers=3,
    )
    assert reads[:2] == ["d", "a"] and sorted(reads[2:]) == ["b", "c"]
    assert journal.state == "handover-complete" and journal.checkedCount == 4
    assert legacy.receipts() == receipts


def test_handover_rejects_missing_rows_with_unchanged_uuid(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        identity: str = native.getIndexUuid()
        assert GrepWriter(native, indexUuid=identity).deleteBuild(legacy.receipts()["a"])
        assert native.getIndexUuid() == identity
    finally:
        native.close()
    with pytest.raises(LexicalIndexError):
        legacy.run("handover")
    assert legacy.run("reconcile").writtenCount == 1
    assert legacy.run("verify").checkedCount == 1


def test_handover_requires_every_checked_index_on_the_node(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        native._request("DELETE", f"/{native.indexName}")
    finally:
        native.close()
    with pytest.raises(LexicalIndexError, match="missing or replaced"):
        legacy.run("handover")


def test_handover_rereads_a_namespace_that_failed_its_coverage_check(legacy: _Fixture) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    original: str = legacy.receipts()["a"]
    native: OpenSearchLexicalIndex = legacy.index.forGrep(_SCOPE)
    try:
        assert GrepWriter(native, indexUuid=native.getIndexUuid()).deleteBuild(original)
    finally:
        native.close()
    assert not GrepCoverage(GrepBackfill(legacy.engine).sessions).checkNamespace(_SCOPE)
    assert legacy.run("handover").writtenCount == 1
    assert legacy.receipts()["a"] != original
    assert legacy.run("verify").checkedCount == 1


def test_a_document_edited_while_it_is_read_is_not_recorded(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    verify = GrepWriter.verifyBuild

    def race(writer: GrepWriter, build: GrepBuild) -> None:
        verify(writer, build)
        with Session(legacy.engine) as db, db.begin():
            db.add(DocumentSection(section_id="late", document_id="a", job_result_id="revision-a",
                                   user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace,
                                   section_path="late", section_title="late", section_level=1, sort_order=1))

    with monkeypatch.context() as patch:
        patch.setattr(GrepWriter, "verifyBuild", race)
        with pytest.raises(LexicalIndexError):
            legacy.run("prebuild")
    assert legacy.run("prebuild").checkedCount == 1


def test_builds_one_namespace_at_a_time_and_closes_idle_indexes(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scopes: list[LexicalScope] = [LexicalScope(ownerId="test-backfill", namespace=f"library-{i}") for i in range(6)]
    for i in range(12):
        legacy.seed(f"doc-{i:02}", scopes[i % 6])
    # Six libraries need twelve indexes, twice the limit.
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 6)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 5)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 2)
    order: list[str] = []
    capture = GrepSource.capture.__func__

    def observe(cls: type[GrepSource], db: Session, sources: tuple[GrepSource, ...], **options: object) -> object:
        order.append(sources[0].scope.namespace)
        return capture(cls, db, sources, **options)

    with monkeypatch.context() as patch:
        patch.setattr(GrepSource, "capture", classmethod(observe))
        assert legacy.run("prebuild").checkedCount == 12
    assert order == sorted(order) and len(set(order)) == 6
    with Session(legacy.engine) as db:
        states = [*db.scalars(select(GrepNamespaceIndex.state)), *db.scalars(select(LexicalNamespaceIndex.state))]
        assert states.count("open") <= 6 and states.count("closed") >= 7
    opened: list[str] = []
    setIndexOpen = OpenSearchLexicalIndex.setIndexOpen

    def countOpens(native: OpenSearchLexicalIndex, *, isOpen: bool, operationId: str, timeoutSeconds: float) -> None:
        if isOpen:
            opened.append(native.indexName)
        setIndexOpen(native, isOpen=isOpen, operationId=operationId, timeoutSeconds=timeoutSeconds)

    with monkeypatch.context() as patch:
        patch.setattr(OpenSearchLexicalIndex, "setIndexOpen", countOpens)
        assert legacy.run("handover").checkedCount == 12
    assert opened and len(opened) == len(set(opened))


@pytest.mark.parametrize("operation", ("setIndexOpen", "writeBuild"))
def test_an_unanswered_request_is_settled_and_repeated(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    legacy.seed("doc-first")
    legacy.run("prebuild")
    legacy.seed("doc-second")
    with Session(legacy.engine) as db, db.begin():
        db.execute(update(LexicalNamespaceIndex).values(lastUsedAt=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        db.execute(update(GrepNamespaceIndex).values(lastUsedAt=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 2)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 0)
    owner: type = OpenSearchLexicalIndex if operation == "setIndexOpen" else GrepWriter
    original = getattr(owner, operation)
    lost: list[str] = []

    def loseAnswer(*args: object, **options: object) -> object:
        result: object = original(*args, **options)
        if not lost and options.get("isOpen", True):
            lost.append(operation)
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True,
                                    hasUnknownOutcome=True, isTimeout=True)
        return result

    monkeypatch.setattr(owner, operation, loseAnswer)
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)
    # The unanswered attempt neither stops the frozen step nor leaves a writer that blocks its completion.
    assert legacy.run("handover").state == "handover-complete"
    assert lost == [operation]


def _prepareIdleIndexes(legacy: _Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy.seed("doc-first")
    legacy.run("prebuild")
    with Session(legacy.engine) as db, db.begin():
        for registry in (LexicalNamespaceIndex, GrepNamespaceIndex):
            db.execute(update(registry).values(lastUsedAt=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 2)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 0)
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)


@pytest.mark.parametrize("hasUnregisteredIndex", [False, True])
def test_verify_checks_acknowledged_closes_without_a_retry_pause_or_redundant_reads(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, hasUnregisteredIndex: bool,
) -> None:
    _prepareIdleIndexes(legacy, monkeypatch)
    if hasUnregisteredIndex:
        # After the first close, the registry alone cannot prove that occupancy still exceeds one.
        extra: OpenSearchLexicalIndex = legacy.index.forScope(LexicalScope(ownerId="other", namespace="unregistered"))
        try:
            extra.createIndex()
        finally:
            extra.close()
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 3)
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 1)
    waits: list[float] = []
    closed: list[str] = []
    inventories: list[str] = []
    inspected: list[str] = []
    getSnapshot = OpenSearchLexicalIndex.getLifecycleSnapshot
    setIndexOpen = OpenSearchLexicalIndex.setIndexOpen

    def readSnapshot(self: OpenSearchLexicalIndex, *, isExact: bool, timeoutSeconds: float) -> NativeLifecycleSnapshot:
        if len(closed) < 2:
            if not isExact:
                inventories.append(self.indexName)
            elif self.indexName not in closed:
                inspected.append(self.indexName)
        return getSnapshot(self, isExact=isExact, timeoutSeconds=timeoutSeconds)

    def recordClose(self: OpenSearchLexicalIndex, *, isOpen: bool, operationId: str, timeoutSeconds: float) -> None:
        setIndexOpen(self, isOpen=isOpen, operationId=operationId, timeoutSeconds=timeoutSeconds)
        if not isOpen:
            closed.append(self.indexName)

    monkeypatch.setattr(OpenSearchLexicalIndex, "getLifecycleSnapshot", readSnapshot)
    monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", recordClose)
    monkeypatch.setattr(coordination, "time", SimpleNamespace(monotonic=time.monotonic, sleep=waits.append))
    assert legacy.run("verify").state == "verify-complete"
    assert len(set(closed)) == 2
    assert waits == []
    assert inspected == closed
    assert len(inventories) == (2 if hasUnregisteredIndex else 1)


@pytest.mark.parametrize("lostResponse", [True, False])
def test_verify_rechecks_a_delayed_close_and_protects_a_new_lease_during_turnover(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, lostResponse: bool,
) -> None:
    _prepareIdleIndexes(legacy, monkeypatch)
    lifecycle: GrepLifecycle = GrepLifecycle(GrepBackfill(legacy.engine).sessions)
    waits: list[float] = []
    requests: list[str] = []
    setIndexOpen = OpenSearchLexicalIndex.setIndexOpen

    def delayClose(self: OpenSearchLexicalIndex, *, isOpen: bool, operationId: str, timeoutSeconds: float) -> None:
        if isOpen:
            setIndexOpen(self, isOpen=True, operationId=operationId, timeoutSeconds=timeoutSeconds)
            return
        requests.append(self.indexName)
        if len(requests) == 1 and not lostResponse:
            # The response arrived, but the node still reports the target open.
            return
        setIndexOpen(self, isOpen=False, operationId=operationId, timeoutSeconds=timeoutSeconds)
        if self.indexName == legacy.index.indexName:
            leases.enter_context(lifecycle.acquire(scope=_SCOPE, kind="verify", native=legacy.index))
            if lostResponse:
                raise LexicalIndexError("Close response lost", isRetryable=True, hasUnknownOutcome=True)

    monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", delayClose)
    monkeypatch.setattr(coordination, "time", SimpleNamespace(monotonic=time.monotonic, sleep=waits.append))
    with ExitStack() as leases:
        assert legacy.run("verify").state == "verify-complete"
    assert requests == [legacy.index.indexName] * (1 if lostResponse else 2)
    assert waits == [0.5]


def test_an_open_that_lands_after_its_index_was_settled_is_repeated(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepareIdleIndexes(legacy, monkeypatch)
    setIndexOpen: Callable[..., None] = OpenSearchLexicalIndex.setIndexOpen
    resolveDue: Callable[[LexicalIndexResolution, float], int] = LexicalIndexResolution.resolveDue
    delayed: list[Callable[[], None]] = []
    landed: list[bool] = []

    def holdFirstOpen(self: OpenSearchLexicalIndex, *, isOpen: bool, operationId: str, timeoutSeconds: float) -> None:
        if isOpen and self.indexName == legacy.index.indexName and not delayed:
            delayed.append(lambda: setIndexOpen(legacy.index, isOpen=True, operationId=operationId,
                                                timeoutSeconds=timeoutSeconds))
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True,
                                    hasUnknownOutcome=True, isTimeout=True)
        setIndexOpen(self, isOpen=isOpen, operationId=operationId, timeoutSeconds=timeoutSeconds)

    def settleThenLand(self: LexicalIndexResolution, deadline: float) -> int:
        resolved: int = resolveDue(self, deadline)
        if delayed and not landed:
            landed.append(True)
            delayed[0]()
        return resolved

    monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", holdFirstOpen)
    monkeypatch.setattr(LexicalIndexResolution, "resolveDue", settleThenLand)
    assert legacy.run("verify").state == "verify-complete"
    assert landed == [True]


@pytest.mark.parametrize("lostAnswers", [4, 5])
def test_verify_settles_each_unanswered_open_and_stops_after_five_attempts(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, lostAnswers: int,
) -> None:
    _prepareIdleIndexes(legacy, monkeypatch)
    setIndexOpen: Callable[..., None] = OpenSearchLexicalIndex.setIndexOpen
    operations: list[str] = []

    def loseOpenAnswer(self: OpenSearchLexicalIndex, *, isOpen: bool, operationId: str, timeoutSeconds: float) -> None:
        setIndexOpen(self, isOpen=isOpen, operationId=operationId, timeoutSeconds=timeoutSeconds)
        if self.indexName != legacy.index.indexName:
            return
        operations.append("open" if isOpen else "close")
        if isOpen and operations.count("open") <= lostAnswers:
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True,
                                    hasUnknownOutcome=True, isTimeout=True)

    monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", loseOpenAnswer)
    if lostAnswers == 4:
        assert legacy.run("verify").state == "verify-complete"
    else:
        with pytest.raises(LexicalIndexError) as failure:
            legacy.run("verify")
        assert failure.value.hasUnknownOutcome
        with Session(legacy.engine) as db:
            journal: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, "first")
            assert journal and journal.state == "verify" and journal.checkedCount == 0
            assert journal.failedDocumentId == "doc-first" and journal.cursor is None
    # The idle sweep closes the index first. Each further close settles one lost answer.
    assert operations == ["close", "open"] * 5


def _observeGrepSnapshot(monkeypatch: pytest.MonkeyPatch, onSnapshot: Callable[[float], None]) -> None:
    getSnapshot = OpenSearchLexicalIndex.getLifecycleSnapshot

    def readSnapshot(self: OpenSearchLexicalIndex, *, isExact: bool, timeoutSeconds: float) -> NativeLifecycleSnapshot:
        snapshot: NativeLifecycleSnapshot = getSnapshot(self, isExact=isExact, timeoutSeconds=timeoutSeconds)
        if isExact and GrepIdentity.isGrepName(self.indexName):
            onSnapshot(timeoutSeconds)
        return snapshot

    monkeypatch.setattr(OpenSearchLexicalIndex, "getLifecycleSnapshot", readSnapshot)


def test_verify_reports_slow_grep_admission_before_it_needs_a_retry(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    elapsed: float = 0

    def delaySnapshot(timeoutSeconds: float) -> None:
        nonlocal elapsed
        elapsed += 4.6

    monkeypatch.setattr(coordination, "time", SimpleNamespace(monotonic=lambda: elapsed))
    _observeGrepSnapshot(monkeypatch, delaySnapshot)
    warnings: list[str] = []
    sink: int = logger.add(lambda message: warnings.append(str(message)), level="WARNING", format="{message}")
    try:
        assert legacy.run("verify").state == "verify-complete"
    finally:
        logger.remove(sink)
    assert any("lexical.index.admission role=grep outcome=admitted elapsed_ms=4600 budget_ms=5000" in warning
               for warning in warnings)


@pytest.mark.parametrize("timeouts", [4, 5])
def test_verify_retries_expired_admission_within_the_five_document_attempts(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, timeouts: int,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    receipts: dict[str, str] = legacy.receipts()
    waits: list[float] = []
    elapsed: float = 0
    attempts: int = 0

    def delayAdmission(timeoutSeconds: float) -> None:
        nonlocal elapsed, attempts
        attempts += 1
        if attempts <= timeouts:
            # The snapshot arrives too late to start the next admission transaction.
            elapsed += timeoutSeconds + 1

    monkeypatch.setattr(coordination, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed))
    monkeypatch.setattr(grepbackfill, "time", SimpleNamespace(monotonic=time.monotonic, sleep=waits.append))
    _observeGrepSnapshot(monkeypatch, delayAdmission)
    if timeouts == 4:
        result: GrepReleaseCheckpoint = legacy.run("verify")
        assert result.state == "verify-complete" and result.checkedCount == 1 and result.writtenCount == 0
    else:
        with pytest.raises(LexicalIndexError, match="Native index admission timed out"):
            legacy.run("verify")
        with Session(legacy.engine) as db:
            journal: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, "first")
            assert journal and journal.state == "verify" and journal.checkedCount == 0
            assert journal.failedDocumentId == "a" and journal.cursor is None
    assert attempts == 5
    assert waits == [5, 10, 15, 20]
    assert legacy.receipts() == receipts


def test_verify_retries_a_postgres_timeout_during_admission(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)
    attempts: int = 0

    def expireStatement(connection: Connection) -> None:
        connection.exec_driver_sql("SET LOCAL statement_timeout = '5ms'")
        connection.execute(select(func.pg_sleep(0.1)))

    def delayFirstTransaction(timeoutSeconds: float) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            event.listen(legacy.engine, "begin", expireStatement, once=True)

    _observeGrepSnapshot(monkeypatch, delayFirstTransaction)
    assert legacy.run("verify").state == "verify-complete"
    assert attempts == 2


def test_verify_stops_on_a_timeout_outside_admission(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)
    reads: int = 0

    def failRead(self: LexicalInputStorage, *, key: str, checksum: str) -> LexicalInput:
        nonlocal reads
        reads += 1
        raise LexicalIndexError("Retained input timed out", isRetryable=True, isTimeout=True)

    monkeypatch.setattr(LexicalInputStorage, "load", failRead)
    with pytest.raises(LexicalIndexError, match="Retained input timed out"):
        legacy.run("verify")
    assert reads == 1


@pytest.mark.parametrize("isUnsettled", [False, True])
def test_verify_stops_on_a_content_mismatch_even_with_an_uncertain_index(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch, isUnsettled: bool,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)
    reads: int = 0

    def loadMismatchedInput(self: LexicalInputStorage, *, key: str, checksum: str) -> LexicalInput:
        nonlocal reads
        reads += 1
        if isUnsettled:
            with Session(legacy.engine) as db, db.begin():
                db.execute(update(GrepNamespaceIndex).values(state="uncertain"))
        return LexicalInput(compilerFingerprint="test", units=())

    monkeypatch.setattr(LexicalInputStorage, "load", loadMismatchedInput)
    with pytest.raises(LexicalIndexError, match="BM25 inputs differ") as failure:
        legacy.run("verify")
    assert failure.value.isRetryable
    assert not failure.value.hasUnknownOutcome
    assert reads == 1


def test_verify_stops_on_a_frozen_document_change_even_with_an_uncertain_index(
    legacy: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy.seed("a")
    legacy.run("prebuild")
    monkeypatch.setattr(grepbackfill, "_RETRY_SECONDS", 0)
    verifyBuild: Callable[[GrepWriter, GrepBuild], None] = GrepWriter.verifyBuild
    checks: int = 0

    def verifyThenEdit(writer: GrepWriter, build: GrepBuild) -> None:
        nonlocal checks
        verifyBuild(writer, build)
        checks += 1
        if checks == 1:
            with Session(legacy.engine) as db, db.begin():
                db.execute(update(LexicalNamespaceIndex).values(state="uncertain"))
                db.add(DocumentSection(section_id="late", document_id="a", job_result_id="revision-a",
                                       user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace,
                                       section_path="late", section_title="late", section_level=1, sort_order=1))

    monkeypatch.setattr(GrepWriter, "verifyBuild", verifyThenEdit)
    with pytest.raises(LexicalIndexError, match="Private document changed") as failure:
        legacy.run("verify")
    assert failure.value.isRetryable
    assert checks == 1
