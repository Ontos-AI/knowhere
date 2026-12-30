"""Exercise the previous release on the latest data in a disposable local database.

Extract `git archive 323e132d23fe8600b336ff91c1e11988558e86b3 packages/shared-python apps/api/app`
into a separate directory. Set KNOWHERE_TEST_POSTGRESQL_URL to an empty, migrated
test database and KNOWHERE_TEST_OPENSEARCH_URL to an isolated test node. Run
`python scripts/probes/verify-grep-rollback.py --legacy-root <directory>`.
The database is left intact for inspection. Dispose of it after the probe.
"""

import argparse
import asyncio
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

_CURRENT: Path = Path(__file__).resolve().parents[2]
_OWNER: str = "rollback-probe"
_NAMESPACE: str = "rollback-probe"
_DOCUMENT: str = "doc_rollback_current"
_SECOND: str = "doc_rollback_replacement"
_ADDED: str = "doc_rollback_added"
_ARCHIVED: str = "doc_rollback_archived"
_HANDOFF: str = "doc_rollback_handoff"
_HANDOFF_JOB: str = "3dd80c8d-09ab-4847-ac26-c4341f72bae5"


def _accept(jobId: str, documentId: str, *terms: str) -> None:
    from shared.core.database_sync import get_sync_session_factory
    from shared.models.database.document import Document
    from shared.models.database.job import Job
    from shared.models.database.user import User
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer

    sessions = get_sync_session_factory()
    with sessions.begin() as db:
        if db.get(User, _OWNER) is None:
            db.add(User(id=_OWNER, name="Rollback probe", email="rollback@example.invalid"))
            db.flush()
        db.add(Job(job_id=jobId, user_id=_OWNER, job_type="document_ingestion",
                   source_type="file", status="running", billing_status="charged", credits_charged=100,
                   job_metadata={"document_id": documentId, "namespace": _NAMESPACE, "source_file_name": "report.pdf"}))
        existing: Document | None = db.get(Document, documentId)
        if existing is not None:
            existing.accepted_job_id = jobId
    with sessions.begin() as db:
        finalization = SyncJobSuccessFinalizer().finalize(
            db, job_id=jobId, result_s3_key=f"results/{jobId}.zip", checksum="test",
            zip_size=100, stored_count=len(terms), delivery_mode="url", section_summaries=None,
            chunks=[{"chunk_id": str(uuid4()), "type": "page", "content": term,
                     "path": f"report.pdf/Chapter {i}", "metadata": {"scope_id": f"p{i}-{i}", "page_nums": [i]}}
                    for i, term in enumerate(terms, 1)],
        )
        if not finalization.response.should_commit():
            raise AssertionError("Parsed job was rejected")


def _deliver(jobId: str) -> None:
    from shared.core.database_sync import get_sync_session_factory
    from shared.models.database.indexing import IndexingAttempt
    from shared.models.database.job import Job
    from shared.services.retrieval.lexical.worker import IndexingWorker

    for _ in range(2):
        if IndexingWorker().run(jobId) != "completed":
            raise AssertionError("Indexing or post-commit redelivery failed")
    with get_sync_session_factory().begin() as db:
        attempt: IndexingAttempt = db.scalars(select(IndexingAttempt).where(IndexingAttempt.jobId == jobId)).one()
        job: Job | None = db.get(Job, jobId)
        if (attempt.state != "succeeded" or attempt.executionCount != 1 or job is None or job.status != "done"
                or job.billing_status != "charged" or job.credits_charged != 100):
            raise AssertionError("Redelivery changed the committed job, execution count or charge")


def _publish(documentId: str, *terms: str) -> None:
    jobId: str = str(uuid4())
    _accept(jobId, documentId, *terms)
    _deliver(jobId)


async def _archive() -> None:
    from app.services.documents.lifecycle_service import DocumentService

    engine: AsyncEngine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            archived = await DocumentService().archive_document(session, user_id=_OWNER, document_id=_ARCHIVED)
            if not archived or archived["status"] != "archived":
                raise AssertionError("Archive failed before the rollback")
    finally:
        await engine.dispose()


