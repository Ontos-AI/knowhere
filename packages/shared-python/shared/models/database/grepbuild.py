"""An immutable source projection, published only in the transaction that selects its body."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from shared.core.database import Base


class GrepBuildReceipt(Base):
    __tablename__ = "grep_build_receipts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespaceIndexId: Mapped[str] = mapped_column("namespace_index_id", String(64), nullable=False)
    documentId: Mapped[str] = mapped_column("document_id", String(36), nullable=False)
    revisionId: Mapped[str] = mapped_column("revision_id", String(36), nullable=False)
    sourceBuildId: Mapped[str] = mapped_column("source_build_id", String(36), nullable=False)
    attemptId: Mapped[str | None] = mapped_column("attempt_id", String(36), nullable=True)
    ownerToken: Mapped[str] = mapped_column("owner_token", String(36), nullable=False)
    publicationNumber: Mapped[int] = mapped_column("publication_number", BigInteger, nullable=False)
    parentNumber: Mapped[int] = mapped_column("parent_number", BigInteger, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    indexUuid: Mapped[str] = mapped_column("index_uuid", String(64), nullable=False)
    bm25IndexUuid: Mapped[str] = mapped_column("bm25_index_uuid", String(128), nullable=False)
    sourceHash: Mapped[str] = mapped_column("source_hash", String(64), nullable=False)
    bm25Hash: Mapped[str] = mapped_column("bm25_hash", String(64), nullable=False)
    expectedCount: Mapped[int] = mapped_column("expected_count", Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    createdAt: Mapped[datetime] = mapped_column("created_at", DateTime(timezone=True), nullable=False)
    verifiedAt: Mapped[datetime | None] = mapped_column("verified_at", DateTime(timezone=True), nullable=True)
    cleanupAfter: Mapped[datetime | None] = mapped_column("cleanup_after", DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_grep_receipt_document", "namespace_index_id", "document_id", "state"),
        Index("idx_grep_receipt_cleanup", "cleanup_after"),
        Index("uq_grep_live_source", "namespace_index_id", "document_id", "source_build_id", unique=True,
              postgresql_where=text("state = 'published'"), sqlite_where=text("state = 'published'")),
    )
