"""Private grep physical identity and its durable lifecycle reservation."""

from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from shared.core.database import Base


class GrepNamespaceIndex(Base):
    __tablename__ = "grep_namespace_indexes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ownerId: Mapped[str] = mapped_column("owner_id", Text, nullable=False)
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    clusterUuid: Mapped[str] = mapped_column("cluster_uuid", String(64), nullable=False)
    backendEpoch: Mapped[int] = mapped_column("backend_epoch", Integer, nullable=False)
    indexName: Mapped[str] = mapped_column("index_name", String(128), nullable=False, unique=True)
    indexUuid: Mapped[str | None] = mapped_column("index_uuid", String(64))
    mappingVersion: Mapped[str] = mapped_column("mapping_version", String(64), nullable=False)
    tokenizerVersion: Mapped[str] = mapped_column("tokenizer_version", String(64), nullable=False)
    compatibilityVersion: Mapped[str] = mapped_column("compatibility_version", String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="uncreated")
    operationId: Mapped[str | None] = mapped_column("operation_id", String(36))
    lastUsedAt: Mapped[datetime] = mapped_column(
        "last_used_at", DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    __table_args__ = (UniqueConstraint("owner_id", "namespace", name="uq_grep_namespace_scope"),)
