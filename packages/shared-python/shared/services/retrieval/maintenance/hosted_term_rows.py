"""Guarded clearing of PostgreSQL term rows that OpenSearch serving no longer reads."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from sqlalchemy import text
from sqlalchemy.engine import Connection

TermCorpus = Literal["private", "demo"]
TermRowReport = dict[str, str | int | bool | None]

_TERM_TABLES: Mapping[TermCorpus, str] = MappingProxyType(
    {
        "private": "document_map_unit_tokens",
        "demo": "demo_document_map_unit_tokens",
    }
)
_DOCUMENT_TABLES: Mapping[TermCorpus, str] = MappingProxyType(
    {"private": "documents", "demo": "demo_documents"}
)


class HostedTermRowMaintenance:
    """Clear one corpus's term rows while keeping its table, indexes and keys.

    PostgreSQL term rows are live search data when PostgreSQL serves, and can be
    rebuilt only from retained indexing inputs when OpenSearch serves. Clearing
    therefore proves both facts in the transaction that clears. The caller owns
    that transaction and must commit promptly: TRUNCATE blocks publications that
    replace map units until then.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection: Connection = connection

    def inspect(self, corpus: TermCorpus) -> TermRowReport:
        """Report identity, serving backend, rebuild readiness and size."""
        control = self._connection.execute(
            text("SELECT backend, mode FROM lexical_backend_control WHERE id = 1")
        ).one_or_none()
        revisions = self._connection.execute(
            text(
                f"""
                SELECT count(*) AS current_count,
                       count(*) FILTER (
                           WHERE result.indexing_input_key IS NULL
                              OR result.indexing_input_gc_state IS DISTINCT FROM 'retained'
                       ) AS unrebuildable_count
                FROM {_DOCUMENT_TABLES[corpus]} AS document
                LEFT JOIN job_results AS result
                  ON result.id = document.current_job_result_id
                WHERE document.status = 'active'
                  AND document.current_job_result_id IS NOT NULL
                """
            )
        ).one()
        table: str = _TERM_TABLES[corpus]
        size = self._connection.execute(
            text(
                """
                SELECT pg_relation_size(to_regclass(:table)) AS row_bytes,
                       pg_total_relation_size(to_regclass(:table)) AS total_bytes
                """
            ),
            {"table": f"public.{table}"},
        ).one()
        return {
            "branch_id": self._connection.scalar(
                text("SELECT current_setting('neon.branch_id', true)")
            ),
            "database": self._connection.scalar(text("SELECT current_database()")),
            "corpus": corpus,
            "table": table,
            "backend": None if control is None else str(control.backend),
            "mode": None if control is None else str(control.mode),
            "current_revisions": int(revisions.current_count),
            "unrebuildable_revisions": int(revisions.unrebuildable_count),
            "row_bytes": size.row_bytes,
            "total_bytes": size.total_bytes,
        }

    def clear(self, corpus: TermCorpus, *, expected_branch_id: str) -> TermRowReport:
        """Clear one term table, or raise without changing anything."""
        # A backend transition must not start between the checks and the commit.
        self._connection.execute(
            text("SELECT id FROM lexical_backend_control WHERE id = 1 FOR SHARE")
        )
        before: TermRowReport = self.inspect(corpus)
        self._require_clearable(before, expected_branch_id=expected_branch_id)
        if before["row_bytes"] == 0:
            return before
        # Without CASCADE, PostgreSQL refuses instead of clearing a dependent table.
        self._connection.execute(text(f"TRUNCATE TABLE public.{_TERM_TABLES[corpus]}"))
        after: TermRowReport = self.inspect(corpus)
        # Row security can hide demo rows from a count, so check the storage itself.
        if after["row_bytes"] != 0:
            raise RuntimeError(f"Term table still holds data: {after['table']}")
        return after

    @staticmethod
    def _require_clearable(report: TermRowReport, *, expected_branch_id: str) -> None:
        if not expected_branch_id or report["branch_id"] != expected_branch_id:
            raise RuntimeError(
                f"Connected to Neon branch {report['branch_id']}, expected {expected_branch_id}"
            )
        if report["row_bytes"] is None:
            raise RuntimeError(f"Term table does not exist: {report['table']}")
        if report["backend"] != "opensearch" or report["mode"] != "serving":
            raise RuntimeError(
                "Term rows may be live search data: expected opensearch/serving, "
                f"found {report['backend']}/{report['mode']}"
            )
        if report["current_revisions"] == 0:
            raise RuntimeError("No current revision is visible; cannot prove rebuild readiness")
        if report["unrebuildable_revisions"] != 0:
            raise RuntimeError(
                f"{report['unrebuildable_revisions']} current revisions have no retained "
                "indexing input, so their term rows could not be rebuilt"
            )
