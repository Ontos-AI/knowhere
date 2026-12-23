"""Per-job selection of the local agent for parse model calls.

A parse task that runs on the local agent registers its job here, keyed by
the task's root greenlet, so greenlets the task spawns find it through their
spawn lineage. The lineage is walked on every lookup: a greenlet id is
reused once its greenlet ends, so a cached child id could later point
another task at this job. ``call_model`` reads it to pick the local
implementation.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from shared.models.schemas.job_metadata import JobMetadataHelper
from shared.utils.greenlet_lineage import greenlet_lineage

if TYPE_CHECKING:
    # ``host`` imports ``model_call``, which imports this module.
    from shared.services.ai.local_agent.host import AgentUnavailableError


@dataclass
class LocalAgentJob:
    """A parse task whose model calls go to the agent pool.

    Several tasks of one job can run at once (one scope enrichment per
    scope, for example); ``task_id`` names this one, so its end cancels only
    its own requests. ``unavailable`` is the failure that showed no agent can
    answer; the task's later calls fail at once.
    """

    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    unavailable: AgentUnavailableError | None = None


_jobs: dict[int, LocalAgentJob] = {}
_lock = threading.Lock()


def _current_greenlet_id() -> int:
    try:
        import gevent

        return id(gevent.getcurrent())
    except ImportError:
        return threading.get_ident()


def _find_root_id() -> int | None:
    gid = _current_greenlet_id()
    if gid in _jobs:
        return gid
    for greenlet in greenlet_lineage():
        if id(greenlet) in _jobs:
            return id(greenlet)
    return None


def init_local_agent_job(
    job_metadata: dict[str, Any] | None,
) -> LocalAgentJob | None:
    """Register the current parse task when its job runs on the local agent.

    Call from the task's root greenlet, next to ``init_llm_overrides``.
    Returns the registered job, or None for a cloud job.
    """
    if JobMetadataHelper.get_model_executor(job_metadata) != "local_agent":
        return None
    job = LocalAgentJob()
    gid = _current_greenlet_id()
    with _lock:
        _jobs[gid] = job
    return job


def cleanup_local_agent_job() -> None:
    """Unregister the current task and drop its own requests still queued in the pool."""
    gid = _current_greenlet_id()
    with _lock:
        job = _jobs.pop(gid, None)
    if job is None:
        return
    from shared.services.ai.local_agent.pool import cancel_pool_task

    cancel_pool_task(job.task_id)


def current_local_agent_job() -> LocalAgentJob | None:
    """The local-agent job of the current task, or None when it runs on the cloud models."""
    root = _find_root_id()
    if root is None:
        return None
    return _jobs.get(root)


def runs_on_local_agent() -> bool:
    """Whether the current task's model calls go to the local agent."""
    return current_local_agent_job() is not None
