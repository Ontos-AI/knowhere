from __future__ import annotations

import os
from collections.abc import Callable

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import gevent  # noqa: E402
from gevent.pool import Pool  # noqa: E402

from shared.services.ai import llm_overrides, token_tracking  # noqa: E402
from shared.utils.greenlet_lineage import greenlet_lineage  # noqa: E402


def test_lineage_reaches_the_spawning_task_through_nested_pools() -> None:
    observed: dict[str, bool] = {}

    def _task() -> None:
        task_greenlet = gevent.getcurrent()

        def _grandchild() -> bool:
            return any(greenlet is task_greenlet for greenlet in greenlet_lineage())

        def _child() -> bool:
            return Pool(1).spawn(_grandchild).get()

        observed["reached"] = Pool(2).spawn(_child).get()

    gevent.spawn(_task).join()
    assert observed == {"reached": True}


def test_pooled_calls_inside_a_task_greenlet_see_task_state() -> None:
    observed: dict[str, object] = {}

    def _pooled(_item: int) -> bool:
        token_tracking.record_tokens({"total_tokens": 1}, model="m", task="t")
        return llm_overrides.get_current_llm_overrides() is not None

    def _task() -> None:
        tracker = token_tracking.init_token_tracker()
        llm_overrides.init_llm_overrides(
            {"api_key": "k", "model": "byok-model", "base_url": "https://example.test"}
        )
        try:
            pool = Pool(2)
            greenlets = [pool.spawn(_pooled, item) for item in range(3)]
            gevent.joinall(greenlets, raise_error=True)
            observed["overrides"] = [greenlet.value for greenlet in greenlets]
            observed["calls"] = tracker.get("calls")
        finally:
            token_tracking.cleanup_token_tracker()
            llm_overrides.cleanup_llm_overrides()

    # Celery's gevent pool runs each task in its own greenlet, like this one.
    gevent.spawn(_task).join()
    assert observed == {"overrides": [True, True, True], "calls": 3}


# Enough short-lived children for CPython to hand a dead child's id to a new one.
_CHILDREN_OF_REGISTERED_TASK = 200


def _lookups_of_an_unrelated_task(
    register: Callable[[], object],
    cleanup: Callable[[], None],
    lookup: Callable[[], object | None],
) -> int:
    """Count children of an unregistered task that resolve to another task's state.

    Task A registers and spawns short-lived children one after another, each
    of which looks its state up; task B, never registered, keeps spawning
    children meanwhile. A dead child's id is soon reused by one of B's.
    """
    state = {"registered_task_done": False, "leaked": 0}

    def _registered_task() -> None:
        register()
        try:
            for _ in range(_CHILDREN_OF_REGISTERED_TASK):
                gevent.spawn(lookup).join()
                gevent.sleep(0)
        finally:
            state["registered_task_done"] = True
            cleanup()

    def _unrelated_child() -> None:
        if not state["registered_task_done"] and lookup() is not None:
            state["leaked"] += 1

    def _unrelated_task() -> None:
        while not state["registered_task_done"]:
            gevent.spawn(_unrelated_child).join()
            gevent.sleep(0)

    gevent.joinall([gevent.spawn(_registered_task), gevent.spawn(_unrelated_task)])
    return state["leaked"]


def test_a_reused_greenlet_id_does_not_resolve_to_another_tasks_overrides() -> None:
    leaked = _lookups_of_an_unrelated_task(
        lambda: llm_overrides.init_llm_overrides(
            {"api_key": "k", "model": "byok-model", "base_url": "https://example.test"}
        ),
        llm_overrides.cleanup_llm_overrides,
        llm_overrides.get_current_llm_overrides,
    )
    assert leaked == 0


def test_a_reused_greenlet_id_does_not_resolve_to_another_tasks_tracker() -> None:
    leaked = _lookups_of_an_unrelated_task(
        token_tracking.init_token_tracker,
        token_tracking.cleanup_token_tracker,
        token_tracking.get_current_token_tracker,
    )
    assert leaked == 0
