"""The pool that answers a parse process's model calls on the user's own agent.

Callers block in ``AgentPool.submit`` the way they block on an HTTP call.
Each pool worker takes the next request in the order they came, hands it
to the runner as one turn (Hipo's plugin runs it on the user's agent) and
validates a JSON reply against the request's schema; a reply that does not
match is repaired once, as a new turn.
"""

from __future__ import annotations

import atexit
import json
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft7Validator
from loguru import logger

from shared.core.exceptions.domain_exceptions import LLMServiceException
from shared.services.ai.local_agent.host import (
    AgentCrashedError,
    AgentHostError,
    AgentPart,
    AgentQuotaExhaustedError,
    AgentRunner,
    AgentTurn,
    AgentUnavailableError,
    Deadline,
)
from shared.services.ai.local_agent.task_server import AgentTaskServer
from shared.services.ai.model_call import ModelReplyFormatError, parse_json_reply
from shared.services.ai.openai_compatible_client_sync import LLMUsage

@dataclass(frozen=True)
class AgentPoolConfig:
    """The pool's runner settings (``LocalAgentConfig``)."""

    size: int
    idle_shutdown: float
    request_timeout: float
    shutdown_grace: float
    quota_probe_interval: float


@dataclass(frozen=True)
class AgentReply:
    """What the pool returns for one request."""

    content: str
    usage: LLMUsage
    model: str | None
    duration_ms: int


@dataclass
class AgentRequest:
    """One model call waiting for, or running on, the agent.

    ``task_id`` is the registered parse task that sent it, whose end cancels it.
    """

    task_id: str
    parts: Sequence[AgentPart]
    output_schema: Mapping[str, Any] | None
    timeout: float | None
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    crash_retried: bool = False
    cancelled: bool = False
    reply: AgentReply | None = None
    error: BaseException | None = None
    done: threading.Event = field(default_factory=threading.Event)

    def finish(self, *, reply: AgentReply | None = None, error: BaseException | None = None) -> None:
        if self.cancelled:
            self.error = LLMServiceException(
                internal_message=f"Local agent request {self.request_id} was cancelled with its job.",
                provider="local_agent",
            )
        else:
            self.reply = reply
            self.error = error
        self.done.set()


class _RequestQueue:
    """Requests in the order they came; a retried or paused one goes back to the front."""

    def __init__(self) -> None:
        self._pending: deque[AgentRequest] = deque()

    def push(self, request: AgentRequest, *, front: bool = False) -> None:
        if front:
            self._pending.appendleft(request)
        else:
            self._pending.append(request)

    def pop(self) -> AgentRequest | None:
        return self._pending.popleft() if self._pending else None

    def drop_task(self, task_id: str) -> list[AgentRequest]:
        """Remove the queued requests of one parse task."""
        dropped = [request for request in self._pending if request.task_id == task_id]
        if dropped:
            self._pending = deque(request for request in self._pending if request.task_id != task_id)
        return dropped

    def drain(self) -> list[AgentRequest]:
        drained = list(self._pending)
        self._pending.clear()
        return drained

    def __len__(self) -> int:
        return len(self._pending)


def _failure(request: AgentRequest, error: BaseException) -> LLMServiceException:
    return LLMServiceException(
        internal_message=f"Local agent request {request.request_id} failed: {error}",
        provider="local_agent",
        original_exception=error if isinstance(error, Exception) else None,
    )


