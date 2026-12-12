"""
Distributed Redis lock for exclusive job processing.

Prevents concurrent processing of the same job when the broker redelivers
tasks while ``task_acks_late=True`` is enabled.

Uses ``SET NX EX`` for atomic acquisition, a Lua script for owner-only
release, and a gevent greenlet for periodic TTL renewal.
"""

import uuid
from collections.abc import Callable
from time import monotonic
from typing import Optional

import gevent
import gevent.event
from loguru import logger

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import UnavailableException
from shared.services.redis.redis_sync_service import SyncRedisService
from shared.services.redis.key_builder import redis_key_builder

# Lua script: atomically check owner token then delete.
# Prevents a stale owner from accidentally deleting a lock
# that was re-acquired by another worker after TTL expiry.
_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

# Lua script: atomically check owner token then renew TTL.
# Prevents extending a lock that expired and was re-acquired
# by another worker between GET and EXPIRE.
_RENEW_SCRIPT = """
local owner = redis.call("get", KEYS[1])
if not owner then
    return 0
end
if owner ~= ARGV[1] then
    return 2
end
return redis.call("expire", KEYS[1], ARGV[2])
"""


class RedisJobLock:
    """Context manager for exclusive job processing via Redis.

    Acquire with ``SET lock_key token NX EX ttl``.  A background gevent
    greenlet renews the TTL every *renewal_interval* seconds so long-running
    tasks (up to the Celery soft time limit) keep the lock alive.

    On exit the lock is released via a Lua script that only deletes the key
    if the stored token still matches (owner-only release).

    Usage::

        with RedisJobLock(redis_service, job_id):
            # only one worker runs this block per job_id
            ...
    """

    def __init__(
        self,
        redis_service: SyncRedisService,
        job_id: str,
        ttl: int = 60,
        renewal_interval: int = 20,
        *, ownerToken: str | None = None, onRenew: Callable[[], bool] | None = None,
    ) -> None:
        self._redis = redis_service
        self._job_id = job_id
        self._ttl = ttl
        self._renewal_interval = renewal_interval

        self._lock_key: str = redis_key_builder.lock_job_processing(job_id)
        self._token: str = ownerToken or uuid.uuid4().hex
        self._onRenew: Callable[[], bool] | None = onRenew
        self._acquired: bool = False
        self._renewal_greenlet: Optional[gevent.Greenlet] = None
        self._stop_event = gevent.event.Event()
        self.ownership_lost = gevent.event.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def acquire(self, *, waitSeconds: float = 0.0) -> bool:
        """Acquire the lock, optionally waiting for its current owner to release it."""
        deadline: float = monotonic() + waitSeconds
        client = self._redis._get_client()
        full_key = self._redis._build_key(self._lock_key)
        while True:
            acquired_at = monotonic()
            if client.set(full_key, self._token, nx=True, ex=self._ttl):
                self._acquired = True
                self._start_renewal(acquired_at)
                logger.debug(f"Lock acquired: {self._lock_key}")
                return True
            remaining: float = deadline - monotonic()
            if remaining <= 0:
                logger.info(f"Lock already held for job {self._job_id}, another worker is processing")
                return False
            gevent.sleep(min(0.25, remaining))

    def release(self) -> bool:
        """Release the lock if we still own it. Returns True if deleted."""
        self._stop_renewal()
        if not self._acquired:
            return False
        try:
            result = self._redis.eval(
                _RELEASE_SCRIPT,
                keys=[self._lock_key],
                args=[self._token],
            )
            released = result == 1
            if released:
                logger.debug(f"Lock released: {self._lock_key}")
            else:
                logger.warning(f"Lock already expired or stolen: {self._lock_key}")
            self._acquired = False
            return released
        except Exception as exc:
            logger.warning(f"Lock release failed for {self._lock_key}: {exc}")
            self._acquired = False
            return False

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    def __enter__(self) -> "RedisJobLock":
        if not self.acquire():
            raise UnavailableException(
                internal_message=(
                    f"Could not acquire processing lock for job {self._job_id}"
                ),
                retry_after=settings.DOCUMENT_INGESTION_TASK_RETRY_COUNTDOWN,
            )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.release()
        return False  # never suppress exceptions

    # ------------------------------------------------------------------
    # Renewal greenlet
    # ------------------------------------------------------------------

    def _start_renewal(self, acquired_at: float) -> None:
        self.ownership_lost.clear()
        self._stop_event.clear()
        self._renewal_greenlet = gevent.spawn(self._renewal_loop, acquired_at)

    def _stop_renewal(self) -> None:
        self._stop_event.set()
        g = self._renewal_greenlet
        if g is not None and not g.dead:
            g.kill(block=True, timeout=2)
        self._renewal_greenlet = None

    def _renewal_loop(self, last_renewed_at: float) -> None:
        """Periodically reset the lock TTL while we still own it."""
        log = logger.bind(
            event="worker.parse_lease_renewal",
            job_id=self._job_id,
            lease_ttl_seconds=self._ttl,
            renewal_interval_seconds=self._renewal_interval,
        )
        last_durable = last_renewed_at
        next_renewal_at = last_renewed_at + self._renewal_interval
        while not self._stop_event.is_set():
            self._stop_event.wait(timeout=self._renewal_interval)
            if self._stop_event.is_set():
                break
            started_at = monotonic()
            observation = log.bind(
                renewal_delay_ms=round(max(0, started_at - next_renewal_at) * 1000),
                since_redis_renewal_ms=round((started_at - last_renewed_at) * 1000),
            )
            stage = "redis"
            try:
                result = self._redis.eval(
                    _RENEW_SCRIPT,
                    keys=[self._lock_key],
                    args=[self._token, self._ttl],
                )
                redis_ms = round((monotonic() - started_at) * 1000)
                observation = observation.bind(redis_renewal_ms=redis_ms)
                if result != 1:
                    self.ownership_lost.set()
                    reason = "owner_changed" if result == 2 else "key_missing"
                    observation.bind(outcome=reason).warning(
                        "Lock lost during renewal: {} ({})", self._lock_key, reason
                    )
                    self._acquired = False
                    break
                last_renewed_at = started_at
                stage = "durable"
                durable_started_at = monotonic()
                if self._onRenew is not None and not self._onRenew():
                    self.ownership_lost.set()
                    observation.bind(
                        outcome="durable_ownership_lost",
                        durable_renewal_ms=round((monotonic() - durable_started_at) * 1000),
                    ).warning("Durable parsing ownership lost: {}", self._job_id)
                    break
                finished = monotonic()
                observation.bind(outcome="renewed", durable_renewal_ms=round((finished - durable_started_at) * 1000),
                                 since_durable_renewal_ms=round((finished - last_durable) * 1000)).info(
                    "Parsing lease renewed for {}", self._job_id
                )
                last_durable = finished
            except Exception as exc:
                observation.bind(
                    outcome="renewal_error",
                    renewal_stage=stage,
                    renewal_elapsed_ms=round((monotonic() - started_at) * 1000),
                    error_type=type(exc).__name__,
                ).warning("Lock renewal failed for {} during {}", self._lock_key, stage)
            next_renewal_at = monotonic() + self._renewal_interval
