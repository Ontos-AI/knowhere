"""Exercise corpus.outline on additive revisions in PostgreSQL."""

import pytest
from sqlalchemy import insert, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import (
    DocumentEnrichmentPublication,
)
from shared.models.database.job_result import JobResult
from shared.services.retrieval import corpus_storage
from shared.services.retrieval.agent_tools.registry import MAP_TOOL_CHAR_BUDGET, REGISTRY, ToolContext, ToolResult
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
async def test_outline_pages_only_read_ready_revisions_and_restart_on_completion(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    await prepare_contract_storage()
    async with contract_db_session() as session:
        for documentId, status in (("pending", "text"), ("ready", "complete"), ("guide", "coarse")):
            identity: dict[str, str] = await seedDocument(session, documentId)
            await session.execute(update(JobResult).where(JobResult.id == identity["job_result_id"]).values(
                document_metadata={"enrichment_status": status},
            ))
            session.add(DocumentSection(
                **identity, section_id=documentId, section_path=f"Part {documentId}", section_level=1,
            ))
            await session.flush()
            session.add(DocumentChunk(**identity, chunk_id=documentId, section_id=documentId))
        await session.flush()
        ctx: ToolContext = ToolContext(
            db=session, db_factory=contract_db_session,
            user_id="outline-user", namespace="outline-tests",
        )
        scope: list[dict[str, str]] = [
            {"document_id": name} for name in ("pending", "ready", "guide")
        ]
        expected: list[dict[str, str]] = [
            {"document_id": name, "section_path": f"Part {name}"} for name in ("ready", "guide")
        ]
        for options in ({}, {"limit": 1}):
            pending = await outline(ctx, {"scope": scope[:1], **options})
            assert pending.error is None and pending.refs == []
            assert pending.payload["rows"] == []
            assert pending.payload["details"]["enrichment_status"] == "text"
            assert "pending.md has no section outline yet" in pending.text

        complete: ToolResult = await outline(ctx, {"scope": scope})
        assert complete.error is None and complete.refs == expected
        first: ToolResult = await outline(ctx, {"scope": scope, "limit": 1})
        assert first.error is None and first.refs == expected[:1]
        cursor: str = first.payload["details"]["nextCursor"]
        assert cursor
        last: ToolResult = await outline(ctx, {"scope": scope, "cursor": cursor})
        assert last.error is None and last.refs == expected[1:]
        assert last.payload["details"]["nextCursor"] is None
        assert first.payload["rows"] + last.payload["rows"] == complete.payload["rows"]
        for result in (complete, first, last):
            assert "pending.md has no section outline yet" in result.text
            assert "Part pending" not in result.text

        # Both the original authorized scope and readiness within a revision matter.
        changed: ToolResult = await outline(ctx, {"scope": scope[1:], "cursor": cursor})
        assert changed.error and "restart" in changed.error
        await session.execute(update(JobResult).where(JobResult.id == "revision-pending").values(
            document_metadata={"enrichment_status": "complete"},
        ))
        stale: ToolResult = await outline(ctx, {"scope": scope, "cursor": cursor})
        assert stale.error and "restart" in stale.error
        restarted: ToolResult = await outline(ctx, {"scope": scope, "limit": 3})
        assert restarted.refs == [{"document_id": "pending", "section_path": "Part pending"}, *expected]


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

        # No query is available to fold a large map for a direct tool caller.
        scope = [{"document_id": "manual"}]
        expected = ["Guide", *(f"Guide / Topic {i}" for i in range(3610))]
        observed: list[str] = []
        arguments: dict[str, object] = {"scope": scope, "limit": 100}
        for _ in range(40):
            page: ToolResult = await outline(ctx, arguments)
            assert page.error is None
            assert len(page.text) <= MAP_TOOL_CHAR_BUDGET
            assert 0 < len(page.refs) <= 100
            observed.extend(ref["section_path"] for ref in page.refs)
            cursor = page.payload["details"]["nextCursor"]
            if cursor is None:
                break
            arguments["cursor"] = cursor
        assert cursor is None
        assert observed == expected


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
        scope = [
            {"document_id": "beta"},
            {"document_id": "hidden"},
            {"document_id": "alpha", "section_path": "Part"},
        ]
        page = await outline(ctx, {"scope": scope, "depth": 1, "limit": 1})
        assert page.error is None
        continuation = page.payload["details"]["nextCursor"]
        remainder = await outline(ctx, {"scope": scope, "depth": 1, "cursor": continuation})
        assert remainder.error is None
        assert page.refs + remainder.refs == result.refs
        assert page.payload["rows"] + remainder.payload["rows"] == result.payload["rows"]
        assert remainder.payload["details"]["nextCursor"] is None


@pytest.mark.asyncio
async def test_outline_pages_respect_character_budget_sort_ties_and_revision_changes(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    await prepare_contract_storage()
    async with contract_db_session() as session:
        for documentId in ("manual", "second"):
            identity = await seedDocument(session, documentId)
            await session.execute(insert(DocumentSection), [
                {
                    **identity, "section_id": f"{documentId}-{i}", "section_path": f"Topic {i}",
                    "sort_order": 1, "section_level": 1, "summary": "概要" * 3500,
                }
                for i in (3, 1, 2)
            ])
            await session.execute(insert(DocumentChunk), [
                {**identity, "chunk_id": f"{documentId}-{i}", "section_id": f"{documentId}-{i}"}
                for i in (3, 1, 2)
            ])
        ctx = ToolContext(
            db=session, db_factory=contract_db_session,
            user_id="outline-user", namespace="outline-tests",
        )
        scope = [{"document_id": "second"}, {"document_id": "manual"}]
        arguments: dict[str, object] = {"scope": scope, "limit": 50}
        expected = [
            {"document_id": documentId, "section_path": f"Topic {i}"}
            for documentId in ("second", "manual") for i in (1, 2, 3)
        ]
        for i in range(3):
            page = await REGISTRY.dispatch("corpus.outline", ctx, arguments)
            assert page.error is None
            assert page.refs == expected[i * 2:i * 2 + 2]
            assert len(page.text) <= MAP_TOOL_CHAR_BUDGET
            assert page.text.count("概要" * 3500) == 2
            cursor = page.payload["details"]["nextCursor"]
            if i == 2:
                assert cursor is None
            else:
                assert cursor and cursor in page.text
                arguments["cursor"] = cursor

        await session.execute(update(Document).where(Document.document_id == "second").values(
            current_job_result_id="revision-manual",
        ))
        stale = await REGISTRY.dispatch("corpus.outline", ctx, arguments)
        assert stale.error and "restart" in stale.error
        assert not stale.refs
