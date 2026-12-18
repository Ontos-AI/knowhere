#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.dev.yml"

log_step() {
    printf '%s\n' "$1"
}

print_usage() {
    cat <<EOF
Usage: ./start-dev.sh

Options:
  -h, --help   Show this help message.
EOF
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help)
                print_usage
                exit 0
                ;;
            *)
                printf 'Unknown option: %s\n' "$1" >&2
                print_usage >&2
                exit 1
                ;;
        esac
        shift
    done
}

run_compose() {
    if command -v docker-compose >/dev/null 2>&1; then
        docker-compose "$@"
        return 0
    fi

    docker compose "$@"
}

require_docker() {
    if ! docker info >/dev/null 2>&1; then
        printf 'Docker is not running. Start Docker first.\n' >&2
        exit 1
    fi
}

wait_for_postgres() {
    log_step "Waiting for PostgreSQL..."

    for _attempt in $(seq 1 30); do
        if docker exec knowhere_postgres pg_isready -U root -d Knowhere >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done

    printf 'PostgreSQL did not become ready in time.\n' >&2
    exit 1
}

wait_for_redis() {
    log_step "Waiting for Redis..."

    for _attempt in $(seq 1 30); do
        if docker exec knowhere_redis redis-cli ping >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done

    printf 'Redis did not become ready in time.\n' >&2
    exit 1
}

wait_for_opensearch() {
    log_step "Waiting for OpenSearch..."

    for _attempt in $(seq 1 60); do
        if curl -fsS "http://127.0.0.1:9200/_cluster/health?wait_for_status=yellow&timeout=1s" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done

    printf 'OpenSearch did not become ready in time. Check: docker logs knowhere_opensearch\n' >&2
    exit 1
}

wait_for_localstack() {
    log_step "Waiting for LocalStack..."

    for _attempt in $(seq 1 30); do
        if curl -fsS http://localhost:4566/_localstack/health >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done

    printf 'LocalStack did not become ready in time.\n' >&2
    exit 1
}

print_summary() {
    cat <<EOF

Local development services are ready.

Service endpoints:
  - LocalStack: http://localhost:4566
  - PostgreSQL: localhost:5432 (runtime: knowhere_runtime/runtime123; migrations: root/root123)
  - Redis: localhost:6379
  - OpenSearch: http://127.0.0.1:9200

Next steps:
  1. Copy the API/Worker .env.example files to .env and configure your provider keys.
  2. Migrate: cd apps/api && MIGRATION_DATABASE_URL=postgresql+asyncpg://root:root123@localhost:5432/Knowhere uv run alembic upgrade heads
  3. Start API + worker with full .env: ./deploy/local-dev/debug-live.sh start
     Do not hand-export a partial env and run main.py / worker.py. Fine title
     detection reads IMAGE_MODEL from the process environment.

Stop services:
  ${SCRIPT_DIR}/stop-dev.sh
EOF
}

main() {
    parse_args "$@"
    log_step "Starting Knowhere local development services..."
    require_docker

    run_compose -f "${COMPOSE_FILE}" up -d

    wait_for_postgres
    # Init scripts only run on empty volumes. Provision existing volumes as well.
    docker exec -i knowhere_postgres psql -U root -d Knowhere -v ON_ERROR_STOP=1 \
        < "${SCRIPT_DIR}/postgres/init/02-runtime-role.sql"
    wait_for_redis
    wait_for_opensearch
    wait_for_localstack
    print_summary
}

main "$@"
