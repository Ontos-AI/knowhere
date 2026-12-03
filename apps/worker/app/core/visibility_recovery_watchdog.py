"""Run expired-reservation recovery outside the saturated Celery task pool."""

from __future__ import annotations

import signal
from threading import Event
from types import FrameType

from loguru import logger

from app.core.visibility_recovery import (
    VisibilityRecoveryResult,
    restore_expired_reservations,
)
from shared.core.config import app_config
from shared.core.logging import setup_logging
from shared.services.worker_health import (
    HEARTBEAT_STALE_AFTER_SECONDS,
    get_worker_heartbeat_age,
    remove_visibility_recovery_heartbeat,
    write_visibility_recovery_heartbeat,
)

_stop_event: Event = Event()


def _request_stop(signal_number: int, frame: FrameType | None) -> None:
    """Request watchdog shutdown after the current bounded recovery attempt."""
    logger.info(f"Visibility recovery watchdog stopping on signal {signal_number}")
    _stop_event.set()


def run_visibility_recovery_watchdog() -> None:
    """Attempt recovery periodically and remain healthy across broker errors."""
    setup_logging(service_name="knowhere-worker")
    _stop_event.clear()
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    period_seconds: float = float(app_config.VISIBILITY_RECOVERY_PERIOD_SECONDS)

    write_visibility_recovery_heartbeat()
    logger.info(
        "Visibility recovery watchdog started: "
        f"period={period_seconds:.0f}s"
    )

    try:
        reported_stale_heartbeat = False
        while True:
            heartbeat_age = get_worker_heartbeat_age()
            stale_heartbeat = (
                heartbeat_age is not None and heartbeat_age >= HEARTBEAT_STALE_AFTER_SECONDS / 2
            )
            if stale_heartbeat and not reported_stale_heartbeat:
                logger.bind(
                    event="worker.heartbeat_delayed", heartbeat_age_seconds=heartbeat_age
                ).warning("Main worker heartbeat delayed by {:.1f} seconds", heartbeat_age)
            reported_stale_heartbeat = stale_heartbeat
            try:
                result: VisibilityRecoveryResult = restore_expired_reservations()
                if result["status"] == "attempted":
                    logger.bind(**result).debug(
                        "Expired Celery reservation recovery sweep attempted"
                    )
            except Exception:
                logger.exception("Expired Celery reservation recovery sweep failed")
            finally:
                write_visibility_recovery_heartbeat()

            if _stop_event.wait(timeout=period_seconds):
                break
    finally:
        remove_visibility_recovery_heartbeat()
        logger.info("Visibility recovery watchdog stopped")


if __name__ == "__main__":
    run_visibility_recovery_watchdog()
