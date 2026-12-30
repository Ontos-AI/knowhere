"""The previous writer remains independent of the additive grep inventory."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from datetime import datetime, timezone

import pytest
from sqlalchemy.orm import Session

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def test_install_twice_without_changing_legacy_writes() -> None:
    versions = Path(__file__).resolve().parents[4] / "apps/api/alembic/versions"
    revision = next(versions.glob("*_add_grep_publication.py"))
    spec = spec_from_file_location("grep_publication_revision", revision)
    assert spec and spec.loader
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(text("CREATE TABLE document_chunks (id text primary key, term_search_text text)"))
        db.execute(text("INSERT INTO document_chunks VALUES ('before', 'old writer')"))
        with Operations.context(MigrationContext.configure(db)):
            migration.upgrade()
            migration.upgrade()
        db.execute(text("INSERT INTO document_chunks VALUES ('after', 'still compatible')"))
        assert db.execute(text("SELECT id FROM document_chunks ORDER BY id")).scalars().all() == ["after", "before"]
        assert set(inspect(db).get_table_names()) == {
            "document_chunks", "grep_namespace_indexes", "grep_operation_leases",
            "grep_build_receipts", "grep_release_checkpoints",
        }


def test_committed_selection_keeps_the_baseline_and_requires_each_published_source() -> None:
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine = create_engine("sqlite://")
    scope = LexicalScope(ownerId="u", namespace="ns")
    now = datetime.now(timezone.utc)
    with Session(engine) as db, db.begin():
        GrepBuildReceipt.__table__.create(db.connection())
        db.execute(text("CREATE TABLE documents (user_id, namespace, document_id, current_job_result_id, current_indexing_build_id, status)"))
        db.execute(text("CREATE TABLE document_enrichment_publications (id, user_id, namespace, document_id, job_result_id, state)"))
        db.execute(text("CREATE TABLE lexical_namespace_indexes (id, index_uuid)"))
        db.execute(text("INSERT INTO lexical_namespace_indexes VALUES (:scope, 'bm')"), {"scope": scope.fingerprint})
        db.execute(text("INSERT INTO documents VALUES ('u','ns','d','r','base','active')"))
        db.execute(text("INSERT INTO document_enrichment_publications VALUES ('fine','u','ns','d','r','writing')"))

        def current() -> set[str]:
            return {row.buildId for row in SelectedGrepBuild.select(db, scope=scope, revisions={"d": "r"})}

        def publish(source: str, attempt: str | None) -> None:
            db.add(GrepBuildReceipt(
                id="g-"+source, namespaceIndexId=scope.fingerprint, documentId="d", revisionId="r",
                sourceBuildId=source, attemptId=attempt, ownerToken="writer", publicationNumber=1,
                parentNumber=0, epoch=1, indexUuid="grep", bm25IndexUuid="bm",
                sourceHash="a"*64, bm25Hash="b"*64, expectedCount=0, state="published",
                createdAt=now, verifiedAt=now,
            ))
            db.flush()

        with pytest.raises(LexicalIndexError):
            current()
        publish("base", None)
        assert current() == {"g-base"}
        db.execute(text("UPDATE document_enrichment_publications SET state='published'"))
        with pytest.raises(LexicalIndexError):
            current()
        publish("fine", "fine")
        assert current() == {"g-base", "g-fine"}
        db.execute(text("UPDATE documents SET current_indexing_build_id='new'"))
        with pytest.raises(LexicalIndexError):
            current()
        db.execute(text("UPDATE documents SET status='archived'"))
        with pytest.raises(LexicalIndexError):
            current()
