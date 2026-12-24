"""
Celery application configuration — Redis-backed broker and result backend.
"""

import os
import socket

from celery import Celery
from celery.schedules import crontab
from kombu import Queue

from shared.core.config import app_config

# Minute past the hour when every periodic database task runs (see beat_schedule).
PERIODIC_DATABASE_MINUTE: int = 7
# The OpenSearch snapshot policy starts at 19:00 UTC; check an hour later.
BACKUP_CHECK_HOUR: int = 20


def get_unique_node_name() -> str:
    """Generate a unique Celery worker node name."""
    hostname = socket.gethostname()
    pid = os.getpid()
    return f"celery@{hostname}-{pid}"


# Create Celery application instance (Redis broker + Redis result backend)
celery_app = Celery(
    "Knowhere API",
    broker=app_config.get_celery_broker_url(),
    backend=app_config.get_celery_result_backend(),
    include=[
        "shared.core.tasks.celery_tasks",
        "shared.services.retrieval.lexical.tasks",
        "shared.services.retrieval.lexical.reconcile",
        "shared.services.retrieval.lexical.maintenance",
        "shared.services.retrieval.lexical.turnover",
        "shared.services.retrieval.lexical.backup_check",
    ],
)

# Task queues — plain Redis transport queues.
# Priority is handled via Celery's Redis transport priority support
# (task_queue_max_priority + task_default_priority).
celery_app.conf.task_queues = (
    # Document Ingestion queues (routed by priority in task invocation)
    Queue("document_ingestion_high", routing_key="document_ingestion.high"),
    Queue("document_ingestion_medium", routing_key="document_ingestion.medium"),
    Queue("document_ingestion_low", routing_key="document_ingestion.low"),
    # Pre-rename ingestion queues kept until old broker messages have drained.
    Queue("kb_high", routing_key="kb.high"),
    Queue("kb_medium", routing_key="kb.medium"),
    Queue("kb_low", routing_key="kb.low"),
    # AI query queue
    Queue("ai_high_priority", routing_key="ai.high"),
    # Default queue for sweeper and other generic tasks
    Queue("default", routing_key="default"),
    Queue("lexical_indexing", routing_key="lexical.indexing"),
    Queue("lexical_maintenance", routing_key="lexical.maintenance"),
)

