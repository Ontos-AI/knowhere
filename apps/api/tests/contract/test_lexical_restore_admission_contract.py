"""Gated restore accounting against owned PG and a fake native boundary."""

from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tests.contract.test_lexical_maintenance_contract import publishedInput as publishedInput, requireRow  # noqa: F401


@dataclass
class RestoreRuntime:
    engine: Engine
    registryId: str
    inventory: dict[str, object]
    native: object


def runAdmission(monkeypatch: pytest.MonkeyPatch, runtime: RestoreRuntime, verb: str, *, inventory: dict[str, object] | None = None,
                 reservation: dict[str, object] | None = None, execute: bool = True, operationId: str = "00000000-0000-0000-0000-000000000001", expectedEpoch: int = 5) -> dict[str, object]:
    from shared.services.retrieval.lexical import restore_admission
    monkeypatch.setattr(restore_admission, "OpenSearchLexicalIndex", lambda **arguments: runtime.native)
    return restore_admission.LexicalRestoreAdmission(sessionFactory=sessionmaker(runtime.engine, expire_on_commit=False)).run(
        verb, inventory=inventory or runtime.inventory, operationId=operationId, expectedEpoch=expectedEpoch, execute=execute, reservation=reservation)


@pytest.fixture
def restoreRuntime(publishedInput: tuple[Engine, str, str, str]) -> RestoreRuntime:
    from shared.core.config import settings
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
    from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
    from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, buildId, namespace, revisionId = publishedInput
    with Session(engine) as db:
        build: LexicalBuild = requireRow(db, LexicalBuild, buildId)
        build.unitCount = 1
        registry: LexicalNamespaceIndex = requireRow(db, LexicalNamespaceIndex, build.namespaceIndexId)
        registry.state = "closed"
        registry.indexName = f"{settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX}-{registry.id[:48]}"
        name: str = registry.indexName
        registryId: str = registry.id
        documentId: str = build.documentId
        control = db.get(LexicalBackendControl, 1)
        if control is None:
            control = LexicalBackendControl(id=1)
            db.add(control)
        control.backend = "opensearch"
        control.mode = "gated"
        control.epoch = 5
        control.clusterUuid = "old-cluster"
        control.nodeIncarnation = "old-node"
        db.commit()
    inventory: dict[str, object] = {"version": 1, "plan": {"expected_backend": "opensearch", "expected_old_cluster_uuid": "old-cluster",
        "expected_old_incarnation": "old-node", "target_cluster_uuid": "new-cluster", "target_incarnation": "new-node", "writers_fenced": True,
        "snapshot": {"repository": "owned-repository", "name": "owned-snapshot", "uuid": "snapshot-uuid", "manifest_sha256": "a" * 64},
        "indices": [{"owner_id": "maintenance-user", "namespace": namespace, "corpus_kind": "private", "index_name": name,
            "old_index_uuid": "test-index", "expected_state": "closed", "expected_operation_id": None,
            "builds": [{"build_id": buildId, "document_id": documentId, "revision_id": revisionId, "unit_count": 1}]}]}, "attestation": None}

    class Native:
        def __init__(self) -> None:
            self.indexName: str = name
            self.indexUuid: str | None = None
            self.isOpen: bool = True
            self.grepName: str | None = None
            self.grepUuid: str | None = None
            self.hasAnalyzerDrift = False
            self.isGrepClosed: bool = False
            self.root: Native = self
            self.grepHits: list[dict[str, object]] = []
            self.grepMetadata: dict[str, str] = GrepMapping.buildMetadata()
            self.cluster: str = "new-cluster"
            self.incarnation: str = "new-node"
            self.snapshotUuid: str = "snapshot-uuid"
            self.snapshotPrimaries: int = 1
            self.hasUnits: bool = True
            self.failRequests: bool = False
            self.snapshotRequests: int = 0
            self.otherIndexes: dict[str, object] = {}
        def assertNoTransaction(self) -> None:
            with Session(engine) as db:
                assert db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='idle in transaction'")) == 0
        def getLifecycleSnapshot(self, **arguments: object) -> NativeLifecycleSnapshot:
            self.assertNoTransaction()
            if self.failRequests:
                raise TimeoutError("native unavailable")
            metadata: dict[str, object] = {} if self.indexUuid is None else {name: {"state": "open" if self.isOpen else "close", "settings": {"index": {"uuid": self.indexUuid}}}}
            metadata.update(self.otherIndexes)
            if self.grepName and self.grepUuid:
                metadata[self.grepName] = {"state": "close" if self.isGrepClosed else "open",
                    "settings": {"index": {"uuid": self.grepUuid}}, "mappings": {"_doc": {"_meta": self.grepMetadata}}}
            return NativeLifecycleSnapshot.model_validate({"cluster_uuid": self.cluster, "nodes": {"node": {"ephemeral_id": self.incarnation}},
                "metadata": {"indices": metadata}, "routing_table": {"indices": {
                    key: {"shards": {"0": [{"primary": True, "state": "STARTED"}]}} for key in metadata}},
                "blocks": {"indices": {key: {"4": {"levels": ["read", "write"]}} for key in metadata
                                       if (key == name and not self.isOpen) or (key == self.grepName and self.isGrepClosed)}}})
        def setIndexOpen(self, *, isOpen: bool, **arguments: object) -> None:
            self.assertNoTransaction()
            if self.indexName == self.grepName:
                self.root.isGrepClosed = self.isGrepClosed = not isOpen
            else:
                self.isOpen = isOpen
        def _request(self, method: str, path: str, **arguments: object) -> object:
            self.assertNoTransaction()
            if self.failRequests:
                raise TimeoutError("native unavailable")
            if self.grepName and method == "GET" and path == GrepIdentity.getAnalysisPath(self.grepName):
                payload = GrepMapping.buildIndexPayload()
                if self.hasAnalyzerDrift:
                    cast(dict[str, object], payload["settings"])["analysis"] = {}
                return {self.grepName: {"settings": {"index": {
                    "uuid": self.grepUuid, "analysis": cast(dict[str, object], payload["settings"])["analysis"],
                }}, "mappings": payload["mappings"]}}
            if path.startswith("/_snapshot/"):
                self.snapshotRequests += 1
                return {"snapshots": [{"snapshot": "owned-snapshot", "uuid": self.snapshotUuid, "state": "SUCCESS",
                                       "shards": {"total": self.snapshotPrimaries + int(self.grepName is not None)},
                                       "indices": [name, self.grepName] if self.grepName else [name]}]}
            payload = cast(dict[str, object], arguments.get("payload") or {})
            match payload.get("query"):
                case {"term": {"buildId": str(identity)}} | {"bool": {"filter": {"term": {"buildId": str(identity)}}}}:
                    pass
                case _:
                    identity = ""
            if identity in ("empty-source", "empty-grep"):
                return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
                        "hits": {"hits": [], "total": {"value": 0, "relation": "eq"}}}
            if self.grepName and path.startswith(f"/{self.grepName}/"):
                return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
                        "hits": {"hits": self.grepHits, "total": {"value": len(self.grepHits), "relation": "eq"}}}
            hits: list[dict[str, object]] = []
            if self.hasUnits and "search_after" not in payload:
                hits = [{"_source": {"buildId": buildId, "documentId": documentId, "revisionId": revisionId, "unitId": "unit",
                                      "sectionId": "section", "pathTokens": "path", "contentTokens": "one two"}, "sort": ["unit"]}]
            return {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": hits, "total": {"value": len(hits), "relation": "eq"}}}
        def forScope(self, scope: LexicalScope) -> Native:
            self.indexName = name
            return self
        def getIndexUuid(self) -> str:
            identity = self.grepUuid if self.indexName == self.grepName else self.indexUuid
            assert identity
            return identity
        def forGrep(self, scope: LexicalScope) -> Native:
            assert self.grepName is not None and scope.fingerprint == registryId
            target = copy(self)
            target.indexName = self.grepName
            return target
        def close(self) -> None:
            pass
    return RestoreRuntime(engine, registryId, inventory, Native())


def attest(runtime: RestoreRuntime, *, receipt: dict[str, object] | None = None) -> dict[str, object]:
    inventory: dict[str, object] = deepcopy(runtime.inventory)
    indices = cast(list[dict[str, object]], cast(dict[str, object], inventory["plan"])["indices"])
    mappings: list[dict[str, object]] = []
    for i, index in enumerate(indices):
        mapping: dict[str, object] = {"index_name": index["index_name"], "old_index_uuid": index["old_index_uuid"],
            "restored_index_uuid": "restored-index" if index["old_index_uuid"] == "test-index" else "restored-grep"}
        if receipt is not None:
            mapping["close_acknowledged"] = True
            mapping["close_operation_id"] = cast(list[dict[str, object]], receipt["indices"])[i]["reservation_id"]
        mappings.append(mapping)
    inventory["attestation"] = {"snapshot_uuid": "snapshot-uuid", "manifest_sha256": "a" * 64, "identity_mapping": mappings}
    return inventory


def test_restore_reserves_before_native_work_and_idempotently_adopts_target(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    assert receipt["status"] == "reserved"
    assert receipt["new_reservations"] == 1
    with Session(restoreRuntime.engine) as db:
        assert requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId).state == "opening"
        control = db.get(LexicalBackendControl, 1)
        assert control is not None and control.clusterUuid == "new-cluster" and control.mode == "gated"
    repeated = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    assert repeated["status"] == "reserved"
    assert repeated["new_reservations"] == 0
    assert repeated["indices"] == receipt["indices"]


def test_gate_restore_and_resume_preserve_the_verified_pair_and_fence_old_work(
    monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime,
) -> None:
    from shared.core.config import settings
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.models.database.greplease import GrepLease
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.services.retrieval.lexical import grepcleanup
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
    from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
    from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
    from shared.services.retrieval.lexical.grepindex.row import GrepRow
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
    from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.transition import LexicalTransition

    sessions: sessionmaker[Session] = sessionmaker(restoreRuntime.engine, expire_on_commit=False)
    service: LexicalTransition = LexicalTransition(sessionFactory=sessions)
    monkeypatch.setattr(service, "_createNative", lambda scope: restoreRuntime.native)
    monkeypatch.setattr(service, "getSourceHash", lambda: "f" * 64)
    monkeypatch.setattr(AdditivePublication, "preparePublishedInputs", lambda *args, **kwargs: (("empty-source", ()),))
    plan = cast(dict[str, object], restoreRuntime.inventory["plan"])
    indices = cast(list[dict[str, object]], plan["indices"])
    baseline = cast(list[dict[str, str]], indices[0]["builds"])[0]
    scope: LexicalScope = LexicalScope(ownerId=str(indices[0]["owner_id"]), namespace=str(indices[0]["namespace"]))
    name: str = GrepIdentity.buildName(settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX, scope)
    from shared.models.database.document import DocumentChunk
    from shared.services.retrieval.lexical.grepindex.bm25digest import Bm25Digest
    from shared.services.retrieval.lexical.storage import LexicalInputStorage

    with sessions.begin() as db:
        revision = requireRow(db, JobResult, baseline["revision_id"])
        assert revision.indexing_input_key and revision.indexing_input_checksum
        retained = LexicalInputStorage().load(key=revision.indexing_input_key, checksum=revision.indexing_input_checksum)
        chunk = db.scalars(select(DocumentChunk).where(DocumentChunk.job_result_id == revision.id)).one()
        assert chunk.term_search_text is not None
        original = GrepRow(chunk.id, chunk.chunk_id, chunk.section_id, chunk.sort_order, chunk.chunk_type, chunk.term_search_text)
    build = GrepCompiler.compileBuild(scope=scope, documentId=baseline["document_id"], revisionId=baseline["revision_id"],
        buildId="published", rows=[original])
    indices.append({**indices[0], "index_name": name, "old_index_uuid": "old-grep",
                    "builds": [{**baseline, "build_id": build.buildId},
                               {**baseline, "build_id": "empty-grep", "unit_count": 0}]})
    setattr(restoreRuntime.native, "grepName", name)
    now: datetime = datetime.now(timezone.utc)
    with sessions.begin() as db:
        control = requireRow(db, LexicalBackendControl, 1)
        control.mode = "serving"
        control.epoch = 4
        requireRow(db, JobResult, build.revisionId).indexing_input_compiler = "test"
        db.add(GrepNamespaceIndex(id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
            clusterUuid="old-cluster", backendEpoch=4, indexName=name, indexUuid="old-grep", state="closed",
            mappingVersion=GrepMapping.VERSION, tokenizerVersion=GrepMapping.TOKENIZER_VERSION,
            compatibilityVersion=GrepMapping.COMPATIBILITY_VERSION))
        db.flush()
        db.add(GrepLease(id="old-writer", namespaceIndexId=scope.fingerprint, backendEpoch=4,
                         kind="write", expiresAt=now + timedelta(minutes=5)))
        db.add(DocumentEnrichmentPublication(id="empty-source", state="published", document_id=build.documentId,
            job_result_id=build.revisionId, user_id=scope.ownerId, namespace=scope.namespace, scope_id="empty",
            expected_index_count=0, index_uuid="test-index"))
        db.add(GrepBuildReceipt(id="empty-grep", namespaceIndexId=scope.fingerprint, documentId=build.documentId,
            revisionId=build.revisionId, sourceBuildId="empty-source", attemptId="empty-source", ownerToken="owner",
            publicationNumber=2, parentNumber=1, epoch=4, indexUuid="old-grep", bm25IndexUuid="test-index",
            sourceHash=GrepCompiler.getSourceHash(scope.fingerprint, build.documentId, build.revisionId, []),
            bm25Hash=Bm25Digest.hashUnits(()), expectedCount=0, state="published", createdAt=now, verifiedAt=now))
        for identity in ("published", "retired", "writing", "cleaning", "foreign"):
            db.add(GrepBuildReceipt(id=identity, namespaceIndexId=scope.fingerprint, documentId=build.documentId,
                revisionId=build.revisionId, sourceBuildId=baseline["build_id"], ownerToken="owner",
                publicationNumber=1, parentNumber=0, epoch=4, indexUuid="foreign" if identity == "foreign" else "old-grep",
                bm25IndexUuid="test-index", sourceHash=build.sourceHash, bm25Hash=Bm25Digest.hashUnits(retained.units),
                expectedCount=1, state="retired" if identity == "foreign" else identity, createdAt=now,
                verifiedAt=now if identity == "published" else None, cleanupAfter=None if identity == "published" else now))

    service.run("gate", targetBackend="opensearch", execute=True, expectedEpoch=4)
    # One primary fits alongside rollback and recovery. Reserving the pair
    # together needs one more shard even when both names are absent on target.
    with monkeypatch.context() as limits:
        limits.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 5)
        limits.setattr(settings, "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS", {"peer": 2})
        limits.setattr(settings, "KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE", 2)
        limits.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 9)
        denied = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
        assert denied["status"] == "retained" and denied["errors"]
        assert denied["node_shards_after"] == 2 and denied["rollback_shards"] == 6
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    assert reserved["status"] == "reserved", reserved["errors"]
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    setattr(restoreRuntime.native, "grepUuid", "restored-grep")
    failed = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    assert failed["status"] == "unknown" and failed["errors"]
    with sessions() as db:
        assert requireRow(db, GrepBuildReceipt, "published").epoch == 5
        assert requireRow(db, GrepBuildReceipt, "cleaning").indexUuid == "old-grep"
    record = build.records[0]
    setattr(restoreRuntime.native, "grepHits", [{
        "_id": record.identity, "_index": name, "_source": build.getSource(record), "sort": [record.rowId],
        "matched_queries": ["words", "characters", "characters.trigrams"], "fields": build.getVerificationFields(record),
    }])
    with monkeypatch.context() as fault:
        fault.setattr(restoreRuntime.native, "hasAnalyzerDrift", True)
        drift = runAdmission(monkeypatch, restoreRuntime, "verify-restore",
                             inventory=attest(restoreRuntime), reservation=reserved)
        assert drift["status"] == "unknown" and drift["errors"]
    verified = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    assert verified["status"] == "verified", verified["errors"]
    repeated = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=verified)
    assert repeated["status"] == "verified", repeated["errors"]
    setattr(restoreRuntime.native, "isOpen", False)
    setattr(restoreRuntime.native, "isGrepClosed", True)
    released = runAdmission(monkeypatch, restoreRuntime, "release-restore",
                            inventory=attest(restoreRuntime, receipt=verified), reservation=verified)
    assert released["status"] == "released", released["errors"]

    setattr(restoreRuntime.native, "grepMetadata", {**GrepMapping.buildMetadata(), "tokenizerVersion": "other"})
    with pytest.raises(LexicalIndexError, match="Grep mapping"):
        service.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=5)
    setattr(restoreRuntime.native, "grepMetadata", GrepMapping.buildMetadata())
    setattr(restoreRuntime.native, "grepUuid", "unexpected")
    with pytest.raises(LexicalIndexError, match="Grep index identity"):
        service.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=5)
    setattr(restoreRuntime.native, "grepUuid", "restored-grep")
    service.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=5)
    # A cold, verified restore must be eligible for backup before the first grep read.
    from shared.services.retrieval.lexical.backup_inventory import LexicalBackupInventory

    exported = LexicalBackupInventory(sessionFactory=sessions).export(
        expectedEpoch=6, expectedClusterUuid="new-cluster", expectedIncarnation="new-node",
    )
    catalog = cast(list[dict[str, object]], exported["inventory"])
    assert any(item["name"] == name and item["state"] == "closed" for item in catalog)
    lifecycle: GrepLifecycle = GrepLifecycle(sessions)
    native: OpenSearchLexicalIndex = cast(OpenSearchLexicalIndex, restoreRuntime.native)
    with lifecycle.acquire(scope=scope, native=native, kind="verify") as reader:
        assert (reader.epoch, reader.indexUuid) == (6, "restored-grep")
    with lifecycle.acquire(scope=scope, native=native, kind="write") as writer, sessions.begin() as db:
        lifecycle.requireLease(db, writer)
    with sessions() as db:
        control = requireRow(db, LexicalBackendControl, 1)
        assert control.mode == "serving" and control.epoch == 6
        grep = requireRow(db, GrepNamespaceIndex, scope.fingerprint)
        GrepIdentity.requireCurrent(grep, clusterUuid=control.clusterUuid, epoch=control.epoch)
        selected = SelectedGrepBuild.select(db, scope=scope, revisions={build.documentId: build.revisionId})
        assert {(item.buildId, item.indexUuid, item.epoch) for item in selected} == {
            ("published", "restored-grep", 6), ("empty-grep", "restored-grep", 6),
        }
        assert requireRow(db, GrepLease, "old-writer").backendEpoch == 4
        for state in ("retired", "writing", "cleaning"):
            pending = requireRow(db, GrepBuildReceipt, state)
            assert (pending.indexUuid, pending.bm25IndexUuid) == ("restored-grep", "restored-index")
            assert (pending.state, pending.epoch, pending.cleanupAfter) == (state, 4, now)
        assert requireRow(db, GrepBuildReceipt, "foreign").indexUuid == "foreign"
    deleted: set[str] = set()

    def deleteBuild(writer: GrepWriter, buildId: str) -> bool:
        deleted.add(buildId)
        return True

    monkeypatch.setattr(grepcleanup, "OpenSearchLexicalIndex", lambda **arguments: native)
    monkeypatch.setattr(GrepWriter, "deleteBuild", deleteBuild)
    assert grepcleanup.GrepCleanup(sessions).runBatch(documentId=build.documentId).succeeded == 3
    assert deleted == {"retired", "writing", "cleaning"}

    # Return through the supported PostgreSQL backend without a new publication.
    native.forScope(scope)
    service.run("gate", targetBackend="postgresql", execute=True, expectedEpoch=6)
    service.run("backfill", targetBackend="postgresql", execute=True, expectedEpoch=7)
    service.run("resume", targetBackend="postgresql", execute=True, expectedEpoch=7)
    service.run("gate", targetBackend="opensearch", execute=True, expectedEpoch=8)
    with monkeypatch.context() as fault:
        fault.setattr(restoreRuntime.native, "grepUuid", "foreign")
        with pytest.raises(LexicalIndexError, match="Grep index identity"):
            service.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=9)
    service.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=9)
    with lifecycle.acquire(scope=scope, native=native, kind="verify") as reopened:
        assert (reopened.epoch, reopened.indexUuid) == (10, "restored-grep")
    with sessions() as db:
        selected = SelectedGrepBuild.select(db, scope=scope, revisions={build.documentId: build.revisionId})
        assert {(item.buildId, item.epoch) for item in selected} == {("published", 10), ("empty-grep", 10)}
        assert requireRow(db, GrepLease, "old-writer").backendEpoch == 4


