"""Carry private index ownership across the operator's locked OpenSearch barrier."""

from loguru import logger
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import Exists

from shared.core.config import settings
from shared.models.database.document import Document
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.corpus_storage import DEMO_OWNER, CorpusStorage
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.backup import GrepBackup
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
from shared.services.retrieval.lexical.scope import LexicalScope


class GrepEpoch:
    @staticmethod
    def requirePair(row: GrepNamespaceIndex, baseline: LexicalNamespaceIndex | None,
                     control: LexicalBackendControl, epoch: int) -> None:
        scope: LexicalScope = LexicalScope(ownerId=row.ownerId, namespace=row.namespace)
        prefix: str = settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX
        if (baseline is None or not baseline.indexUuid or baseline.corpusKind != "private"
                or baseline.ownerId != row.ownerId or baseline.namespace != row.namespace
                or row.ownerId == DEMO_OWNER or CorpusStorage.resolve_namespace(row.namespace).is_demo
                or scope.fingerprint != row.id or baseline.indexName != f"{prefix}-{row.id[:48]}"
                or row.indexName != GrepIdentity.buildName(prefix, scope)):
            raise LexicalIndexError("Grep epoch has no matching private BM25 registry")
        GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=epoch)

    @staticmethod
    def _requireLive(row: GrepNamespaceIndex, native: NativeLifecycleSnapshot) -> None:
        identity: str | None = native.getIndexUuid(row.indexName)
        if row.state == "uncreated" and row.indexUuid is None and identity is None:
            return
        if (not identity or row.indexUuid != identity or row.state not in ("open", "closed")
                or row.state == "open" and (row.operationId is not None or not native.isReady(row.indexName))
                or row.state == "closed" and not native.isClosed(row.indexName)):
            raise LexicalIndexError("Grep index identity or lifecycle changed before backend activation")
        GrepIdentity.requireMapping(native, row.indexName)

    @classmethod
    def _lockCatalog(
        cls, db: Session, control: LexicalBackendControl, sourceEpoch: int, native: NativeLifecycleSnapshot | None,
    ) -> tuple[list[GrepNamespaceIndex], dict[str, dict[str, object]]]:
        rows: list[GrepNamespaceIndex] = []
        baselines: dict[str, dict[str, object]] = {}
        for row, baseline in db.execute(select(GrepNamespaceIndex, LexicalNamespaceIndex)
                .outerjoin(LexicalNamespaceIndex, LexicalNamespaceIndex.id == GrepNamespaceIndex.id)
                .order_by(GrepNamespaceIndex.id).with_for_update(of=GrepNamespaceIndex)):
            try:
                cls.requirePair(row, baseline, control, sourceEpoch)
            except LexicalIndexError as error:
                if control.mode != "serving":
                    raise
                logger.warning("Leaving grep registry fenced during gate: registry_id={}, reason={}", row.id, error)
                continue
            if control.mode == "gated":
                if (native is None or native.cluster_uuid != control.clusterUuid
                        or native.getIncarnation() != control.nodeIncarnation
                        or native.getIndexUuid(baseline.indexName) != baseline.indexUuid):
                    raise LexicalIndexError("Grep pair lost its native cluster or BM25 identity")
                # A first PUT can still be in flight when PostgreSQL owns the gate.
                # Only its original reservation may finish it before the final check.
                if row.indexUuid is not None or row.operationId is None:
                    cls._requireLive(row, native)
                baselines[row.id] = {"index_name": baseline.indexName, "index_uuid": baseline.indexUuid}
            rows.append(row)
        return rows, baselines

    @classmethod
    def prepareReturn(
        cls, db: Session, control: LexicalBackendControl, native: NativeLifecycleSnapshot | None,
    ) -> set[tuple[str, str, str, str]]:
        """Fence the inactive catalog under the locked gate. Never transfer writer leases."""
        if control.mode != "gated" or control.backend != "postgresql":
            raise LexicalIndexError("Grep preparation requires the PostgreSQL gate")
        previous: int | None = db.scalar(select(GrepNamespaceIndex.backendEpoch).limit(1))
        if previous is None:
            return set()
        if previous > control.epoch:
            raise LexicalIndexError("Grep catalog is ahead of the backend epoch")
        rows, _ = cls._lockCatalog(db, control, previous, native)
        for row in rows:
            row.backendEpoch = control.epoch
        # Only verified, paired publications may be reused. The final locked
        # inventory still has to match every current revision and enrichment.
        receipt = GrepBuildReceipt
        return set(db.execute(update(receipt).where(
            receipt.namespaceIndexId == GrepNamespaceIndex.id, receipt.epoch == previous,
            receipt.indexUuid == GrepNamespaceIndex.indexUuid, receipt.state == "published",
            receipt.namespaceIndexId == LexicalNamespaceIndex.id, receipt.bm25IndexUuid == LexicalNamespaceIndex.indexUuid,
            receipt.verifiedAt.is_not(None), receipt.cleanupAfter.is_(None),
            GrepNamespaceIndex.incompleteSince.is_(None),
        ).values(epoch=control.epoch).returning(
            receipt.namespaceIndexId, receipt.documentId, receipt.revisionId, receipt.sourceBuildId,
        )).tuples())

    @classmethod
    def advance(cls, db: Session, control: LexicalBackendControl, *,
                native: NativeLifecycleSnapshot | None = None,
                documents: list[dict[str, object]] | None = None) -> None:
        """The control row is locked. A gate must still work during a native outage."""
        if control.backend == "postgresql" and control.mode == "serving":
            return
        sourceEpoch = control.epoch
        rows, baselines = cls._lockCatalog(db, control, sourceEpoch, native)
        if not rows:
            if control.backend == "postgresql" and documents:
                raise LexicalIndexError("Grep activation requires verified private publications")
            return
        expected: set[str] | None = None
        if control.mode == "gated":
            if documents is None or not control.clusterUuid:
                raise LexicalIndexError("Grep activation requires the current private inventory")
            for row in rows:
                if row.operationId is not None and row.indexUuid is None:
                    raise LexicalIndexError("Grep creation is still unresolved at activation")
            _, builds, _ = GrepBackup.capture(db, documents, baselines, clusterUuid=control.clusterUuid, epoch=sourceEpoch)
            expected = {str(build["build_id"]) for build in builds}
        advanced: set[str] = cls._advancePublications(db, [row.id for row in rows], sourceEpoch, control.epoch + 1)
        if expected is not None and advanced != expected:
            raise LexicalIndexError("Committed grep coverage changed before backend activation")
        for row in rows:
            row.backendEpoch = control.epoch + 1
            if control.backend == "postgresql" and expected is not None:
                row.incompleteSince = None

    @staticmethod
    def _advancePublications(db: Session, namespaces: list[str], epoch: int, nextEpoch: int) -> set[str]:
        # A lease, candidate or cleanup claim must never inherit the new authority.
        receipt: type[GrepBuildReceipt] = GrepBuildReceipt
        publication: type[DocumentEnrichmentPublication] = DocumentEnrichmentPublication
        enrichment: Exists = select(publication.id).where(
            publication.id == receipt.attemptId, publication.state == "published",
            publication.user_id == Document.user_id, publication.namespace == Document.namespace,
            publication.document_id == receipt.documentId, publication.job_result_id == receipt.revisionId,
            publication.index_uuid == receipt.bm25IndexUuid,
        ).exists()
        return set(db.scalars(update(receipt).where(
            receipt.namespaceIndexId.in_(namespaces), receipt.epoch == epoch,
            receipt.state == "published", receipt.verifiedAt.is_not(None), receipt.cleanupAfter.is_(None),
            receipt.namespaceIndexId == GrepNamespaceIndex.id, receipt.indexUuid == GrepNamespaceIndex.indexUuid,
            receipt.namespaceIndexId == LexicalNamespaceIndex.id, receipt.bm25IndexUuid == LexicalNamespaceIndex.indexUuid,
            Document.user_id == GrepNamespaceIndex.ownerId, Document.namespace == GrepNamespaceIndex.namespace,
            Document.document_id == receipt.documentId, Document.current_job_result_id == receipt.revisionId,
            Document.status == "active",
            or_(and_(receipt.attemptId.is_(None), receipt.sourceBuildId == Document.current_indexing_build_id),
                and_(receipt.attemptId == receipt.sourceBuildId, enrichment)),
        ).values(epoch=nextEpoch).returning(receipt.id)))
