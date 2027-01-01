from __future__ import annotations

from shared.services.retrieval.document_scope import DocumentScope

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.schemas.llm_config import LLMConfig
from shared.models.schemas.retrieval_namespace import normalize_retrieval_namespace
from shared.services.retrieval.execution.route_types import RetrievalRouteContext
from shared.services.retrieval.agent_explore.harness.resolve import resolve_harness_name
from shared.services.retrieval.settings import (
    INTERNAL_RECALL_K_MULTIPLIER,
)

# Why the caller retrieved. "explicit" (a person or Agent asked) records
# retrieval hits; "automatic" (context the caller fetched on its own, such as a
# per-turn recall) does not, so unrequested retrieval cannot raise a document's
# importance. Both make the day an active day for the namespace. "background"
# (work the caller runs without a person or Agent turn) records neither.
RetrievalPurpose = Literal["automatic", "explicit", "background"]


@dataclass(frozen=True)
class RetrievalQuery:
    db: AsyncSession
    user_id: str
    namespace: str
    query: str
    top_k: int
    exclude_document_ids: list[str]
    exclude_sections: list[dict[str, str]]
    chunk_types: set[str] | None = None
    signal_paths: list[str] | None = None
    filter_mode: str = "delete"
    rerank: bool = False
    threshold: float = 0.0
    internal_recall_k: int | None = None
    use_agentic: bool | None = None
    agent_explore_model: str | None = None
    conversation_id: str | None = None
    llm_config: LLMConfig | None = None
    include_document_ids: list[str] | None = None
    purpose: RetrievalPurpose = "explicit"
    include_images: bool = True
    # Links are projected after cache lookup. Both modes share the unsigned rows.
    include_page_asset_urls: bool = True

    @property
    def records_hits(self) -> bool:
        return self.purpose == "explicit"

    @property
    def records_activity(self) -> bool:
        return self.purpose != "background"

    @classmethod
    def from_parameters(
        cls,
        *,
        db: AsyncSession,
        user_id: str,
        namespace: str,
        query: str,
        top_k: int,
        exclude_document_ids: list[str],
        exclude_sections: list[dict[str, str]],
        include_document_ids: list[str] | None = None,
        chunk_types: set[str] | None = None,
        signal_paths: list[str] | None = None,
        filter_mode: str = "delete",
        rerank: bool = False,
        threshold: float = 0.0,
        internal_recall_k: int | None = None,
        use_agentic: bool | None = None,
        agent_explore_model: str | None = None,
        conversation_id: str | None = None,
        llm_config: LLMConfig | None = None,
        purpose: RetrievalPurpose = "explicit",
        include_images: bool = True,
        include_page_asset_urls: bool = True,
    ) -> "RetrievalQuery":
        return cls(
            db=db,
            user_id=user_id,
            namespace=normalize_retrieval_namespace(namespace),
            query=str(query).strip(),
            top_k=top_k,
            exclude_document_ids=exclude_document_ids,
            exclude_sections=exclude_sections,
            include_document_ids=include_document_ids,
            chunk_types=chunk_types,
            signal_paths=signal_paths,
            filter_mode=filter_mode,
            rerank=rerank,
            threshold=threshold,
            internal_recall_k=internal_recall_k,
            use_agentic=use_agentic,
            agent_explore_model=agent_explore_model,
            conversation_id=conversation_id,
            llm_config=llm_config,
            purpose=purpose,
            include_images=include_images,
            include_page_asset_urls=include_page_asset_urls,
        )

    def build_cache_extra(self) -> dict[str, Any]:
        text_model: str | None = None
        vision_model: str | None = None
        harness: str = (
            resolve_harness_name() if self.use_agentic is not False else "classic"
        )
        if self.llm_config is not None:
            text_provider = self.llm_config.text_effective()
            vision_provider = self.llm_config.vision_effective()
            text_model = text_provider.model if text_provider is not None else None
            vision_model = vision_provider.model if vision_provider is not None else None
        return {
            "include_document_ids": (
                None if self.include_document_ids is None else sorted(set(self.include_document_ids))
            ),
            "chunk_types": sorted(self.chunk_types) if self.chunk_types else None,
            "signal_paths": self.signal_paths,
            "filter_mode": self.filter_mode,
            "rerank": self.rerank,
            "threshold": self.threshold,
            "internal_recall_k": self.internal_recall_k,
            "use_agentic": self.use_agentic,
            "agent_explore_model": self.agent_explore_model,
            "llm_text_model": text_model,
            "llm_vision_model": vision_model,
            "include_images": self.include_images,
            # Legacy Cursor cache entries may contain provider failures.
            "harness": (
                "cursor_sdk:terminal_status_v1" if harness == "cursor_sdk" else harness
            ),
        }

    def resolve_allowed_chunk_types(self) -> set[str] | None:
        return self.chunk_types

    def resolve_effective_recall_k(self) -> int:
        if self.internal_recall_k is not None:
            return self.internal_recall_k
        return self.top_k * INTERNAL_RECALL_K_MULTIPLIER

    def build_route_context(self) -> RetrievalRouteContext:
        return RetrievalRouteContext(
            db=self.db,
            user_id=self.user_id,
            namespace=self.namespace,
            query=self.query,
            top_k=self.top_k,
            exclude_document_ids=self.exclude_document_ids,
            exclude_sections=self.exclude_sections,
            document_scope=DocumentScope(
                None if self.include_document_ids is None else frozenset(self.include_document_ids),
                frozenset(self.exclude_document_ids),
            ),
            allowed_chunk_types=self.resolve_allowed_chunk_types(),
            chunk_types=self.chunk_types,
            signal_paths=self.signal_paths,
            filter_mode=self.filter_mode,
            rerank=self.rerank,
            threshold=self.threshold,
            internal_recall_k=self.internal_recall_k,
            effective_recall_k=self.resolve_effective_recall_k(),
            use_agentic=self.use_agentic,
            agent_explore_model=self.agent_explore_model,
            conversation_id=self.conversation_id,
            include_images=self.include_images,
        )
