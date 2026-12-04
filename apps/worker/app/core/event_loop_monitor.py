"""Log gevent loop stalls in the worker process together with the blocking stack.

A stall on the hub thread stops every greenlet in the process: parse lease
renewal, heartbeats and all concurrent tasks. The heartbeat already measures
how late the loop is; this module also records *what* blocked it.

gevent's monitor thread checks the main hub every ``max_blocking_time``
seconds and emits ``EventLoopBlocked`` on each check that saw no greenlet
switch, so one long stall emits many events, and the event's
``blocking_time`` is the threshold rather than the stall's length. The
monitor thread therefore only keeps the stack from the first event of a
stall. A reporter greenlet on the hub measures how late it woke, the stall's
real length, and logs one warning with that stack. Logging stays on the hub
thread: the monitor thread never touches the process's gevent-patched locks.
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from dataclasses import dataclass
from typing import ClassVar

import gevent
from gevent.events import EventLoopBlocked, subscribers
from gevent.hub import Hub
from loguru import logger

# The monitor thread checks the hub this often (seconds).
_DETECTION_INTERVAL_SECONDS = 1.0
# Stalls shorter than this are not logged; it matches the heartbeat's
# runtime-pressure threshold.
_REPORT_THRESHOLD_SECONDS = 2.0
# How often the reporter greenlet wakes to measure its own delay.
_REPORTER_INTERVAL_SECONDS = 1.0
# Innermost frames kept from the blocked stack.
_STACK_FRAMES = 30


@dataclass(frozen=True)
class _BlockedStack:
    greenlet: str
    stack: str


class EventLoopMonitor:
    """Install once per worker process, from the hub thread, after monkey patching."""

    _hub: ClassVar[Hub | None] = None
    _captured: ClassVar[_BlockedStack | None] = None
    _reporter: ClassVar[gevent.Greenlet | None] = None

    @classmethod
    def install(cls) -> None:
        if cls._reporter is not None and not cls._reporter.dead:
            return
        gevent.config.monitor_thread = True
        gevent.config.max_blocking_time = _DETECTION_INTERVAL_SECONDS
        # The default report prints every greenlet to stderr on every check.
        gevent.config.print_blocking_reports = False
        cls._hub = gevent.get_hub()
        if cls._record_first_stack not in subscribers:
            subscribers.append(cls._record_first_stack)
        cls._hub.start_periodic_monitoring_thread()
        cls._reporter = gevent.spawn(cls._report_stalls)
        logger.info(
            "Event loop monitor started: detection={}s report_threshold={}s",
            _DETECTION_INTERVAL_SECONDS,
            _REPORT_THRESHOLD_SECONDS,
        )

    @classmethod
    def stop(cls) -> None:
        reporter, cls._reporter = cls._reporter, None
        if reporter is not None and not reporter.dead:
            reporter.kill(block=True, timeout=1)

    @classmethod
    def _record_first_stack(cls, event: object) -> None:
        """Runs in gevent's monitor thread: no gevent API, no logging."""
        hub = cls._hub
        if not isinstance(event, EventLoopBlocked) or hub is None or event.hub is not hub:
            # Thread-pool hubs block natively by design; only the main hub matters.
            return
        if cls._captured is not None:
            return
        frame = sys._current_frames().get(hub.thread_ident)
        stack = (
            "".join(traceback.format_stack(frame)[-_STACK_FRAMES:])
            if frame is not None
            else "unavailable"
        )
        cls._captured = _BlockedStack(greenlet=str(event.greenlet), stack=stack)

    @classmethod
    def _report_stalls(cls) -> None:
        while True:
            expected = time.monotonic() + _REPORTER_INTERVAL_SECONDS
            gevent.sleep(_REPORTER_INTERVAL_SECONDS)
            blocked_seconds = max(0.0, time.monotonic() - expected)
            captured, cls._captured = cls._captured, None
            if blocked_seconds < _REPORT_THRESHOLD_SECONDS:
                continue
            logger.bind(
                event="worker.event_loop_blocked",
                worker_pid=os.getpid(),
                blocked_ms=round(blocked_seconds * 1000),
                blocking_greenlet=captured.greenlet if captured else None,
                blocked_stack=captured.stack if captured else None,
            ).warning(
                "Worker event loop blocked for {} ms",
                round(blocked_seconds * 1000),
            )
