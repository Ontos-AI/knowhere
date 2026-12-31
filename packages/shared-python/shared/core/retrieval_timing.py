"""One bounded timing record per retrieval request. Parallel intervals overlap."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import perf_counter
from typing import ParamSpec, TypeVar

from loguru import logger

from shared.core.logging import LogEvent

_SAMPLE_SECONDS = 0.05
_Parameters = ParamSpec("_Parameters")
_Result = TypeVar("_Result")


@dataclass
class _RequestTiming:
    started: float = field(default_factory=perf_counter)
    stages: dict[str, dict[str, float]] = field(default_factory=dict)
    totals: dict[str, float] = field(default_factory=dict)
    active_statements: dict[int, float] = field(default_factory=dict)
    maximum_lag: float = 0
    closed: bool = False

    def add(self, name: str, started: float, *, stage: bool = False) -> None:
        if self.closed:
            return
        end = perf_counter()
        elapsed = (end - started) * 1000
        if stage:
            values = self.stages.setdefault(name, {})
            offset = (started - self.started) * 1000
            values["start_ms"] = min(values.get("start_ms", offset), offset)
            values["end_ms"] = round((end - self.started) * 1000, 2)
        else:
            values = self.totals
        prefix = "" if stage else name + "_"
        values[prefix + "count"] = values.get(prefix + "count", 0) + 1
        values[prefix + "ms"] = values.get(prefix + "ms", 0) + elapsed
        if not stage:
            current = self.stages.setdefault(_stage.get(), {})
            current[name + "_ms"] = current.get(name + "_ms", 0) + elapsed
            if name == "sql":
                current["sql_count"] = current.get("sql_count", 0) + 1
                current["sql_max_ms"] = max(current.get("sql_max_ms", 0), elapsed)


_request: ContextVar[_RequestTiming | None] = ContextVar("retrieval_timing", default=None)
_stage: ContextVar[str] = ContextVar("retrieval_stage", default="outside_stages")


def current_timing() -> _RequestTiming | None:
    timing = _request.get()
    return timing if timing is not None and not timing.closed else None


@contextmanager
def exclude_background_timing() -> Iterator[None]:
    """Keep unrelated trace context when spawning work outside the response path."""
    token = _request.set(None)
    try:
        yield
    finally:
        _request.reset(token)


def measure_stage(
    name: str,
) -> Callable[
    [Callable[_Parameters, Awaitable[_Result]]],
    Callable[_Parameters, Coroutine[object, object, _Result]],
]:
    """Use fixed stage names. Nested SQL is charged to its innermost task-local stage."""
    def decorate(
        function: Callable[_Parameters, Awaitable[_Result]],
    ) -> Callable[_Parameters, Coroutine[object, object, _Result]]:
        @wraps(function)
        async def measured(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Result:
            timing = current_timing()
            if timing is None:
                return await function(*args, **kwargs)
            token = _stage.set(name)
            started = perf_counter()
            try:
                return await function(*args, **kwargs)
            finally:
                _stage.reset(token)
                timing.add(name, started, stage=True)

        return measured

    return decorate


@contextmanager
def observe_retrieval(status: Callable[[], int]) -> Iterator[None]:
    timing = _RequestTiming()
    token = _request.set(timing)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SAMPLE_SECONDS
    cancelled = False

    def sample() -> None:
        nonlocal handle, deadline
        now = loop.time()
        timing.maximum_lag = max(timing.maximum_lag, now - deadline)
        deadline = now + _SAMPLE_SECONDS
        handle = loop.call_at(deadline, sample)

    handle = loop.call_at(deadline, sample)
    try:
        yield
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        handle.cancel()
        _request.reset(token)
        timing.closed = True
        # A blocking handler can finish before the overdue callback runs.
        lag = max(timing.maximum_lag, loop.time() - deadline)
        totals = {key: round(value, 2) for key, value in timing.totals.items()}
        totals.setdefault("checkout_count", 0)
        totals.setdefault("reuse_count", 0)
        for operation in ("connect", "connect_failed", "pool_wait", "acquire", "sql"):
            totals.setdefault(operation + "_count", 0)
            totals.setdefault(operation + "_ms", 0)
        status_code = 499 if cancelled else status()
        logger.bind(
            event=LogEvent.RETRIEVAL_QUERY_TIMING.value,
            status_code=status_code,
            cancelled=status_code == 499,
            elapsed_ms=round((perf_counter() - timing.started) * 1000, 2),
            loop_lag_max_ms=round(lag * 1000, 2),
            stages={
                name: {key: round(value, 2) for key, value in values.items()}
                for name, values in timing.stages.items()
            },
            **totals,
        ).info("Retrieval timing")
