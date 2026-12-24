"""Daily check that OpenSearch took a good scheduled snapshot of the lexical indexes.

A Snapshot Management policy on the node takes the snapshots. This check runs in the
worker, outside that node, and writes one error record when the last day has no good
snapshot. The record reaches the existing Logfire error-log alert through Loguru.
"""

import time
from datetime import UTC, datetime, timedelta
from typing import Final

import httpx
from loguru import logger
from pydantic import AliasPath, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from shared.core.celery_app import celery_app
from shared.core.config import settings
from shared.core.database_sync import get_sync_session_factory
from shared.core.logging import LogEvent
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.redis.periodic_task_lock import periodic_task_lock
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.runtime import OpenSearchRuntime

CHECK_BACKUP_TASK: Final[str] = "shared.services.retrieval.lexical.backup_check.checkLexicalBackup"
# Duplicate Beat firings arrive together, so an hour is enough to drop them.
_DUPLICATE_WINDOW_SECONDS: Final[int] = 3600
# The check runs about an hour after the snapshot starts. Yesterday's snapshot is then
# older than a day, so a single missed run is reported the same day.
_MAXIMUM_AGE: Final[timedelta] = timedelta(hours=24)
_MAXIMUM_ATTEMPTS: Final[int] = 3
_RETRY_DELAY_SECONDS: Final[float] = 20
_REQUEST_TIMEOUT_SECONDS: Final[float] = 30
_FIELDS: Final[str] = ",".join(
    f"snapshots.{name}" for name in ("snapshot", "state", "start_time_in_millis", "end_time_in_millis", "metadata.sm_policy", "indices"))


class _Metadata(BaseModel):
    sm_policy: str | None = None


class _Snapshot(BaseModel):
    snapshot: str
    state: str
    start_time_in_millis: int = 0
    end_time_in_millis: int = 0
    metadata: _Metadata = Field(default_factory=_Metadata)
    indices: frozenset[str] = frozenset()


class _SnapshotList(BaseModel):
    # The response filter drops the key when the repository is empty.
    snapshots: tuple[_Snapshot, ...] = ()


class _IndexIdentity(BaseModel):
    uuid: str = Field(validation_alias=AliasPath("settings", "index", "uuid"), min_length=1)
    createdAtMillis: int = Field(validation_alias=AliasPath("settings", "index", "creation_date"), gt=0)


class _IndexCatalog(BaseModel):
    indices: dict[str, _IndexIdentity] = Field(validation_alias=AliasPath("metadata", "indices"))


@celery_app.task(name=CHECK_BACKUP_TASK)
def checkLexicalBackup() -> str:
    """Report whether the last day has a good snapshot; does nothing without a repository."""
    repository: str = settings.KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY
    if not repository:
        return "disabled"
    with periodic_task_lock(CHECK_BACKUP_TASK, period_seconds=_DUPLICATE_WINDOW_SECONDS) as acquired:
        if not acquired:
            return "skipped"
        try:
            snapshots: tuple[_Snapshot, ...] = _readScheduledSnapshots(repository)
            return _report(repository, snapshots, datetime.now(UTC))
        except (LexicalIndexError, httpx.HTTPError, ValueError, SQLAlchemyError) as error:
            logger.bind(event=LogEvent.LEXICAL_BACKUP_UNVERIFIED.value, repository=repository,
                error_type=type(error).__name__, http_status=_getStatus(error)).error(
                "OpenSearch backup status could not be read")
            return "unverified"


