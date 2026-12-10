"""Child workers must flush the multiprocessing queue before exiting."""

from __future__ import annotations

from threading import Event
from types import SimpleNamespace

import pytest
from gevent.threadpool import ThreadPool

import app.services.document_parser.formats.pdf.pymupdf_subprocess as subprocess_mod
from shared.core.exceptions.domain_exceptions import PDFParsingException, TimeoutException


class _FakeQueue:
    def __init__(self) -> None:
        self.items: list[object] = []
        self.closed = False
        self.joined = False

    def put(self, item: object) -> None:
        self.items.append(item)

    def close(self) -> None:
        self.closed = True

    def join_thread(self) -> None:
        self.joined = True


def test_worker_decorator_flushes_queue_after_success() -> None:
    @subprocess_mod.worker
    def _ok(queue: _FakeQueue, value: str) -> None:
        queue.put({"ok": True, "value": value})

    queue = _FakeQueue()
    _ok(queue, "payload")

    assert len(queue.items) == 1
    payload = queue.items[0]
    assert isinstance(payload, dict)
    # The wrapper adds the child's own CPU time; the parent logs and drops it.
    child_cpu_ms = payload.pop("child_cpu_ms")
    assert child_cpu_ms >= 0
    assert payload == {"ok": True, "value": "payload"}
    assert queue.closed is True
    assert queue.joined is True


def test_worker_decorator_flushes_queue_after_failure() -> None:
    @subprocess_mod.worker
    def _boom(queue: _FakeQueue) -> None:
        raise RuntimeError("child failed")

    queue = _FakeQueue()
    _boom(queue)

    assert queue.items[0]["ok"] is False
    assert queue.items[0]["error_type"] == "RuntimeError"
    assert queue.closed is True
    assert queue.joined is True


def test_empty_queue_exit_is_retryable() -> None:
    exc = PDFParsingException(
        user_message="Failed to process your document. Please try again.",
        reason="SUBPROCESS_CRASH",
        internal_message=(
            "pymupdf child exited with code=0 and no result: "
            "fn=_probe_assets_worker, pid=2049"
        ),
    )
    assert subprocess_mod._is_empty_queue_exit(exc) is True


def test_nonzero_crash_is_not_retryable() -> None:
    exc = PDFParsingException(
        user_message="Failed to process your document. Please try again.",
        reason="SUBPROCESS_CRASH",
        internal_message="pymupdf child exited with code=-9 and no result: fn=x, pid=1",
    )
    assert subprocess_mod._is_empty_queue_exit(exc) is False


@pytest.mark.parametrize(
    ("overall_deadline", "expected_batch_deadline"),
    [(None, None), (1900.0, 1300.0), (1120.0, 1120.0)],
)
def test_empty_queue_exit_retries_once_with_same_batch_budget(
    monkeypatch: pytest.MonkeyPatch,
    overall_deadline: float | None,
    expected_batch_deadline: float | None,
) -> None:
    attempt_deadlines: list[float | None] = []
    crash = PDFParsingException(
        user_message="Failed to process your document. Please try again.",
        reason="SUBPROCESS_CRASH",
        internal_message=(
            "pymupdf child exited with code=0 and no result: "
            "fn=_probe_assets_worker, pid=2049"
        ),
    )

    def run_attempt(
        _worker_fn: object, _args: tuple, _timeout: int, *, deadline: float | None
    ) -> dict[str, object]:
        attempt_deadlines.append(deadline)
        if len(attempt_deadlines) == 1:
            raise crash
        return {"ok": True, "assets": []}

    monkeypatch.setattr(subprocess_mod, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    monkeypatch.setattr(subprocess_mod, "_run_worker_in_spawned_process_once", run_attempt)
    result: dict[str, object] = subprocess_mod._run_worker_in_spawned_process(
        lambda: None, (), 300, deadline=overall_deadline
    )
    assert result == {"ok": True, "assets": []}
    assert attempt_deadlines == [expected_batch_deadline, expected_batch_deadline]


def test_deadline_expires_while_waiting_for_process_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor: ThreadPool = ThreadPool(maxsize=1)
    release_slot: Event = Event()
    late_starts: list[bool] = []
    executor.spawn(release_slot.wait)
    monkeypatch.setattr(subprocess_mod, "_get_process_pool_executor", lambda: executor)
    # Model the hub timer waking before the next monotonic clock tick.
    monkeypatch.setattr(subprocess_mod, "time", SimpleNamespace(monotonic=lambda: 1000.0))

    def reject_late_process(*_args: object, **_kwargs: object) -> None:
        late_starts.append(True)
        raise AssertionError("An expired batch must not start a child process")

    monkeypatch.setattr(subprocess_mod.PROCESS_POOL_CONTEXT, "Process", reject_late_process)
    try:
        with pytest.raises(TimeoutException, match="PyMuPDF deadline"):
            subprocess_mod.run_in_child_process(
                reject_late_process, timeout=300, deadline=1000.05
            )
    finally:
        release_slot.set()
        executor.join()
        executor.kill()
    assert late_starts == []


def test_worker_called_in_process_keeps_the_caller_priority() -> None:
    import os

    @subprocess_mod.worker
    def _ok(queue: _FakeQueue) -> None:
        queue.put({"ok": True})

    before = os.nice(0)
    _ok(_FakeQueue())

    assert os.nice(0) == before
