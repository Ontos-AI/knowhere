"""Exercise corpus.outline on additive revisions in PostgreSQL."""

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import (
    DocumentEnrichmentPublication,
)
from shared.services.retrieval import corpus_storage
from shared.services.retrieval.agent_tools.registry import ToolContext, ToolResult
from shared.services.retrieval.agent_tools.tools.outline import outline
from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    configure_contract_environment,
    prepare_contract_storage,
)
from tests.support.publication_benchmark_support import ensure_benchmark_import_path
from tests.support.retrieval_snapshot_support import contract_db_session

ensure_benchmark_import_path()

from scripts.publication_benchmark.publication_execution import (  # noqa: E402
    PublicationScope,
    seed_publication_fixture,
)


async def seedDocument(session: AsyncSession, documentId: str) -> dict[str, str]:
    scope: PublicationScope = PublicationScope(
        user_ref="outline-user",
        namespace_ref="outline-tests",
        source_file_name=f"{documentId}.md",
        job_ref=f"job-{documentId}",
        revision_ref=f"revision-{documentId}",
    )
    await session.run_sync(seed_publication_fixture, scope=scope)
    identity: dict[str, str] = {
        "document_id": documentId,
        "job_result_id": scope.revision_ref,
        "user_id": scope.user_ref,
        "namespace": scope.namespace_ref,
    }
    session.add(Document(
        document_id=documentId,
        current_job_result_id=scope.revision_ref,
        user_id=scope.user_ref,
        namespace=scope.namespace_ref,
        source_file_name=scope.source_file_name,
    ))
    await session.flush()
    return identity


@pytest.mark.asyncio
async def test_large_outline_keeps_parent_with_only_deep_chunks(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    await prepare_contract_storage()
    async with contract_db_session() as session:
        identity: dict[str, str] = await seedDocument(session, "manual")
        session.add(DocumentSection(
            **identity, section_id="guide", section_path="Guide", section_level=1,
        ))
        await session.flush()
        # Match the size of the revision that exhausted the API statement timeout.
        await session.execute(insert(DocumentSection), [
            {
                **identity, "section_id": f"leaf-{i}", "parent_section_id": "guide",
                "section_path": f"Guide / Topic {i}", "section_level": 2, "sort_order": i + 1,
            }
            for i in range(3610)
        ])
        await session.execute(insert(DocumentChunk), [
            {
                **identity, "chunk_id": f"chunk-{i}", "section_id": f"leaf-{i % 3610}",
                "source_chunk_path": f"fragment-{i}", "sort_order": i,
            }
            for i in range(4470)
        ])
        ctx: ToolContext = ToolContext(
            db=session, db_factory=contract_db_session,
            user_id=identity["user_id"], namespace=identity["namespace"],
        )
        # A prepared statement reused across documents can have a generic plan.
        await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        await session.execute(text("SET LOCAL statement_timeout = '3s'"))
        result: ToolResult = await outline(ctx, {"scope": [{"document_id": "manual"}], "depth": 1})
        assert result.error is None
        assert result.refs == [{"document_id": "manual", "section_path": "Guide"}]


@pytest.mark.asyncio
async def test_outline_visibility_is_local_to_each_revision(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    await prepare_contract_storage()
    async with contract_db_session() as session:
        for documentId, state in (("alpha", "published"), ("beta", "writing"), ("hidden", "failed")):
            identity: dict[str, str] = await seedDocument(session, documentId)
            session.add(DocumentEnrichmentPublication(
                **identity, id=documentId, scope_id="part", state=state,
            ))
            # Legacy paths can describe ancestors without a parent_section_id.
            for i, path in enumerate(("Part", "Part 2", "Part / Intro")):
                session.add(DocumentSection(
                    **identity, section_id=f"{documentId}-{i}", section_path=path,
                    section_level=2 if i == 2 else 1, sort_order=i, summary=path,
                ))
            await session.flush()
            session.add(DocumentChunk(
                **identity, chunk_id=documentId, section_id=f"{documentId}-2",
                enrichment_attempt_id=documentId, source_chunk_path="part/intro",
            ))
        await session.flush()
        ctx: ToolContext = ToolContext(
            db=session, db_factory=contract_db_session,
            user_id="outline-user", namespace="outline-tests",
        )
        result: ToolResult = await outline(ctx, {
            "scope": [
                {"document_id": "beta"},
                {"document_id": "hidden"},
                {"document_id": "alpha", "section_path": "Part"},
            ],
            "depth": 1,
        })
        assert result.error is None
        assert result.refs == [
            {"document_id": "beta", "section_path": "Part"},
            {"document_id": "alpha", "section_path": "Part"},
            {"document_id": "alpha", "section_path": "Part / Intro"},
        ]
        assert [row["depth"] for row in result.payload["rows"]] == [1, 0, 1]
        assert "summary: Part / Intro" in result.text