@pytest.mark.parametrize("missingUnit", [True, False])
def test_restore_checks_committed_enrichment_content_before_remapping_its_identity(
    monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime, missingUnit: bool,
) -> None:
    from shared.models.database.document import DocumentChunk, DocumentSection
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.grepindex.record import GrepRecord
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    plan: dict[str, object] = cast(dict[str, object], restoreRuntime.inventory["plan"])
    index = cast(list[dict[str, object]], plan["indices"])[0]
    baseline = cast(list[dict[str, str]], index["builds"])[0]
    scope: DocumentPublicationScope = DocumentPublicationScope(
        str(index["owner_id"]), str(index["namespace"]), baseline["document_id"], baseline["revision_id"], None,
    )
    keys: dict[str, str] = dict(document_id=scope.document_id, job_result_id=scope.job_result_id,
                                user_id=scope.user_id, namespace=scope.namespace)
    with Session(restoreRuntime.engine) as database, database.begin():
        for identity, state in (("refined", "published"), ("empty", "published"), ("abandoned", "failed")):
            database.add(DocumentEnrichmentPublication(
                **keys, id=identity, state=state, scope_id=identity,
                expected_index_count=0 if identity == "empty" else 1, index_uuid="test-index",
            ))
        database.add(DocumentSection(**keys, section_id="refined-section", section_path="Refined", section_title="Refined"))
        database.flush()
        database.add(DocumentChunk(**keys, id="refined-row", enrichment_attempt_id="refined", chunk_id="refined-unit",
                                   section_id="refined-section", content="refined page", source_chunk_path="Refined"))
    sessions: sessionmaker[Session] = sessionmaker(restoreRuntime.engine, expire_on_commit=False)
    unit, = AdditivePublication._prepareUnits(sessions, scope, "refined", state="published")
    checked: set[str] = set()
    original = getattr(restoreRuntime.native, "_request")

    def search(method: str, path: str, **arguments: object) -> object:
        payload = cast(dict[str, object], arguments.get("payload") or {})
        query = cast(dict[str, dict[str, str]], payload.get("query", {}))
        identity: str = query.get("term", {}).get("buildId", "")
        if identity not in ("refined", "empty"):
            return original(method, path, **arguments)
        getattr(restoreRuntime.native, "assertNoTransaction")()
        checked.add(identity)
        hits: list[dict[str, object]] = []
        if identity == "refined" and not missingUnit:
            hits.append({"_id": GrepRecord.getIdentity(identity, unit.unitId), "_index": index["index_name"],
                         "_source": {**unit.model_dump(), "buildId": identity}, "sort": [unit.unitId]})
        return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
                "hits": {"hits": hits, "total": {"value": len(hits), "relation": "eq"}}}

    monkeypatch.setattr(restoreRuntime.native, "_request", search)
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    assert reserved["status"] == "reserved"
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    result = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime),
                          reservation=reserved)
    assert result["status"] == ("unknown" if missingUnit else "verified")
    assert checked == {"empty", "refined"}
    expected: str = "test-index" if missingUnit else "restored-index"
    with Session(restoreRuntime.engine) as database:
        assert requireRow(database, LexicalNamespaceIndex, restoreRuntime.registryId).indexUuid == expected
        assert requireRow(database, DocumentEnrichmentPublication, "empty").index_uuid == expected
        assert requireRow(database, DocumentEnrichmentPublication, "refined").index_uuid == expected
        assert requireRow(database, DocumentEnrichmentPublication, "abandoned").index_uuid == "test-index"


