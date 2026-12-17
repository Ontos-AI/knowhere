"""Inspect or clear PostgreSQL term rows in a database that OpenSearch serves."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import cast

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from shared.services.retrieval.maintenance.hosted_term_rows import (
    HostedTermRowMaintenance,
    TermCorpus,
    TermRowReport,
)


def main() -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", choices=("demo", "private"), required=True)
    parser.add_argument("--apply", action="store_true", help="Clear the corpus's term rows")
    parser.add_argument(
        "--expected-branch-id", help="Neon branch this command may change; required by --apply"
    )
    parser.add_argument("--statement-timeout-seconds", type=int, default=120)
    arguments: argparse.Namespace = parser.parse_args()
    database_url: str | None = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL must be set in the environment")
    if arguments.apply and not arguments.expected_branch_id:
        parser.error("--apply requires --expected-branch-id")
    if arguments.statement_timeout_seconds <= 0:
        parser.error("--statement-timeout-seconds must be positive")
    url: URL = make_url(database_url).set(drivername="postgresql+psycopg2")
    ssl_variables: dict[str, str] = {
        "DB_SSL_MODE": "sslmode",
        "DB_SSL_CERT": "sslcert",
        "DB_SSL_KEY": "sslkey",
        "DB_SSL_ROOT_CERT": "sslrootcert",
    }
    connection_arguments: dict[str, str] = {
        parameter: os.environ[variable]
        for variable, parameter in ssl_variables.items()
        if os.environ.get(variable)
    }
    corpus: TermCorpus = cast(TermCorpus, arguments.corpus)
    engine: Engine = create_engine(url, connect_args=connection_arguments, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            if not arguments.apply:
                connection.execute(text("SET TRANSACTION READ ONLY"))
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text(
                f"SET LOCAL statement_timeout = '{arguments.statement_timeout_seconds}s'"
            ))
            maintenance: HostedTermRowMaintenance = HostedTermRowMaintenance(connection)
            before: TermRowReport = maintenance.inspect(corpus)
            after: TermRowReport | None = (
                maintenance.clear(corpus, expected_branch_id=arguments.expected_branch_id)
                if arguments.apply else None
            )
        # Report success only after the commit above.
        print(json.dumps({"before": before, "after": after}, indent=2, sort_keys=True))
    except RuntimeError as error:
        print(f"Nothing was changed. {error}", file=sys.stderr)
        return 1
    except DBAPIError as error:
        # Driver messages may include connection details. Report only the types.
        print(
            f"Term row maintenance failed: {type(error).__name__} ({type(error.orig).__name__})",
            file=sys.stderr,
        )
        return 1
    except Exception as error:
        print(f"Term row maintenance failed: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
