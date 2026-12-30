"""Operational progress for one resumable grep inventory pass, independent of serving reads."""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from shared.core.database import Base


class GrepReleaseCheckpoint(Base):
    __tablename__ = "grep_release_checkpoints"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    cursor: Mapped[str | None] = mapped_column(String(36), nullable=True)
    checkedCount: Mapped[int] = mapped_column("checked_count", Integer, nullable=False)
    writtenCount: Mapped[int] = mapped_column("written_count", Integer, nullable=False)
    failedDocumentId: Mapped[str | None] = mapped_column("failed_document_id", String(36), nullable=True)
    errorType: Mapped[str | None] = mapped_column("error_type", String(128), nullable=True)
    updatedAt: Mapped[datetime] = mapped_column("updated_at", DateTime(timezone=True), nullable=False)
