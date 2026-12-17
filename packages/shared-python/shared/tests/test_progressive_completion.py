"""Final artifact publication and its outbox event form one logical commit."""

from unittest.mock import Mock

import pytest

from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.models.schemas.progressive_ingestion import StoredSnapshot
from shared.services.jobs.progressive_completion import commit_final_completion
from shared.services.jobs.progressive_ingestion import (
    initialize_baseline_state,
    read_progressive_state,
)
from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox, WebhookOutboxEvent
from shared.services.retrieval import corpus_storage


def test_final_completion_records_identity_and_emits_only_once() -> None:
    baseline = StoredSnapshot(
        snapshot_id="s0",
        stage="baseline",
        job_id="j",
        job_result_id="r",
        document_id="d",
        checksum="a" * 64,
        archive_key="results/j/s0.zip",
    )
    result = JobResult(
        id="r",
        job_id="j",
        document_id="d",
        delivery_mode="url",
        document_metadata={
            "progressive": initialize_baseline_state(
                snapshot=baseline, missing_pages=[]
            ).model_dump()
        },
    )
    final = baseline.model_copy(
        update={
            "snapshot_id": "s1",
            "stage": "final",
            "archive_key": "results/j/s1.zip",
        }
    )
    outbox = Mock(spec=SyncJobWebhookOutbox)
    db = Mock()
    commit_final_completion(
        db, job_id="j", job_result=result, snapshot=final, outbox=outbox
    )
    state = read_progressive_state(result.document_metadata)
    assert state is not None
    assert state.enhancement.status == "complete"
    assert state.current_snapshot_id == "s1"
    assert state.snapshots[0] == baseline
    assert result.result_s3_key == "results/j/s1.zip"
    outbox.create_event.assert_called_once()
    assert (
        outbox.create_event.call_args.kwargs["event_type"] == "job.enrichment.completed"
    )
    assert outbox.create_event.call_args.kwargs["extra_payload"]["snapshot_id"] == "s1"
    assert (
        commit_final_completion(
            db, job_id="j", job_result=result, snapshot=final, outbox=outbox
        )
        is None
    )
    outbox.create_event.assert_called_once()


@pytest.mark.parametrize("backend", ["postgresql", "opensearch"])
def test_final_webhook_respects_publication_backend(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", backend)
    db: Mock = Mock()
    db.scalar.return_value = Job(
        webhook_url="https://callback.example",
        webhook_enabled=True,
        webhook_events=None,
    )
    db.scalars.return_value.first.return_value = None
    db.execute.return_value.one_or_none.return_value = None
    event: WebhookOutboxEvent | None = SyncJobWebhookOutbox().create_event(
        db, job_id="j", event_type="job.enrichment.completed"
    )
    if backend == "opensearch":
        assert event is None
        db.add.assert_not_called()
        return
    payload: dict[str, object] = db.add.call_args.args[0].payload
    assert payload["status"] == "completed"
    assert "completed_at" in payload
