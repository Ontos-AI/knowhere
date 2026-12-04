"""A stall on the worker's hub thread is logged once, with what blocked it."""

from __future__ import annotations

import time

import gevent
from app.core.event_loop_monitor import EventLoopMonitor
from gevent.events import subscribers
from loguru import logger


def _hold_the_hub(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pass


def test_a_long_stall_is_logged_once_with_the_blocking_stack() -> None:
    captured: list[dict[str, object]] = []
    sink = logger.add(lambda message: captured.append(dict(message.record["extra"])))
    hub = gevent.get_hub()
    try:
        EventLoopMonitor.install()
        gevent.sleep(1.2)  # Let the reporter and the monitor thread settle.
        _hold_the_hub(4.5)
        gevent.sleep(2.5)  # The reporter wakes late once, then on time.
    finally:
        EventLoopMonitor.stop()
        monitor = hub.periodic_monitoring_thread
        if monitor is not None:
            monitor.kill()
            hub.periodic_monitoring_thread = None
        gevent.config.monitor_thread = False
        if EventLoopMonitor._record_first_stack in subscribers:
            subscribers.remove(EventLoopMonitor._record_first_stack)
        logger.remove(sink)

    stalls = [record for record in captured if record.get("event") == "worker.event_loop_blocked"]
    assert len(stalls) == 1
    assert 3_000 <= int(stalls[0]["blocked_ms"]) <= 5_000  # type: ignore[arg-type]
    assert "_hold_the_hub" in str(stalls[0]["blocked_stack"])
