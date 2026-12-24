"""Short-lived protection for grep writers and verification across native requests."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from shared.core.database import Base


class GrepLease(Base):
    __tablename__ = "grep_operation_leases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespaceIndexId: Mapped[str] = mapped_column(
        "namespace_index_id", String(64), ForeignKey("grep_namespace_indexes.id"), nullable=False
    )
    backendEpoch: Mapped[int] = mapped_column("backend_epoch", Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    expiresAt: Mapped[datetime] = mapped_column("expires_at", DateTime(timezone=True), nullable=False)
    __table_args__ = (Index("idx_grep_live_leases", "namespace_index_id", "expires_at"),)
