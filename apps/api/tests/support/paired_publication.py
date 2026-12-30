"""Stand in for native writes while exercising the real SQL leases and paired activation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from shared.services.retrieval.lexical.grepindex.build import GrepBuild
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.unit import LexicalUnit


@dataclass
class PairedIndexes:
    units: dict[str, tuple[LexicalUnit, ...]] = field(default_factory=dict)
    grep: dict[str, GrepBuild] = field(default_factory=dict)
    writes: list[tuple[str, list[str]]] = field(default_factory=list)
    deletes: list[tuple[str, list[str]]] = field(default_factory=list)

    def install(
        self, monkeypatch: pytest.MonkeyPatch, sessions: sessionmaker[Session], scope: LexicalScope,
    ) -> None:
        from shared.core.config import settings
        from shared.models.database.grepnamespace import GrepNamespaceIndex
        from shared.models.database.lexicalcontrol import LexicalBackendControl
        from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
        from shared.services.retrieval.lexical.coordination import LexicalCoordination
        from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
        from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
        from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
        from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
        from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex

        prefix: str = settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX
        with sessions.begin() as db:
            db.merge(LexicalBackendControl(id=1, backend="opensearch", mode="serving", epoch=1,
                                           clusterUuid="test-cluster"))
            db.add(LexicalNamespaceIndex(
                id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace, corpusKind="private",
                indexName=f"{prefix}-{scope.fingerprint[:48]}", indexUuid="test-bm25-uuid", state="open",
            ))
            db.add(GrepNamespaceIndex(
                id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace, backendEpoch=1,
                clusterUuid="test-cluster", indexName=GrepIdentity.buildName(prefix, scope),
                indexUuid="test-grep-uuid", state="open", mappingVersion=GrepMapping.VERSION,
                tokenizerVersion=GrepMapping.TOKENIZER_VERSION, compatibilityVersion=GrepMapping.COMPATIBILITY_VERSION,
            ))

        def getIdentity(native: OpenSearchLexicalIndex) -> str:
            return "test-grep-uuid" if GrepIdentity.isGrepName(native.indexName) else "test-bm25-uuid"

        def writeBuild(
            native: OpenSearchLexicalIndex, *, buildId: str, units: tuple[LexicalUnit, ...],
            beforeBatch: Callable[[], None] | None = None,
        ) -> None:
            if beforeBatch:
                beforeBatch()
            self.units[buildId] = units
            self.writes.append((buildId, sorted(unit.unitId for unit in units)))

        def writeGrep(
            writer: GrepWriter, build: GrepBuild, *, beforeBatch: Callable[[], None] | None = None,
        ) -> None:
            if beforeBatch:
                beforeBatch()
            self.grep[build.buildId] = build
            writer.verifyBuild(build)

        def readBuild(
            native: OpenSearchLexicalIndex, method: str, path: str, *, payload: dict[str, object] | None = None,
        ) -> dict[str, object]:
            # Return stored records, including any injected corruption, to the production verifiers.
            if method == "GET":
                assert GrepIdentity.isGrepName(native.indexName)
                assert path == GrepIdentity.getAnalysisPath(native.indexName) and payload is None
                configuration = GrepMapping.buildIndexPayload()
                return {native.indexName: {"settings": {"index": {
                    "uuid": getIdentity(native),
                    "analysis": cast(dict[str, object], configuration["settings"])["analysis"],
                }}, "mappings": configuration["mappings"]}}
            assert method == "POST" and payload is not None
            match payload.get("query"):
                case {"term": {"buildId": str(buildId)}} | {"bool": {"filter": {"term": {"buildId": str(buildId)}}}}:
                    pass
                case _:
                    raise AssertionError(f"Unexpected publication query for {path}")
            shards: dict[str, int] = {"total": 1, "successful": 1, "failed": 0}
            if path.endswith("/_count"):
                return {"_shards": shards, "count": len(self.units.get(buildId, ()))}
            stored: BuildVerification = (
                BuildVerification.forGrep(native.indexName, self.grep[buildId])
                if GrepIdentity.isGrepName(native.indexName) else
                BuildVerification.forBm25(native.indexName, buildId, self.units[buildId])
            )
            assert path == stored.path and "search_after" not in payload
            hits: list[dict[str, object]] = [
                {"_index": native.indexName, "_id": row.identity, "_source": row.source,
                 "sort": [row.source[stored.sortField]], "fields": row.fields or {},
                 "matched_queries": ["words", "characters", "characters.trigrams"] if row.fields is not None else []}
                for row in stored.records
            ]
            return {"_shards": shards, "timed_out": False,
                    "hits": {"total": {"value": len(hits), "relation": "eq"}, "hits": hits}}

        def deleteBuild(native: OpenSearchLexicalIndex, buildId: str) -> bool:
            self.units.pop(buildId, None)
            return True

        def deleteBuildExcept(native: OpenSearchLexicalIndex, buildId: str, unitIds: tuple[str, ...]) -> bool:
            self.deletes.append((buildId, sorted(unitIds)))
            return True

        def deleteGrep(writer: GrepWriter, buildId: str) -> bool:
            self.grep.pop(buildId, None)
            return True

        monkeypatch.setattr(LexicalCoordination, "ensureIndex", lambda self, *, native, **options: (getIdentity(native), 1))
        monkeypatch.setattr(OpenSearchLexicalIndex, "getIndexUuid", getIdentity)
        monkeypatch.setattr(OpenSearchLexicalIndex, "writeBuild", writeBuild)
        monkeypatch.setattr(OpenSearchLexicalIndex, "_request", readBuild)
        monkeypatch.setattr(OpenSearchLexicalIndex, "deleteBuild", deleteBuild)
        monkeypatch.setattr(OpenSearchLexicalIndex, "deleteBuildExcept", deleteBuildExcept)
        monkeypatch.setattr(GrepWriter, "writeBuild", writeGrep)
        monkeypatch.setattr(GrepWriter, "deleteBuild", deleteGrep)