class AgentPool:
    """The agent turns of every parse job of this process."""

    def __init__(self, runner: AgentRunner, config: AgentPoolConfig) -> None:
        self._runner = runner
        self._config = config
        self._condition = threading.Condition()
        self._queue = _RequestQueue()
        self._workers = 0
        self._idle_workers = 0
        self._running: dict[str, AgentRequest] = {}
        self._closed = False
        self._paused_until: float | None = None
        self._probe_in_flight = False

    # ── caller side ──────────────────────────────────────────────────────

    def submit(self, request: AgentRequest) -> AgentReply:
        """Queue ``request`` and block until an agent has answered it."""
        with self._condition:
            if self._closed:
                raise LLMServiceException(
                    internal_message="The local agent pool is shut down.",
                    provider="local_agent",
                )
            self._queue.push(request)
            self._add_worker_if_needed()
            self._condition.notify()
        request.done.wait()
        if request.error is not None:
            raise request.error
        assert request.reply is not None
        return request.reply

    def cancel_task(self, task_id: str) -> None:
        """Drop a parse task's queued requests; its running ones finish and their replies are discarded."""
        with self._condition:
            dropped = self._queue.drop_task(task_id)
            for running in self._running.values():
                if running.task_id == task_id:
                    running.cancelled = True
        for request in dropped:
            request.cancelled = True
            request.finish()

    def shutdown(self) -> None:
        """Stop taking requests, let running ones finish within the grace period, fail the rest."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            queued = self._queue.drain()
            self._condition.notify_all()
        for request in queued:
            request.finish(error=LLMServiceException(
                internal_message="The local agent pool shut down before the request ran.",
                provider="local_agent",
            ))
        grace_end = time.monotonic() + self._config.shutdown_grace
        with self._condition:
            while self._running and time.monotonic() < grace_end:
                self._condition.wait(timeout=grace_end - time.monotonic())
        self._runner.close()

    # ── worker side ──────────────────────────────────────────────────────

    def _add_worker_if_needed(self) -> None:
        """Start a worker when queued requests outnumber waiting workers and the pool has room.

        Call under the lock.
        """
        if len(self._queue) > self._idle_workers and self._workers < self._config.size:
            self._workers += 1
            threading.Thread(target=self._work, daemon=True).start()

    def _take(self) -> tuple[AgentRequest | None, bool]:
        """Wait for the next request.

        Returns ``(request, is_probe)``. ``request`` None means the worker
        exits; its count is released here, under the same lock a submitter
        checks, so no request is left queued without a worker.
        """
        with self._condition:
            self._idle_workers += 1
            try:
                idle_since = time.monotonic()
                while True:
                    if self._closed:
                        self._workers -= 1
                        return None, False
                    now = time.monotonic()
                    paused = self._paused_until is not None
                    if self._queue and not paused:
                        request = self._queue.pop()
                        assert request is not None
                        self._running[request.request_id] = request
                        return request, False
                    if self._queue and paused and not self._probe_in_flight:
                        assert self._paused_until is not None
                        if now >= self._paused_until:
                            request = self._queue.pop()
                            assert request is not None
                            self._probe_in_flight = True
                            self._running[request.request_id] = request
                            return request, True
                    idle_left = idle_since + self._config.idle_shutdown - now
                    if idle_left <= 0:
                        if not self._queue:
                            self._workers -= 1
                            return None, False
                        # Requests wait out the usage limit: keep the worker.
                        idle_since = now
                        idle_left = self._config.idle_shutdown
                    wait = idle_left
                    if self._queue and paused and not self._probe_in_flight:
                        assert self._paused_until is not None
                        wait = min(wait, max(self._paused_until - now, 0.0))
                    self._condition.wait(timeout=wait)
            finally:
                self._idle_workers -= 1

    def _work(self) -> None:
        released = False
        try:
            while True:
                request, is_probe = self._take()
                if request is None:
                    released = True
                    return
                self._serve(request, is_probe=is_probe)
        finally:
            with self._condition:
                if not released:
                    self._workers -= 1
                    # A worker ended by an error: queued requests may need another.
                    self._add_worker_if_needed()
                self._condition.notify_all()

    def _serve(self, request: AgentRequest, *, is_probe: bool) -> None:
        """Answer one request."""
        timeout = request.timeout if request.timeout is not None else self._config.request_timeout
        deadline = Deadline(timeout)
        started = time.monotonic()
        try:
            content, usage, model = self._answer(request, deadline)
        except AgentQuotaExhaustedError as limit:
            self._pause(request, limit, is_probe=is_probe)
            return
        except AgentCrashedError as error:
            self._settle(request, is_probe=is_probe)
            self._retry_or_fail(request, error)
            return
        except (AgentHostError, ModelReplyFormatError, OSError) as error:
            self._settle(request, is_probe=is_probe)
            request.finish(error=_failure(request, error))
            return
        except Exception as error:
            # Never leave a caller blocked: an unexpected failure ends the request.
            logger.exception("[local_agent] request {} failed unexpectedly", request.request_id)
            self._settle(request, is_probe=is_probe)
            request.finish(error=_failure(request, error))
            return
        self._settle(request, is_probe=is_probe)
        request.finish(reply=AgentReply(
            content=content,
            usage=usage,
            model=model,
            duration_ms=int((time.monotonic() - started) * 1000),
        ))

    def _retry_or_fail(self, request: AgentRequest, error: AgentCrashedError) -> None:
        """Run a crashed request once more.

        A model call has no side effects.
        """
        with self._condition:
            retry = not request.crash_retried and not request.cancelled and not self._closed
            if retry:
                request.crash_retried = True
                self._queue.push(request, front=True)
                self._add_worker_if_needed()
                self._condition.notify()
        if retry:
            logger.warning(
                "[local_agent] agent crashed on request {}; running it once more: {}",
                request.request_id,
                error,
            )
        else:
            request.finish(error=_failure(request, error))

    def _answer(
        self, request: AgentRequest, deadline: Deadline
    ) -> tuple[str, LLMUsage, str | None]:
        """Run the request; for a schema'd request validate the reply and repair it once.

        The repair is a new turn: its prompt carries the reply to fix, so it
        needs nothing of the first turn.
        """
        turn = self._runner.run(request.parts, request.output_schema, deadline)
        if request.output_schema is None:
            return turn.text, turn.usage, turn.model
        validator = Draft7Validator(dict(request.output_schema))
        problem = _schema_problem(turn.text, validator)
        if problem is None:
            return _canonical_json(turn.text), turn.usage, turn.model
        repair = self._runner.run(
            [_repair_prompt(turn.text, problem, request.output_schema)],
            request.output_schema,
            deadline,
        )
        usage = _add_usage(turn, repair)
        repaired_problem = _schema_problem(repair.text, validator)
        if repaired_problem is not None:
            raise ModelReplyFormatError(
                f"Agent reply does not match the output schema after one repair: {repaired_problem}"
            )
        return _canonical_json(repair.text), usage, repair.model

    def _settle(self, request: AgentRequest, *, is_probe: bool) -> None:
        """Mark ``request`` as no longer running; a probe that got an answer ends the pause."""
        with self._condition:
            self._running.pop(request.request_id, None)
            if is_probe:
                self._probe_in_flight = False
                self._paused_until = None
            self._condition.notify_all()

    def _pause(self, request: AgentRequest, limit: AgentQuotaExhaustedError, *, is_probe: bool) -> None:
        """Stop dispatching until the reset time; the request goes back to the head of its queue."""
        if limit.resets_at is not None:
            delay = max(limit.resets_at - time.time(), 0.0)
        else:
            delay = self._config.quota_probe_interval
        with self._condition:
            self._running.pop(request.request_id, None)
            if is_probe:
                self._probe_in_flight = False
            self._paused_until = time.monotonic() + delay
            requeue = not request.cancelled and not self._closed
            if requeue:
                self._queue.push(request, front=True)
            self._condition.notify_all()
        if request.cancelled:
            request.finish()
        elif not requeue:
            request.finish(error=_failure(request, limit))
        logger.warning(
            "[local_agent] agent quota used up, parsing paused; resets_at={} (epoch s)",
            limit.resets_at,
        )


def _schema_problem(text: str, validator: Draft7Validator) -> str | None:
    try:
        value = parse_json_reply(text)
    except ModelReplyFormatError as error:
        return str(error)
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.path))
    if not errors:
        return None
    first = errors[0]
    location = "/".join(str(step) for step in first.path) or "(root)"
    return f"{location}: {first.message}"


def _canonical_json(text: str) -> str:
    return json.dumps(parse_json_reply(text), ensure_ascii=False)


def _repair_prompt(reply: str, problem: str, schema: Mapping[str, Any]) -> str:
    return (
        "Your reply does not match the required JSON Schema.\n"
        f"Your reply:\n{reply}\n"
        f"Problem: {problem}\n"
        f"JSON Schema:\n{json.dumps(schema, ensure_ascii=False)}\n"
        "Reply again with only the corrected JSON value."
    )


def _add_usage(first: AgentTurn, second: AgentTurn) -> LLMUsage:
    return {
        key: int(first.usage.get(key, 0)) + int(second.usage.get(key, 0))
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    }


# ── process-wide pool ────────────────────────────────────────────────────

_pool: AgentPool | None = None
_pool_lock = threading.Lock()


def _pool_config() -> AgentPoolConfig:
    from shared.core.config import settings

    return AgentPoolConfig(
        size=settings.AGENT_POOL_SIZE,
        idle_shutdown=settings.AGENT_IDLE_SHUTDOWN_SECONDS,
        request_timeout=settings.AGENT_REQUEST_TIMEOUT_SECONDS,
        shutdown_grace=settings.AGENT_SHUTDOWN_GRACE_SECONDS,
        quota_probe_interval=settings.AGENT_QUOTA_PROBE_INTERVAL_SECONDS,
    )


def _no_task_server(message: str, cause: Exception | None = None) -> LLMServiceException:
    """No agent can be asked: the pool has no claim server."""
    unavailable = AgentUnavailableError(message)
    unavailable.__cause__ = cause
    return LLMServiceException(
        internal_message=message,
        provider="local_agent",
        original_exception=unavailable,
    )


def _task_server() -> AgentTaskServer:
    """The claim server on the port and key of Hipo's descriptor."""
    from shared.core.config import settings

    descriptor = settings.AGENT_TASKS_DESCRIPTOR
    if descriptor is None:
        raise _no_task_server("Local agent pool settings are not set: AGENT_TASKS_DESCRIPTOR.")
    try:
        return AgentTaskServer.from_descriptor(descriptor)
    except FileNotFoundError as error:
        raise _no_task_server(
            f"Hipo's agent task descriptor {descriptor} does not exist; "
            "run the Hipo plugin's knowhere-tasks once to create it.",
            error,
        ) from error
    except (OSError, ValueError, KeyError) as error:
        raise _no_task_server(
            f"The agent task service of {descriptor} could not start: {error}", error
        ) from error


def get_agent_pool() -> AgentPool:
    """The process's agent pool, created on first use with its claim server."""
    global _pool
    with _pool_lock:
        if _pool is None:
            config = _pool_config()
            _pool = AgentPool(_task_server(), config)
            atexit.register(_pool.shutdown)
        return _pool


def cancel_pool_task(task_id: str) -> None:
    """Drop a parse task's queued requests if the pool exists; never creates the pool."""
    with _pool_lock:
        pool = _pool
    if pool is not None:
        pool.cancel_task(task_id)
