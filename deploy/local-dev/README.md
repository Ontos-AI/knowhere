# Local Development Stack

This directory contains the Docker Compose stack used for local development.

## Services

- Redis
- PostgreSQL
- OpenSearch (search index)
- LocalStack

## Start the Stack

From the repository root:

```bash
cd deploy/local-dev
./start-dev.sh
```

## Run the API and Worker

Start them with the debug-live helper, never with a hand-exported partial env:

```bash
./deploy/local-dev/debug-live.sh start
./deploy/local-dev/debug-live.sh check
./deploy/local-dev/debug-live.sh stop
```

Before starting, `start` and `check` make the local run behave like staging and
production:

- The literal `KNOWHERE_*` settings of `deploy/ecs/task-definition-*.staging.json`
  (the templates also rendered for production) override `.env`, for example the
  60 s indexing timeout and the on-demand PostgreSQL lexical copy.
- `KNOWHERE_LEXICAL_BACKEND` is the backend the database's control row serves, or
  the one in `.env` for a new database. It is read with
  `shared.services.retrieval.lexical.deployment_backend`, as the release workflow
  does.
- Celery uses `CELERY_REDIS_URL` for the broker and results, as in production.
  `CELERY_BROKER_URL` or `CELERY_RESULT_BACKEND` in `.env` is refused.
- Postgres, Redis, S3 and, for the OpenSearch backend, `KNOWHERE_OPENSEARCH_URL`
  must accept connections. A stopped Docker container publishing that port is
  started first.

To parse a file, set `KNOWHERE_LOCAL_TEST_API_KEY` in `apps/api/.env` to an API
key of the local database, then:

```bash
./deploy/local-dev/debug-live.sh submit "/path/to/file.pdf"
./deploy/local-dev/debug-live.sh submit "/path/to/file.pdf" --mode full --namespace my-test
```

It prints the job id; follow the run in `/tmp/knowhere-debug-live-worker.log`.

## Search Backend

The stack starts OpenSearch in the version the hosted service runs, and the
example settings select it. It needs about 2 GB of memory. On Linux hosts it
also needs `vm.max_map_count` of at least `262144`:

```bash
sudo sysctl -w vm.max_map_count=262144
```

The database records its backend on first use, and changing the setting does not
move an index. If search returns 503 and the API log says "This database serves
lexical search from postgresql", the local database is older than this default.
Either keep it and set this in both `.env` files:

```bash
KNOWHERE_LEXICAL_BACKEND=postgresql
```

or recreate the stack, which deletes all local data:

```bash
./stop-dev.sh --volumes
./start-dev.sh
```

To test PostgreSQL search, the self-hosted default, set
`KNOWHERE_LEXICAL_BACKEND=postgresql` before the first start on a new database.

## Verify the Local API

After you start the API process locally, confirm the service is reachable:

```bash
curl http://localhost:5005/health
```

You can also open the local OpenAPI docs at
`http://localhost:5005/docs`.

## Stop the Stack

From the repository root:

```bash
cd deploy/local-dev
./stop-dev.sh
```

Or run the helper directly:

```bash
cd deploy/local-dev
./stop-dev.sh
```

## Service Endpoints

- PostgreSQL: `localhost:5432`
- Redis: `localhost:6379`
- OpenSearch: `http://127.0.0.1:9200`
- LocalStack: `http://localhost:4566`

## Notes

- The Compose file is `deploy/local-dev/docker-compose.dev.yml`.
- `stop-dev.sh` automatically uses `docker-compose` when available and falls back to `docker compose` otherwise.
- Local development infrastructure belongs here; remote deployment assets do not.
- Community LocalStack keeps S3 objects only while its container runs. After a
  restart the buckets are recreated empty, so files of earlier local jobs are
  gone; submit a new job to test.
