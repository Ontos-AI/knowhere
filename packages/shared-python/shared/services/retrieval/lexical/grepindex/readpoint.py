"""Choose the instant whose published builds a grep read returns, without a lease."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import time

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.config import settings
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.servingbackend import requireServingBackend


@dataclass(frozen=True)
class GrepReadPoint:
    """A build is read if it was live at ``instant``, which is never after the search began.

    Its rows were complete in the index by then, and cleanup keeps them for longer
    than a read can last.
    """

    namespaceIndexId: str
    indexUuid: str
    epoch: int
    instant: datetime
    # The database clock when this point was loaded.
    observedAt: datetime
    # The instant was derived after the search and can be slightly too early. A
    # version published in that gap may already be known to the caller.
    isEstimated: bool

    @classmethod
    async def load(
        cls, db: AsyncSession, scope: LexicalScope, *, searchStartedAt: float | None, earliest: datetime | None,
    ) -> GrepReadPoint:
        """Check that the index may be served and read the database clock.

        ``searchStartedAt`` is the ``time.monotonic()`` before a search that has
        already run, or None if the search follows. ``earliest`` is a database
        time that is known to precede that search.
        """
        # Before a search, take the start of the transaction. It precedes the snapshot,
        # so every version live at that time is visible to it.
        clock = func.transaction_timestamp() if searchStartedAt is None else func.clock_timestamp()
        control = LexicalBackendControl
        registry = GrepNamespaceIndex
        row = (await db.execute(
            select(control.backend, control.mode, control.epoch, control.clusterUuid, registry, clock)
            .select_from(control).outerjoin(registry, registry.id == scope.fingerprint).where(control.id == 1)
            # The session can outlive several reads.
            .execution_options(populate_existing=True)
        )).one_or_none()
        elapsed: float = 0 if searchStartedAt is None else time.monotonic() - searchStartedAt
        if row is None:
            raise LexicalIndexError("No verified grep index is available", isRetryable=True)
        backend, mode, epoch, clusterUuid, index, now = row
        requireServingBackend(backend=backend, mode=mode, expected=settings.KNOWHERE_LEXICAL_BACKEND)
        if index is None or not index.indexUuid:
            raise LexicalIndexError("No verified grep index is available", isRetryable=True)
        if index.incompleteSince is not None:
            raise LexicalIndexError("The grep index is missing committed rows")
        GrepIdentity.requireCurrent(index, clusterUuid=clusterUuid, epoch=epoch)
        # Subtracting the time since the search began keeps both sides on the database clock.
        instant: datetime = now - timedelta(seconds=elapsed)
        if earliest is not None:
            instant = max(instant, earliest)
        return cls(index.id, index.indexUuid, epoch, instant, now,
                   isEstimated=searchStartedAt is not None and earliest is None)
