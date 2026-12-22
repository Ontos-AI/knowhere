"""The daily OpenSearch backup check writes one error when the last day has no good backup."""

import contextlib
import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest
from pydantic import ValidationError

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-backup-check-unit")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

if TYPE_CHECKING:
    from loguru import Record

_Handler = Callable[[httpx.Request], httpx.Response]
_Check = Callable[[_Handler], str]


def _snapshot(name: str, state: str, hoursAgo: float, *, isScheduled: bool = True) -> dict[str, object]:
    moment: datetime = datetime.now(UTC) - timedelta(hours=hoursAgo)
    millis: int = int(moment.timestamp() * 1000)
    body: dict[str, object] = {"snapshot": name, "state": state, "start_time_in_millis": millis - 60_000,
        "end_time_in_millis": 0 if state == "IN_PROGRESS" else millis}
    return {**body, "metadata": {"sm_policy": "knowhere-prod-daily"}} if isScheduled else body


def _respond(*snapshots: dict[str, object]) -> _Handler:
    # The response filter returns an empty object when nothing matches.
    return lambda request: httpx.Response(200, json={"snapshots": list(snapshots)} if snapshots else {})


@pytest.fixture
def records() -> Iterator[list["Record"]]:
    from loguru import logger

    captured: list["Record"] = []
    sink: int = logger.add(lambda message: captured.append(message.record), level="INFO")
    yield captured
    logger.remove(sink)


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> _Check:
    from shared.core.config import settings
    from shared.services.retrieval.lexical import backup_check

    @contextlib.contextmanager
    def freeLock(name: str, period_seconds: int, buffer_seconds: int = 0) -> Iterator[bool]:
        yield True

    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY", "knowhere-prod-full")
    monkeypatch.setattr(backup_check, "periodic_task_lock", freeLock)
    monkeypatch.setattr(backup_check, "_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(backup_check, "_getPublishedPairs", lambda: {})

    def run(handler: _Handler) -> str:
        client: httpx.Client = httpx.Client(
            base_url="https://opensearch.test:9200", transport=httpx.MockTransport(handler))
        monkeypatch.setattr(backup_check.OpenSearchRuntime, "resolve", lambda endpoint: SimpleNamespace(client=client))
        return backup_check.checkLexicalBackup()

    return run


def _errors(records: list["Record"]) -> list["Record"]:
    return [record for record in records if record["level"].name == "ERROR"]


def test_successful_snapshot_must_cover_both_published_indexes(
    check: _Check, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.lexical import backup_check

    published: datetime = datetime.now(UTC) - timedelta(days=2)
    monkeypatch.setattr(backup_check, "_getPublishedPairs", lambda: {"business-a": published, "business_grep-a": published})
    snapshot: dict[str, object] = _snapshot("today", "SUCCESS", 1)
    assert check(_respond({**snapshot, "indices": ["business-a"]})) == "overdue"
    assert check(_respond({**snapshot, "indices": ["business-a", "business_grep-a"]})) == "verified"


def test_fresh_good_backup_writes_no_error(check: _Check, records: list["Record"]) -> None:
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return _respond(_snapshot("old", "SUCCESS", 25), _snapshot("new", "SUCCESS", 1))(request)

    assert check(handle) == "verified"
    assert requested == ["/_snapshot/knowhere-prod-full/_all"]
    assert not _errors(records)
    assert records[-1]["extra"]["event"] == "lexical.backup.verified"
    assert records[-1]["extra"]["last_good_snapshot"] == "new"


@pytest.mark.parametrize(("snapshots", "lastGood", "latestState"), [
    ((), None, None),
    ((_snapshot("failed", "FAILED", 1),), None, "FAILED"),
    ((_snapshot("yesterday", "SUCCESS", 25),), "yesterday", "SUCCESS"),
    ((_snapshot("yesterday", "SUCCESS", 25), _snapshot("today", "PARTIAL", 1)), "yesterday", "PARTIAL"),
    ((_snapshot("yesterday", "SUCCESS", 25), _snapshot("today", "IN_PROGRESS", 1)), "yesterday", "IN_PROGRESS"),
    ((_snapshot("manual", "SUCCESS", 1, isScheduled=False),), None, None),
], ids=["none", "failed", "missed-run", "partial", "still-running", "manual-only"])
def test_day_without_a_good_backup_writes_one_error(
    check: _Check, records: list["Record"], snapshots: tuple[dict[str, object], ...],
    lastGood: str | None, latestState: str | None,
) -> None:
    assert check(_respond(*snapshots)) == "overdue"
    errors: list["Record"] = _errors(records)
    assert len(errors) == 1
    assert errors[0]["extra"]["event"] == "lexical.backup.overdue"
    assert errors[0]["extra"]["last_good_snapshot"] == lastGood
    assert errors[0]["extra"]["latest_state"] == latestState


def test_unreadable_status_writes_one_error_after_retries(check: _Check, records: list["Record"]) -> None:
    attempts: list[int] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(403, json={"error": "security_exception"})

    assert check(refuse) == "unverified"
    assert len(attempts) == 3
    errors: list["Record"] = _errors(records)
    assert len(errors) == 1
    assert errors[0]["extra"]["event"] == "lexical.backup.unverified"
    assert errors[0]["extra"]["http_status"] == 403


@pytest.mark.parametrize("failure", ["timeout", "malformed"])
def test_one_failed_read_recovers_without_an_error(check: _Check, records: list["Record"], failure: str) -> None:
    attempts: list[int] = []

    def recover(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) > 1:
            return _respond(_snapshot("new", "SUCCESS", 1))(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, content=json.dumps({"snapshots": "unexpected"}))

    assert check(recover) == "verified"
    assert len(attempts) == 2
    assert not _errors(records)


def test_empty_repository_turns_the_check_off(
    check: _Check, records: list["Record"], monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared.core.config import settings

    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("A disabled check must not contact OpenSearch")

    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY", "")
    assert check(fail) == "disabled"
    assert not records


def test_repository_setting_is_off_by_default_and_rejects_paths() -> None:
    from shared.core.config.publication import PublicationConfig

    assert PublicationConfig.model_fields["KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY"].default == ""
    with pytest.raises(ValidationError):
        PublicationConfig(KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY="repository/../other")


def test_check_runs_once_a_day_after_the_snapshot() -> None:
    from celery.schedules import crontab
    from shared.core.celery_app import celery_app
    from shared.services.retrieval.lexical.backup_check import CHECK_BACKUP_TASK

    entry: dict[str, object] = celery_app.conf.beat_schedule["check-lexical-backup"]
    schedule: object = entry["schedule"]
    assert isinstance(schedule, crontab)
    assert (schedule.hour, schedule.minute) == ({20}, {7})
    assert entry["task"] == CHECK_BACKUP_TASK
    assert CHECK_BACKUP_TASK in celery_app.tasks
    assert "shared.services.retrieval.lexical.backup_check" in celery_app.conf.include
    route: dict[str, object] = celery_app.amqp.router.route({}, CHECK_BACKUP_TASK, args=(), kwargs={})
    assert getattr(route["queue"], "name") == "lexical_maintenance"
