"""Share only the admission metadata of authenticated automatic queries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.asyncread import AdditiveAdmission
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.stats.recorder import schedule_batch_active_days

_current: ContextVar[RetrievalBatchAdmission | None] = ContextVar("retrieval_batch", default=None)


class RetrievalBatchAdmission:
    def __init__(self, user_id: str, namespaces: frozenset[str]) -> None:
        self._user_id = user_id
        self._namespaces = namespaces
        self._registry: asyncio.Task[AdditiveAdmission] | None = None

    @staticmethod
    @asynccontextmanager
    async def bind(user_id: str, namespaces: frozenset[str]) -> AsyncIterator[None]:
        batch = RetrievalBatchAdmission(user_id, namespaces)
        schedule_batch_active_days(user_id=user_id, namespaces=namespaces)
        token = _current.set(batch)
        try:
            yield
        finally:
            _current.reset(token)
            if batch._registry is not None:
                batch._registry.cancel()
                await asyncio.gather(batch._registry, return_exceptions=True)

    @staticmethod
    def current(user_id: str, namespace: str) -> RetrievalBatchAdmission | None:
        batch = _current.get()
        if batch is None or user_id != batch._user_id or namespace not in batch._namespaces:
            return None
        return batch

    async def read_registry(self, engine: AsyncEngine) -> AdditiveAdmission | None:
        if self._registry is None:
            fingerprints = frozenset(
                LexicalScope(ownerId=self._user_id, namespace=namespace).fingerprint
                for namespace in self._namespaces
                if CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
            )
            self._registry = asyncio.create_task(AdditiveAdmission.capture(engine, fingerprints))
        try:
            return await asyncio.shield(self._registry)
        except SQLAlchemyError as error:
            # A failed shared read cannot admit a group. Each reader must check its own gate.
            logger.warning("Batch registry read failed: error_type={}", type(error).__name__)
            return None
