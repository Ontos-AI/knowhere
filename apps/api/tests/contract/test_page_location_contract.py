"""Page-by-page rows are shown with the chapter and page they lie in."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient

from tests.support.contract_database import ContractDatabase

_OWNER = "local-dev-user"


def _title(path: str, start: int | None, end: int | None) -> dict[str, object]:
    return {
        "directory_title": {
            "path": path, "page_start": start, "page_end": end, "scope_id": None,
        }
    }


async def _publish_paged_document(namespace: str) -> str:
    """A document kept page by page, whose chapters hold pages 1 to 4 and not page 9."""
    from tests.contract.test_retrieval_classic_map_unit_contract import _publish_document

    published = await _publish_document(
        namespace=namespace,
        source_file_name="guide.pdf",
        chunks=[
            {
                "chunk_id": f"page-{page}", "type": "page", "content": f"zebra marker {page}",
                "path": f"guide.pdf/p{page}", "order": page,
                "metadata": {"page_nums": [page], "enrichment_state": "text"},
            }
            for page in (1, 3, 4, 9)
        ],
    )
    document_id = published["document_id"]
    revision = await ContractDatabase.fetch_one(
        "SELECT current_job_result_id AS id FROM documents WHERE document_id=:document",
        {"document": document_id},
    )
    assert revision is not None
    # Pages 3 and 4 also lie in subchapters, which share page 3.
    for order, (path, level, start, end) in enumerate(
        [
            ("1 Basics", 1, 1, 4),
            ("1 Basics / 1.1 Setup", 2, 2, 3),
            ("1 Basics / 1.2 Use", 2, 3, 4),
            ("2 Later", 1, None, None),
        ],
        start=100,
    ):
        await ContractDatabase.insert_document_section(
            section_id=f"sec_{uuid4().hex[:12]}",
            user_id=_OWNER,
            namespace=namespace,
            document_id=document_id,
            job_result_id=str(revision["id"]),
            section_path=path,
            section_title=path.split(" / ")[-1],
            section_level=level,
            section_metadata=_title(path, start, end),
            sort_order=order,
        )
    return document_id


async def test_page_rows_and_evidence_name_the_chapter_that_holds_the_page(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
) -> None:
    namespace = f"page-location-{uuid4().hex[:8]}"
    async with developer_api_client_factory() as client:
        document_id = await _publish_paged_document(namespace)

        async def invoke(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            response = await client.post(
                "/api/v2/retrieval/tools/invoke",
                headers={"X-Knowhere-Namespace": namespace},
                json={"tool": tool, "arguments": arguments},
            )
            assert response.status_code == 200
            assert response.json()["error"] is None
            return response.json()

        found = await invoke("corpus.grep", {"pattern": "zebra"})
        assert {
            row["section_path"]: (row["pages"], row["chapter"]) for row in found["payload"]["rows"]
        } == {
            "p1": ("1", "1 Basics"),
            "p3": ("3", "1 Basics / 1.1 Setup"),
            "p4": ("4", "1 Basics / 1.2 Use"),
            "p9": ("9", ""),
        }

        # The page's address still reads the page.
        read = await invoke(
            "corpus.read", {"refs": [{"document_id": document_id, "section_path": "p4"}]}
        )
        assert "\n1 Basics / 1.2 Use · page 4\nzebra marker 4" in read["text"]

        response = await client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": namespace, "query": "zebra marker", "top_k": 10, "use_agentic": False,
            },
        )
        assert response.status_code == 200
        titles = [
            part["text"].split("] ", 1)[1]
            for part in response.json()["evidence"]
            if part["type"] == "text" and part["text"].startswith("[E")
        ]
        assert titles == [
            "[§ guide.pdf / 1 Basics · page 1]",
            "[§ guide.pdf / 1 Basics / 1.1 Setup · page 3]",
            "[§ guide.pdf / 1 Basics / 1.2 Use · page 4]",
            "[§ guide.pdf / page 9]",
        ]


@pytest.mark.parametrize("additive", [False, True])
async def test_a_listed_chapter_is_read_and_searched_through_its_pages(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch,
    additive: bool,
) -> None:
    namespace = f"title-pages-{uuid4().hex[:8]}"
    async with developer_api_client_factory() as client:
        document_id = await _publish_paged_document(namespace)
        if additive:
            # Additive publication lists and reads a section by what is visible under it.
            # The client factory loads the application's modules again, so take the ones it uses.
            from shared.services.retrieval import corpus_storage

            monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
            assert corpus_storage.CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
        revision = await ContractDatabase.fetch_one(
            "SELECT current_job_result_id AS id FROM documents WHERE document_id=:document",
            {"document": document_id},
        )
        assert revision is not None
        # The chapter's own pages end at its first subsection; the last subchapter holds 3 to 4.
        for path, unit, start, end in [("1 Basics", "unit-own", 1, 1), ("1 Basics / 1.2 Use", "unit-use", 3, 4)]:
            await ContractDatabase.execute(
                "UPDATE document_sections SET section_metadata = jsonb_set("
                "section_metadata::jsonb, '{directory_title,scope_id}', to_jsonb(CAST(:unit AS text)))"
                " WHERE document_id=:document AND section_path=:path",
                {"unit": unit, "document": document_id, "path": path},
            )
            await ContractDatabase.execute(
                "INSERT INTO document_scope_enrichments (id, document_id, job_result_id, scope_id,"
                " scope_kind, page_start, page_end, state, attempts, updated_at) VALUES"
                " (:id, :document, :revision, :unit, 'page_range', :start, :end, 'coarse', 0, now())",
                {
                    "id": f"dse_{uuid4().hex[:12]}", "document": document_id,
                    "revision": revision["id"], "unit": unit, "start": start, "end": end,
                },
            )

        async def invoke(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            response = await client.post(
                "/api/v2/retrieval/tools/invoke",
                headers={"X-Knowhere-Namespace": namespace},
                json={"tool": tool, "arguments": arguments},
            )
            assert response.status_code == 200
            return response.json()

        def target(path: str) -> dict[str, str]:
            return {"document_id": document_id, "section_path": path}

        async def read(path: str, mode: str) -> dict[str, Any]:
            return await invoke("corpus.read", {"refs": [target(path)], "mode": mode})

        def pages_read(result: dict[str, Any]) -> list[str]:
            return [chunk["section_path"] for chunk in result["payload"]["chunks"]]

        listed = await invoke("corpus.outline", {"scope": [{"document_id": document_id}]})
        assert "1 Basics / 1.2 Use" in listed["text"]

        # A chapter alone is its own pages; with what lies below it, theirs too.
        assert pages_read(await read("1 Basics", "self")) == ["p1"]
        assert pages_read(await read("1 Basics", "descendants")) == ["p1", "p3", "p4"]

        # So it is while the chapter's own end page is not located, and it says so.
        for end in ("null", "4"):
            await ContractDatabase.execute(
                "UPDATE document_sections SET section_metadata = jsonb_set("
                "section_metadata::jsonb, '{directory_title,page_end}', CAST(:end AS jsonb))"
                " WHERE document_id=:document AND section_path='1 Basics'",
                {"end": end, "document": document_id},
            )
            if end == "null":
                unended = await read("1 Basics", "descendants")
                assert pages_read(unended) == ["p1", "p3", "p4"]
                assert "end page of 1 Basics is not located yet" in unended["text"]

        # A search inside the chapter looks at its pages and no others.
        found = await invoke(
            "corpus.grep", {"pattern": "zebra", "scope": [target("1 Basics / 1.2 Use")]}
        )
        assert found["error"] is None
        assert [row["section_path"] for row in found["payload"]["rows"]] == ["p3", "p4"]

        assets = await invoke("corpus.assets", {"scope": [target("1 Basics / 1.2 Use")]})
        assert assets["error"] is None
        assert "pages 3-4" in assets["text"]
        if not additive:
            recalled = await invoke(
                "corpus.recall", {"query": "zebra", "scope": [target("1 Basics / 1.2 Use")]}
            )
            assert recalled["error"] is None

        # A chapter without a page says so, read or searched.
        unlocated = await read("2 Later", "self")
        assert "pages are not located yet" in unlocated["error"]
        searched = await invoke("corpus.grep", {"pattern": "zebra", "scope": [target("2 Later")]})
        assert "pages are not located yet" in searched["error"]

        # A chapter with a first page and no end is its first page, and says its end is not located.
        await ContractDatabase.execute(
            "UPDATE document_sections SET section_metadata = jsonb_set("
            "section_metadata::jsonb, '{directory_title,page_start}', '9')"
            " WHERE document_id=:document AND section_path='2 Later'",
            {"document": document_id},
        )
        opened = await read("2 Later", "descendants")
        assert pages_read(opened) == ["p9"]
        assert "end page of 2 Later is not located yet" in opened["text"]
        searched = await invoke("corpus.grep", {"pattern": "zebra", "scope": [target("2 Later")]})
        assert [row["section_path"] for row in searched["payload"]["rows"]] == ["p9"]
        assert "end page of 2 Later is not located yet" in searched["text"]

        # Reading the chapter reads its pages, which is what starts its refinement.
        used = await read("1 Basics / 1.2 Use", "self")
        assert pages_read(used) == ["p3", "p4"]
        counted = await ContractDatabase.fetch_one(
            "SELECT count(*) AS pages FROM document_read_pages"
            " WHERE job_result_id=:revision AND page IN (3, 4)",
            {"revision": revision["id"]},
        )
        assert counted is not None and counted["pages"] == 2

        # A refined chapter is read from its own rows, not from page rows.
        await ContractDatabase.execute(
            "UPDATE document_scope_enrichments SET state='refined'"
            " WHERE job_result_id=:revision AND scope_id='unit-use'",
            {"revision": revision["id"]},
        )
        refined = await read("1 Basics / 1.2 Use", "self")
        assert "no body chunk found" in refined["error"]

        # A chapter whose first subsection starts on its own page is read as that subsection.
        for path, field, value in [
            ("1 Basics", "scope_id", "null"),
            ("1 Basics / 1.1 Setup", "page_start", "1"),
            ("1 Basics / 1.1 Setup", "scope_id", '"unit-own"'),
        ]:
            await ContractDatabase.execute(
                "UPDATE document_sections SET section_metadata = jsonb_set("
                "section_metadata::jsonb, CAST(:field AS text[]), CAST(:value AS jsonb))"
                " WHERE document_id=:document AND section_path=:path",
                {"field": ["directory_title", field], "value": value,
                 "document": document_id, "path": path},
            )
        assert pages_read(await read("1 Basics", "self")) == ["p1"]

        # So it is once that subsection is refined, from the rows refinement put under it.
        subsection = await ContractDatabase.fetch_one(
            "SELECT section_id AS id FROM document_sections"
            " WHERE document_id=:document AND section_path='1 Basics / 1.1 Setup'",
            {"document": document_id},
        )
        assert subsection is not None
        await ContractDatabase.execute(
            "UPDATE document_chunks SET section_id=:section"
            " WHERE document_id=:document AND chunk_id='page-1'",
            {"section": subsection["id"], "document": document_id},
        )
        await ContractDatabase.execute(
            "UPDATE document_scope_enrichments SET state='refined'"
            " WHERE job_result_id=:revision AND scope_id='unit-own'",
            {"revision": revision["id"]},
        )
        assert pages_read(await read("1 Basics", "self")) == ["1 Basics / 1.1 Setup"]


def test_a_chapter_without_an_end_page_is_planned_with_what_is_located_below_it() -> None:
    from shared.services.retrieval.agent_tools.title_pages import TitleAddress, _plan

    def record(start: int | None, end: int | None, unit: str | None) -> dict[str, object]:
        return {"page_start": start, "page_end": end, "scope_id": unit}

    records = [
        ("1", record(10, None, "own")),
        ("1 / 1.1", record(12, 20, "first")),
        ("1 / 1.2", record(None, None, None)),
        # The last subsection ends where the chapter does.
        ("1 / 1.3", record(33, None, None)),
    ]
    address = TitleAddress(document_id="document", job_result_id="revision", section_path="1")

    below = _plan(address, records, with_descendants=True)
    assert below.unit_ids == {"own", "first"} and below.pages == {33}
    assert below.note is not None

    alone = _plan(address, records, with_descendants=False)
    assert alone.unit_ids == {"own"} and alone.pages == set() and alone.note is None

    # The chapter's own first page is not located, while pages below it are.
    startless = [("1", record(None, None, None)), *records[1:]]
    below = _plan(address, startless, with_descendants=True)
    assert below.unit_ids == {"first"} and below.pages == {33}
    assert below.note is not None and below.unlocated is None
    assert _plan(address, startless, with_descendants=False).unlocated is not None
    nothing = [("1", record(None, None, None)), ("1 / 1.2", record(None, None, None))]
    assert _plan(address, nothing, with_descendants=True).unlocated is not None
