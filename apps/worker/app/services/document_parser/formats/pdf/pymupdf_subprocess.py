"""
Run PyMuPDF work in bounded gevent-managed spawned children.

PyMuPDF's C extension is not safe under gevent's cooperative threading.
This module provides a single entry point that:
  1. Schedules work through a shared gevent ThreadPool capped per pod
  2. Each scheduled job still gets its own multiprocessing("spawn") child
  3. An optional deadline includes pool wait and bounds all child attempts

Worker contract:
  - Must be a top-level function (picklable by spawn)
  - Decorated with @worker to handle error serialization automatically
  - Signature: (queue: Queue, *args) -> None
  - On success: queue.put({"ok": True, ...payload...})
  - On failure: handled by @worker decorator
"""

import atexit
import functools
import multiprocessing
import os
import queue as queue_module
import time
from shared.services.jobs.parse_checkpoint import check_parse_ownership
from collections.abc import Callable, Iterator, Sequence
from contextvars import copy_context
from dataclasses import dataclass
from multiprocessing.process import BaseProcess
from multiprocessing.queues import Queue as MultiprocessingQueue
from threading import RLock
from typing import TYPE_CHECKING, Any

import psutil
from app.core.runtime_limits import read_pymupdf_max_concurrent
from loguru import logger

from shared.core.exceptions.domain_exceptions import (
    PDFParsingException,
    TimeoutException,
)

if TYPE_CHECKING:
    from gevent.threadpool import ThreadPool as GeventThreadPool

# Default timeout for child processes (seconds)
DEFAULT_TIMEOUT = 3000
PDF_BATCH_PAGES: int = 100
PDF_BATCH_TIMEOUT_SECONDS: int = 300
PDF_STAGE_TIMEOUT_SECONDS: int = 1800
QUEUE_POLL_INTERVAL_SECONDS = 0.1
CHILD_EXIT_GRACE_SECONDS = 5
POST_RESULT_EXIT_GRACE_SECONDS = 5
# Child can exit 0 before multiprocessing.Queue's feeder flushes; retry once.
EMPTY_QUEUE_EXIT_RETRIES = 1
# Children run below the worker process's CPU priority. When the task's CPU is
# saturated the kernel schedules the gevent loop (lease renewal, heartbeats,
# VLM I/O) first; idle CPU still goes to the children at full speed.
CHILD_NICE_INCREMENT = 10
# Payload key the child adds with its own CPU time; the parent logs and drops it.
_CHILD_CPU_KEY = "child_cpu_ms"
PROCESS_POOL_SIZE = read_pymupdf_max_concurrent()
PROCESS_POOL_CONTEXT = multiprocessing.get_context("spawn")

_PROCESS_POOL_EXECUTOR: "GeventThreadPool | None" = None
_PROCESS_POOL_LOCK = RLock()


@dataclass(frozen=True)
class _ChildWaitResult:
    status: str
    result: dict | None = None
    child_pid: int | None = None
    received_at: float | None = None


@dataclass(frozen=True)
class _ThreadPoolTaskResult:
    result: dict | None = None
    error: Exception | None = None


def _wait_for_child_result(
    proc: BaseProcess,
    result_queue: MultiprocessingQueue,
    timeout: int,
    *,
    deadline: float | None = None,
) -> _ChildWaitResult:
    """Read the child queue before join() so large payloads cannot self-timeout."""
    if deadline is None:
        deadline = time.monotonic() + timeout

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _ChildWaitResult(status="timeout")

        try:
            result = result_queue.get(
                timeout=min(remaining, QUEUE_POLL_INTERVAL_SECONDS)
            )
            return _ChildWaitResult(
                status="result",
                result=result,
                received_at=time.monotonic(),
            )
        except queue_module.Empty:
            if not proc.is_alive():
                return _ChildWaitResult(status="crash")