def test_restore_batches_enrichment_bodies_without_crossing_revisions(
    monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime,
) -> None:
    from sqlalchemy import event
    from shared.models.database.document import Document, DocumentChunk, DocumentSection
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical import restore_admission
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.unit import LexicalUnit

    sessions: sessionmaker[Session] = sessionmaker(restoreRuntime.engine, expire_on_commit=False)
    index = restore_admission._Inventory.model_validate(restoreRuntime.inventory).plan.indices[0]
    with sessions.begin() as database:
        for i in range(6):
            keys: dict[str, str] = dict(document_id=f"document-{i}", job_result_id=f"revision-{i}",
                                        user_id=index.owner_id, namespace=index.namespace)
            database.add(Job(job_id=f"job-{i}", user_id=index.owner_id, job_type="document_ingestion",
                             source_type="file", status="done"))
            database.flush()
            database.add(JobResult(id=keys["job_result_id"], job_id=f"job-{i}", delivery_mode="url"))
            database.flush()
            database.add(Document(document_id=keys["document_id"], current_job_result_id=keys["job_result_id"],
                                  user_id=index.owner_id, namespace=index.namespace))
            database.flush()
            database.add(DocumentSection(**keys, section_id=f"parent-{i}", section_path="Parent", section_title="Parent"))
            database.flush()
            database.add(DocumentSection(**keys, section_id=f"child-{i}", parent_section_id=f"parent-{i}",
                                         section_path="Parent / Child", section_title="Child"))
            for label in ("alpha", "beta"):
                database.add(DocumentEnrichmentPublication(
                    **keys, id=f"{label}-{i}", state="published", scope_id=label,
                    expected_index_count=1, index_uuid="test-index",
                ))
            database.flush()
            for label in ("alpha", "beta"):
                database.add(DocumentChunk(**keys, id=f"row-{label}-{i}", enrichment_attempt_id=f"{label}-{i}",
                    chunk_id="shared", section_id=f"child-{i}", content=label, source_chunk_path="Parent/Child"))
        database.flush()
        registry = requireRow(database, LexicalNamespaceIndex, restoreRuntime.registryId)
        builds = restore_admission.LexicalRestoreAdmission._captureEnrichments(database, registry)
    binding = restore_admission._Binding(index, {}, "coverage", enrichments=builds)
    service = restore_admission.LexicalRestoreAdmission(sessionFactory=sessions)
    statements: list[str] = []
    checked: set[str] = set()

    def countQueries(connection: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    def verifyBuild(native: OpenSearchLexicalIndex, *, buildId: str, units: tuple[LexicalUnit, ...]) -> None:
        label, number = buildId.split("-")
        unit, = units
        assert (unit.documentId, unit.revisionId, unit.sectionId) == (
            f"document-{number}", f"revision-{number}", f"child-{number}",
        )
        assert label in unit.contentTokens and ("beta" if label == "alpha" else "alpha") not in unit.contentTokens
        checked.add(buildId)

    monkeypatch.setattr(restore_admission, "verifyBm25Build", verifyBuild)
    native: OpenSearchLexicalIndex = cast(OpenSearchLexicalIndex, restoreRuntime.native)
    event.listen(restoreRuntime.engine, "before_cursor_execute", countQueries)
    try:
        service._verifyEnrichments(native, binding)
    finally:
        event.remove(restoreRuntime.engine, "before_cursor_execute", countQueries)
    assert len(statements) == 3
    assert len(checked) == 12
    with sessions.begin() as database:
        requireRow(database, DocumentSection, "child-0").parent_section_id = "parent-1"
    with pytest.raises(LexicalIndexError, match="section is missing"):
        service._verifyEnrichments(native, binding)


def test_restore_refuses_unproven_single_primary_before_charging(
    monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime,
) -> None:
    setattr(restoreRuntime.native, "snapshotPrimaries", 2)
    for execute in (False, True):
        result = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", execute=execute)
        assert result["status"] == "retained" and "primary" in str(result["errors"])
        assert result["new_reservations"] == 0


def test_restore_charges_unrelated_shards_and_peer_rollback_before_adoption(
    monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime,
) -> None:
    from shared.core.config import settings
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex

    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 6)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS", {"peer": 2})
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE", 2)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 16)
    setattr(restoreRuntime.native, "otherIndexes", {
        "unrelated": {"state": "open", "settings": {"index": {
            "uuid": "multi", "number_of_shards": 3, "number_of_replicas": 1,
        }}},
        ".system": {"state": "open", "settings": {"index": {"uuid": "system"}}},
        "peer-" + "a" * 48: {"state": "open", "settings": {"index": {"uuid": "peer"}}},
    })
    for execute in (False, True):
        denied = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", execute=execute)
        assert denied["status"] == "retained" and "shard capacity" in str(denied["errors"])
        assert denied["node_shards_after"] == 9 and denied["rollback_shards"] == 6
        assert denied["new_reservations"] == 0
    with Session(restoreRuntime.engine) as database:
        assert requireRow(database, LexicalBackendControl, 1).clusterUuid == "old-cluster"
        assert requireRow(database, LexicalNamespaceIndex, restoreRuntime.registryId).state == "closed"
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 17)
    for additional in (1, 0):
        reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
        assert reserved["status"] == "reserved" and reserved["additional_slots"] == additional
        assert reserved["charged_after"] == 1 and reserved["node_shards_after"] == 9


