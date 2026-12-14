"""
Local-only worker heartbeat used by container health probes.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Optional

import gevent
from gevent.event import Event
from gevent.lock import Semaphore
from loguru import logger

from shared.core.config import app_config
from shared.services.worker_cpu import WorkerCpuSample

HEARTBEAT_PATH = Path(
    os.getenv("WORKER_HEARTBEAT_FILE", "/tmp/knowhere-worker-heartbeat.json")
)
HEARTBEAT_INTERVAL_SECONDS = float(os.getenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "5"))
HEARTBEAT_STALE_AFTER_SECONDS = float(
    os.getenv("WORKER_HEARTBEAT_STALE_AFTER_SECONDS", "45")
)
VISIBILITY_RECOVERY_HEARTBEAT_PATH = Path(
    os.getenv(
        "VISIBILITY_RECOVERY_HEARTBEAT_FILE",
        "/tmp/knowhere-visibility-recovery-heartbeat.json",
    )
)
VISIBILITY_RECOVERY_HEARTBEAT_STALE_AFTER_SECONDS: float = float(
    max(app_config.VISIBILITY_RECOVERY_PERIOD_SECONDS * 3, 90)
)

_heartbeat_greenlet: Optional[gevent.Greenlet] = None
_heartbeat_stop_event = Event()
_heartbeat_lock = Semaphore()
_RUNTIME_WARNING_INTERVAL_SECONDS = 60.0
_SCHEDULING_DELAY_WARNING_SECONDS = 2.0


def _resource_usage() -> dict[str, int]:
    observations: dict[str, int] = {}
    try:
        observations["temporary_disk_free_bytes"] = shutil.disk_usage(HEARTBEAT_PATH.parent).free
        observations["memory_current_bytes"] = int(Path("/sys/fs/cgroup/memory.current").read_text())
    except (OSError, ValueError):
        # A local worker can run without a Linux cgroup.
        pass
    return observations


def _write_heartbeat(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(f"{path.suffix}.tmp")
    temp_path.write_text(str(os.getpid()), encoding="utf-8")
    os.replace(temp_path, path)


def write_worker_heartbeat() -> None:
    _write_heartbeat(HEARTBEAT_PATH)


def write_visibility_recovery_heartbeat() -> None:
    _write_heartbeat(VISIBILITY_RECOVERY_HEARTBEAT_PATH)


def remove_visibility_recovery_heartbeat() -> None:
    VISIBILITY_RECOVERY_HEARTBEAT_PATH.unlink(missing_ok=True)


def _heartbeat_loop() -> None:
    try:
        task_capacity = int(os.getenv("WORKER_TASK_CPU_UNITS", "0")) / 1024 or None
    except ValueError:
        task_capacity = None
    previous_cpu = WorkerCpuSample.read()
    last_warning = float("-inf")
    # Warnings are rate limited; keep the worst delay in between so a stall
    # that lands right after a warning is still reported by the next one.
    max_delay = 0.0
    while not _heartbeat_stop_event.is_set():
        try:
            write_worker_heartbeat()
        except Exception as exc:
            logger.warning(f"Failed to write worker heartbeat: {exc}")
        expected = time.monotonic() + HEARTBEAT_INTERVAL_SECONDS
        gevent.sleep(HEARTBEAT_INTERVAL_SECONDS)
        now = time.monotonic()
        delay = max(0.0, now - expected)
        max_delay = max(max_delay, delay)
        cpu = WorkerCpuSample.read()
        observations = cpu.since(previous_cpu, task_capacity) if cpu and previous_cpu else {}
        previous_cpu = cpu
        if (
            now - last_warning >= _RUNTIME_WARNING_INTERVAL_SECONDS
            and max_delay >= _SCHEDULING_DELAY_WARNING_SECONDS
        ):
            logger.bind(
                event="worker.runtime_pressure",
                worker_pid=os.getpid(),
                gevent_delay_ms=round(delay * 1000),
                max_gevent_delay_ms=round(max_delay * 1000),
                max_gevent_delay_window_seconds=(
                    None if last_warning == float("-inf") else round(now - last_warning)
                ),
                **_resource_usage(),
                **observations,
            ).warning(
                "Worker runtime pressure: max gevent delay {} ms, CPU utilization {}%",
                round(max_delay * 1000),
                observations.get("cpu_utilization_percent", "unavailable"),
            )
            last_warning = now
            max_delay = 0.0


def get_worker_heartbeat_age() -> float | None:
    """Read the main worker heartbeat from the independent recovery process."""
    try:
        return max(0.0, time.time() - HEARTBEAT_PATH.stat().st_mtime)
    except OSError:
        return None


def start_worker_heartbeat() -> None:
    global _heartbeat_greenlet

    with _heartbeat_lock:
        if _heartbeat_greenlet is not None and not _heartbeat_greenlet.dead:
            return
        _heartbeat_stop_event.clear()
        write_worker_heartbeat()
        _heartbeat_greenlet = gevent.spawn(_heartbeat_loop)
        logger.info(
            "Worker heartbeat started: "
            f"path={HEARTBEAT_PATH}, interval={HEARTBEAT_INTERVAL_SECONDS}s"
        )


def stop_worker_heartbeat() -> None:
    global _heartbeat_greenlet

    with _heartbeat_lock:
        _heartbeat_stop_event.set()
        heartbeat_greenlet = _heartbeat_greenlet
        _heartbeat_greenlet = None

    if heartbeat_greenlet is not None and not heartbeat_greenlet.dead:
        heartbeat_greenlet.kill(block=True, timeout=1)

    try:
        HEARTBEAT_PATH.unlink(missing_ok=True)
    except Exception as exc:
        logger.warning(f"Failed to remove worker heartbeat file: {exc}")


def _assert_heartbeat_is_fresh(
    *,
    name: str,
    path: Path,
    stale_after_seconds: float,
) -> None:
    if not path.exists():
        raise SystemExit(f"{name} heartbeat file not found: {path}")

    age_seconds = time.time() - path.stat().st_mtime
    if age_seconds > stale_after_seconds:
        raise SystemExit(
            f"{name} heartbeat stale: "
            f"path={path}, age={age_seconds:.1f}s, "
            f"threshold={stale_after_seconds:.1f}s"
        )


def assert_worker_healthy() -> None:
    _assert_heartbeat_is_fresh(
        name="Worker",
        path=HEARTBEAT_PATH,
        stale_after_seconds=HEARTBEAT_STALE_AFTER_SECONDS,
    )
    _assert_heartbeat_is_fresh(
        name="Visibility recovery",
        path=VISIBILITY_RECOVERY_HEARTBEAT_PATH,
        stale_after_seconds=VISIBILITY_RECOVERY_HEARTBEAT_STALE_AFTER_SECONDS,
    )
