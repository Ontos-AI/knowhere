"""Stream independently scoped automatic retrieval results."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated, Literal

from app.api.dependencies.auth import get_current_user_id
from app.api.v1.routes.retrieval import (
    RetrievalQueryRequest,
    RetrievalQueryResponse,
    execute_retrieval_query,
)
from app.services.rate_limit.data_structures import CurrentUser, RouteAdmissionContext
from app.services.rate_limit.job_admission_service import JobAdmissionService
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from shared.core.constants.api import APIConstants
from shared.core.database import get_db, get_db_context
from shared.models.schemas.retrieval_namespace import normalize_retrieval_namespace
from shared.services.retrieval.execution.batch import RetrievalBatchAdmission
from shared.services.retrieval.search.visual_discovery import VisualQueryEmbedding

router = APIRouter()
_admission = JobAdmissionService()
_QUERY_ROUTE = "/v2/retrieval/query"
_Identifier = Annotated[str, Field(pattern=r"\S", max_length=255)]


class RetrievalGroup(BaseModel, extra="forbid", strict=True):
    group_id: _Identifier
    namespace: _Identifier
    include_document_ids: list[_Identifier] = Field(min_length=1)
    exclude_document_ids: list[_Identifier] = Field(default_factory=list)
    signal_paths: list[str] = Field(default_factory=list)
    filter_mode: Literal["delete", "keep"] = "delete"
    threshold: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    top_k: int = Field(ge=1, le=12)
    data_type: Literal[1]
    use_agentic: Literal[False]
    include_images: Literal[False]
    include_page_asset_urls: Literal[False]
    purpose: Literal["automatic"]

    @field_validator("use_agentic", "include_images", "include_page_asset_urls", mode="before")
    @classmethod
    def validate_false(cls, value: object) -> Literal[False]:
        # Pydantic accepts numeric zero for Literal[False] even in strict mode.
        if value is not False:
            raise ValueError("Expected false")
        return False

    @field_validator("data_type", mode="before")
    @classmethod
    def validate_data_type(cls, value: object) -> int:
        if type(value) is not int:
            raise ValueError("Expected an integer")
        return value

    def build_query(self, query: str) -> RetrievalQueryRequest:
        return RetrievalQueryRequest(
            query=query, **self.model_dump(exclude={"group_id", "include_page_asset_urls"})
        )


class RetrievalBatch(BaseModel, extra="forbid"):
    query: str = Field(pattern=r"\S")
    groups: list[RetrievalGroup] = Field(min_length=1, max_length=13)

    @field_validator("groups")
    @classmethod
    def validate_distinct_groups(cls, groups: list[RetrievalGroup]) -> list[RetrievalGroup]:
        if len({group.group_id for group in groups}) != len(groups):
            raise ValueError("group_id must be unique within a batch")
        return groups


class _GroupResult(BaseModel):
    group_id: str
    status: Literal["ok"] = "ok"
    result: RetrievalQueryResponse


class _GroupFailure(BaseModel):
    group_id: str
    status: Literal["error", "timeout"]
    retryable: Literal[False] = False


async def _execute_group(
    group: RetrievalGroup, query: str, current_user: CurrentUser, embedding: VisualQueryEmbedding,
) -> str:
    try:
        async with asyncio.timeout(APIConstants.AI_QUERY_TIMEOUT), get_db_context() as session:
            result = await execute_retrieval_query(
                group.build_query(query), current_user, session,
                include_page_asset_urls=group.include_page_asset_urls,
                query_embedding=embedding,
            )
        return _GroupResult(
            group_id=group.group_id, result=RetrievalQueryResponse.model_validate(result)
        ).model_dump_json()
    except Exception as error:
        status: Literal["error", "timeout"] = "timeout" if isinstance(error, TimeoutError) else "error"
        logger.warning("Retrieval batch group failed: status={} error_type={}", status, type(error).__name__)
        return _GroupFailure(group_id=group.group_id, status=status).model_dump_json()


async def _stream_results(batch: RetrievalBatch, current_user: CurrentUser) -> AsyncGenerator[str]:
    # The validated group limit bounds concurrent reads. No group waits for another's result.
    namespaces = frozenset(normalize_retrieval_namespace(group.namespace) for group in batch.groups)
    async with (
        VisualQueryEmbedding.share_for_batch(batch.query) as embedding,
        RetrievalBatchAdmission.bind(current_user.user_id, namespaces),
    ):
        pending = {
            asyncio.create_task(_execute_group(group, batch.query, current_user, embedding)): group.group_id
            for group in batch.groups
        }
        try:
            while pending:
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for completed in done:
                    group_id = pending.pop(completed)
                    if completed.cancelled():
                        # A dependency cancelled this group. The client can still read its peers.
                        logger.warning("Retrieval batch group cancelled")
                        yield _GroupFailure(group_id=group_id, status="error").model_dump_json() + "\n"
                    else:
                        yield completed.result() + "\n"
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


class _BatchStream(StreamingResponse):
    """Watch for disconnects even while ASGI 2.4 is waiting for the next result."""

    media_type = "application/x-ndjson"

    def __init__(self, results: AsyncGenerator[str]) -> None:
        self._results = results
        super().__init__(
            results, headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def _send_results(self, send: Send) -> None:
        # Close request-scoped contexts in their own task if the socket fails between yields.
        async with aclosing(self._results):
            await self.stream_response(send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stream = asyncio.create_task(self._send_results(send))
        disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait((stream, disconnect), return_when=asyncio.FIRST_COMPLETED)
            for completed in done:
                await completed
        finally:
            for task in (stream, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stream, disconnect, return_exceptions=True)
        if self.background is not None:
            await self.background()


@router.post("/query-batch", response_class=_BatchStream, status_code=200)
async def query_batch(
    payload: RetrievalBatch,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream one JSON line per group, in completion order.

    Each line contains group_id and status. A successful line has status ok and
    the v2 query response in result. A failed line has status error or timeout
    and retryable=false because retrieval may have recorded activity already.
    """
    # All groups share the principal, guest permissions and rate window of /query.
    current_user = await _admission.resolve_current_user(
        route_context=RouteAdmissionContext(
            method="POST", path=_QUERY_ROUTE, limit_identifier=_QUERY_ROUTE, cost=len(payload.groups)
        ),
        user_id=user_id,
        db=db,
    )
    if db.in_transaction():
        await db.rollback()
    return _BatchStream(_stream_results(payload, current_user))