def test_restore_capacity_preserves_unknown_charges(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    with Session(restoreRuntime.engine) as db:
        for number in range(400):
            db.add(LexicalNamespaceIndex(id=f"{number:064x}", ownerId="unknown", namespace=f"unknown-{number}", corpusKind="private", indexName=f"unknown-{number}", indexUuid="unknown", state="uncertain"))
        db.commit()
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    assert receipt["status"] == "retained" and receipt["errors"]
    with Session(restoreRuntime.engine) as db:
        assert requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId).state == "closed"


def test_restore_mapping_requires_live_build_coverage_then_keeps_close_fence(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    setattr(restoreRuntime.native, "hasUnits", False)
    failed = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    assert failed["status"] == "unknown" and failed["errors"]
    assert cast(list[dict[str, object]], failed["indices"])[0]["reservation_id"] == cast(list[dict[str, object]], reserved["indices"])[0]["reservation_id"]
    with Session(restoreRuntime.engine) as db:
        row = requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId)
        assert row.state == "uncertain" and row.indexUuid == "test-index"
    setattr(restoreRuntime.native, "hasUnits", True)
    verified = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    assert verified["status"] == "verified" and not verified["errors"]
    with Session(restoreRuntime.engine) as db:
        row = requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId)
        assert row.state == "closing" and row.indexUuid == "restored-index"
        assert row.operationId == cast(list[dict[str, object]], verified["indices"])[0]["reservation_id"]
    assert verified["indices"] != reserved["indices"]


