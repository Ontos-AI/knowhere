from __future__ import annotations

import gevent

from app.services.document_parser.support.stage_profiler import (
    cleanup_stage_tracker,
    get_current_stage_tracker,
    init_stage_tracker,
)

# Enough short-lived children for CPython to hand a dead child's id to a new one.
_CHILDREN_OF_REGISTERED_TASK = 200


def test_a_reused_greenlet_id_does_not_resolve_to_another_tasks_timings() -> None:
    """Children of an unregistered task never see another task's stage tracker.

    Task A registers and spawns short-lived children one after another, each
    of which looks its tracker up; task B, never registered, keeps spawning
    children meanwhile. A dead child's id is soon reused by one of B's.
    """
    state = {"registered_task_done": False, "leaked": 0}

    def _registered_task() -> None:
        init_stage_tracker()
        try:
            for _ in range(_CHILDREN_OF_REGISTERED_TASK):
                gevent.spawn(get_current_stage_tracker).join()
                gevent.sleep(0)
        finally:
            state["registered_task_done"] = True
            cleanup_stage_tracker()

    def _unrelated_child() -> None:
        if not state["registered_task_done"] and get_current_stage_tracker() is not None:
            state["leaked"] += 1

    def _unrelated_task() -> None:
        while not state["registered_task_done"]:
            gevent.spawn(_unrelated_child).join()
            gevent.sleep(0)

    gevent.joinall([gevent.spawn(_registered_task), gevent.spawn(_unrelated_task)])
    assert state["leaked"] == 0
