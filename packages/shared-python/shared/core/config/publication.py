"""Lexical backend selection, publication measurement, and snapshot bounds."""

from typing import Annotated, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings

DEFAULT_PUBLICATION_NAMESPACE_SNAPSHOT_MAX_BYTES: int = 8 * 1024 * 1024
_IndexPrefix = Annotated[str, Field(pattern="^[a-z][a-z0-9-]{0,39}$")]


class PublicationConfig(BaseSettings):
    """Lexical backend and publication support settings."""

    KNOWHERE_LEXICAL_BACKEND: str = Field(
        default="opensearch", pattern="^(postgresql|opensearch)$",
        description=(
            "Service that holds the lexical search index. The hosted service and local development "
            "use OpenSearch. Self-hosting sets postgresql, which needs no extra service. It must "
            "match the backend recorded in the database, so changing it does not move an index."
        ),
    )
    KNOWHERE_OPENSEARCH_PG_COPY_ON_DEMAND: bool = Field(
        default=False,
        description="Build PostgreSQL scoring terms only during a backend transition from OpenSearch.",
    )
    KNOWHERE_OPENSEARCH_URL: str = Field(default="http://127.0.0.1:9200")
    KNOWHERE_OPENSEARCH_ALLOW_INSECURE_HTTP: bool = Field(
        default=False,
        description=(
            "Allow a private http:// endpoint without TLS or authentication, for a self-hosted "
            "OpenSearch reachable only inside its private network. Staging and production refuse it."
        ),
    )
    KNOWHERE_OPENSEARCH_CA_FILE: str | None = None
    KNOWHERE_OPENSEARCH_CLIENT_CERT_FILE: str | None = None
    KNOWHERE_OPENSEARCH_CLIENT_KEY_FILE: str | None = None
    KNOWHERE_OPENSEARCH_USERNAME: str | None = None
    KNOWHERE_OPENSEARCH_PASSWORD_FILE: str | None = None
    KNOWHERE_OPENSEARCH_INDEX_PREFIX: _IndexPrefix = "knowhere-lexical-v1"
    KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY: str = Field(
        default="", pattern="^[a-z0-9-]{0,64}$",
        description=(
            "Snapshot repository whose daily scheduled backup is checked. The worker logs an error "
            "when the last day has no good backup. Empty turns the check off."
        ),
    )
    KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES: int = Field(
        default=4 * 1024 * 1024, ge=1, le=32 * 1024 * 1024,
        description="Maximum UTF-8 NDJSON bytes per lexical bulk request.",
    )
    KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT: int = Field(
        default=400, ge=2, le=1_000,
        description=(
            "Shared BM25 and grep budget including opening, open, closing or uncertain indexes. "
            "A private namespace uses two indexes. Keep the previous release's BM25 limit "
            "available on the same node for rollback."
        ),
    )
    KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT: int = Field(default=1_000, ge=3)
    KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE: int = Field(default=40, ge=1)
    KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS: dict[_IndexPrefix, Annotated[int, Field(ge=2, le=1_000)]] = Field(
        default_factory=dict,
        description="Each other deployment's BM25 prefix and rollback open-index limit on this node.",
    )
    KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK: int = Field(default=360, ge=1)
    KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK: int = Field(default=320, ge=0)
    KNOWHERE_INDEXING_TIMEOUT_SECONDS: float = Field(default=10, gt=0, le=300)
    KNOWHERE_PG_INDEXING_TIMEOUT_SECONDS: float = Field(default=300, gt=0, le=3600)
    KNOWHERE_INDEXING_UNSTARTED_TIMEOUT_SECONDS: int = Field(default=300, ge=1, le=1800)
    KNOWHERE_INDEXING_SETTLEMENT_TIMEOUT_SECONDS: float = Field(default=2, gt=0, le=10)
    KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS: int = Field(
        default=524_288, ge=1_024, le=2_097_152,
        description="Maximum raw character/work count per record or scoring unit, before tokenization.",
    )
    KNOWHERE_INDEXING_MAXIMUM_CJK_SPAN_CHARACTERS: int = Field(default=4_096, ge=256, le=8_192)
    KNOWHERE_INDEXING_MAXIMUM_HIERARCHY_DEPTH: int = Field(default=256, ge=1, le=1_024)
    KNOWHERE_INDEXING_INPUT_MAXIMUM_BYTES: int = Field(default=64 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024)

    KNOWHERE_PUBLICATION_TRACE_ENABLED: bool = Field(
        default=False,
        description="Enable measurement-only publication traces for every attempt.",
    )

    KNOWHERE_PUBLICATION_NAMESPACE_SNAPSHOT_MAX_BYTES: int = Field(
        default=DEFAULT_PUBLICATION_NAMESPACE_SNAPSHOT_MAX_BYTES,
        ge=0,
        description=(
            "Maximum compressed namespace snapshot size maintained during "
            "publication. Larger snapshots become stale best-effort cache rows "
            "and retrieval uses the manifest/table fallback. Zero disables the "
            "bound."
        ),
    )

    @model_validator(mode="after")
    def validateIdleWatermarks(self) -> Self:
        peers: dict[str, int] = self.KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS
        if self.KNOWHERE_OPENSEARCH_INDEX_PREFIX in peers:
            raise ValueError("OpenSearch peer prefixes must exclude the local deployment")
        rollback: int = self.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT + sum(peers.values())
        if rollback + self.KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE > self.KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT:
            raise ValueError("OpenSearch index limit must leave the node recovery shard reserve available")
        if self.KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK > self.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT:
            raise ValueError("OpenSearch idle high watermark must not exceed the open index limit")
        if self.KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK >= self.KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK:
            raise ValueError("OpenSearch idle low watermark must be below the high watermark")
        return self
