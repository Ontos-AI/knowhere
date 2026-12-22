"""Unit tests for the OpenSearch open-index limit and idle watermarks."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from shared.core.config.publication import PublicationConfig


def test_open_index_limit_defaults_to_four_hundred_with_its_watermarks() -> None:
    config = PublicationConfig()
    assert (
        config.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT,
        config.KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK,
        config.KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK,
    ) == (400, 360, 320)


def test_watermarks_follow_a_smaller_open_index_limit() -> None:
    config = PublicationConfig(
        KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT=100,
        KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK=90,
        KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK=80,
    )
    assert config.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT == 100


def test_high_watermark_above_the_open_index_limit_is_rejected() -> None:
    with pytest.raises(ValidationError, match="must not exceed the open index limit"):
        PublicationConfig(KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT=100)


@pytest.mark.parametrize("limit", [0, 1, 1_001])
def test_open_index_limit_outside_the_node_shard_budget_is_rejected(limit: int) -> None:
    with pytest.raises(ValidationError):
        PublicationConfig(
            KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT=limit,
            KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK=1,
            KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK=0,
        )


def test_node_budget_preserves_recovery_headroom() -> None:
    with pytest.raises(ValidationError, match="recovery shard reserve"):
        PublicationConfig(
            KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT=430,
            KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE=40,
        )


def test_peer_limits_must_fit_simultaneous_rollback() -> None:
    with pytest.raises(ValidationError, match="recovery shard reserve"):
        PublicationConfig(KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS={"peer": 561})
    with pytest.raises(ValidationError, match="exclude the local deployment"):
        PublicationConfig(KNOWHERE_OPENSEARCH_INDEX_PREFIX="local", KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS={"local": 5})


def test_grep_admission_reserves_unopened_peer_slots_and_charges_replicas(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.core.config import settings
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot

    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", "local")
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 6)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS", {"peer": 2})
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE", 1)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 13)
    indices: dict[str, int] = {"local-" + "a" * 48: 0, "peer-" + "b" * 48: 1, ".system": 0, "peer-temp": 0}
    inventory: NativeLifecycleSnapshot = NativeLifecycleSnapshot.model_validate({
        "cluster_uuid": "test", "nodes": {},
        "metadata": {"indices": {name: {"state": "open", "settings": {"index": {
            "uuid": name, "number_of_replicas": replicas,
        }}} for name, replicas in indices.items()}},
    })
    capacity = LexicalCoordination._measureCapacity([], inventory)
    assert capacity.nodeShards == 5
    assert capacity.rollbackShards == 6
    assert capacity.canOpen("local_grep-new", inventory)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT", 12)
    assert not capacity.canOpen("local_grep-new", inventory)
    assert capacity.canOpen("local-new", inventory)