def test_release_requires_verified_fence_acknowledgment_and_live_closed_identity(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    verified = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    blocked = runAdmission(monkeypatch, restoreRuntime, "release-restore", inventory=attest(restoreRuntime, receipt=verified), reservation=verified)
    assert blocked["status"] == "retained"
    setattr(restoreRuntime.native, "isOpen", False)
    released = runAdmission(monkeypatch, restoreRuntime, "release-restore", inventory=attest(restoreRuntime, receipt=verified), reservation=verified)
    assert released["status"] == "released" and not released["errors"]
    with Session(restoreRuntime.engine) as db:
        row = requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId)
        assert row.state == "closed" and row.operationId == cast(list[dict[str, object]], verified["indices"])[0]["reservation_id"] and row.indexUuid == "restored-index"


def test_restore_native_timeout_retains_reservation(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore")
    setattr(restoreRuntime.native, "failRequests", True)
    failed = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=attest(restoreRuntime), reservation=reserved)
    assert failed["status"] == "unknown"
    assert cast(list[dict[str, object]], failed["indices"])[0]["reservation_id"] == cast(list[dict[str, object]], reserved["indices"])[0]["reservation_id"]
    with Session(restoreRuntime.engine) as db:
        row = requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId)
        assert row.state == "uncertain" and row.operationId is not None


