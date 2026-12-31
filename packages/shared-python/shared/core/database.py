import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable, Callable, TypeVar

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool, QueuePool

from shared.core.config import settings
from shared.core.constants import ProcessingConstants
from shared.core.database_timing import TimedQueuePool, observe_database

logger = logging.getLogger(__name__)

# Get SSL connection parameters.
ssl_connect_args = settings.get_async_ssl_connect_args()
is_async_database_pool_disabled: bool = (
    os.getenv("DB_USE_NULL_POOL", "false").lower() == "true"
)
IDLE_TRANSACTION_TIMEOUT_MS: int = 60_000


def _async_engine_options(
    *,
    statement_timeout_ms: int,
    command_timeout_seconds: int,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "pool_recycle": settings.DB_POOL_RECYCLE,
        "pool_pre_ping": ProcessingConstants.DB_POOL_PRE_PING,
        "pool_reset_on_return": ProcessingConstants.DB_POOL_RESET_ON_RETURN,
        "connect_args": {
            "server_settings": {
                "application_name": "knowhere_api",
                "timezone": "UTC",
                "statement_timeout": str(statement_timeout_ms),
                "idle_in_transaction_session_timeout": str(IDLE_TRANSACTION_TIMEOUT_MS),
            },
            "command_timeout": command_timeout_seconds,
            **ssl_connect_args,
        },
        "pool_events": [],
    }
    if is_async_database_pool_disabled:
        options["poolclass"] = NullPool
    else:
        options.update(
            {
                "poolclass": TimedQueuePool,
                "pool_size": settings.DB_POOL_SIZE,
                "max_overflow": settings.DB_MAX_OVERFLOW,
                "pool_timeout": settings.DB_POOL_TIMEOUT,
            }
        )
    return options


def _createApiEngine(
    *, statementTimeoutMs: int, commandTimeoutSeconds: int
) -> AsyncEngine:
    apiEngine: AsyncEngine = create_async_engine(
        settings.DATABASE_URL,
        **_async_engine_options(
            statement_timeout_ms=statementTimeoutMs,
            command_timeout_seconds=commandTimeoutSeconds,
        ),
    )

    observe_database(apiEngine.sync_engine)

    @event.listens_for(apiEngine.sync_engine, "begin")
    def applyTransactionTimeouts(connection: Connection) -> None:
        # Pooled PostgreSQL connections can ignore the driver's startup settings.
        # SET also leaves callers free to issue SET TRANSACTION before their first query.
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {statementTimeoutMs:d}")
        connection.exec_driver_sql(
            f"SET LOCAL idle_in_transaction_session_timeout = {IDLE_TRANSACTION_TIMEOUT_MS:d}"
        )

    return apiEngine


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _api_engine() -> AsyncEngine:
    """The default API engine, created on first use."""
    global _engine
    if _engine is None:
        _engine = _createApiEngine(statementTimeoutMs=30_000, commandTimeoutSeconds=30)
        setup_pool_event_listeners(_engine)
    return _engine


