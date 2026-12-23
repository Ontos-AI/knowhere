"""Requests to locate the pages of a directory's chapters."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import uuid4

import pytest
from httpx import AsyncClient

from tests.support.contract_database import ContractDatabase

_OWNER = "local-dev-user"
_NAMESPACE = "directory-locate-contract"


class _Seeded:
    def __init__(self, suffix: str) -> None:
        self.document_id: str = f"doc_{suffix}"
        self.job_id: str = f"job_{suffix}"
        self.revision_id: str = f"rev_{suffix}"
        self.located_id: str = f"sec_located_{suffix}"
        self.waiting_id: str = f"sec_waiting_{suffix}"
        self.page_id: str = f"sec_page_{suffix}"

    @property
    def url(self) -> str:
        return f"/api/v2/documents/{self.document_id}/structure/locate"


async def _seed(*, structure: str, waiting: bool = True) -> _Seeded:
    """A revision whose tree has one located chapter, one waiting when asked, and a page section."""
    seeded = _Seeded(uuid4().hex[:10])
    await ContractDatabase.insert_document(
        document_id=seeded.document_id, user_id=_OWNER, namespace=_NAMESPACE
    )
    await ContractDatabase.insert_job(job_id=seeded.job_id, user_id=_OWNER, status="done")
    await ContractDatabase.insert_job_result(
        job_result_id=seeded.revision_id,
        job_id=seeded.job_id,
        document_id=seeded.document_id,
        document_metadata={"progressive": {"stages": {"structure": {"status": structure}}}},
    )
    await ContractDatabase.execute(
        "UPDATE documents SET current_job_result_id=:revision WHERE document_id=:document",
        {"revision": seeded.revision_id, "document": seeded.document_id},
    )
    sections: list[tuple[str, str, dict[str, object]]] = [
        (
            seeded.located_id,
            "Located",
            {"directory_title": {"path": "doc.pdf/Located", "page_start": 1, "page_end": 4,
                                 "scope_id": "p1-4"}},
        ),
        (seeded.page_id, "p9", {}),
    ]
    if waiting:
        sections.append((
            seeded.waiting_id,
            "Waiting",
            {"directory_title": {"path": "doc.pdf/Waiting", "page_start": None,
                                 "page_end": None, "scope_id": None}},
        ))
    for order, (section_id, title, metadata) in enumerate(sections):
        await ContractDatabase.insert_document_section(
            section_id=section_id,
            user_id=_OWNER,
            namespace=_NAMESPACE,
            document_id=seeded.document_id,
            job_result_id=seeded.revision_id,
            section_path=title,
            section_title=title,
            section_level=1,
            section_metadata=metadata,
            sort_order=order,
        )
    return seeded


def _record_sent_tasks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[object]]]:
    """Replace the task sender once the application is loaded."""
    from shared.core import celery_app as celery_app_mod

    sent: list[tuple[str, list[object]]] = []

    class _FakeCelery:
        def send_task(self, name: str, args: list[object] | None = None, **kwargs: object) -> None:
            del kwargs
            sent.append((name, list(args or [])))

    monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: _FakeCelery())
    return sent


async def _claim(revision_id: str) -> object:
    row = await ContractDatabase.fetch_one(
        "SELECT document_metadata->'directory_locate_claim' AS claim FROM job_results WHERE id=:id",
        {"id": revision_id},
    )
    assert row is not None
    return row["claim"]


@pytest.mark.asyncio
async def test_locate_request_claims_the_revision_and_sends_one_task(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as client:
        sent_tasks = _record_sent_tasks(monkeypatch)
        seeded = await _seed(structure="complete")
        assert (await client.get(seeded.url)).json()["status"] == "idle"

        response = await client.post(seeded.url, json={"section_ids": [seeded.waiting_id]})

        assert response.status_code == 202
        assert response.json() == {
            "document_id": seeded.document_id,
            "job_result_id": seeded.revision_id,
            "status": "running",
        }
        claim = await _claim(seeded.revision_id)
        assert isinstance(claim, dict)
        assert sent_tasks == [(
            "app.core.tasks.enrichment_tasks.locate_page_memory_directory",
            [seeded.revision_id, [seeded.waiting_id], claim["generation"]],
        )]
        # The request holds the locate before the task starts.
        assert (await client.get(seeded.url)).json()["status"] == "running"
        assert (await client.post(seeded.url, json={})).status_code == 409
        assert len(sent_tasks) == 1


@pytest.mark.asyncio
async def test_locate_request_without_ids_asks_for_every_waiting_chapter(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as client:
        sent_tasks = _record_sent_tasks(monkeypatch)
        seeded = await _seed(structure="complete")
        assert (await client.post(seeded.url, json={})).status_code == 202
        assert sent_tasks[0][1][:2] == [seeded.revision_id, None]

        located = await _seed(structure="complete", waiting=False)
        assert (await client.post(located.url, json={})).status_code == 409
        assert await _claim(located.revision_id) is None
        assert len(sent_tasks) == 1


@pytest.mark.asyncio
async def test_locate_request_is_refused_without_a_tree_or_for_other_sections(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as client:
        sent_tasks = _record_sent_tasks(monkeypatch)
        pending = await _seed(structure="running")
        assert (await client.post(pending.url, json={})).status_code == 409

        seeded = await _seed(structure="complete")
        # A page section is not a chapter of the tree.
        response = await client.post(seeded.url, json={"section_ids": [seeded.page_id]})
        assert response.status_code == 400
        assert (await client.post(seeded.url, json={"section_ids": []})).status_code == 400
        assert await _claim(seeded.revision_id) is None

        unknown = f"/api/v2/documents/doc_{uuid4().hex[:10]}/structure/locate"
        assert (await client.post(unknown, json={})).status_code == 404
        assert (await client.get(unknown)).status_code == 404
        assert sent_tasks == []


@pytest.mark.asyncio
async def test_locate_request_releases_its_claim_when_the_task_cannot_be_sent(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core import celery_app as celery_app_mod

    class _DownCelery:
        def send_task(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("broker down")

    async with developer_api_client_factory() as client:
        monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: _DownCelery())
        seeded = await _seed(structure="complete")
        # The test transport raises what the application could not handle.
        with pytest.raises(Exception, match="broker down"):
            await client.post(seeded.url, json={})
        assert await _claim(seeded.revision_id) is None
        assert (await client.get(seeded.url)).json()["status"] == "idle"
