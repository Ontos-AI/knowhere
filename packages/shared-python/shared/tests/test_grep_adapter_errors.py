"""Native acknowledgments and PIT failure semantics without a test cluster."""

import asyncio
import json

import httpx
import pytest

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope

_SCOPE: LexicalScope = LexicalScope(ownerId="test", namespace="test")
_ENDPOINT: str = "http://127.0.0.1:19211"
_SHARDS: dict[str, int] = {"total": 1, "successful": 1, "failed": 0}
_BUILD: GrepBuild = GrepCompiler.compileBuild(
    scope=_SCOPE, documentId="document", revisionId="revision", buildId="build",
    rows=(GrepRow("row", "chunk", "section", 1, "text", "Hit", "hit"),),
)


@pytest.mark.parametrize("failure", ["wrong_id", "item", "refresh", "timeout"])
def test_failed_bulk_or_refresh_never_verifies(failure: str) -> None:
    native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(endpoint=_ENDPOINT, scope=_SCOPE)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("_settings"):
            return httpx.Response(200, json={native.indexName: {"settings": {"index.uuid": "expected"}}})
        if request.url.path.endswith("_refresh"):
            return httpx.Response(200, json={"_shards": {**_SHARDS, "failed": 1}})
        assert request.url.path.endswith("_bulk")
        if failure == "timeout":
            raise httpx.ReadTimeout("Connection lost")
        item: dict[str, object] = {
            "_id": "wrong" if failure == "wrong_id" else _BUILD.records[0].identity,
            "_index": native.indexName, "_shards": _SHARDS, "result": "created",
            "status": 429 if failure == "item" else 201,
        }
        return httpx.Response(200, json={"errors": False, "items": [{"index": item}]})

    with httpx.Client(base_url=_ENDPOINT, transport=httpx.MockTransport(respond)) as client:
        native._client = client
        with pytest.raises(LexicalIndexError) as err:
            GrepWriter(native, indexUuid="expected").writeBuild(_BUILD)
        if failure == "timeout":
            assert err.value.hasUnknownOutcome


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "open_partial", "coverage", "shards", "timed_out", "inexact", "truncated", "error",
    "missing_term", "missing_rows", "expired", "cancelled",
])
async def test_no_partial_results_and_always_closes_snapshot(failure: str) -> None:
    native: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(endpoint=_ENDPOINT, scope=_SCOPE)
    closed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            closed.extend(json.loads(request.content)["pit_id"])
            return httpx.Response(200, json={"pits": [{"successful": True, "pit_id": "pit"}]})
        if request.url.path.endswith("point_in_time"):
            return httpx.Response(200, json={
                "pit_id": "pit", "_shards": {**_SHARDS, "successful": int(failure != "open_partial")},
            })
        if request.url.path.endswith("_settings"):
            return httpx.Response(200, json={native.indexName: {"settings": {"index.uuid": "expected"}}})
        payload: dict[str, object] = json.loads(request.content)
        coverage: bool = "builds" in payload.get("aggs", {})
        binding: str = _BUILD.selection.getBinding(_SCOPE.fingerprint)
        buckets: dict[str, object] = {
            "doc_count_error_upper_bound": int(not coverage and failure == "error"),
            "sum_other_doc_count": int(not coverage and failure == "truncated"),
            "buckets": [] if failure == "coverage" else [{"key": binding, "doc_count": 1}],
        }
        if not coverage and failure == "expired":
            return httpx.Response(404, json={})
        if not coverage and failure == "cancelled":
            raise asyncio.CancelledError()
        mentions: dict[str, object] = {} if failure == "missing_term" else {"0": {"builds": buckets, "doc_count": 1}}
        return httpx.Response(200, json={
            "_shards": {**_SHARDS, "failed": int(not coverage and failure == "shards")},
            "timed_out": not coverage and failure == "timed_out",
            "hits": {"hits": [], "total": {
                "relation": "gte" if not coverage and failure == "inexact" else "eq", "value": 1,
            }},
            "aggregations": {"builds": buckets} if coverage else {"mentions": {"buckets": mentions}},
        })

    try:
        async with httpx.AsyncClient(base_url=_ENDPOINT, transport=httpx.MockTransport(respond)) as client:
            native._client = client
            reader: GrepReader = GrepReader(native, scope=_SCOPE, indexUuid="expected")
            with pytest.raises(asyncio.CancelledError if failure == "cancelled" else LexicalIndexError):
                async with reader.openSnapshot((_BUILD.selection,)) as snapshot:
                    if failure == "missing_rows":
                        await anext(snapshot.findMatches(("hit",), wholeWord=True))
                    else:
                        await snapshot.findDocuments(("hit",), wholeWord=True)
            assert closed == ["pit"]
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()


@pytest.mark.asyncio
async def test_cancelled_opening_releases_the_returned_point_before_giving_up_its_handle() -> None:
    opening: asyncio.Event = asyncio.Event()
    resume: asyncio.Event = asyncio.Event()
    closed: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            closed.extend(json.loads(request.content)["pit_id"])
            return httpx.Response(200, json={"pits": [{"successful": True, "pit_id": "opening"}]})
        opening.set()
        await resume.wait()
        return httpx.Response(200, json={"pit_id": "opening", "_shards": _SHARDS})

    async def read(reader: GrepReader) -> None:
        async with reader.openSnapshot((_BUILD.selection,)):
            pytest.fail("Cancelled request entered the reader")

    native: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(endpoint=_ENDPOINT, scope=_SCOPE)
    try:
        async with httpx.AsyncClient(base_url=_ENDPOINT, transport=httpx.MockTransport(respond)) as client:
            native._client = client
            task: asyncio.Task[None] = asyncio.create_task(read(GrepReader(native, scope=_SCOPE, indexUuid="test")))
            await asyncio.wait_for(opening.wait(), timeout=5)
            task.cancel()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed == ["opening"]
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()