def _readScheduledSnapshots(repository: str) -> tuple[_Snapshot, ...]:
    """Read the snapshots a policy created; a manual snapshot may cover only some indexes."""
    attempt: int = 1
    while True:
        try:
            response: httpx.Response = OpenSearchRuntime.resolve(settings.KNOWHERE_OPENSEARCH_URL).client.get(
                f"/_snapshot/{repository}/_all", params={"filter_path": _FIELDS}, timeout=_REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            listed: _SnapshotList = _SnapshotList.model_validate_json(response.content)
            return tuple(snapshot for snapshot in listed.snapshots if snapshot.metadata.sm_policy)
        except (LexicalIndexError, httpx.HTTPError, ValueError):
            if attempt >= _MAXIMUM_ATTEMPTS:
                raise
            attempt += 1
            time.sleep(_RETRY_DELAY_SECONDS)


def _getRegisteredIndexes() -> dict[str, int]:
    """Receipt cleanup cannot change when a physical index first needed coverage."""
    with get_sync_session_factory().begin() as database:
        records = database.execute(select(
            LexicalNamespaceIndex.indexName, LexicalNamespaceIndex.indexUuid,
            GrepNamespaceIndex.indexName, GrepNamespaceIndex.indexUuid,
        ).select_from(GrepNamespaceIndex)
          .outerjoin(LexicalNamespaceIndex, LexicalNamespaceIndex.id == GrepNamespaceIndex.id)
          .where(GrepNamespaceIndex.indexUuid.is_not(None)))
        registered: dict[str, str] = {}
        for baseline, baselineUuid, grep, grepUuid in records:
            if not baseline or not baselineUuid or not grepUuid:
                raise LexicalIndexError("Backup cannot identify the registered index pair")
            registered[baseline] = baselineUuid
            registered[grep] = grepUuid
    if not registered:
        return {}
    # One catalog read covers open and idle closed indexes. A replacement with
    # the same name cannot use its newer creation time to excuse a missing backup.
    prefix: str = settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX
    response: httpx.Response = OpenSearchRuntime.resolve(settings.KNOWHERE_OPENSEARCH_URL).client.get(
        f"/_cluster/state/metadata/{prefix}-*,{prefix}_grep-*",
        params={"expand_wildcards": "all", "filter_path": (
            "metadata.indices.*.settings.index.uuid,metadata.indices.*.settings.index.creation_date"
        )},
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    identities: dict[str, _IndexIdentity] = _IndexCatalog.model_validate_json(response.content).indices
    if any(name not in identities or identities[name].uuid != identity for name, identity in registered.items()):
        raise LexicalIndexError("Backup catalog differs from the registered index identities")
    return {name: identities[name].createdAtMillis for name in registered}


def _report(repository: str, snapshots: tuple[_Snapshot, ...], now: datetime) -> str:
    latest: _Snapshot | None = max(snapshots, key=lambda snapshot: snapshot.start_time_in_millis, default=None)
    indexes: dict[str, int] = _getRegisteredIndexes() if snapshots else {}
    good: _Snapshot | None = max((snapshot for snapshot in snapshots if snapshot.state == "SUCCESS"
        and 0 < snapshot.start_time_in_millis <= snapshot.end_time_in_millis
        and all(createdAt > snapshot.start_time_in_millis or name in snapshot.indices
                for name, createdAt in indexes.items())),
        key=lambda snapshot: snapshot.end_time_in_millis, default=None)
    goodAt: datetime | None = None if good is None else datetime.fromtimestamp(good.end_time_in_millis / 1000, UTC)
    record = logger.bind(repository=repository,
        last_good_snapshot=None if good is None else good.snapshot,
        last_good_at=None if goodAt is None else goodAt.isoformat(),
        latest_snapshot=None if latest is None else latest.snapshot,
        latest_state=None if latest is None else latest.state)
    if goodAt is None or now - goodAt > _MAXIMUM_AGE:
        record.bind(event=LogEvent.LEXICAL_BACKUP_OVERDUE.value).error(
            "OpenSearch has no good backup from the last 24 hours")
        return "overdue"
    record.bind(event=LogEvent.LEXICAL_BACKUP_VERIFIED.value).info("OpenSearch backup is up to date")
    return "verified"


def _getStatus(error: Exception) -> int | None:
    return error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
