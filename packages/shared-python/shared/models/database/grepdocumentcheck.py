"""The committed state of a document when the grep operator last read its rows back."""

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from shared.core.database import Base


class GrepDocumentCheck(Base):
    __tablename__ = "grep_document_checks"

    documentId: Mapped[str] = mapped_column("document_id", String(36), primary_key=True)
    sourceHash: Mapped[str] = mapped_column("source_hash", String(64), nullable=False)
    receiptHash: Mapped[str] = mapped_column("receipt_hash", String(64), nullable=False)
    checkedAt: Mapped[datetime] = mapped_column("checked_at", DateTime(timezone=True), nullable=False)