def _api_session_factory() -> async_sessionmaker[AsyncSession]:
    """The async session factory of the default engine, created on first use."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=_api_engine(),
            expire_on_commit=False,  # Keep ORM objects usable after commit.
        )
    return _session_factory


if TYPE_CHECKING:
    # What ``__getattr__`` below gives under these names.
    engine: AsyncEngine
    AsyncSessionFactory: async_sessionmaker[AsyncSession]


def __getattr__(name: str) -> Any:
    """``engine`` and ``AsyncSessionFactory`` are made on first use.

    A process that never opens the database, such as a local parse, then
    needs no database URL.
    """
    if name == "engine":
        return _api_engine()
    if name == "AsyncSessionFactory":
        return _api_session_factory()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_timeout_session_factories: dict[
    tuple[int, int], async_sessionmaker[AsyncSession]
] = {}
_timeout_engines: list[AsyncEngine] = []


def _session_factory_for_timeouts(
    statement_timeout_ms: int,
    command_timeout_seconds: int,
) -> async_sessionmaker[AsyncSession]:
    key = (statement_timeout_ms, command_timeout_seconds)
    factory = _timeout_session_factories.get(key)
    if factory is not None:
        return factory
    extra_engine: AsyncEngine = _createApiEngine(
        statementTimeoutMs=statement_timeout_ms,
        commandTimeoutSeconds=command_timeout_seconds,
    )
    factory = async_sessionmaker(bind=extra_engine, expire_on_commit=False)
    _timeout_session_factories[key] = factory
    _timeout_engines.append(extra_engine)
    return factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Get a database session with the SQLAlchemy 2.0 async-with pattern.

    Uses AsyncSession as context manager for automatic cleanup.
    """
    async with _api_session_factory()() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def _session_context(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    session: AsyncSession | None = None
    try:
        session = session_factory()
        yield session
        try:
            await session.commit()
        except Exception as commit_error:
            # Roll back if commit fails.
            try:
                if session.is_active:
                    await session.rollback()
            except Exception as rollback_error:
                # Log rollback failures only to avoid cross-event-loop connection work.
                logger.warning(f"Database session rollback failed: {rollback_error}")
            raise commit_error
    except Exception:
        # Attempt rollback if the session exists and is still active.
        if session:
            try:
                if session.is_active:
                    await session.rollback()
            except Exception as rollback_error:
                # Log rollback failures only to avoid cross-event-loop connection work.
                logger.warning(
                    f"Database session rollback failed during exception handling: {rollback_error}"
                )
            raise
    finally:
        # Close the session safely.
        if session:
            try:
                await session.close()
            except Exception as close_error:
                # Log close failures only to avoid cross-event-loop connection work.
                logger.warning(f"Database session close failed: {close_error}")


# Create an app-level context manager for operations without an injected DB session.
@asynccontextmanager
async def get_db_context() -> AsyncGenerator[AsyncSession, None]:
    async with _session_context(_api_session_factory()) as session:
        yield session


@asynccontextmanager
async def get_db_context_with_timeouts(
    statement_timeout_ms: int,
    command_timeout_seconds: int,
) -> AsyncGenerator[AsyncSession, None]:
    """Open a session on a dedicated engine with the given statement/command timeouts."""
    async with _session_context(
        _session_factory_for_timeouts(
            statement_timeout_ms, command_timeout_seconds
        )
    ) as session:
        yield session


# Helper for DB work when a session cannot be passed in directly.
T = TypeVar("T")


async def db_operation(operation: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """
    Execute a database operation via a managed session.
    """
    async with get_db_context() as db:
        return await operation(db)


Base = declarative_base()


async def create_tables():
    """Create all database tables."""
    async with _api_engine().begin() as conn:
        # Import all models to ensure they are registered.
        pass

        # Create all tables.
        await conn.run_sync(Base.metadata.create_all)


# Database retry helpers.
class DatabaseRetryManager:
    """Database retry manager."""

    def __init__(
        self, max_retries: int = 3, retry_delay: float = 1.0, backoff_factor: float = 2.0
    ):
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.backoff_factor = backoff_factor

    async def execute_with_retry(
        self,
        operation: Callable[..., Awaitable[T]],
        *args: object,
        **kwargs: object,
    ) -> T:
        """Execute a database operation with retries."""
        last_exception: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                return await operation(*args, **kwargs)
            except Exception as e:
                last_exception = e
                logger.warning(
                    f"Database operation failed (attempt {attempt + 1}/{self.max_retries + 1}): {e}"
                )

                if attempt < self.max_retries:
                    delay = self.retry_delay * (self.backoff_factor**attempt)
                    logger.info(f"Retrying in {delay} seconds...")
                    await asyncio.sleep(delay)
                else:
                    logger.error("All retry attempts failed for database operation")
                    raise last_exception

        raise RuntimeError("Database retry manager exhausted without raising") from (
            last_exception
        )


# Shared retry-manager instance.
db_retry_manager = DatabaseRetryManager()


async def safe_db_operation(
    operation: Callable[..., Awaitable[T]], *args: object, **kwargs: object
) -> T:
    """Run a database operation through the retry manager."""
    return await db_retry_manager.execute_with_retry(operation, *args, **kwargs)


# Connection-pool event listeners.
def setup_pool_event_listeners(apiEngine: AsyncEngine) -> None:
    """Register connection-pool event listeners on the default engine."""

    @event.listens_for(apiEngine.sync_engine, "connect")
    def on_connect(dbapi_connection, connection_record):
        """Handle new connection events."""
        logger.info("New database connection established")

    @event.listens_for(apiEngine.sync_engine.pool, "checkout")
    def on_checkout(dbapi_connection, connection_record, connection_proxy):
        """Handle connection checkout events and surface pool pressure."""
        pool = apiEngine.sync_engine.pool
        if not isinstance(pool, QueuePool):
            logger.debug("Connection checked out from pool")
            return
        checked_out = pool.checkedout()
        overflow = pool.overflow()
        pool_size = pool.size()
        logger.debug(
            "Connection checked out from pool "
            "(checkedout=%s overflow=%s pool_size=%s)",
            checked_out,
            overflow,
            pool_size,
        )
        # QueuePool does not expose a first-party wait-started hook; treat
        # checkedout >= pool_size (overflow in use) as pressure / likely wait.
        if checked_out >= pool_size:
            logger.warning(
                "Database pool under pressure: checkedout=%s overflow=%s "
                "pool_size=%s max_overflow=%s (checkout waits may exceed 1s)",
                checked_out,
                overflow,
                pool_size,
                settings.DB_MAX_OVERFLOW,
            )

    @event.listens_for(apiEngine.sync_engine.pool, "checkin")
    def on_checkin(dbapi_connection, connection_record):
        """Handle connection check-in events."""
        logger.debug("Connection checked in to pool")

    @event.listens_for(apiEngine.sync_engine, "invalidate")
    def on_invalidate(dbapi_connection, connection_record, exception):
        """Handle connection invalidation events."""
        logger.warning(f"Database connection invalidated: {exception}")


# Connection-pool prewarming.
async def prewarm_connection_pool():
    """Prewarm the connection pool by opening connections early."""
    if not ProcessingConstants.DB_POOL_PREWARM:
        return

    logger.info("Starting connection pool prewarming...")
    try:
        # Warm the base connection pool.
        connections_to_warm = min(settings.DB_POOL_SIZE, 5)
        tasks = []

        for _ in range(connections_to_warm):
            task = asyncio.create_task(_warm_connection())
            tasks.append(task)

        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info(
            f"Connection pool prewarming completed. Warmed {connections_to_warm} connections."
        )

    except Exception as e:
        logger.warning(f"Connection pool prewarming failed: {e}")


async def _warm_connection():
    """Warm a single connection."""
    try:
        async with _api_engine().begin() as conn:
            await conn.execute(text(ProcessingConstants.DB_VALIDATION_QUERY))
    except Exception as e:
        logger.debug(f"Connection warming failed: {e}")


async def safe_dispose_engine(db_engine: AsyncEngine) -> None:
    """
    Close a database engine safely.

    Args:
        db_engine: SQLAlchemy async engine instance.
    """
    try:
        await db_engine.dispose()
        logger.info("Database engine shut down safely")
    except Exception as e:
        logger.error(f"Error while shutting down the database engine: {e}")
        # Suppress dispose failures to avoid blocking app shutdown.


async def dispose_all_engines() -> None:
    """Dispose timeout-bound engines first, then the default engine."""
    extras = list(_timeout_engines)
    _timeout_engines.clear()
    _timeout_session_factories.clear()
    for extra_engine in extras:
        await safe_dispose_engine(extra_engine)
    if _engine is not None:
        await safe_dispose_engine(_engine)
