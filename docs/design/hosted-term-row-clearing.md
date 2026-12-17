# Clearing hosted PostgreSQL term rows

## Purpose

The hosted service searches with OpenSearch. It no longer reads or writes the
PostgreSQL term rows in `document_map_unit_tokens` and
`demo_document_map_unit_tokens`, but the rows still cost space and slow down
deletes: each deleted map unit cascades into the term table through random index
reads. Measured on a copy of production on 2026-12-17:

- The private term table and its indexes take 13 GB of a 23 GB database.
- A cold delete of 2,037 map units took 1.8 seconds, of which the term-row
  cascade took 98%.

`scripts/clear_hosted_term_rows.py` removes the rows and keeps the tables,
because PostgreSQL search still uses them on self-hosted installs and every
environment shares one schema. **Never run it on an install that searches with
PostgreSQL.** It is an operator command, not a migration, so a release never
clears data and the operator can stop between steps.

## What clearing gives up

[ADR 0024](../adr/0024-keep-postgresql-lexical-index-for-migration-rollback-only.md)
keeps the term tables for rollback to PostgreSQL search until OpenSearch
snapshots are recoverable. After clearing, that rollback has to rebuild every
revision from its retained indexing input instead of reusing existing rows. Get
explicit approval for each environment before applying.

## Safeguards

With `--apply`, the command runs one transaction and refuses, changing nothing,
unless all of these hold:

- The connected Neon branch is the one named by `--expected-branch-id`.
- `lexical_backend_control` says `opensearch` and `serving`. The row stays locked
  until the commit, so a backend change cannot start in between.
- Every current revision of the chosen corpus has a retained indexing input.

It then runs `TRUNCATE` on that one table without `CASCADE`, so PostgreSQL refuses
rather than clear a dependent table, and checks that no row storage is left
before committing. Waiting for a lock stops after five seconds. Interrupting the
command before the commit changes nothing, and repeating it after success is
safe.

The input check reads the database record. It does not prove that the S3 objects
exist; check them separately before production.

## Procedure

Supply `DATABASE_URL` through the protected environment, as the role that owns the
tables; the runtime role cannot truncate. `DB_SSL_MODE`, `DB_SSL_CERT`,
`DB_SSL_KEY` and `DB_SSL_ROOT_CERT` are honored. Do not put credentials in shell
arguments or reports. Run from the repository root.

Follow these steps for staging first, then production. Stop and check after each.

1. Create a Neon backup branch without compute and without expiry. Neon history
   alone is too short to rely on.
2. Inspect. This is the default and opens a read-only transaction:

   ```bash
   uv run --package knowhere-api-app python scripts/clear_hosted_term_rows.py --corpus demo
   ```

3. Compare `branch_id` and `database` in the output with the intended target.
   `unrebuildable_revisions` must be 0.
4. Clear the small demo corpus, then check publication and retrieval:

   ```bash
   uv run --package knowhere-api-app python scripts/clear_hosted_term_rows.py \
     --corpus demo --apply --expected-branch-id <branch-id>
   ```

5. Repeat steps 2 to 4 with `--corpus private`. Watch publication errors,
   retrieval errors and delete time.
6. Delete the backup branch after seven healthy days.

If the command reports `LockNotAvailable`, a publication held the table. Nothing
changed; run it again.

## Restoring rows

Hosted search reads nothing from these tables, so investigate a fault after
clearing as unrelated first. If the rows are still wanted, copy them back from
the backup branch. Load them into a staging table, then insert only the rows
whose map unit still exists:

```sql
INSERT INTO document_map_unit_tokens
SELECT restored.*
FROM restored_term_rows AS restored
JOIN document_map_units AS unit ON unit.id = restored.map_unit_id
ON CONFLICT DO NOTHING;
```

## Verification boundary

PostgreSQL contract tests cover read-only inspection, clearing either corpus
without touching the other, unchanged indexes and constraints, repeated runs, and
refusal for a wrong branch, another backend or mode, a missing indexing input, no
visible revision, and a held lock. They run against a small database. They do not
measure production timing and do not change any hosted environment.
