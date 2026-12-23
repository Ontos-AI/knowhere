"""Greenlet-safe token usage tracker for document parsing pipeline.

In the gevent worker, child greenlets (GeventPool.spawn) do NOT inherit
``ContextVar`` or ``threading.local`` from the parent.  We therefore use
a module-level dict keyed by the *root* greenlet id of the current parse
task.  ``init_tracker`` sets the greenlet id; ``record_tokens`` looks it
up the chain via ``gevent.getcurrent()`` so that child greenlets spawned
within the same parse task all accumulate into the same dict.

Thread-safety: multiple parse tasks in the same worker process each have
distinct root greenlet ids, so their accumulators never collide.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from collections.abc import Iterator
from typing import Any

from shared.utils.greenlet_lineage import greenlet_lineage

_trackers: dict[int, dict[str, Any]] = {}
_lock = threading.Lock()

# Native threads (or greenlets) bound to a parse task by ``bind_token_tracker``,
# keyed by their own id.  Each entry is owned by a live ``bind_token_tracker``
# block and removed when it exits; looked-up lineage ids are never stored here,
# because a greenlet id is reused once its greenlet ends.
_bound_root_ids: dict[int, int] = {}

# TODO(parse-total-token-limit): Add one optional parse-wide token limit here,
# defaulting to unlimited. Enforcement must reserve before provider calls and
# commit/refund atomically so concurrent greenlets and native threads share the
# same limit without reintroducing stage-specific ledgers.


def _current_greenlet_id() -> int:
    try:
        import gevent
        return id(gevent.getcurrent())
    except ImportError:
        import threading as _threading
        return _threading.get_ident()


def _find_root_id() -> int | None:
    """Walk the greenlet spawn lineage to find a registered root id.

    The lineage is walked on every lookup: a greenlet id is reused once its
    greenlet ends, so a cached child id could later point another task at
    this task's ledger.
    """
    gid = _current_greenlet_id()
    # Check self first (fastest path for the root greenlet)
    if gid in _trackers:
        return gid
    # A native thread bound by ``bind_token_tracker`` has no lineage to the root
    if gid in _bound_root_ids:
        return _bound_root_ids[gid]
    for greenlet in greenlet_lineage():
        if id(greenlet) in _trackers:
            return id(greenlet)
    return None


def init_token_tracker() -> dict[str, Any]:
    """Create a new token accumulator for the current parse task.

    Must be called from the root greenlet of the task (i.e. from
    ``execute_document_parse``).  Returns the mutable dict that will
    accumulate all token usage for the lifetime of this task.
    """
    gid = _current_greenlet_id()
    tracker = empty_token_usage()
    with _lock:
        _trackers[gid] = tracker
    return tracker


def get_current_token_tracker() -> dict[str, Any] | None:
    """Return the active token accumulator for this task, if any."""
    root = _find_root_id()
    if root is None:
        return None
    return _trackers.get(root)


def get_current_token_tracker_root_id() -> int | None:
    """Return the active parse tracker root id for child-context propagation."""
    return _find_root_id()


@contextmanager
def bind_token_tracker(root_id: int | None) -> Iterator[None]:
    """Temporarily bind the current native thread/greenlet to a parse tracker."""
    if root_id is None:
        yield
        return

    gid = _current_greenlet_id()
    with _lock:
        previous = _bound_root_ids.get(gid)
        _bound_root_ids[gid] = root_id
    try:
        yield
    finally:
        with _lock:
            if previous is None:
                _bound_root_ids.pop(gid, None)
            else:
                _bound_root_ids[gid] = previous


def cleanup_token_tracker() -> None:
    """Remove the tracker for the current greenlet.  Call after parsing."""
    gid = _current_greenlet_id()
    with _lock:
        _trackers.pop(gid, None)


def _normalize_bucket_key(value: str | None, fallback: str) -> str:
    normalized = str(value or "").strip()
    return normalized or fallback


def empty_token_usage() -> dict[str, Any]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "calls": 0,
        "duration_ms": 0,
        "by_model": {},
        "by_task": {},
    }


def merge_token_usage(destination: dict[str, Any], source: dict[str, Any]) -> None:
    """Add ``source`` token buckets into ``destination`` in place."""
    for key, value in source.items():
        if isinstance(value, dict):
            child = destination.setdefault(str(key), {})
            if isinstance(child, dict):
                merge_token_usage(child, value)
        elif isinstance(value, int | float) and not isinstance(value, bool):
            destination[str(key)] = int(destination.get(str(key), 0) or 0) + int(value)


def _add_usage(
    bucket: dict[str, Any],
    usage: dict[str, int],
    *,
    duration_ms: int = 0,
) -> None:
    bucket["prompt_tokens"] = bucket.get("prompt_tokens", 0) + usage.get("prompt_tokens", 0)
    bucket["completion_tokens"] = bucket.get("completion_tokens", 0) + usage.get("completion_tokens", 0)
    bucket["total_tokens"] = bucket.get("total_tokens", 0) + usage.get("total_tokens", 0)
    if "audio_seconds" in usage:
        # Speech providers bill audio duration instead of tokens.
        bucket["audio_seconds"] = int(bucket.get("audio_seconds", 0) or 0) + int(
            usage["audio_seconds"]
        )
    bucket["calls"] = bucket.get("calls", 0) + 1
    bucket["duration_ms"] = int(bucket.get("duration_ms", 0) or 0) + max(int(duration_ms), 0)


def record_tokens(
    usage: dict[str, int],
    *,
    model: str | None = None,
    task: str | None = None,
    duration_ms: int = 0,
) -> None:
    """Accumulate token usage into the current task's tracker.

    Safe to call from any greenlet (root or child).  If no tracker is
    active (e.g. called from retrieval or outside a parse task), this
    is a silent no-op.
    """
    root = _find_root_id()
    if root is None:
        return
    tracker = _trackers.get(root)
    if tracker is None:
        return
    model_key = _normalize_bucket_key(model, "unknown")
    task_key = _normalize_bucket_key(task, "unknown")
    elapsed_ms = max(int(duration_ms), 0)
    with _lock:
        _add_usage(tracker, usage, duration_ms=elapsed_ms)
        by_model = tracker.setdefault("by_model", {})
        if isinstance(by_model, dict):
            model_bucket = by_model.setdefault(model_key, {})
            if isinstance(model_bucket, dict):
                _add_usage(model_bucket, usage, duration_ms=elapsed_ms)
        by_task = tracker.setdefault("by_task", {})
        if isinstance(by_task, dict):
            task_bucket = by_task.setdefault(task_key, {})
            if isinstance(task_bucket, dict):
                _add_usage(task_bucket, usage, duration_ms=elapsed_ms)
                task_models = task_bucket.setdefault("models", {})
                if isinstance(task_models, dict):
                    task_model_bucket = task_models.setdefault(model_key, {})
                    if isinstance(task_model_bucket, dict):
                        _add_usage(task_model_bucket, usage, duration_ms=elapsed_ms)


def record_provider_usage(
    usage: dict[str, int],
    *,
    model: str | None = None,
    task: str | None = None,
    duration_ms: int = 0,
) -> None:
    """Record one successful provider call onto the active parse or retrieval ledger."""
    record_tokens(usage, model=model, task=task, duration_ms=duration_ms)
    from shared.services.ai.retrieval_ledger import record_retrieval_call

    record_retrieval_call(
        usage,
        model=model,
        task=task,
        duration_ms=duration_ms,
    )
