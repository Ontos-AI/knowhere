"""Coalesce native access hints; persist them outside retrieval requests."""

import asyncio
from datetime import datetime, timezone
from threading import RLock
from typing import ClassVar

from loguru import logger
from sqlalchemy import DateTime, String, column, func, update, values
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import Values

from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex

_Registry = type[LexicalNamespaceIndex] | type[GrepNamespaceIndex]


class LexicalRecency:
    _pending: ClassVar[dict[tuple[_Registry, str], datetime]] = {}
    _lock: ClassVar[RLock] = RLock()
    _MAX_PENDING: ClassVar[int] = 4096
    _FLUSH_SECONDS: ClassVar[float] = 10

    @classmethod
    def recordAccess(cls, indexId: str, *, registry: _Registry = LexicalNamespaceIndex) -> None:
        key: tuple[_Registry, str] = (registry, indexId)
        with cls._lock:
            cls._pending.pop(key, None)
            cls._pending[key] = datetime.now(timezone.utc)
            if len(cls._pending) > cls._MAX_PENDING:
                cls._pending.pop(next(iter(cls._pending)))

    @classmethod
    def flushAccess(cls, db: Session) -> None:
        with cls._lock:
            pending: dict[tuple[_Registry, str], datetime] = cls._pending
            cls._pending = {}
        # Recency is an eviction hint, not a lifecycle fence. Never change an
        # opening/closing operation's timestamp or move lastUsedAt backwards.
        for registry in (LexicalNamespaceIndex, GrepNamespaceIndex):
            batch: list[tuple[str, datetime]] = [
                (indexId, usedAt) for (role, indexId), usedAt in pending.items() if role is registry
            ]
            if not batch:
                continue
            recent: Values = values(column("identity", String),
                column("used_at", DateTime(timezone=True))).data(batch).alias("recent_access")
            db.execute(update(registry).where(
                registry.id == recent.c.identity, registry.state == "open",
            ).values(lastUsedAt=func.greatest(registry.lastUsedAt, recent.c.used_at)))

    @classmethod
    async def runFlushes(cls, bind: AsyncEngine) -> None:
        while True:
            await asyncio.sleep(cls._FLUSH_SECONDS)
            try:
                async with AsyncSession(bind) as db, db.begin():
                    await db.run_sync(cls.flushAccess)
            except Exception as error:
                # Losing hints can cause an unnecessary reopen, not mixed
                # revisions or lost data. The next batch continues normally.
                logger.warning("Lexical recency flush deferred: error_type={}", type(error).__name__)