def _refine() -> None:
    from shared.core.database_sync import get_sync_session_factory
    from shared.models.database.document import Document
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    sessions = get_sync_session_factory()
    with sessions.begin() as db:
        revision: str | None = db.scalar(select(Document.current_job_result_id).where(Document.document_id == _DOCUMENT))
    if not revision:
        raise AssertionError("Replacement did not activate")
    scope: DocumentPublicationScope = DocumentPublicationScope(_OWNER, _NAMESPACE, _DOCUMENT, revision, "report.pdf")
    attempt: str = str(uuid4())
    with sessions.begin() as db:
        AdditivePublication.storeBody(db, scope=scope, scopeId="p1-1", attemptId=attempt, chunks=[
            {"chunk_id": "fine", "type": "page", "content": "renewed", "path": "report.pdf/Chapter 1",
             "metadata": {"scope_id": "p1-1", "page_nums": [1]}},
        ])
    AdditivePublication.writeIndex(scope=scope, attemptId=attempt)
    with AdditiveRetirement.retiring(scope=scope, attemptId=attempt, scopeId="p1-1") as retirement:
        with sessions.begin() as db:
            if not AdditiveRetirement.complete(db, scope=scope, attemptId=attempt, retirement=retirement):
                raise AssertionError("Scope refinement did not commit")


async def _probe(*, previous: bool, afterRollback: bool) -> None:
    from shared.services.retrieval.agent_tools import REGISTRY, ToolContext
    from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
    from shared.services.retrieval.search.map_unit_discovery import map_unit_discovery

    expected: dict[str, str] = {"renewed": _DOCUMENT, "unaffected": _DOCUMENT}
    if afterRollback:
        expected.update(rollback=_SECOND, freshly=_ADDED, handedoff=_HANDOFF)
    else:
        expected.update(prior=_SECOND)
    engine: AsyncEngine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as db:
            for term, document in expected.items():
                rows = await map_unit_discovery(db, user_id=_OWNER, namespace=_NAMESPACE, query=term,
                                                top_k=20, exclude_document_ids=[], exclude_sections=[],
                                                publish_index_readiness=False)
                if not any(row["document_id"] == document and term in row["content"]
                           for row in rows.payload["fused_rows"]):
                    raise AssertionError(f"BM25 failed to return {term}")
                await db.commit()
            for wholeWord in (True, False):
                labels: dict[str, str] = {term if wholeWord else term[1:]: document
                                          for term, document in expected.items()}
                patterns: list[str] = [*labels, "superseded", "coarse", "withdrawn"]
                if not afterRollback:
                    patterns.append("handedoff")
                context = ToolContext(db=db, db_factory=sessions, user_id=_OWNER, namespace=_NAMESPACE)
                result = await REGISTRY.dispatch("corpus.grep", context, {
                    "patterns": patterns, "whole_word": wholeWord, "document_counts": True,
                })
                if result.error:
                    raise AssertionError(result.error)
                groups = result.payload["details"]["document_counts"]
                for pattern, group in zip(patterns, groups, strict=True):
                    documents: list[str] = [entry["document_id"] for entry in group["documents"]]
                    if group["term"] != pattern or documents != ([labels[pattern]] if pattern in labels else []):
                        raise AssertionError(f"Incorrect grep membership for {pattern}")
                hits = await REGISTRY.dispatch("corpus.grep", context, {"patterns": patterns, "whole_word": wholeWord})
                if hits.error or len(hits.refs) != len(labels) or any(term not in hits.text for term in labels):
                    raise AssertionError("Grep snippets or references changed")
                if not previous and context.log_fields.get("indexed") != 1:
                    raise AssertionError("The upgrade did not exercise indexed grep")
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()
        await engine.dispose()