def test_restore_dry_run_does_not_adopt_or_charge(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", execute=False)
    assert receipt["status"] == "retained" and receipt["planned_new_reservations"] == 1
    with Session(restoreRuntime.engine) as db:
        assert requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId).state == "closed"
        control = db.get(LexicalBackendControl, 1)
        assert control is not None and control.clusterUuid == "old-cluster"


def remoteInventory(runtime: RestoreRuntime, *, reserved: dict[str, object] | None = None) -> dict[str, object]:
    inventory: dict[str, object] = deepcopy(runtime.inventory)
    plan = cast(dict[str, object], inventory["plan"])
    plan.pop("snapshot")
    plan["recovery_source"] = "live_remote"
    selected = cast(list[dict[str, object]], plan["indices"])[0]
    plan["remote_state"] = {"evidence_sha256": "b" * 64, "indices": [{"index_name": selected["index_name"], "index_uuid": "restored-index"}]}
    if reserved is not None:
        inventory["attestation"] = {"remote_evidence_sha256": "b" * 64, "identity_mapping": [{"index_name": selected["index_name"],
            "old_index_uuid": "test-index", "restored_index_uuid": "restored-index", "remote_restore_acknowledged": True,
            "remote_restore_operation_id": cast(list[dict[str, object]], reserved["indices"])[0]["reservation_id"]}]}
    return inventory


