"""Freeze the paired private inventory and verify restored records by source identity."""

from collections.abc import Callable, Iterator
import re

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection
from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
from shared.services.retrieval.lexical.scope import LexicalScope


class _FrozenBuild(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    index_name: str
    namespace_index_id: str
    document_id: str
    revision_id: str
    build_id: str
    source_build_id: str
    source_hash: str
    expected_count: int = Field(ge=0)
    publication_number: int


class GrepBackup:
    PAGE_BYTES: int = 4 * 1024 * 1024

    @staticmethod
    def capture(
        db: Session, documents: list[dict[str, object]], baseline: dict[str, dict[str, object]],
        *, clusterUuid: str, epoch: int, namespaceId: str | None = None,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
        """Capture the grep catalog, its receipts and the BM25 contributions they select."""
        from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
        from shared.models.database.grepbuild import GrepBuildReceipt
        from shared.models.database.grepnamespace import GrepNamespaceIndex

        catalog: list[dict[str, object]] = []
        registry: dict[str, GrepNamespaceIndex] = {}
        indexes = select(GrepNamespaceIndex).order_by(GrepNamespaceIndex.indexName)
        if namespaceId is not None:
            indexes = indexes.where(GrepNamespaceIndex.id == namespaceId)
        for row in db.scalars(indexes):
            scope: LexicalScope = LexicalScope(ownerId=row.ownerId, namespace=row.namespace)
            original: str = str(baseline.get(row.id, {}).get("index_name"))
            if (scope.fingerprint != row.id or not original.endswith(f"-{row.id[:48]}")
                    or row.indexName != GrepIdentity.buildName(original[:-49], scope)):
                raise LexicalIndexError("Grep backup registry has no corresponding private BM25 identity")
            GrepIdentity.requireCurrent(row, clusterUuid=clusterUuid, epoch=epoch)
            registry[row.id] = row
            catalog.append({
                "namespace_index_id": row.id, "index_name": row.indexName, "index_uuid": row.indexUuid,
                "state": row.state, "operation_id": row.operationId, "mapping": GrepMapping.buildMetadata(),
            })
        active: dict[str, tuple[str, str, str]] = {
            str(document["document_id"]): (
                LexicalScope(ownerId=str(document["owner_id"]), namespace=str(document["namespace"])).fingerprint,
                str(document["revision_id"]), str(document["build_id"]),
            )
            for document in documents if document["corpus_kind"] == "private"
            and document["status"] == "active" and document["revision_id"] is not None
        }
        expected: set[tuple[str, str, str | None]] = {
            (documentId, sourceBuildId, None) for documentId, (_, _, sourceBuildId) in active.items()
        }
        enrichments: dict[str, dict[str, object]] = {}
        publication = DocumentEnrichmentPublication
        attempts = select(
            publication.id, publication.document_id, publication.job_result_id,
            publication.user_id, publication.namespace, publication.index_uuid, publication.expected_index_count,
        ).where(publication.state == "published").order_by(publication.id)
        if namespaceId is not None:
            attempts = attempts.where(publication.document_id.in_(active.keys()))
        for attempt in db.execute(attempts):
            if attempt.document_id not in active or active[attempt.document_id][1] != attempt.job_result_id:
                continue
            scopeId, revision, baselineId = active[attempt.document_id]
            originalIndex: dict[str, object] | None = baseline.get(scopeId)
            if (originalIndex is None or not attempt.index_uuid or attempt.index_uuid != originalIndex["index_uuid"]
                    or LexicalScope(ownerId=attempt.user_id, namespace=attempt.namespace).fingerprint != scopeId
                    or attempt.expected_index_count is None or attempt.expected_index_count < 0
                    or not attempt.id or attempt.id == baselineId):
                raise LexicalIndexError("Backup found an ambiguous committed BM25 enrichment")
            expected.add((attempt.document_id, attempt.id, attempt.id))
            enrichments[attempt.id] = {
                "index_name": originalIndex["index_name"], "namespace_index_id": scopeId,
                "document_id": attempt.document_id, "revision_id": revision,
                "build_id": attempt.id, "unit_count": attempt.expected_index_count,
            }
        builds: list[dict[str, object]] = []
        publications = select(GrepBuildReceipt).where(
            GrepBuildReceipt.state == "published").order_by(GrepBuildReceipt.id)
        if namespaceId is not None:
            publications = publications.where(GrepBuildReceipt.namespaceIndexId == namespaceId)
        for receipt in db.scalars(publications):
            if receipt.documentId not in active:
                continue
            scopeId, revision, _ = active[receipt.documentId]
            index: GrepNamespaceIndex | None = registry.get(scopeId)
            binding: tuple[str, str, str | None] = (receipt.documentId, receipt.sourceBuildId, receipt.attemptId)
            if (index is None or binding not in expected or receipt.namespaceIndexId != scopeId
                    or receipt.revisionId != revision or receipt.verifiedAt is None
                    or receipt.indexUuid != index.indexUuid or receipt.epoch != epoch
                    or receipt.bm25IndexUuid != baseline[scopeId]["index_uuid"]):
                raise LexicalIndexError("Grep backup encountered an unverified or stale publication")
            expected.remove(binding)
            if receipt.attemptId is not None:
                if not re.fullmatch(r"[0-9a-f]{64}", receipt.bm25Hash):
                    raise LexicalIndexError("Backup is missing the committed BM25 enrichment digest")
                enrichments[receipt.attemptId]["bm25_hash"] = receipt.bm25Hash
            builds.append(_FrozenBuild(
                index_name=index.indexName, namespace_index_id=scopeId, document_id=receipt.documentId,
                revision_id=revision, build_id=receipt.id, source_build_id=receipt.sourceBuildId,
                source_hash=receipt.sourceHash, expected_count=receipt.expectedCount,
                publication_number=receipt.publicationNumber,
            ).model_dump())
        # Legacy namespaces without a grep registry need separate input checks.
        if registry and expected:
            raise LexicalIndexError("Grep backup is missing committed publications")
        return catalog, builds, list(enrichments.values())

    @staticmethod
    def _getProjectionBudgets(build: _FrozenBuild, search: Callable[[dict[str, object]], object]) -> Iterator[int]:
        # A restored build has no staging file. Read only lengths before requesting
        # stored fields. Allow for case expansion, separators and both projections.
        if build.expected_count <= 1:
            if build.expected_count:
                yield 0
            return
        previous: str | None = None
        for start in range(0, build.expected_count, BuildVerification.PAGE_SIZE):
            request = BuildVerification.getRequest(build.build_id, "rowId", previous)
            del request["stored_fields"]
            del request["docvalue_fields"]
            request["_source"] = ["textBytes", "rowId"]
            page: SearchResponse = SearchResponse.decode(search(request))
            if (page.hits.total.value != build.expected_count
                    or len(page.hits.hits) != min(BuildVerification.PAGE_SIZE, build.expected_count - start)):
                raise LexicalIndexError("Restored grep coverage is incomplete")
            for hit in page.hits.hits:
                length = hit.source.get("textBytes")
                rowId = hit.source.get("rowId")
                if (type(length) is not int or length < 0 or not isinstance(rowId, str)
                        or rowId <= (previous or "") or hit.sort != [rowId]):
                    raise LexicalIndexError("Invalid restored grep projection metadata")
                previous = rowId
                yield length * 8

    @classmethod
    def verify(cls, indexName: str, frozen: dict[str, object], search: Callable[[dict[str, object]], object]) -> None:
        build: _FrozenBuild = _FrozenBuild.model_validate(frozen)
        selection: GrepSelection = GrepSelection(build.document_id, build.revision_id, build.build_id,
                                                 build.expected_count, build.source_hash)
        binding: str = selection.getBinding(build.namespace_index_id)
        digests: list[str] = []
        previous: str = ""
        budgets = cls._getProjectionBudgets(build, search)
        for size in BuildVerification.getPageSizes(budgets, cls.PAGE_BYTES):
            request = BuildVerification.getRequest(build.build_id, "rowId", previous or None)
            request["size"] = max(1, size)
            page: SearchResponse = SearchResponse.decode(search(request))
            if page.hits.total.value != build.expected_count or len(page.hits.hits) != size:
                raise LexicalIndexError("Restored grep coverage is incomplete")
            for hit in page.hits.hits:
                source: dict[str, object] = hit.source
                rowId: object = source.get("rowId")
                if (hit.index != indexName or not isinstance(rowId, str) or rowId <= previous
                        or hit.sort != [rowId] or hit.identity != GrepRecord.getIdentity(build.build_id, rowId)
                        or source.get("scope") != build.namespace_index_id or source.get("binding") != binding
                        or source.get("buildId") != build.build_id or source.get("documentId") != build.document_id
                        or source.get("revisionId") != build.revision_id or not isinstance(source.get("digest"), str)
                        or any(source.get(key) != value for key, value in GrepMapping.buildMetadata().items())):
                    raise LexicalIndexError("Restored grep row differs from its frozen binding")
                BuildVerification.checkGrepFields(hit)
                previous = rowId
                digests.append(GrepBuild.hashIndexedFields(hit.fields))
        if GrepCompiler.getSourceHash(build.namespace_index_id, build.document_id,
                                      build.revision_id, digests) != build.source_hash:
            raise LexicalIndexError("Restored grep digest differs from the frozen source")
