"""A restarted native node cannot silently release ownership or resume traffic."""

from __future__ import annotations

from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from test_lexical_operator_authority_contract import (
    _SOURCE_HASH, _claim, _getAuthority, issuerRuntime as issuerRuntime,
)


@pytest.mark.parametrize("scenario", ["matched", "matched-manifest", "foreign-cluster", "foreign-incarnation",
                                     "unknown-catalog", "serving", "matched-grep", "stale-grep", "wrong-tokenizer",
                                     "rollback-short", "rollback-exact"])
def test_gated_restart_matches_same_cluster_and_keeps_uncertain_charge(
        issuerRuntime: tuple[Engine, sessionmaker[Session]], scenario: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.core.config import settings
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
    from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
    from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
    from shared.services.retrieval.lexical.restart_identity import LexicalRestartIdentity
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.transition import LexicalTransition

    _, factory = issuerRuntime
    if scenario.startswith("rollback-"):
        # One unrecognized uncertain slot plus both rollback allowances and one recovery shard.
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", "knowhere")
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 6)
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS", {"peer": 2})
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE", 1)
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 9 if scenario == "rollback-short" else 10)
    hasGrep: bool = scenario in ("matched-grep", "stale-grep", "wrong-tokenizer")
    scope: LexicalScope = LexicalScope(ownerId="private-owner", namespace="paired")
    baselineName: str = f"knowhere-{scope.fingerprint[:48]}"
    grepName: str = GrepIdentity.buildName("knowhere", scope)
    with factory.begin() as database:
        control: LexicalBackendControl = cast(LexicalBackendControl, database.get(LexicalBackendControl, 1))
        control.nodeIncarnation = "old-node"
        database.add(LexicalNamespaceIndex(id="one", ownerId="owner-one", namespace="a", corpusKind="private",
            indexName="knowhere-first", indexUuid="index-one", state="closing", operationId="close-in-doubt"))
        database.add(LexicalNamespaceIndex(id="two", ownerId="owner-two", namespace="b", corpusKind="demo",
            indexName="knowhere-second", indexUuid="index-two", state="closed"))
        if hasGrep:
            monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", "knowhere")
            control.mode = "serving"
            control.epoch = 6
            database.add(LexicalNamespaceIndex(id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
                corpusKind="private", indexName=baselineName, indexUuid="baseline", state="closed"))
            database.add(GrepNamespaceIndex(id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
                clusterUuid="cluster-one", backendEpoch=5 if scenario == "stale-grep" else 6, indexName=grepName,
                indexUuid="grep", state="closed", mappingVersion=GrepMapping.VERSION,
                tokenizerVersion=GrepMapping.TOKENIZER_VERSION, compatibilityVersion=GrepMapping.COMPATIBILITY_VERSION))
    if hasGrep:
        LexicalTransition(sessionFactory=factory).run("gate", targetBackend="opensearch", execute=True, expectedEpoch=6)
    authority = _getAuthority(factory)
    owner: dict[str, object] = _claim(authority, str(uuid4()))
    if scenario == "serving":
        with factory.begin() as database:
            cast(LexicalBackendControl, database.get(LexicalBackendControl, 1)).mode = "serving"
    inventory: dict[str, object] = {"version": 1, "cluster_uuid": "cluster-one", "old_incarnation": "old-node",
        "new_incarnation": "new-node", "host_recovery_receipt_sha256": "a" * 64}
    host: dict[str, object] = {"mode": "actual", "status": "recovered-host", "route": "healthy-volume",
        "host": {"active_state": "active", "main_pid": 55}, "fence": {"native_issuer_fenced": True}, "issuer": owner}
    calls: list[str] = []
    canReconcile: bool = scenario in ("matched", "matched-manifest", "matched-grep", "rollback-exact")

    def observe() -> NativeLifecycleSnapshot:
        calls.append("native-state")
        indices: dict[str, object] = {name: {"state": "close", "settings": {"index": {"uuid": identity}}}
            for name, identity in (("knowhere-first", "index-one"), ("knowhere-second", "index-two"))}
        if hasGrep:
            metadata: dict[str, str] = GrepMapping.buildMetadata()
            if scenario == "wrong-tokenizer":
                metadata["tokenizerVersion"] = "unexpected"
            indices[baselineName] = {"state": "close", "settings": {"index": {"uuid": "baseline"}}}
            indices[grepName] = {"state": "close", "settings": {"index": {"uuid": "grep"}},
                                 "mappings": {"_doc": {"_meta": metadata}}}
        if scenario in ("matched-manifest", "unknown-catalog"):
            indices["knowhere-published-manifests"] = {"state": "open", "settings": {"index": {"uuid": "manifest"}}}
        if scenario == "unknown-catalog":
            indices["knowhere-published-manifests-extra"] = {"state": "open", "settings": {"index": {"uuid": "unowned"}}}
        return NativeLifecycleSnapshot.model_validate({"cluster_uuid": "foreign" if scenario == "foreign-cluster" else "cluster-one",
            "nodes": {"node": {"ephemeral_id": "foreign-node" if scenario == "foreign-incarnation" else "new-node"}},
            "metadata": {"indices": indices}, "blocks": {"indices": {name: {"4": {"levels": ["read", "write"]}} for name in indices}}})

    service: LexicalRestartIdentity = LexicalRestartIdentity(sessionFactory=factory, indexPrefix="knowhere", readNative=observe)

    def run() -> dict[str, object]:
        return service.reconcile(inventory, expectedEpoch=7, expectedBackend="opensearch", sourceHash=_SOURCE_HASH,
            issuer=owner, hostReceipt=host, hostReceiptSha256="a" * 64, execute=True)

    if canReconcile:
        result: dict[str, object] = run()
        assert result["status"] == "reconciled" and result["service_restored"] is False
        assert result["catalog_indices"] == (4 if hasGrep else 2)
        assert result["charged_slots"] == (2 if scenario == "matched-manifest" else 1)
        assert result["uncertain_indices"] == ["knowhere-first"]
    else:
        with pytest.raises(LexicalIndexError):
            run()
    assert calls == ([] if scenario == "serving" else ["native-state"])
    with factory() as database:
        control = cast(LexicalBackendControl, database.get(LexicalBackendControl, 1))
        first: LexicalNamespaceIndex = cast(LexicalNamespaceIndex, database.get(LexicalNamespaceIndex, "one"))
        second: LexicalNamespaceIndex = cast(LexicalNamespaceIndex, database.get(LexicalNamespaceIndex, "two"))
        assert control.epoch == 7 and control.clusterUuid == "cluster-one"
        assert control.nodeIncarnation == ("new-node" if canReconcile else "old-node")
        assert first.state == ("uncertain" if canReconcile else "closing")
        assert first.operationId == "close-in-doubt" and first.indexUuid == "index-one"
        assert second.state == "closed" and second.indexUuid == "index-two"
        if hasGrep:
            grep: GrepNamespaceIndex | None = database.get(GrepNamespaceIndex, scope.fingerprint)
            assert grep is not None and grep.backendEpoch == (5 if scenario == "stale-grep" else 7)
