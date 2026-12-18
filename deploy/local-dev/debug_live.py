#!/usr/bin/env python3
"""Load local .env files into the process, then run the live API + worker.

Fine title detection reads IMAGE_MODEL from the process environment, not
from pydantic settings. Starting `uv run worker.py` with a partial export
skips VLM and leaves fat leaves unsplit. This script is the local entry
that must be used instead of hand-started processes.

Before starting, it makes the local run behave like staging and production:
- the literal ``KNOWHERE_*`` settings of the ECS task definition templates
  (``deploy/ecs/task-definition-*.staging.json``, also rendered for
  production) override the .env values;
- ``KNOWHERE_LEXICAL_BACKEND`` is the backend the database's control row
  serves, read the way the release workflow reads it, or the .env value for a
  database that has none yet;
- Celery uses ``CELERY_REDIS_URL`` for the broker and results as in
  production, so ``CELERY_BROKER_URL`` or ``CELERY_RESULT_BACKEND`` in .env is
  refused;
- every local service the settings point at (Postgres, Redis, S3, OpenSearch)
  must accept connections; a stopped Docker container publishing that port is
  started first.

Usage (from repo root):
  ./deploy/local-dev/debug-live.sh check
  ./deploy/local-dev/debug-live.sh start
  ./deploy/local-dev/debug-live.sh stop
  ./deploy/local-dev/debug-live.sh ensure-credits
  ./deploy/local-dev/debug-live.sh requeue-scope --document-id doc_xxx --scope-id p481-634
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
API_ROOT = ROOT / "apps" / "api"
WORKER_ROOT = ROOT / "apps" / "worker"
PID_PATH = Path("/tmp/knowhere-debug-live.json")
REQUIRED_ENV = ("IMAGE_MODEL", "DATABASE_URL")
CREDIT_TOP_UP = 50_000_000
TASK_DEFINITIONS = (
    ROOT / "deploy" / "ecs" / "task-definition-api.staging.json",
    ROOT / "deploy" / "ecs" / "task-definition-worker.staging.json",
)
PRODUCTION_SETTING_PREFIX = "KNOWHERE_"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
SERVICE_START_TIMEOUT_SECONDS = 90
CELERY_ENV_OVERRIDES = ("CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")
LOCAL_JOBS_URL = "http://127.0.0.1:5005/api/v2/jobs"
LOCAL_TEST_API_KEY_ENV = "KNOWHERE_LOCAL_TEST_API_KEY"


def _load_env_file(path: Path, env: dict[str, str]) -> None:
    if not path.is_file():
        raise SystemExit(f"missing env file: {path}")
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key.startswith("#"):
            continue
        env[key] = value.strip().strip("'").strip('"')


def load_debug_env(*, database_url: str | None = None) -> dict[str, str]:
    env = dict(os.environ)
    _load_env_file(API_ROOT / ".env", env)
    _load_env_file(WORKER_ROOT / ".env", env)
    if database_url:
        env["DATABASE_URL"] = database_url
    env.setdefault("LOCAL_DEBUG", "1")
    return env


def _redact_db(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or "?"
    port = parsed.port or "?"
    db = (parsed.path or "/").lstrip("/") or "?"
    return f"{host}:{port}/{db}"


def _present(env: Mapping[str, str], key: str) -> str:
    value = str(env.get(key) or "").strip()
    return f"set({len(value)})" if value else "MISSING"


def check_env(env: Mapping[str, str]) -> None:
    missing = [key for key in REQUIRED_ENV if not str(env.get(key) or "").strip()]
    print(f"IMAGE_MODEL={_present(env, 'IMAGE_MODEL')}")
    print(f"CURSOR_API_KEY={_present(env, 'CURSOR_API_KEY')}")
    print(f"ALI_API_KEYS={_present(env, 'ALI_API_KEYS')}")
    print(f"DATABASE_URL={_redact_db(str(env.get('DATABASE_URL') or ''))}")
    if missing:
        raise SystemExit("refusing to start: " + ", ".join(missing) + " empty after loading .env")


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def production_settings() -> dict[str, str]:
    """Literal ``KNOWHERE_*`` settings the ECS templates give every service."""
    settings: dict[str, str] = {}
    for path in TASK_DEFINITIONS:
        definition = json.loads(path.read_text())
        for container in definition["containerDefinitions"]:
            for item in container.get("environment", []):
                name, value = str(item["name"]), str(item["value"])
                if not name.startswith(PRODUCTION_SETTING_PREFIX) or "${" in value:
                    continue
                if settings.setdefault(name, value) != value:
                    raise SystemExit(f"{name} differs between the ECS task definitions")
    return settings


def _served_lexical_backend(env: Mapping[str, str]) -> str:
    """The backend the control row serves, as the release workflow reads it."""
    proc = subprocess.run(
        [sys.executable, "-m", "shared.services.retrieval.lexical.deployment_backend"],
        cwd=WORKER_ROOT,
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
    )
    prefix = "KNOWHERE_LEXICAL_BACKEND="
    for line in proc.stdout.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    raise SystemExit(
        "could not read the lexical backend control row: "
        + (proc.stderr.strip().splitlines() or ["no output"])[-1]
    )


def apply_production_settings(env: dict[str, str]) -> None:
    # Celery reads these from the environment over the app's own config.
    overrides = [key for key in CELERY_ENV_OVERRIDES if str(env.get(key) or "").strip()]
    if overrides:
        raise SystemExit(
            f"{', '.join(overrides)} set in .env; production uses CELERY_REDIS_URL "
            "for the broker and results. Remove them."
        )
    for name, value in production_settings().items():
        env[name] = value
        print(f"production setting {name}={value}")
    backend = _served_lexical_backend(env)
    env["KNOWHERE_LEXICAL_BACKEND"] = backend
    print(f"lexical backend from the control row: {backend}")


def _base_services(env: Mapping[str, str]) -> list[tuple[str, str, int]]:
    """``(name, host, port)`` of Postgres, Redis and S3 as the settings name them."""
    services: list[tuple[str, str, int]] = []
    database = urlparse(str(env["DATABASE_URL"]))
    services.append(("postgres", database.hostname or "", database.port or 5432))
    services.append(
        ("redis", str(env.get("REDIS_HOST") or ""), int(env.get("REDIS_PORT") or 6379))
    )
    s3 = urlparse(str(env.get("S3_ENDPOINT_URL") or ""))
    if s3.hostname:
        services.append(("s3", s3.hostname, s3.port or (443 if s3.scheme == "https" else 80)))
    return services


def _opensearch_services(env: Mapping[str, str]) -> list[tuple[str, str, int]]:
    if env.get("KNOWHERE_LEXICAL_BACKEND") != "opensearch":
        return []
    opensearch = urlparse(str(env.get("KNOWHERE_OPENSEARCH_URL") or ""))
    if not opensearch.hostname:
        raise SystemExit("the opensearch backend needs KNOWHERE_OPENSEARCH_URL in .env")
    return [("opensearch", opensearch.hostname, opensearch.port or 9200)]


def _container_publishing(port: int) -> str | None:
    proc = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"publish={port}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    names = proc.stdout.split()
    return names[0] if proc.returncode == 0 and names else None


def ensure_local_services(services: list[tuple[str, str, int]]) -> None:
    """Start stopped containers behind local services and wait until they accept connections."""
    for name, host, port in services:
        if host not in LOCAL_HOSTS:
            continue
        if _port_open(port, host):
            print(f"{name} {host}:{port} up")
            continue
        container = _container_publishing(port)
        if container is None:
            raise SystemExit(
                f"{name} {host}:{port} is down and no Docker container publishes it; "
                "run ./deploy/local-dev/start-dev.sh"
            )
        subprocess.run(["docker", "start", container], check=True, capture_output=True)
        deadline = time.time() + SERVICE_START_TIMEOUT_SECONDS
        while not _port_open(port, host):
            if time.time() > deadline:
                raise SystemExit(f"{name} container {container} did not open {host}:{port}")
            time.sleep(1)
        print(f"{name} {host}:{port} up (started {container})")


def prepare_env(database_url: str | None) -> dict[str, str]:
    """Load .env, start local services and apply the production settings."""
    env = load_debug_env(database_url=database_url)
    check_env(env)
    # The backend is read from the database, so Postgres must be up first.
    ensure_local_services(_base_services(env))
    apply_production_settings(env)
    ensure_local_services(_opensearch_services(env))
    return env


def _read_pids() -> dict[str, int]:
    if not PID_PATH.is_file():
        return {}
    try:
        raw = json.loads(PID_PATH.read_text())
    except json.JSONDecodeError:
        return {}
    return {str(name): int(pid) for name, pid in raw.items()}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _write_pids(pids: dict[str, int]) -> None:
    PID_PATH.write_text(json.dumps(pids, indent=2))


def _spawn(name: str, cwd: Path, args: list[str], env: dict[str, str]) -> int:
    log_path = Path(f"/tmp/knowhere-debug-live-{name}.log")
    log_file = log_path.open("ab")
    proc = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    print(f"{name} pid={proc.pid} log={log_path}")
    return proc.pid


def cmd_start(args: argparse.Namespace) -> None:
    env = prepare_env(args.database_url)
    existing = _read_pids()
    live = {name: pid for name, pid in existing.items() if _pid_alive(pid)}
    if live:
        raise SystemExit(f"already running: {live}. stop first.")
    api_pid = _spawn("api", API_ROOT, ["uv", "run", "main.py"], env)
    worker_pid = _spawn("worker", WORKER_ROOT, ["uv", "run", "worker.py"], env)
    _write_pids({"api": api_pid, "worker": worker_pid})
    deadline = time.time() + 45
    while time.time() < deadline:
        if _port_open(5005):
            print("api listening on :5005")
            return
        if not _pid_alive(api_pid):
            raise SystemExit("api exited during startup; see /tmp/knowhere-debug-live-api.log")
        time.sleep(0.5)
    raise SystemExit("api did not bind :5005 in time")


def cmd_stop(_args: argparse.Namespace) -> None:
    pids = _read_pids()
    for name, pid in pids.items():
        if not _pid_alive(pid):
            print(f"{name} already stopped")
            continue
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            print(f"{name} already stopped")
            continue
        print(f"stopped {name} pid={pid}")
    if PID_PATH.exists():
        PID_PATH.unlink()


def cmd_check(args: argparse.Namespace) -> None:
    prepare_env(args.database_url)
    print(f"api_port_5005={'up' if _port_open(5005) else 'down'}")
    pids = _read_pids()
    for name, pid in pids.items():
        print(f"{name} pid={pid} {'alive' if _pid_alive(pid) else 'dead'}")


def _psql(env: Mapping[str, str], sql: str) -> str:
    parsed = urlparse(str(env["DATABASE_URL"]))
    proc = subprocess.run(
        [
            "psql",
            "-h",
            parsed.hostname or "127.0.0.1",
            "-p",
            str(parsed.port or 5432),
            "-U",
            parsed.username or "knowhere_runtime",
            "-d",
            (parsed.path or "/Knowhere").lstrip("/"),
            "-t",
            "-A",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PGPASSWORD": parsed.password or ""},
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.stderr.strip() or "psql failed")
    return proc.stdout.strip()


def cmd_ensure_credits(args: argparse.Namespace) -> None:
    env = load_debug_env(database_url=args.database_url)
    check_env(env)
    user_id = args.user_id
    _psql(
        env,
        f"""
        UPDATE user_balances
        SET credits_balance = credits_balance + {CREDIT_TOP_UP},
            updated_at = NOW()
        WHERE user_id = '{user_id}';
        INSERT INTO credits_transactions (
          id, user_id, credits_amount, transaction_type, description, created_at
        ) VALUES (
          'topup_' || substr(md5(random()::text), 1, 24),
          '{user_id}',
          {CREDIT_TOP_UP},
          'purchase',
          'Local debug-live credit top-up',
          NOW()
        );
        """,
    )
    balance = _psql(
        env,
        f"SELECT credits_balance FROM user_balances WHERE user_id='{user_id}';",
    )
    print(f"credits_balance={balance}")


def cmd_requeue_scope(args: argparse.Namespace) -> None:
    env = load_debug_env(database_url=args.database_url)
    check_env(env)
    document_id = args.document_id
    scope_id = args.scope_id
    row = _psql(
        env,
        f"""
        UPDATE document_scope_enrichments
        SET state='queued', priority='high', refined_at=NULL, updated_at=NOW()
        WHERE document_id='{document_id}' AND scope_id='{scope_id}'
        RETURNING job_result_id;
        """,
    )
    if not row:
        raise SystemExit(f"no scope {scope_id} for {document_id}")
    job_result_id = row.splitlines()[0]
    send = subprocess.run(
        [
            "uv",
            "run",
            "python",
            "-c",
            (
                "from shared.core.celery_app import get_celery_app;"
                "r=get_celery_app().send_task("
                "'app.core.tasks.enrichment_tasks.enrich_page_memory_scope',"
                f"args=['{job_result_id}','{scope_id}'],"
                "queue='document_ingestion_high',priority=9);"
                "print(r.id)"
            ),
        ],
        cwd=WORKER_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if send.returncode != 0:
        raise SystemExit(send.stderr.strip() or send.stdout.strip() or "enqueue failed")
    print(f"requeued scope={scope_id} job_result_id={job_result_id} task={send.stdout.strip()}")


def cmd_health(_args: argparse.Namespace) -> None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:5005/", timeout=3) as resp:
            print(f"api http={resp.status}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"api down: {exc}") from exc


def _post_job_api(url: str, api_key: str, payload: Mapping[str, object] | None) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload or {}).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def cmd_submit(args: argparse.Namespace) -> None:
    """Create a job on the local API, upload the file and confirm it."""
    env = load_debug_env(database_url=args.database_url)
    api_key = str(env.get(LOCAL_TEST_API_KEY_ENV) or "").strip()
    if not api_key:
        raise SystemExit(f"set {LOCAL_TEST_API_KEY_ENV} in apps/api/.env to a key of the local database")
    path = Path(args.file).expanduser()
    job = _post_job_api(
        LOCAL_JOBS_URL,
        api_key,
        {
            "source_type": "file",
            "file_name": path.name,
            "namespace": args.namespace,
            "ingestion_mode": args.mode,
        },
    )
    upload = urllib.request.Request(
        job["upload_url"],
        data=path.read_bytes(),
        headers=dict(job.get("upload_headers") or {}),
        method="PUT",
    )
    with urllib.request.urlopen(upload, timeout=300) as response:
        if response.status not in (200, 204):
            raise SystemExit(f"upload failed: http {response.status}")
    _post_job_api(f"{LOCAL_JOBS_URL}/{job['job_id']}/confirm-upload", api_key, None)
    print(f"job_id={job['job_id']} file={path.name} mode={args.mode} namespace={args.namespace}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Start the local live debug stack with full .env")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        help="Override DATABASE_URL after loading .env files",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Print whether required env is present; do not start")
    sub.add_parser("start", help="Start API + worker with loaded .env")
    sub.add_parser("stop", help="Stop processes started by this script")
    sub.add_parser("health", help="Hit local API :5005")
    credits = sub.add_parser("ensure-credits", help="Add debug credits for the local user")
    credits.add_argument("--user-id", default="debug_local_user")
    requeue = sub.add_parser("requeue-scope", help="Reset one scope to queued and enqueue Fine")
    requeue.add_argument("--document-id", required=True)
    requeue.add_argument("--scope-id", required=True)
    submit = sub.add_parser("submit", help="Upload a file to the local API as a new job")
    submit.add_argument("file")
    submit.add_argument("--mode", choices=("progressive", "full"), default="progressive")
    submit.add_argument("--namespace", default="local-test")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    commands = {
        "check": cmd_check,
        "start": cmd_start,
        "stop": cmd_stop,
        "health": cmd_health,
        "ensure-credits": cmd_ensure_credits,
        "requeue-scope": cmd_requeue_scope,
        "submit": cmd_submit,
    }
    commands[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