def test_live_remote_recovery_does_not_require_latest_snapshot_catalog(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    setattr(restoreRuntime.native, "isOpen", False)
    setattr(restoreRuntime.native, "snapshotUuid", "obsolete-snapshot")
    inventory = remoteInventory(restoreRuntime)
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", inventory=inventory)
    assert reserved["status"] == "reserved" and not reserved["errors"]
    setattr(restoreRuntime.native, "isOpen", True)
    verified = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=remoteInventory(restoreRuntime, reserved=reserved), reservation=reserved)
    assert verified["status"] == "verified" and not verified["errors"]
    assert getattr(restoreRuntime.native, "snapshotRequests") == 0
    finalInventory = remoteInventory(restoreRuntime, reserved=reserved)
    mapping = cast(list[dict[str, object]], cast(dict[str, object], finalInventory["attestation"])["identity_mapping"])[0]
    mapping["close_acknowledged"] = True
    mapping["close_operation_id"] = cast(list[dict[str, object]], verified["indices"])[0]["reservation_id"]
    setattr(restoreRuntime.native, "isOpen", False)
    released = runAdmission(monkeypatch, restoreRuntime, "release-restore", inventory=finalInventory, reservation=verified)
    assert released["status"] == "released" and not released["errors"]


def test_live_remote_unknown_acceptance_cannot_become_verified_close_fence(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    setattr(restoreRuntime.native, "isOpen", False)
    reserved = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", inventory=remoteInventory(restoreRuntime))
    setattr(restoreRuntime.native, "isOpen", True)
    inventory = remoteInventory(restoreRuntime, reserved=reserved)
    mapping = cast(list[dict[str, object]], cast(dict[str, object], inventory["attestation"])["identity_mapping"])[0]
    mapping["remote_restore_acknowledged"] = False
    failed = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=inventory, reservation=reserved)
    assert failed["status"] == "retained" and failed["errors"]
    with Session(restoreRuntime.engine) as db:
        row = requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId)
        assert row.state == "opening" and row.indexUuid == "test-index"


