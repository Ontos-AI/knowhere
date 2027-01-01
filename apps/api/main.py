import asyncio
import os
import uvicorn
from fastapi import FastAPI
from starlette.routing import Route

# Import custom OpenAPI function
from custom_openapi import custom_openapi

# Import from shared packages
from shared.core.config import redis_pool_manager, settings
from shared.core.database import dispose_all_engines
from shared.core.logging import omit_user_text_from_request_attributes, setup_logging

# Import from local API project
from loguru import logger
from contextlib import asynccontextmanager
from app.api.api_router import api_router
from app.core.middleware import setup_cors, LoggingMiddleware
from app.core.middleware.telemetry import ApiTelemetryMiddleware
from app.core.exception_handlers import setup_exception_handlers
from app.mcp import create_retrieval_mcp_server
from app.services.rate_limit.rule_loader import load_rules
from shared.services.telemetry.api_metrics import ApiRequestTelemetryMetrics

# Must stay above the load balancer's idle timeout (120 seconds). Otherwise the
# API can close an idle connection just as the load balancer reuses it, and the
# caller gets a 502 that the API never logs.
KEEP_ALIVE_TIMEOUT_SECONDS: int = 125


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifecycle management
    """


    from shared.core.database import prewarm_connection_pool
    from shared.services.retrieval.lexical.maintenance_signals import LexicalMaintenanceSignals

    # Archival and indexing commits here dispatch their lexical cleanup.
    LexicalMaintenanceSignals.install()
    await prewarm_connection_pool()
    logger.info("database connection pool warmed up.")

    await redis_pool_manager.init_pool()
    logger.info("Redis connection pool created.")

    # Initialize rate limiter rules from DB.
    # Changes now require a pod restart to take effect.
    from app.services.rate_limit.config import RateLimitConfig
    from shared.core.database import get_db_context

    redis_url = redis_pool_manager.config.get_connection_url()
    RateLimitConfig.get_instance(redis_url)
    async with get_db_context() as session:
        from shared.services.retrieval.demo_authorization import verify_runtime_database_role
        await session.run_sync(verify_runtime_database_role)
        await load_rules(session)
    logger.info("rate limit rules loaded at startup; restart the pod to apply changes")

    import time

    from shared.services.telemetry.aggregates import (
        start_self_hosted_aggregate_telemetry,
    )
    from shared.services.telemetry.runtime import (
        build_postgres_health_probe,
        build_redis_health_probe,
        start_self_hosted_heartbeat_telemetry,
        start_self_hosted_telemetry,
    )

    telemetry_started_at = time.monotonic()

    async def _redis_ping() -> bool:
        redis_service = redis_pool_manager.get_redis_service()
        return await redis_service.ping()

    telemetry_runtime = await start_self_hosted_telemetry(
        settings,
        service_name="knowhere-api",
        api_healthy=True,
        postgres_healthy=True,
        redis_healthy=True,
    )
    if telemetry_runtime is None:
        app.state.self_hosted_telemetry_client = None
        app.state.self_hosted_telemetry_config = None
        app.state.self_hosted_aggregate_telemetry_runner = None
        app.state.self_hosted_heartbeat_telemetry_runner = None
    else:
        telemetry_client, telemetry_config = telemetry_runtime
        app.state.self_hosted_telemetry_client = telemetry_client
        app.state.self_hosted_telemetry_config = telemetry_config
        app.state.self_hosted_aggregate_telemetry_runner = (
            await start_self_hosted_aggregate_telemetry(
                settings,
                telemetry_client=telemetry_client,
                config=telemetry_config,
                db_session_factory=get_db_context,
                api_metrics=app.state.self_hosted_api_telemetry_metrics,
            )
        )
        app.state.self_hosted_heartbeat_telemetry_runner = (
            await start_self_hosted_heartbeat_telemetry(
                settings,
                telemetry_client=telemetry_client,
                config=telemetry_config,
                started_at_monotonic=telemetry_started_at,
                postgres_probe=build_postgres_health_probe(get_db_context),
                redis_probe=build_redis_health_probe(_redis_ping),
            )
        )

    mcp_server = getattr(app.state, "retrieval_mcp_server", None)
    mcp_session_manager = getattr(mcp_server, "session_manager", None)

    from shared.services.retrieval.agent_explore.harness.resolve import (
        resolve_harness_name,
    )

    if resolve_harness_name() == "cursor_sdk" and not os.environ.get(
        "CURSOR_API_KEY", ""
    ).strip():
        logger.error(
            "Default retrieval harness is cursor_sdk but CURSOR_API_KEY is unset; "
            "agentic retrieval requests will fail until the key is set"
        )

    from shared.services.retrieval.lexical.preparation import LexicalPreparation
    LexicalPreparation.warmCompiler()
    logger.info("Document API service started!")
    from shared.services.retrieval.lexical.recency import LexicalRecency
    from shared.core.database import engine

    recencyTask: asyncio.Task[None] | None = (
        asyncio.create_task(LexicalRecency.runFlushes(engine))
        if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch" else None
    )
    try:
        if mcp_session_manager is not None:
            async with mcp_session_manager.run():
                yield
        else:
            yield
    finally:
        if recencyTask is not None:
            recencyTask.cancel()
            await asyncio.gather(recencyTask, return_exceptions=True)

        from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
        from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox
        LegacyCopyDispatch.close()
        SyncJobWebhookOutbox.close()
        LexicalMaintenanceSignals.uninstall()
        from shared.services.storage.async_presigner import AsyncStoragePresigner
        AsyncStoragePresigner.closeCurrent()

        try:
            from shared.services.telemetry.aggregates import (
                stop_self_hosted_aggregate_telemetry,
            )
            from shared.services.telemetry.runtime import (
                stop_self_hosted_heartbeat_telemetry,
                stop_self_hosted_telemetry,
            )

            await stop_self_hosted_heartbeat_telemetry(
                getattr(app.state, "self_hosted_heartbeat_telemetry_runner", None)
            )
            await stop_self_hosted_aggregate_telemetry(
                getattr(app.state, "self_hosted_aggregate_telemetry_runner", None)
            )
            await stop_self_hosted_telemetry(
                getattr(app.state, "self_hosted_telemetry_client", None),
                config=getattr(app.state, "self_hosted_telemetry_config", None),
            )
        except Exception as e:
            logger.error(f"self-hosted telemetry shutdown failed: {e}")

        try:
            from shared.services.retrieval.stats.recorder import (
                drain_retrieval_hit_stats_updates,
            )

            await drain_retrieval_hit_stats_updates()
        except Exception as e:
            logger.error(f"retrieval hit stats drain failed: {e}")

        try:
            from shared.services.http.client_pool import close_async_client

            from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime

            await AsyncOpenSearchRuntime.closeCurrent()
            await close_async_client()
        except Exception as e:
            logger.error(f"async HTTP client close failed: {e}")

        logger.info("Document API service stopped!")
        await dispose_all_engines()
        logger.info("database engine connection pool disposed.")
        logger.info("service stopped.")


def create_app() -> FastAPI:
    # Setup structured logging BEFORE creating FastAPI app
    # This ensures all logs (including lifespan) use structured format
    # Note: We pass app=None initially, then instrument FastAPI after app creation
    setup_logging(service_name="knowhere-api")
    from shared.services.retrieval.lexical.stage_observer import StageObserver
    StageObserver.install()

    app = FastAPI(
        title=settings.APP_TITLE,
        version=settings.APP_VERSION,
        description=settings.APP_DESCRIPTION,
        lifespan=lifespan,  # Bind lifecycle manager
        docs_url="/docs",
        openapi_version="3.1.0",
        root_path="/api",
    )

    # Now instrument FastAPI with Logfire (if enabled)
    from shared.core.config import settings as config_settings

    if config_settings.LOGFIRE_TOKEN:
        try:
            import logfire

            logfire.instrument_fastapi(
                app,
                excluded_urls="/$,/health,/api/health,/database/*",
                request_attributes_mapper=omit_user_text_from_request_attributes,
            )
        except ImportError:
            pass

    # Setup middleware
    setup_cors(app)
    api_telemetry_metrics = ApiRequestTelemetryMetrics()
    app.state.self_hosted_api_telemetry_metrics = api_telemetry_metrics
    app.add_middleware(ApiTelemetryMiddleware, metrics=api_telemetry_metrics)
    app.add_middleware(LoggingMiddleware)

    @app.get("/", tags=["Root"])
    async def read_root():
        return {"message": f"Welcome to {app.title} - Document API Service!"}

    @app.api_route("/health", methods=["GET", "HEAD"], tags=["Health"])
    async def health_check():
        """Simple health check endpoint, supports GET and HEAD methods"""
        version = os.getenv("APP_VERSION", settings.APP_VERSION)
        return {"status": "healthy", "service": "knowhere-api", "version": version}

    # Register other API routes
    app.include_router(api_router)

    retrieval_mcp_server = create_retrieval_mcp_server(
        streamable_http_path="/mcp",
    )
    retrieval_mcp_app = retrieval_mcp_server.streamable_http_app()
    app.state.retrieval_mcp_server = retrieval_mcp_server
    for route in retrieval_mcp_app.routes:
        if isinstance(route, Route) and route.path == "/mcp":
            app.router.routes.append(route)
            break
    else:  # pragma: no cover - guards against upstream FastMCP route changes
        raise RuntimeError(
            "FastMCP streamable HTTP app did not expose the expected /mcp route"
        )

    # Setup global exception handlers
    setup_exception_handlers(app)

    # Set up custom OpenAPI schema (flattens $ref references)
    app.openapi = lambda: custom_openapi(app)

    return app


app = create_app()

if __name__ == "__main__":
    logger.info("Document API service starting...")
    port = 5005
    reload = False  # Enable hot reload
    host = "0.0.0.0"
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=reload,
        log_level="debug",
        timeout_keep_alive=KEEP_ALIVE_TIMEOUT_SECONDS,
    )
