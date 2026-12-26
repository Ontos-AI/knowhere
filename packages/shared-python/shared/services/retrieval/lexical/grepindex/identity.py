"""Physical names stay outside every previous '<prefix>-' BM25 inventory."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
from shared.services.retrieval.lexical.scope import LexicalScope

if TYPE_CHECKING:
    from shared.models.database.grepnamespace import GrepNamespaceIndex


class GrepIdentity:
    @staticmethod
    def buildPrefix(indexPrefix: str) -> str:
        return f"{indexPrefix}_grep-"

    @classmethod
    def buildName(cls, indexPrefix: str, scope: LexicalScope) -> str:
        if scope.corpusKind != "private":
            raise LexicalIndexError("Only private namespaces own a grep index")
        return f"{cls.buildPrefix(indexPrefix)}{scope.fingerprint[:48]}"

    @staticmethod
    def isGrepName(indexName: str) -> bool:
        # Underscores are disallowed in configured BM25 prefixes.
        return "_grep-" in indexName

    @staticmethod
    def buildPayload(operationId: str | None) -> dict[str, object]:
        payload: dict[str, object] = GrepMapping.buildIndexPayload()
        if operationId:
            # A lost create response can be recovered only by its original reservation.
            mappings: dict[str, object] = cast(dict[str, object], payload["mappings"])
            mappings["_meta"] = {**GrepMapping.buildMetadata(), "creationToken": operationId}
        return payload

    @staticmethod
    def requireCurrent(row: GrepNamespaceIndex, *, clusterUuid: str | None, epoch: int) -> None:
        if (row.clusterUuid != clusterUuid or row.backendEpoch != epoch
                or row.mappingVersion != GrepMapping.VERSION
                or row.tokenizerVersion != GrepMapping.TOKENIZER_VERSION
                or row.compatibilityVersion != GrepMapping.COMPATIBILITY_VERSION):
            raise LexicalIndexError("Grep registry identity requires reverification", isRetryable=True)

    @staticmethod
    def requireMapping(snapshot: NativeLifecycleSnapshot, name: str, *, creationToken: str | None = None) -> None:
        metadata: dict[str, object] = snapshot.getMappingMetadata(name)
        if (any(metadata.get(key) != value for key, value in GrepMapping.buildMetadata().items())
                or (creationToken is not None and metadata.get("creationToken") != creationToken)):
            raise LexicalIndexError("Grep mapping or creation identity requires reverification", isRetryable=True)