def test_live_remote_existing_open_metadata_is_charged_once(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    setattr(restoreRuntime.native, "indexUuid", "restored-index")
    with Session(restoreRuntime.engine) as db:
        for number in range(399):
            db.add(LexicalNamespaceIndex(id=f"{number:064x}", ownerId="unknown", namespace=f"unknown-{number}", corpusKind="private", indexName=f"unknown-{number}", indexUuid="unknown", state="uncertain"))
        db.commit()
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", inventory=remoteInventory(restoreRuntime))
    assert receipt["status"] == "reserved" and not receipt["errors"]
    assert receipt["charged_before"] == {"open": 1, "reserved": 0, "uncertain": 399}


def test_unowned_closed_index_cannot_release_with_a_fabricated_verified_receipt(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    dry = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", execute=False)
    dry["execute"] = True
    dry["status"] = "reserved"
    setattr(restoreRuntime.native, "indexUuid", "test-index")
    inventory = attest(restoreRuntime)
    mapping = cast(list[dict[str, object]], cast(dict[str, object], inventory["attestation"])["identity_mapping"])[0]
    mapping["restored_index_uuid"] = "test-index"
    refused = runAdmission(monkeypatch, restoreRuntime, "verify-restore", inventory=inventory, reservation=dry, execute=False)
    assert refused["status"] == "retained"
    forged = deepcopy(refused)
    forged.update({"status": "verified", "errors": [], "execute": True})
    mapping["close_acknowledged"] = True
    mapping["close_operation_id"] = cast(list[dict[str, object]], refused["indices"])[0]["reservation_id"]
    setattr(restoreRuntime.native, "isOpen", False)
    released = runAdmission(monkeypatch, restoreRuntime, "release-restore", inventory=inventory, reservation=forged)
    assert released["status"] == "retained" and released["errors"]


def test_restore_requires_exact_gate_before_native_queries(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", expectedEpoch=6)
    assert receipt["status"] == "retained" and receipt["errors"]
    assert getattr(restoreRuntime.native, "snapshotRequests") == 0
    with Session(restoreRuntime.engine) as db:
        assert requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId).state == "closed"


def test_restore_refuses_a_role_without_complete_private_demo_visibility(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from uuid import uuid4
    from sqlalchemy import event
    from sqlalchemy.engine import Connection
    from sqlalchemy.orm import SessionTransaction
    from shared.services.retrieval.lexical import restore_admission
    role: str = f"restore_scoped_{uuid4().hex}"
    with Session(restoreRuntime.engine) as db:
        db.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
        db.commit()
    class ScopedSession(Session):
        pass
    @event.listens_for(ScopedSession, "after_begin")
    def chooseRole(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
        connection.execute(text(f'SET LOCAL ROLE "{role}"'))
    monkeypatch.setattr(restore_admission, "OpenSearchLexicalIndex", lambda **arguments: restoreRuntime.native)
    receipt = restore_admission.LexicalRestoreAdmission(sessionFactory=sessionmaker(restoreRuntime.engine, class_=ScopedSession)).run(
        "reserve-restore", inventory=restoreRuntime.inventory, operationId="00000000-0000-0000-0000-000000000001", expectedEpoch=5, execute=True)
    assert receipt["status"] == "retained" and receipt["errors"]
    assert getattr(restoreRuntime.native, "snapshotRequests") == 0


def test_already_charged_namespace_is_not_charged_again_on_target_adoption(monkeypatch: pytest.MonkeyPatch, restoreRuntime: RestoreRuntime) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    inventory = deepcopy(restoreRuntime.inventory)
    cast(list[dict[str, object]], cast(dict[str, object], inventory["plan"])["indices"])[0]["expected_state"] = "open"
    with Session(restoreRuntime.engine) as db:
        requireRow(db, LexicalNamespaceIndex, restoreRuntime.registryId).state = "open"
        db.add(LexicalNamespaceIndex(id="f" * 64, ownerId="old-owner", namespace="old-open", corpusKind="private",
            indexName="old-open", indexUuid="old-uuid", state="open", operationId="old-operation"))
        db.commit()
    receipt = runAdmission(monkeypatch, restoreRuntime, "reserve-restore", inventory=inventory)
    assert receipt["status"] == "reserved" and receipt["new_reservations"] == 0
    with Session(restoreRuntime.engine) as db:
        prior = requireRow(db, LexicalNamespaceIndex, "f" * 64)
        assert prior.state == "uncertain" and prior.operationId == "old-operation"
