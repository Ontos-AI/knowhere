"""Real search visibility and interrupted publication at the adapter boundary."""

from collections.abc import Iterator
import os
from uuid import uuid4

import pytest

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.asyncwriter import AsyncGrepWriter
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build, verifyBm25BuildAsync
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.unit import LexicalUnit

_PREFIX: str = "testadapter"


@pytest.fixture
def native() -> Iterator[OpenSearchLexicalIndex]:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    if not endpoint:
        pytest.skip("Set KNOWHERE_TEST_OPENSEARCH_URL to an isolated test node")
    scope: LexicalScope = LexicalScope(ownerId="integration", namespace=uuid4().hex)
    index: OpenSearchLexicalIndex = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=_PREFIX)
    try:
        yield index
    finally:
        index._request("DELETE", f"/{index.indexName}?ignore_unavailable=true")
        index.close()


def _makeBuild(*rows: GrepRow) -> GrepBuild:
    return GrepCompiler.compileBuild(scope=LexicalScope(ownerId="test", namespace="test"),
                                     documentId="document", revisionId="revision",
                                     buildId="build", rows=rows)


def _makeRow(rowId: str) -> GrepRow:
    return GrepRow(rowId, "chunk", None, 1, "text", "Mixed 文", "mixed 文")


def test_bulk_verification_checks_exact_membership_digest_and_zero_rows(native: OpenSearchLexicalIndex) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    writer: GrepWriter = GrepWriter(native, indexUuid=native.getIndexUuid(), maximumBulkBytes=1100)
    writer.writeBuild(_makeBuild())
    build: GrepBuild = _makeBuild(_makeRow("row1"), _makeRow("row2"))
    checks: list[bool] = []
    writer.writeBuild(build, beforeBatch=lambda: checks.append(True))
    assert len(checks) >= 2
    writer.writeBuild(build)
    with pytest.raises(LexicalIndexError):
        writer.verifyBuild(_makeBuild())
    with pytest.raises(LexicalIndexError):
        writer.verifyBuild(_makeBuild(_makeRow("row1"), _makeRow("row3")))
    changed: dict[str, object] = build.getSource(build.records[0])
    changed["sortOrder"] = 123
    native._request("PUT", f"/{native.indexName}/_doc/{build.records[0].identity}?refresh=true", payload=changed)
    with pytest.raises(LexicalIndexError):
        writer.verifyBuild(build)
    with pytest.raises(LexicalIndexError):
        GrepWriter(native, indexUuid="stale").deleteBuild("build")
    assert native.countBuild("build") == 2
    assert writer.deleteBuild("build")
    writer.verifyBuild(_makeBuild())


@pytest.mark.asyncio
async def test_both_runtimes_reject_corrupted_bm25_content(native: OpenSearchLexicalIndex) -> None:
    native.createIndex()
    unit: LexicalUnit = LexicalUnit(documentId="doc", revisionId="revision", unitId="unit",
                                    sectionId="section", contentTokens="hello")
    native.writeBuild(buildId="build", units=(unit,))
    verifyBm25Build(native, buildId="build", units=(unit,))
    stale: LexicalUnit = unit.model_copy(update={"contentTokens": "goodbye"})
    with pytest.raises(LexicalIndexError):
        verifyBm25Build(native, buildId="build", units=(stale,))
    asynchronous: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(
        endpoint=native._endpoint, scope=LexicalScope(ownerId="test", namespace="test"), indexPrefix=_PREFIX)
    asynchronous.indexName = native.indexName
    try:
        await verifyBm25BuildAsync(asynchronous, buildId="build", units=(unit,))
        with pytest.raises(LexicalIndexError):
            await verifyBm25BuildAsync(asynchronous, buildId="build", units=(stale,))
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()


@pytest.mark.asyncio
async def test_async_grep_uses_identical_verification_and_cleanup(native: OpenSearchLexicalIndex) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    asynchronous: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(
        endpoint=native._endpoint, scope=LexicalScope(ownerId="test", namespace="test"), indexPrefix=_PREFIX)
    asynchronous.indexName = native.indexName
    try:
        writer: AsyncGrepWriter = AsyncGrepWriter(asynchronous, indexUuid=native.getIndexUuid())
        build: GrepBuild = _makeBuild(_makeRow("1"))
        await writer.writeBuild(build)
        GrepWriter(native, indexUuid=native.getIndexUuid()).verifyBuild(build)
        assert await writer.deleteBuild("build")
        with pytest.raises(LexicalIndexError):
            await writer.verifyBuild(build)
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()
