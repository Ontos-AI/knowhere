# Use OpenSearch by default and support PostgreSQL for self-hosting

## Status

Accepted on 2026-12-18.

Supersedes the parts of
[ADR 0024](0024-keep-postgresql-lexical-index-for-migration-rollback-only.md)
that treat the PostgreSQL lexical index as a temporary rollback copy to be
retired. ADR 0024 still governs the hosted service: OpenSearch is its only live
lexical backend, and PostgreSQL is never an automatic fallback.

## Context

The hosted service has served lexical search from OpenSearch since the
migration, but `KNOWHERE_LEXICAL_BACKEND` still defaulted to `postgresql`, and
local development started no OpenSearch. Contributors therefore built and
tested on a backend the hosted service does not run.

ADR 0024 planned to remove the PostgreSQL index afterwards. Self-hosted
installs use it, and OpenSearch would cost them another service and about 2 GB
of memory.

## Decision

- **OpenSearch is the default in this repository.** This covers the code
  default, the example settings, local development, and the end-to-end stack.
- **PostgreSQL stays a supported backend for self-hosting.** It is the default
  in [knowhere-self-hosted](https://github.com/Ontos-AI/knowhere-self-hosted),
  where OpenSearch is optional. The self-hosted image sets the backend itself,
  so this default does not reach existing installs.
- **The database decides which backend is valid.** The `lexical_backend_control`
  row records it on first use. A different setting does not move an index;
  search and indexing fail with an error that names both values.
- **Hosted releases name the backend explicitly.** The release reads it from
  the control row, and the task-definition renderer refuses to run without it.
- **Develop and test on OpenSearch first, and keep PostgreSQL working.** A
  feature may need OpenSearch, as document replacement does. It must then
  return a clear validation error on PostgreSQL.

## Consequences

Local development needs about 2 GB more memory. A local database created before
this change records `postgresql`: set `KNOWHERE_LEXICAL_BACKEND=postgresql` for
it, or recreate it.

Changes to publication or lexical search need to consider both backends. The
shared test harness starts PostgreSQL only, so it selects `postgresql`
explicitly, and tests that cover OpenSearch select it themselves.
