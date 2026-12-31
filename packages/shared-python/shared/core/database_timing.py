"""Measure async retrieval database work without recording statements or arguments."""

from time import perf_counter

from sqlalchemy import event
from sqlalchemy.engine import Dialect, Engine, ExceptionContext, ExecutionContext
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry, PoolProxiedConnection
from sqlalchemy.util.queue import AsyncAdaptedQueue

from shared.core.retrieval_timing import current_timing


class _ObservedQueue(AsyncAdaptedQueue[ConnectionPoolEntry]):
    def get(self, block: bool = True, timeout: float | None = None) -> ConnectionPoolEntry:
        timing = current_timing()
        if timing is None or not block or not self.empty():
            return super().get(block, timeout)
        started = perf_counter()
        try:
            return super().get(block, timeout)
        finally:
            timing.add("pool_wait", started)


class TimedQueuePool(AsyncAdaptedQueuePool):
    # SQLAlchemy 2.0 checkout events fire only after queueing, connecting and pinging.
    # Observe the actual blocking queue get, including cancelled and timed-out waits.
    _queue_class = _ObservedQueue

    def connect(self) -> PoolProxiedConnection:
        timing = current_timing()
        if timing is None:
            return super().connect()
        started = perf_counter()
        try:
            return super().connect()
        finally:
            timing.add("acquire", started)


def observe_database(engine: Engine) -> None:
    @event.listens_for(engine, "do_connect")
    def connect(
        dialect: Dialect, record: ConnectionPoolEntry, args: list[object], params: dict[str, object]
    ) -> object:
        timing = current_timing()
        if timing is None:
            return None
        started = perf_counter()
        try:
            connection = dialect.connect(*args, **params)
        except BaseException:
            # Include driver cancellation, then propagate it without alteration.
            timing.add("connect_failed", started)
            raise
        timing.add("connect", started)
        return connection

    @event.listens_for(engine, "checkout")
    def checkout(connection: object, record: ConnectionPoolEntry, proxy: PoolProxiedConnection) -> None:
        # SQLAlchemy clears info when the physical connection is replaced.
        # A warm-up or background task can be the first borrower.
        reused = "knowhere_checked_out" in record.info
        if not reused:
            record.info["knowhere_checked_out"] = True
        timing = current_timing()
        if timing is not None:
            timing.totals["checkout_count"] = timing.totals.get("checkout_count", 0) + 1
            if reused:
                timing.totals["reuse_count"] = timing.totals.get("reuse_count", 0) + 1

    @event.listens_for(engine, "before_cursor_execute")
    def start_sql(connection: object, cursor: object, statement: str, parameters: object,
                  context: ExecutionContext, executemany: bool) -> None:
        timing = current_timing()
        if timing is not None:
            timing.active_statements[id(context)] = perf_counter()

    def finish_sql(context: ExecutionContext | None) -> None:
        timing = current_timing()
        if timing is None or context is None:
            return
        started = timing.active_statements.pop(id(context), None)
        if started is not None:
            timing.add("sql", started)

    @event.listens_for(engine, "after_cursor_execute")
    def complete_sql(connection: object, cursor: object, statement: str, parameters: object,
                     context: ExecutionContext, executemany: bool) -> None:
        finish_sql(context)

    @event.listens_for(engine, "handle_error")
    def fail_sql(error: ExceptionContext) -> None:
        finish_sql(error.execution_context)