def _get_process_pool_executor() -> "GeventThreadPool":
    global _PROCESS_POOL_EXECUTOR
    with _PROCESS_POOL_LOCK:
        if _PROCESS_POOL_EXECUTOR is None:
            from gevent.threadpool import ThreadPool

            _PROCESS_POOL_EXECUTOR = ThreadPool(maxsize=PROCESS_POOL_SIZE)
            logger.info(
                f"[pymupdf-subprocess] initialized gevent thread pool size={PROCESS_POOL_SIZE}"
            )
        return _PROCESS_POOL_EXECUTOR


def _shutdown_process_pool() -> None:
    global _PROCESS_POOL_EXECUTOR
    with _PROCESS_POOL_LOCK:
        executor = _PROCESS_POOL_EXECUTOR
        _PROCESS_POOL_EXECUTOR = None

    if executor is None:
        return

    executor.kill()
    executor.join()


def _close_result_queue(result_queue: MultiprocessingQueue) -> None:
    """Release parent-side queue resources once the child result is no longer needed."""
    try:
        # Avoid joining the queue feeder thread after we already have the payload;
        # otherwise parent/child teardown can stall each other.
        result_queue.cancel_join_thread()
    except Exception as exc:
        logger.debug(f"Failed to cancel PyMuPDF result queue join: {exc}")

    try:
        result_queue.close()
    except Exception as exc:
        logger.debug(f"Failed to close PyMuPDF result queue: {exc}")


def _is_empty_queue_exit(exc: Exception) -> bool:
    if not isinstance(exc, PDFParsingException):
        return False
    if exc.details.get("reason") != "SUBPROCESS_CRASH":
        return False
    return "exited with code=0 and no result" in (exc.internal_message or "")


