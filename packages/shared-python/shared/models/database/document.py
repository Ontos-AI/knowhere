"""Canonical retrieval-serving document state models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional
from uuid import uuid4

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    BigInteger,
    Date,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.core.database import Base
from shared.utils.utc_now import utc_now_naive

# Length of the in-row prefix of a page vector. The embedding model is trained
# so that leading dimensions work alone, and 768 is its smallest recommended size.
PAGE_EMBEDDING_PREFIX_DIMENSIONS: int = 768


class Document(Base):
    """Durable user document in a retrieval namespace."""

    __tablename__ = "documents"

    document_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"doc_{uuid4().hex[:12]}"
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("user.id", ondelete="RESTRICT"), nullable=False
    )
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    current_job_result_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("job_results.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    latest_parsed_job_result_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="SET NULL", use_alter=True), nullable=True
    )
    accepted_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("jobs.job_id", deferrable=True, initially="DEFERRED", use_alter=True), nullable=True
    )
    current_indexing_build_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_file_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    document_metadata: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    parse_track: Mapped[str] = mapped_column(
        String(32), nullable=False, default="chunk"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        nullable=False,
    )
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    index_cleanup_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sections: Mapped[List["DocumentSection"]] = relationship(
        "DocumentSection",
        back_populates="document",
        cascade="all, delete-orphan",
        lazy="noload",
    )
    chunks: Mapped[List["DocumentChunk"]] = relationship(
        "DocumentChunk",
        back_populates="document",
        cascade="all, delete-orphan",
        lazy="noload",
    )

    __table_args__ = (
        Index("idx_documents_user_namespace_status", "user_id", "namespace", "status"),
        Index("idx_documents_current_job_result", "current_job_result_id"),
        Index("ix_documents_due_index_cleanup", "index_cleanup_after", postgresql_where=index_cleanup_after.is_not(None)),
    )


class DocumentSection(Base):
    """Canonical hierarchy node for one published document revision."""

    __tablename__ = "document_sections"

    section_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"sec_{uuid4().hex[:12]}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    parent_section_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("document_sections.section_id", ondelete="SET NULL"),
        nullable=True,
    )
    section_path: Mapped[str] = mapped_column(Text, nullable=False)
    section_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    section_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    section_metadata: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    document: Mapped[Document] = relationship("Document", back_populates="sections")

    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "job_result_id",
            "section_path",
            name="uq_document_sections_revision_path",
        ),
        Index("idx_document_sections_scope", "user_id", "namespace"),
        Index("idx_document_sections_doc_revision", "document_id", "job_result_id"),
        Index(
            "idx_document_sections_revision_snapshot_order",
            "document_id",
            "job_result_id",
            "sort_order",
            "section_id",
        ),
    )


SCOPE_KIND_PAGE_RANGE = "page_range"
SCOPE_KIND_SHEET_GROUP = "sheet_group"
# ``sheet_group`` scope ids are ``sheets:<ordinal of the group's first sheet>``.
SHEET_GROUP_SCOPE_PREFIX = "sheets:"


class DocumentScopeEnrichment(Base):
    """Per-scope on-demand enrichment state for one published progressive revision.

    ``page_range`` scopes cover a page-memory page span; ``sheet_group`` scopes
    cover the spreadsheet sheets connected by formula references.
    """

    __tablename__ = "document_scope_enrichments"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"dse_{uuid4().hex[:12]}"
    )
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=SCOPE_KIND_PAGE_RANGE,
        server_default=SCOPE_KIND_PAGE_RANGE,
    )
    page_start: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    page_end: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sheet_names: Mapped[Optional[List[str]]] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="coarse")
    priority: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_generation: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    last_hit_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    refined_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "job_result_id",
            "scope_id",
            name="uq_document_scope_enrichments_revision_scope",
        ),
        CheckConstraint(
            f"(scope_kind = '{SCOPE_KIND_PAGE_RANGE}'"
            " AND page_start IS NOT NULL AND page_end IS NOT NULL"
            " AND sheet_names IS NULL)"
            f" OR (scope_kind = '{SCOPE_KIND_SHEET_GROUP}'"
            " AND page_start IS NULL AND page_end IS NULL"
            " AND sheet_names IS NOT NULL)",
            name="ck_document_scope_enrichments_kind_payload",
        ),
    )


class DocumentReadPage(Base):
    """A page whose text a ``read`` returned for one progressive revision.

    A coarse chapter starts Fine once the read pages cover enough of its range.
    """

    __tablename__ = "document_read_pages"

    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), primary_key=True
    )
    page: Mapped[int] = mapped_column(Integer, primary_key=True)


class DocumentReadSheet(Base):
    """A sheet whose table a ``read`` returned for one progressive revision.

    A sheet group starts Fine once the read sheets cover enough of the group.
    """

    __tablename__ = "document_read_sheets"

    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), primary_key=True
    )
    sheet_name: Mapped[str] = mapped_column(Text, primary_key=True)


class DocumentChunk(Base):
    """Canonical retrieval payload row for one published document revision."""

    __tablename__ = "document_chunks"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"dchk_{uuid4().hex[:12]}"
    )

    chunk_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    enrichment_attempt_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("document_enrichment_publications.id", ondelete="CASCADE"),
        nullable=True, index=True,
    )
    section_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("document_sections.section_id", ondelete="SET NULL"),
        nullable=True,
    )
    chunk_type: Mapped[str] = mapped_column(String(64), nullable=False, default="text")
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_lexical_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    path_lexical_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_search_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    path_search_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    term_search_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_chunk_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    chunk_metadata: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    document: Mapped[Document] = relationship("Document", back_populates="chunks")

    __table_args__ = (
        Index(
            "uq_document_chunks_baseline_path",
            "document_id",
            "job_result_id",
            "source_chunk_path",
            unique=True,
            postgresql_where=enrichment_attempt_id.is_(None),
        ),
        UniqueConstraint(
            "enrichment_attempt_id", "source_chunk_path", name="uq_document_chunks_attempt_path",
        ),
        Index("idx_document_chunks_scope", "user_id", "namespace"),
        Index("idx_document_chunks_chunk_id", "chunk_id"),
        Index("idx_document_chunks_doc_revision", "document_id", "job_result_id"),
        Index(
            "idx_document_chunks_revision_snapshot_order",
            "document_id",
            "job_result_id",
            "sort_order",
            "chunk_id",
            "id",
        ),
        Index(
            "idx_document_chunks_revision_section_order",
            "document_id",
            "job_result_id",
            "section_id",
            "sort_order",
            "chunk_id",
            "id",
        ),
        Index("idx_document_chunks_section", "section_id"),
    )


class DocumentMapUnit(Base):
    """Persisted lexical map unit for one document revision.

    These rows are a derived index of the leaf and interstitial units used
    by classic map-unit BM25 and agent recall. Full chunk payloads remain in
    ``document_chunks`` and are loaded separately for evidence hydration.
    """

    __tablename__ = "document_map_units"

    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    unit_id: Mapped[str] = mapped_column(String(128), nullable=False)
    section_id: Mapped[str] = mapped_column(String(36), nullable=False)
    unit_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    path_token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    content_token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Asset presence under this unit's section, after root-asset remount
    # (``KnowhereProvider._remount_root_assets``). Lets type-scoped queries
    # (e.g. chunk_types=["image"]) narrow map-unit candidates *before*
    # scoring instead of scoring everything and discarding after the fact.
    has_image: Mapped[bool] = mapped_column(nullable=False, default=False)
    has_table: Mapped[bool] = mapped_column(nullable=False, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    __table_args__ = (
        Index(
            "idx_document_map_units_revision_order",
            "document_id",
            "job_result_id",
            "sort_order",
            "unit_id",
        ),
        Index("idx_document_map_units_section", "section_id"),
        Index(
            "idx_document_map_units_has_image",
            "document_id",
            "job_result_id",
            postgresql_where=has_image.is_(True),
        ),
        Index(
            "idx_document_map_units_has_table",
            "document_id",
            "job_result_id",
            postgresql_where=has_table.is_(True),
        ),
    )


class DocumentMapUnitToken(Base):
    """One exact token frequency in a persisted map unit channel."""

    __tablename__ = "document_map_unit_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    map_unit_id: Mapped[str] = mapped_column(
        String(160),
        ForeignKey(
            "document_map_units.id",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    token: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    frequency: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index(
            "idx_document_map_unit_tokens_token_lookup_binary",
            "channel",
            text("decode(token_hash, 'hex'::text)"),
            postgresql_include=["map_unit_id", "token", "frequency"],
        ),
        Index("idx_document_map_unit_tokens_unit", "map_unit_id", "channel"),
    )


class DocumentMapUnitIndex(Base):
    """Completeness marker and corpus statistics for a materialized index."""

    __tablename__ = "document_map_unit_indexes"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_count: Mapped[int] = mapped_column(Integer, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # rank_bm25 Okapi average IDF for the revision's units (path/content).
    # Written at index time so query scoring never rescans all tokens.
    average_idf_path: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    average_idf_content: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0
    )
    path_document_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    path_total_length: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    content_document_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    content_total_length: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "job_result_id",
            name="uq_document_map_unit_indexes_revision",
        ),
        Index(
            "idx_document_map_unit_indexes_revision",
            "document_id",
            "job_result_id",
        ),
    )


class DocumentPageEmbedding(Base):
    """Persisted multimodal page embedding for one published document revision."""

    __tablename__ = "document_page_embeddings"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"dpe_{uuid4().hex[:12]}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    chunk_id: Mapped[str] = mapped_column(String(64), nullable=False)
    page_num: Mapped[int] = mapped_column(Integer, nullable=False)
    modality: Mapped[str] = mapped_column(
        String(16), nullable=False, default="visual"
    )
    model: Mapped[str] = mapped_column(
        String(64), nullable=False, default="google/gemini-embedding-2"
    )
    dims: Mapped[int] = mapped_column(Integer, nullable=False, default=3072)
    embedding: Mapped[Any] = mapped_column(HALFVEC(3072), nullable=False)
    # Leading dimensions of ``embedding``, kept in the row so that ranking a
    # scope does not read the full vectors. The database trigger
    # ``derive_page_embedding_prefix`` sets it; writers must not. NULL only until
    # the migration's backfill reaches the row.
    embedding_prefix: Mapped[Any | None] = mapped_column(
        HALFVEC(PAGE_EMBEDDING_PREFIX_DIMENSIONS), nullable=True, deferred=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "job_result_id",
            "page_num",
            name="uq_document_page_embeddings_revision_page",
        ),
        Index(
            "idx_document_page_embeddings_scope",
            "user_id",
            "namespace",
            "job_result_id",
        ),
        Index(
            "idx_document_page_embeddings_revision",
            "document_id",
            "job_result_id",
            "page_num",
        ),
    )


class RetrievalNamespaceGeneration(Base):
    """Monotonic serving generation for one user-owned namespace."""

    __tablename__ = "retrieval_namespace_generations"

    id: Mapped[str] = mapped_column(
        String(100), primary_key=True, default=lambda: f"rng_{uuid4().hex}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, onupdate=utc_now_naive, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "namespace",
            name="uq_retrieval_namespace_generations_scope",
        ),
    )


class RetrievalServingRevisionManifest(Base):
    """Compressed ordered metadata for one document revision."""

    __tablename__ = "retrieval_serving_revision_manifests"

    id: Mapped[str] = mapped_column(
        String(100), primary_key=True, default=lambda: f"rsm_{uuid4().hex}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("documents.document_id", ondelete="CASCADE"), nullable=False
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_zlib: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "job_result_id",
            name="uq_retrieval_serving_revision_manifests_revision",
        ),
        Index(
            "idx_retrieval_serving_revision_manifests_scope",
            "user_id",
            "namespace",
            "document_id",
            "job_result_id",
        ),
    )


class RetrievalNamespaceMapSnapshot(Base):
    """Persisted namespace-level MAP (sections + chunk index + map units).

    Incrementally patched at publish/archive time (one document's subtree at
    a time). Live query and ``corpus.outline`` read ``document_sections``
    instead of this blob. Overwritten in place -- no generation history is
    retained.
    """

    __tablename__ = "retrieval_namespace_map_snapshots"

    id: Mapped[str] = mapped_column(
        String(100), primary_key=True, default=lambda: f"rnmap_{uuid4().hex}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_zlib: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, onupdate=utc_now_naive, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "namespace",
            name="uq_retrieval_namespace_map_snapshots_scope",
        ),
    )


class GraphNode(Base):
    """Persisted derived graph node used for routing and expansion."""

    __tablename__ = "graph_nodes"

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    node_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    ref_document_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    ref_section_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    properties: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        nullable=False,
    )

    __table_args__ = (
        Index("idx_graph_nodes_scope", "user_id", "namespace", "node_kind"),
        Index("idx_graph_nodes_owner_revision", "owner_document_id", "job_result_id"),
        Index("idx_graph_nodes_ref_document", "ref_document_id"),
        Index("idx_graph_nodes_ref_section", "ref_section_id"),
        Index(
            "idx_graph_nodes_top_entities_gin",
            text("(properties::jsonb -> 'top_entities')"),
            postgresql_using="gin",
        ),
    )


class GraphEdge(Base):
    """Persisted derived graph edge used for routing and expansion."""

    __tablename__ = "graph_edges"

    edge_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    edge_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_node_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("graph_nodes.node_id", ondelete="CASCADE"),
        nullable=False,
    )
    target_node_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("graph_nodes.node_id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    job_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("job_results.id", ondelete="CASCADE"), nullable=False
    )
    is_directed: Mapped[bool] = mapped_column(nullable=False, default=True)
    weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    properties: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        nullable=False,
    )

    __table_args__ = (
        Index("idx_graph_edges_scope", "user_id", "namespace", "edge_kind"),
        Index("idx_graph_edges_owner_revision", "owner_document_id", "job_result_id"),
        Index("idx_graph_edges_source", "source_node_id"),
        Index("idx_graph_edges_target", "target_node_id"),
    )


class RetrievalHitStat(Base):
    """Append-only retrieval usage analytics row."""

    __tablename__ = "retrieval_hit_stats"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"rhs_{uuid4().hex[:12]}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    hit_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_hit_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        nullable=False,
    )

    __table_args__ = (
        Index(
            "uq_retrieval_hit_stats_document_key",
            "user_id",
            "namespace",
            "hit_kind",
            "document_id",
            unique=True,
            postgresql_where=chunk_id.is_(None),
        ),
        Index(
            "uq_retrieval_hit_stats_chunk_key",
            "user_id",
            "namespace",
            "hit_kind",
            "document_id",
            "chunk_id",
            unique=True,
            postgresql_where=chunk_id.is_not(None),
        ),
        Index("idx_retrieval_hit_stats_scope_kind", "user_id", "namespace", "hit_kind"),
        Index("idx_retrieval_hit_stats_document", "document_id"),
        Index("idx_retrieval_hit_stats_chunk", "chunk_id"),
    )


class RetrievalActiveDay(Base):
    """A UTC day on which a caller searched a namespace.

    Documents in the namespace age only by these days, so a namespace nobody
    uses does not grow older. The scope matches RetrievalHitStat.
    """

    __tablename__ = "retrieval_active_days"

    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    namespace: Mapped[str] = mapped_column(String(255), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)


class RetrievalRun(Base):
    """One row per agentic retrieval query.  Append-only analytics."""

    __tablename__ = "retrieval_runs"

    run_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"aret_{uuid4().hex[:12]}"
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default"
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    query_hash: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    top_k: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    chunk_types: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    filters: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    policy_name: Mapped[str] = mapped_column(
        String(64), nullable=False, default="rule_based_v1"
    )
    agentic_enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    cache_hit: Mapped[bool] = mapped_column(nullable=False, default=False)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    final_doc_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    result_provenance: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    parent_run_id: Mapped[Optional[str]] = mapped_column(
        String(36), nullable=True, index=True
    )
    workflow_step_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    workflow_plan: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    token_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_retrieval_runs_user_namespace", "user_id", "namespace"),
        Index("idx_retrieval_runs_created", "created_at"),
        Index("idx_retrieval_runs_query_hash", "query_hash"),
    )


class RetrievalStep(Base):
    """One row per agent step within a retrieval run.  Append-only analytics."""

    __tablename__ = "retrieval_steps"

    step_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: f"arst_{uuid4().hex[:12]}"
    )
    run_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    step_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    action_input: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    observation: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    selected_doc_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    selected_paths: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    token_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    model_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    __table_args__ = (
        Index("idx_retrieval_steps_run", "run_id", "step_index"),
        Index("idx_retrieval_steps_created", "created_at"),
    )
