"""End-to-end tests on an isolated OpenSearch node with one immutable PIT."""

from collections.abc import AsyncIterator
from dataclasses import replace
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.asyncwriter import AsyncGrepWriter
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.bulk import GrepBulk
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection
from shared.services.retrieval.lexical.scope import LexicalScope

_SCOPE: LexicalScope = LexicalScope(ownerId="adapter-reader", namespace="tests")
_LONG: str = "A" * 270


def _compile(document: str, build: str, *texts: str) -> GrepBuild:
    return GrepCompiler.compileBuild(
        scope=_SCOPE, documentId=document, revisionId="revision", buildId=build,
        rows=(
            GrepRow(f"{build}-{i}", "same", "fees" if not i else "tax", 0,
                    "page" if not i else "text", text, text.lower())
            for i, text in enumerate(texts)
        ),
    )


@pytest_asyncio.fixture
async def pair() -> AsyncIterator[tuple[AsyncGrepWriter, GrepReader]]:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    if not endpoint:
        pytest.skip("Set KNOWHERE_TEST_OPENSEARCH_URL to an isolated test node")
    native: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(
        endpoint=endpoint, scope=_SCOPE, indexPrefix=f"testadapter-{uuid4().hex[:12]}")
    try:
        await native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
        identity: str = await native.getIndexUuid()
        yield AsyncGrepWriter(native, indexUuid=identity), GrepReader(
            native, scope=_SCOPE, indexUuid=identity, pageSize=1)
    finally:
        await native._request("DELETE", f"/{native.indexName}?ignore_unavailable=true")
        await AsyncOpenSearchRuntime.closeCurrent()


@pytest.mark.asyncio
async def test_complete_lists_and_ordered_paginated_hits(pair: tuple[AsyncGrepWriter, GrepReader]) -> None:
    writer, reader = pair
    first: GrepBuild = _compile("a", "first", f"cart 中 文 {_LONG}", "mixed %_\tx", "İtem")
    second: GrepBuild = _compile("a", "second", "cart", "fees")
    other: GrepBuild = _compile("b", "third", "mixed", "cart")
    hidden: GrepBuild = _compile("c", "writing", "cart")
    for build in (first, second, other, hidden):
        await writer.writeBuild(build)
    selections: tuple[GrepSelection, ...] = (other.selection, second.selection, first.selection)
    async with reader.openSnapshot(selections) as snapshot:
        terms: tuple[str, ...] = ("cart", "CART", "art", "中-文", _LONG, _LONG[:255], _LONG[255:], "!!", "cart fees", "tem")
        result: dict[str, set[str]] = await snapshot.findDocuments(terms, wholeWord=True)
        assert result == {
            "cart": {"a", "b"}, "CART": {"a", "b"}, "art": set(), "中-文": {"a"},
            _LONG: {"a"}, _LONG[:255]: set(), _LONG[255:]: set(), "!!": set(),
            "cart fees": set(), "tem": {"a"},
        }
        # Force several term windows, with a term in each window matching the first row.
        literals: tuple[str, ...] = ("art", "ArT", "%_\t", "tem", *map(str, range(70)), "中 文")
        hits: list[GrepHit] = [hit async for hit in snapshot.findMatches(literals, wholeWord=False)]
        assert [(hit.rowId, hit.terms) for hit in hits] == [
            ("first-0", ("art", "ArT", "中 文")), ("first-1", ("%_\t",)),
            ("second-0", ("art", "ArT")), ("third-1", ("art", "ArT")),
        ]
        assert [hit.rowId async for hit in snapshot.findExceptions()] == ["first-2"]
        assert snapshot.pages > len(hits)
        assert await snapshot.findDocuments(("art", "%_\t", "tem"), wholeWord=False) == {
            "art": {"a", "b"}, "%_\t": {"a"}, "tem": set(),
        }
        assert await writer.deleteBuild("first")
        assert await snapshot.findDocuments((_LONG,), wholeWord=True) == {_LONG: {"a"}}
    with pytest.raises(LexicalIndexError):
        async with reader.openSnapshot(selections):
            pytest.fail("A missing build cannot be interpreted as zero matches")


@pytest.mark.asyncio
async def test_scope_is_applied_before_either_output(pair: tuple[AsyncGrepWriter, GrepReader]) -> None:
    writer, reader = pair
    first: GrepBuild = _compile("a", "first", "hit", "İtem")
    second: GrepBuild = _compile("b", "second", "hit", "miss")
    for build in (first, second):
        await writer.writeBuild(build)
    selections: tuple[GrepSelection, ...] = (
        replace(first.selection, sectionIds=("fees", "fees")),
        replace(second.selection, sectionIds=("tax",)),
    )
    async with reader.openSnapshot(selections, chunkTypes=("page",)) as snapshot:
        assert await snapshot.findDocuments(("hit", "miss"), wholeWord=True) == {"hit": {"a"}, "miss": set()}
        assert [hit.rowId async for hit in snapshot.findMatches(("hit",), wholeWord=False)] == ["first-0"]
        assert [hit async for hit in snapshot.findExceptions()] == []
    async with reader.openSnapshot((replace(first.selection, sectionIds=()),)) as snapshot:
        assert await snapshot.findDocuments(("hit",), wholeWord=False) == {"hit": set()}
    with pytest.raises(LexicalIndexError):
        async with reader.openSnapshot((replace(first.selection, sourceHash="stale"),)):
            pytest.fail("Missing source binding")


@pytest.mark.asyncio
async def test_large_section_subtree_is_merged_in_source_order(pair: tuple[AsyncGrepWriter, GrepReader]) -> None:
    writer, reader = pair
    build: GrepBuild = _compile("doc", "first", "hit", "hit")
    await writer.writeBuild(build)
    sections: tuple[str, ...] = ("tax", *map(str, range(4096)), "fees", "tax")
    async with reader.openSnapshot((replace(build.selection, sectionIds=sections),)) as snapshot:
        assert await snapshot.findDocuments(("hit",), wholeWord=True) == {"hit": {"doc"}}
        assert [hit.rowId async for hit in snapshot.findMatches(("hit",), wholeWord=True)] == [
            "first-0", "first-1",
        ]


@pytest.mark.asyncio
async def test_exact_document_groups_above_native_bucket_limit(pair: tuple[AsyncGrepWriter, GrepReader]) -> None:
    """Seed many independent bindings in a few fixture batches to exercise a wide read."""
    writer, reader = pair
    native: AsyncOpenSearchLexicalIndex = writer._native
    bulk: GrepBulk = GrepBulk(native.indexName, await native.getIndexUuid(), 4 * 1024 * 1024)
    terms: tuple[str, ...] = tuple(f"term{i}" for i in range(12))
    selections: list[GrepSelection] = []
    for start in range(0, 5673, 1000):
        lines: list[str] = []
        for i in range(start, min(start + 1000, 5673)):
            build: GrepBuild = _compile(f"doc{i}", f"build{i}", " ".join(terms))
            selections.append(build.selection)
            lines.extend(batch.textBody for batch in bulk.createRequests(build))
        response: object = await native._request(
            "POST", f"/{native.indexName}/_bulk?refresh=false", textBody="".join(lines),
        )
        assert isinstance(response, dict) and response["errors"] is False
    await native._request("POST", f"/{native.indexName}/_refresh")
    async with reader.openSnapshot(tuple(selections)) as snapshot:
        groups: dict[str, set[str]] = await snapshot.findDocuments(terms, wholeWord=True)
        assert set(groups) == set(terms)
        assert sum(map(len, groups.values())) == 68076
        assert all(documents == {entry.documentId for entry in selections} for documents in groups.values())