celery_app.conf.update(
    # Serialization
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # Task execution
    task_track_started=True,
    task_time_limit=app_config.TASK_TIME_LIMIT_SECONDS,
    task_soft_time_limit=3300,  # 55 minutes soft limit
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    worker_disable_rate_limits=True,
    worker_soft_shutdown_timeout=90,
    worker_enable_soft_shutdown_on_idle=True,
    # Redis serverless does not support the pidbox PSUBSCRIBE control channel.
    worker_enable_remote_control=False,
    task_reject_on_worker_lost=True,
    worker_cancel_long_running_tasks_on_connection_loss=True,
    task_ignore_result=True,
    result_expires=3600,
    # Worker logging
    worker_hijack_root_logger=False,
    worker_log_color=False,
    # Redis broker connection
    broker_connection_retry_on_startup=True,
    broker_connection_retry=True,
    broker_pool_limit=app_config.BROKER_POOL_LIMIT,
    # Redis transport — visibility_timeout must exceed task_time_limit
    broker_transport_options={
        "visibility_timeout": app_config.BROKER_VISIBILITY_TIMEOUT_SECONDS,
        "retry_on_timeout": True,
        # Keep all Kombu Redis broker keys in one Redis Cluster hash slot.
        "global_keyprefix": "{celery}",
    },
    # Priority support for Redis transport
    task_queue_max_priority=10,
    task_default_priority=5,
    # RedBeat — scheduler backed by the Celery Redis instance
    redbeat_redis_url=app_config.get_celery_redis_url(),
    beat_scheduler="redbeat.RedBeatScheduler",
    redbeat_key_prefix="{redbeat}",  # Hash tag for Redis Cluster CROSSSLOT compatibility
    redbeat_lock_timeout=120,
    beat_max_loop_interval=30,
    # Task routing
    task_routes={
        "shared.services.retrieval.lexical.tasks.*": {"queue": "lexical_indexing"},
        "shared.services.retrieval.lexical.reconcile.*": {"queue": "default"},
        "shared.services.retrieval.lexical.maintenance.*": {"queue": "lexical_maintenance"},
        "shared.services.retrieval.lexical.turnover.*": {"queue": "lexical_maintenance"},
        "shared.services.retrieval.lexical.backup_check.*": {"queue": "lexical_maintenance"},
        # Document Ingestion tasks (default medium priority)
        "app.core.tasks.document_ingestion_tasks.*": {
            "queue": "document_ingestion_medium"
        },
        "app.core.tasks.enrichment_tasks.build_page_memory_structure": {
            "queue": "document_ingestion_medium"
        },
        "app.core.tasks.enrichment_tasks.run_chunk_final_enrichment": {
            "queue": "document_ingestion_medium"
        },
        "app.core.tasks.enrichment_tasks.enrich_page_memory_scope": {
            "queue": "document_ingestion_high"
        },
        "app.core.tasks.enrichment_tasks.enrich_sheet_group_scope": {
            "queue": "document_ingestion_high"
        },
        "app.core.tasks.enrichment_tasks.locate_page_memory_directory": {
            "queue": "document_ingestion_high"
        },
        "app.core.tasks.enrichment_tasks.recover_progressive_revision": {
            "queue": "document_ingestion_low"
        },
        "app.core.tasks.enrichment_tasks.sweep_progressive_enrichments": {
            "queue": "default"
        },
        "app.core.tasks.kb_tasks.*": {"queue": "kb_medium"},
        # Webhook orphan recovery
        "app.core.tasks.webhook_tasks.recover_orphaned_webhooks": {"queue": "default"},
        # Sweeper task
        "app.core.tasks.stale_job_sweeper.expire_stale_jobs": {"queue": "default"},
        "app.core.tasks.upload_parse_dispatch_tasks.recover_upload_parse_dispatches": {
            "queue": "default"
        },
    },
    # Periodic tasks (Celery Beat). Entries that query the database all share one
    # minute: a scale-to-zero database wakes once per slot instead of once per task.
    # Lexical maintenance and index turnover are dispatched when their work is
    # committed; maintain-lexical-builds is only the safety sweep. Progressive
    # enrichment is retried when retrieval reads the scope. check-lexical-backup
    # reads only OpenSearch.
    beat_schedule={
        "maintain-lexical-builds": {
            "task": "shared.services.retrieval.lexical.maintenance.maintainLexical",
            "schedule": crontab(minute=PERIODIC_DATABASE_MINUTE),
        },
        "recover-orphaned-webhooks": {
            "task": "app.core.tasks.webhook_tasks.recover_orphaned_webhooks",
            "schedule": crontab(minute=PERIODIC_DATABASE_MINUTE),
        },
        "expire-stale-jobs": {
            "task": "app.core.tasks.stale_job_sweeper.expire_stale_jobs",
            "schedule": crontab(minute=PERIODIC_DATABASE_MINUTE),
        },
        "recover-upload-parse-dispatches": {
            "task": "app.core.tasks.upload_parse_dispatch_tasks.recover_upload_parse_dispatches",
            "schedule": crontab(minute=f"{PERIODIC_DATABASE_MINUTE},{PERIODIC_DATABASE_MINUTE + 30}"),
        },
        "check-lexical-backup": {
            "task": "shared.services.retrieval.lexical.backup_check.checkLexicalBackup",
            "schedule": crontab(hour=BACKUP_CHECK_HOUR, minute=PERIODIC_DATABASE_MINUTE),
        },
    },
)


def get_celery_app() -> Celery:
    """Get the Celery application instance."""
    return celery_app


def get_task_priority(task_type: str) -> int:
    """Get task priority by type."""
    return app_config.get_task_priority(task_type)


def get_queue_name(task_type: str) -> str:
    """Get queue name by task type."""
    return app_config.get_queue_name(task_type)