def _flush_child_result_queue(queue: object) -> None:
    """Block until the child's queue feeder has written the payload.

    ``Queue.put()`` returns after buffering on a feeder thread. If the child
    process exits before that thread flushes, the parent sees exitcode=0 and
    an empty queue (production CRASH on otherwise-healthy PDFs).
    """
    close = getattr(queue, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        return
    join_thread = getattr(queue, "join_thread", None)
    if not callable(join_thread):
        return
    try:
        join_thread()
    except Exception as exc:
        logger.debug(f"Failed to join PyMuPDF child result queue feeder thread: {exc}")


def _run_worker_in_spawned_process(
    worker_fn,
    args: tuple,
    timeout: int,
    *,
    deadline: float | None = None,
) -> dict:
    """Spawn an isolated child, retrying once if the result queue is dropped."""
    if deadline is not None:
        deadline = min(deadline, time.monotonic() + timeout)
    last_empty_exit: PDFParsingException | None = None
    attempts = 1 + EMPTY_QUEUE_EXIT_RETRIES
    for attempt in range(1, attempts + 1):
        try:
            return _run_worker_in_spawned_process_once(
                worker_fn, args, timeout, deadline=deadline
            )
        except PDFParsingException as exc:
            if attempt < attempts and _is_empty_queue_exit(exc):
                logger.warning(
                    f"[pymupdf-subprocess] retrying fn={worker_fn.__name__} "
                    f"after empty-queue exit 0 (attempt {attempt}/{attempts})"
                )
                last_empty_exit = exc
                continue
            if _is_empty_queue_exit(exc):
                logger.error("PDF child returned no result after {} attempts", attempt)
            raise
    if last_empty_exit is not None:
        raise last_empty_exit
    raise RuntimeError("pymupdf child retry loop exited without a result")


def _run_worker_in_spawned_process_once(
    worker_fn,
    args: tuple,
    timeout: int,
    *,
    deadline: float | None = None,
) -> dict:
    """Spawn one isolated child process, but only after a pooled slot is available."""
    if deadline is not None and time.monotonic() >= deadline:
        raise _make_deadline_error(worker_fn.__name__)

    ctx = PROCESS_POOL_CONTEXT
    result_queue = ctx.Queue()
    proc = ctx.Process(target=worker_fn, args=(result_queue, *args))

    t0: float = time.monotonic()
    if deadline is not None and t0 >= deadline:
        _close_result_queue(result_queue)
        raise _make_deadline_error(worker_fn.__name__)
    proc.start()
    child_pid = proc.pid
    timeout_seconds: float = timeout if deadline is None else deadline - t0
    child_log = logger.bind(
        pymupdf_function=worker_fn.__name__,
        child_pid=child_pid,
        child_timeout_seconds=timeout_seconds,
        child_spawn_ms=round((time.monotonic() - t0) * 1_000),
    )
    child_log.info(f"[pymupdf-subprocess] started pid={child_pid} fn={worker_fn.__name__}")

    wait_result = _wait_for_child_result(proc, result_queue, timeout, deadline=deadline)

    if wait_result.status == "timeout" and not proc.is_alive():
        wait_result = _ChildWaitResult(status="crash")

    if wait_result.status == "timeout":
        child_observation = _read_child_observation(child_pid)
        proc.kill()
        proc.join(timeout=CHILD_EXIT_GRACE_SECONDS)
        _close_result_queue(result_queue)
        elapsed = time.monotonic() - t0
        child_log.bind(
            event="worker.pymupdf_timeout",
            child_elapsed_ms=round(elapsed * 1_000),
            child_exit_code=proc.exitcode,
            **child_observation,
        ).error(
            f"[pymupdf-subprocess] TIMEOUT pid={child_pid} fn={worker_fn.__name__} "
            f"after {timeout_seconds:g}s elapsed={elapsed:.1f}s — child killed"
        )
        raise TimeoutException(
            internal_message=(
                f"pymupdf child timed out after {timeout_seconds:g}s: "
                f"fn={worker_fn.__name__}, pid={child_pid}"
            ),
            retry_after=30,
        )

    if wait_result.status == "crash":
        proc.join(timeout=CHILD_EXIT_GRACE_SECONDS)
        elapsed = time.monotonic() - t0
        _close_result_queue(result_queue)
        child_log.bind(
            event="worker.pymupdf_child_exit",
            child_elapsed_ms=round(elapsed * 1_000),
            child_exit_code=proc.exitcode,
        ).log("WARNING" if proc.exitcode == 0 else "ERROR",
            f"[pymupdf-subprocess] Child exited pid={child_pid} fn={worker_fn.__name__} "
            f"exitcode={proc.exitcode} elapsed={elapsed:.1f}s — no result on queue"
        )
        raise PDFParsingException(
            user_message="Failed to process your document. Please try again.",
            reason="SUBPROCESS_CRASH",
            internal_message=(
                f"pymupdf child exited with code={proc.exitcode} and no result: "
                f"fn={worker_fn.__name__}, pid={child_pid}"
            ),
        )

    # Success path: wait for natural child exit before tearing down the queue.
    # Do not kill — the payload is already in hand; forced kill only adds noise.
    proc.join(timeout=POST_RESULT_EXIT_GRACE_SECONDS)
    elapsed = time.monotonic() - t0
    exit_lag = None
    if wait_result.received_at is not None:
        exit_lag = elapsed - (wait_result.received_at - t0)

    if proc.is_alive():
        logger.debug(
            f"[pymupdf-subprocess] EXIT_DELAY pid={child_pid} fn={worker_fn.__name__} "
            f"elapsed={elapsed:.1f}s exit_lag={exit_lag:.1f}s "
            f"— result returned; leaving child to finish exit without kill"
        )

    _close_result_queue(result_queue)

    result = dict(wait_result.result or {})
    child_cpu_ms = result.pop(_CHILD_CPU_KEY, None)
    child_log = child_log.bind(child_cpu_ms=child_cpu_ms)
    if not result.get("ok"):
        child_log.error(
            f"[pymupdf-subprocess] FAILED pid={child_pid} fn={worker_fn.__name__} "
            f"elapsed={elapsed:.1f}s — {result.get('error_type')}: {result.get('error_msg')}"
        )
        raise PDFParsingException(
            user_message="Failed to process your document. Please try again.",
            reason="SUBPROCESS_FAILED",
            internal_message=(
                f"pymupdf child failed: {result.get('error_type')}: "
                f"{result.get('error_msg')}"
            ),
        )

    child_log.bind(
        child_elapsed_ms=round(elapsed * 1_000),
        child_result_ms=(
            None if wait_result.received_at is None
            else round((wait_result.received_at - t0) * 1_000)
        ),
    ).info(
        f"[pymupdf-subprocess] done pid={child_pid} fn={worker_fn.__name__} "
        f"elapsed={elapsed:.1f}s"
    )
    return result


def _read_child_observation(pid: int | None) -> dict[str, int | str]:
    """Sample an unresponsive child before killing it. It may exit during the read."""
    if pid is None:
        return {}
    try:
        child = psutil.Process(pid)
        with child.oneshot():
            cpu = child.cpu_times()
            return {
                "child_cpu_ms": round((cpu.user + cpu.system) * 1_000),
                "child_rss_bytes": child.memory_info().rss,
                "child_state_at_timeout": child.status(),
                "child_thread_count": child.num_threads(),
            }
    except (psutil.Error, OSError):
        return {}


def _run_worker_in_spawned_process_safe(
    worker_fn,
    args: tuple,
    timeout: int,
    queued_at: float,
    deadline: float | None,
) -> _ThreadPoolTaskResult:
    """Return exceptions to the caller greenlet so gevent does not log them as thread failures."""
    with logger.contextualize(
        worker_pid=os.getpid(),
        pymupdf_pool_size=PROCESS_POOL_SIZE,
        pymupdf_queue_wait_ms=round((time.monotonic() - queued_at) * 1_000),
    ):
        try:
            return _ThreadPoolTaskResult(
                result=_run_worker_in_spawned_process(
                    worker_fn, args, timeout, deadline=deadline
                )
            )
        except Exception as exc:
            return _ThreadPoolTaskResult(error=exc)


atexit.register(_shutdown_process_pool)


def worker(fn):
    """Decorator that wraps a child-process worker with error handling.

    The decorated function still receives (queue, *args). On unhandled
    exception, the error is serialized to the queue as a plain dict
    so the parent can raise a clean RuntimeError. The child lowers its own
    CPU priority first and reports the CPU time it spent with its payload.
    """

    @functools.wraps(fn)
    def wrapped(queue, *args):
        _lower_child_priority()
        measured_queue = _CpuReportingQueue(queue)
        try:
            fn(measured_queue, *args)
        except Exception as exc:
            # Log in child before serializing — child stderr may be the only
            # trace if the parent loses the queue result.
            import traceback

            traceback.print_exc()
            measured_queue.put(
                {
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error_msg": str(exc),
                }
            )
        finally:
            _flush_child_result_queue(queue)

    return wrapped


def _lower_child_priority() -> None:
    # Only a spawned child: a direct in-process call must never slow the worker.
    nice = getattr(os, "nice", None)
    if nice is None or multiprocessing.parent_process() is None:
        return
    try:
        nice(CHILD_NICE_INCREMENT)
    except OSError as exc:
        logger.debug(f"[pymupdf-subprocess] could not lower child priority: {exc}")


class _CpuReportingQueue:
    """Adds the child's CPU time since it started work to each payload it puts."""

    def __init__(self, queue: object) -> None:
        self._queue = queue
        self._cpu_started = time.process_time()

    def put(self, payload: object) -> None:
        if isinstance(payload, dict):
            payload = {
                **payload,
                _CHILD_CPU_KEY: round((time.process_time() - self._cpu_started) * 1_000),
            }
        self._queue.put(payload)  # type: ignore[attr-defined]


def _make_deadline_error(worker_name: str) -> TimeoutException:
    return TimeoutException(
        internal_message=f"PyMuPDF deadline exceeded: fn={worker_name}",
        retry_after=30,
    )


def run_pdf_page_batches(
    worker_fn: Callable[..., None],
    pdf_path: str,
    pages: Sequence[int] | None,
    *worker_args: Any,
    timeout: int = PDF_BATCH_TIMEOUT_SECONDS,
    deadline: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield in-order subprocess results under one deadline including pool waits.

    Each worker takes a list of one-based pages after the PDF path. To handle
    an unknown page count, pass None and return page_count with the first batch.
    """
    if deadline is None:
        deadline = time.monotonic() + PDF_STAGE_TIMEOUT_SECONDS
    batch_timeout: int = min(timeout, PDF_BATCH_TIMEOUT_SECONDS)

    def submit_batch(batch: list[int]) -> dict[str, Any]:
        with logger.contextualize(pdf_first_page=batch[0], pdf_last_page=batch[-1]):
            return run_in_child_process(
                worker_fn, pdf_path, batch, *worker_args,
                timeout=batch_timeout, deadline=deadline,
            )

    if pages is None:
        result: dict[str, Any] = submit_batch(list(range(1, PDF_BATCH_PAGES + 1)))
        page_count: int = int(result["page_count"])
        yield result
        pages = range(PDF_BATCH_PAGES + 1, page_count + 1)
    for offset in range(0, len(pages), PDF_BATCH_PAGES):
        yield submit_batch(list(pages[offset : offset + PDF_BATCH_PAGES]))
    if time.monotonic() >= deadline:
        raise _make_deadline_error(worker_fn.__name__)


def run_in_child_process(
    worker_fn,
    *args,
    timeout: int = DEFAULT_TIMEOUT,
    deadline: float | None = None,
):
    """Run PyMuPDF work through a bounded gevent threadpool slot.

    Args:
        worker_fn: Top-level function with signature (queue, *args) -> None.
        *args: Arguments forwarded to worker_fn after the queue.
        timeout: Max seconds to wait before killing the child.
        deadline: Optional monotonic deadline covering pool wait and execution.
            With a deadline, retries also share the execution timeout.

    Returns:
        dict with at least {"ok": True, ...} from the worker.

    Raises:
        TimeoutError: Child did not finish within timeout.
        RuntimeError: Child exited abnormally or reported failure.
    """
    logger.info(
        f"[pymupdf-subprocess] queued fn={worker_fn.__name__} "
        f"pool_size={PROCESS_POOL_SIZE}"
    )

    check_parse_ownership()
    executor = _get_process_pool_executor()
    caller_context = copy_context()
    queued_at = time.monotonic()
    is_waiting_for_batch: bool = True

    def run_with_caller_context() -> _ThreadPoolTaskResult:
        if not is_waiting_for_batch:
            return _ThreadPoolTaskResult(error=_make_deadline_error(worker_fn.__name__))
        return caller_context.run(
            _run_worker_in_spawned_process_safe,
            worker_fn,
            args,
            timeout,
            queued_at,
            deadline,
        )

    if deadline is None:
        task_result = executor.apply(run_with_caller_context)
    else:
        from gevent import Timeout

        remaining: float = deadline - time.monotonic()
        if remaining <= 0:
            raise _make_deadline_error(worker_fn.__name__)
        # The native thread enforces the same deadline before spawning and
        # during the child wait, including when the caller stops waiting.
        try:
            with Timeout(remaining, _make_deadline_error(worker_fn.__name__)):
                task_result = executor.apply(run_with_caller_context)
        finally:
            # Cancelling the wait does not remove work already queued in the pool.
            is_waiting_for_batch = False
    check_parse_ownership()
    if task_result.error is not None:
        raise task_result.error
    return task_result.result or {}