def _exercise(phase: str) -> None:
    database: str = os.environ["KNOWHERE_TEST_POSTGRESQL_URL"]
    endpoint: str = os.environ["KNOWHERE_TEST_OPENSEARCH_URL"]
    if (any(urlsplit(url).hostname not in ("localhost", "127.0.0.1") for url in (database, endpoint))
            or make_url(os.environ["DATABASE_URL"]) != make_url(database).set(drivername="postgresql+asyncpg")
            or os.environ["KNOWHERE_OPENSEARCH_URL"] != endpoint
            or not os.environ["KNOWHERE_OPENSEARCH_INDEX_PREFIX"].startswith("testadapter-")
            or os.environ["S3_TYPE"] != "filesystem"):
        raise ValueError("This phase requires the probe's isolated local configuration")
    from shared.core.database_sync import get_sync_session_factory
    from shared.models.database.document import Document
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.worker import IndexingWorker

    if (find_spec("shared.services.retrieval.lexical.grepindex") is None) != (phase == "previous"):
        raise RuntimeError("Phase loaded the wrong version of the shared library")
    if not Path(sys.modules[IndexingWorker.__module__].__file__ or "").is_relative_to(Path.cwd()):
        raise RuntimeError("Worker did not load from the selected source directory")
    try:
        if phase == "paired":
            with get_sync_session_factory().begin() as db:
                if db.scalar(select(Document.document_id).limit(1)) is not None:
                    raise RuntimeError("This probe requires a disposable empty database")
            _publish(_DOCUMENT, "superseded")
            _publish(_DOCUMENT, "coarse", "unaffected")
            _refine()
            _publish(_SECOND, "prior")
            _publish(_ARCHIVED, "withdrawn")
            asyncio.run(_archive())
            _accept(_HANDOFF_JOB, _HANDOFF, "handedoff")
            asyncio.run(_probe(previous=False, afterRollback=False))
        elif phase == "previous":
            asyncio.run(_probe(previous=True, afterRollback=False))
            _deliver(_HANDOFF_JOB)
            _publish(_SECOND, "rollback")
            _publish(_ADDED, "freshly")
            asyncio.run(_probe(previous=True, afterRollback=True))
        else:
            from shared.services.retrieval.lexical.grepbackfill import GrepBackfill

            backfill: GrepBackfill = GrepBackfill()
            journal = backfill.run(releaseId="rehearsal", mode="reconcile")
            if journal.checkedCount != 4 or journal.writtenCount != 3:
                raise AssertionError("Reconciliation missed rollback writes or duplicated a verified binding")
            backfill.run(releaseId="rehearsal", mode="verify")
            asyncio.run(_probe(previous=False, afterRollback=True))
    finally:
        LegacyCopyDispatch.close()


def run() -> None:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root", type=Path, required=True)
    options: argparse.Namespace = parser.parse_args()
    database: str = os.environ["KNOWHERE_TEST_POSTGRESQL_URL"]
    endpoint: str = os.environ["KNOWHERE_TEST_OPENSEARCH_URL"]
    if any(urlsplit(url).hostname not in ("localhost", "127.0.0.1") for url in (database, endpoint)):
        raise ValueError("Use disposable loopback services for this local compatibility probe")
    prefix: str = f"testadapter-{uuid4().hex[:12]}"
    with TemporaryDirectory(prefix="grep-rollback-") as directory:
        environment: dict[str, str] = dict(
            os.environ, DATABASE_URL=make_url(database).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False),
            DB_SSL_MODE="disable", KNOWHERE_OPENSEARCH_URL=endpoint, KNOWHERE_LEXICAL_BACKEND="opensearch",
            KNOWHERE_OPENSEARCH_INDEX_PREFIX=prefix, OBJECT_STORAGE_LOCAL_ROOT=directory, S3_TYPE="filesystem",
            S3_BUCKET_NAME="test-uploads", S3_RESULTS_BUCKET="test-results", KNOWHERE_INDEXING_TIMEOUT_SECONDS="120",
        )
        from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
        from shared.services.retrieval.lexical.scope import LexicalScope

        scope: LexicalScope = LexicalScope(ownerId=_OWNER, namespace=_NAMESPACE)
        handle: OpenSearchLexicalIndex = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        try:
            for phase in ("paired", "previous", "upgraded"):
                root: Path = options.legacy_root.resolve() if phase == "previous" else _CURRENT
                started: float = monotonic()
                environment["PYTHONPATH"] = os.pathsep.join((
                    str(root / "packages/shared-python"), str(root / "apps/api"), str(root),
                    os.environ.get("PYTHONPATH", ""),
                ))
                subprocess.run([sys.executable, str(Path(__file__).resolve()), phase],
                               cwd=root, env=environment, check=True)
                print(json.dumps({"phase": phase, "passed": True, "seconds": round(monotonic() - started, 2)}),
                      flush=True)
        finally:
            for index in (handle.indexName, handle.forGrep(scope).indexName):
                handle._request("DELETE", f"/{index}?ignore_unavailable=true")
            handle.close()


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in ("paired", "previous", "upgraded"):
        _exercise(sys.argv[1])
    else:
        run()
