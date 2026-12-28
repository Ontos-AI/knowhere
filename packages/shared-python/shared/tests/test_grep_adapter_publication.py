"""Real search visibility and interrupted publication at the adapter boundary."""

from collections.abc import Iterator
from dataclasses import replace
import json
import os
from tempfile import SpooledTemporaryFile
from threading import get_ident
from typing import cast
from uuid import uuid4

import httpx
import pytest

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.asyncwriter import AsyncGrepWriter
from shared.services.retrieval.lexical.grepindex.backup import GrepBackup
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build, verifyBm25BuildAsync
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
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
    return GrepRow(rowId, "chunk", None, 1, "text", "Mixed 文")


def _freeze(build: GrepBuild) -> dict[str, object]:
    return {
        "index_name": "original-index", "namespace_index_id": build.scope,
        "document_id": build.documentId, "revision_id": build.revisionId,
        "build_id": build.buildId, "source_build_id": "baseline",
        "source_hash": build.sourceHash, "expected_count": len(build.records), "publication_number": 1,
    }


def _verifyRestore(native: OpenSearchLexicalIndex, build: GrepBuild) -> None:
    configuration = native._request("GET", GrepIdentity.getAnalysisPath(native.indexName))
    assert GrepIdentity.getVerifiedUuid(native.indexName, configuration) == native.getIndexUuid()
    GrepBackup.verify(native.indexName, _freeze(build), lambda payload: native._request(
        "POST", f"/{native.indexName}/_search?allow_partial_search_results=false", payload=payload,
    ))


@pytest.mark.parametrize("missing", [
    "words", "characters", "characters.trigrams", "words.count", "characters.count",
    "characters.trigramCount", "chunkType",
])
def test_verification_requires_native_evidence_even_with_intact_source(missing: str) -> None:
    build: GrepBuild = _makeBuild(_makeRow("row"))
    record: GrepRecord = build.records[0]
    check: BuildVerification = BuildVerification.forGrep("test", build)
    page = next(check.getPages())
    fields: dict[str, list[str | int]] = {
        "rowId": ["row"], "chunkId": ["chunk"], "chunkType": ["text"], "sortOrder": [1],
        "textBytes": [9], "digest": [record.digest], "words.count": [2], "characters.count": [7],
        "characters.trigramCount": [5], "words": [record.words], "characters": [record.characters],
    }
    labels: list[str] = ["words", "characters", "characters.trigrams"]
    hit: dict[str, object] = {
        "_index": "test", "_id": record.identity, "_source": build.getSource(record), "sort": ["row"],
        "matched_queries": labels, "fields": fields,
    }
    body: dict[str, object] = {
        "timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
        "hits": {"total": {"value": 1, "relation": "eq"}, "hits": [hit]},
    }
    check.checkPage(page, body)
    GrepBackup.verify("test", _freeze(build), lambda request: body)
    if missing in labels:
        labels.remove(missing)
    else:
        del fields[missing]
    with pytest.raises(LexicalIndexError):
        check.checkPage(page, body)
    with pytest.raises(LexicalIndexError):
        GrepBackup.verify("test", _freeze(build), lambda request: body)


@pytest.mark.parametrize("change", ["field", "tokenizer", "search"])
@pytest.mark.parametrize("restoring", [False, True])
def test_reject_analyzer_drift_with_intact_projection_and_counts(
    native: OpenSearchLexicalIndex, change: str, restoring: bool,
) -> None:
    payload = GrepMapping.buildIndexPayload()
    mappings = cast(dict[str, object], payload["mappings"])
    properties = cast(dict[str, dict[str, object]], mappings["properties"])
    fields = cast(dict[str, dict[str, object]], properties["characters"]["fields"])
    if change == "tokenizer":
        settings = cast(dict[str, object], payload["settings"])
        analysis = cast(dict[str, dict[str, dict[str, object]]], settings["analysis"])
        # Preserve the count field's tokenizer while changing the named search analyzer.
        analysis["analyzer"]["count_only"] = dict(analysis["analyzer"]["trigram"])
        analysis["analyzer"]["trigram"]["tokenizer"] = "whitespace"
        fields["trigramCount"]["analyzer"] = "count_only"
    elif change == "search":
        fields["trigrams"]["search_analyzer"] = "whitespace"
    else:
        fields["trigrams"]["analyzer"] = "whitespace"
    native._request("PUT", f"/{native.indexName}", payload=payload)
    build = _makeBuild(replace(_makeRow("row"), text="cart"))
    record = build.records[0]
    native._request("PUT", f"/{native.indexName}/_doc/{record.identity}?refresh=true",
                    payload=dict(build.getSource(record), words=record.words, characters=record.characters))
    phrase = "cart" if change == "search" else "art"
    response = native._request("POST", f"/{native.indexName}/_count", payload={
        "query": {"match_phrase": {"characters.trigrams": phrase}},
    })
    assert isinstance(response, dict) and response["count"] == 0
    with pytest.raises(LexicalIndexError, match="analy"):
        if restoring:
            _verifyRestore(native, build)
        else:
            GrepWriter(native, indexUuid=native.getIndexUuid()).verifyBuild(build)


@pytest.mark.parametrize("projection", ["words", "characters"])
@pytest.mark.parametrize("restoring", [False, True])
def test_reject_same_length_projection_substitution(
    native: OpenSearchLexicalIndex, projection: str, restoring: bool,
) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    writer = GrepWriter(native, indexUuid=native.getIndexUuid())
    build = _makeBuild(_makeRow("row"))
    writer.writeBuild(build)
    record = build.records[0]
    changed: dict[str, object] = dict(build.getSource(record), words=record.words, characters=record.characters)
    # Keep every metadata value, byte length, word count and n-gram count intact.
    changed[projection] = "fixed 文"
    native._request("PUT", f"/{native.indexName}/_doc/{record.identity}?refresh=true", payload=changed)
    with pytest.raises(LexicalIndexError):
        if restoring:
            _verifyRestore(native, build)
        else:
            writer.verifyBuild(build)


@pytest.mark.parametrize("change", [
    {"words": None, "characters": None},
    {"words": None}, {"characters": None},
    {"words": ""}, {"characters": ""},
    {"words": "mixed"}, {"characters": "mixed "},
    {"chunkType": "image"}, {"sectionId": "other"}, {"sortOrder": 123},
])
def test_activation_and_restore_reject_drift_with_unchanged_digest(
    native: OpenSearchLexicalIndex, change: dict[str, object],
) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    writer: GrepWriter = GrepWriter(native, indexUuid=native.getIndexUuid())
    build: GrepBuild = _makeBuild(_makeRow("row"))
    writer.writeBuild(build)
    _verifyRestore(native, build)
    record: GrepRecord = build.records[0]
    changed: dict[str, object] = dict(build.getSource(record), words=record.words, characters=record.characters)
    for key, value in change.items():
        if value is None:
            del changed[key]
        else:
            changed[key] = value
    native._request("PUT", f"/{native.indexName}/_doc/{record.identity}?refresh=true", payload=changed)
    with pytest.raises(LexicalIndexError):
        writer.verifyBuild(build)
    with pytest.raises(LexicalIndexError):
        _verifyRestore(native, build)


def test_verification_bounds_projection_bytes_without_losing_rows(
    native: OpenSearchLexicalIndex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    writer = GrepWriter(native, indexUuid=native.getIndexUuid(), maximumBulkBytes=4096)
    build = _makeBuild(*(replace(_makeRow(str(i)), text="cart " * length)
                         for i, length in enumerate((256, 256, 512, 8, 16))))
    sizes: list[int] = []

    def observe(request: httpx.Request) -> None:
        if request.url.path.endswith("/_search"):
            payload = json.loads(request.content)
            if "stored_fields" in payload:
                sizes.append(payload["size"])

    native._client.event_hooks["request"].append(observe)
    writer.writeBuild(build)
    assert sizes == [1, 1, 1, 2]
    sizes.clear()
    monkeypatch.setattr(GrepBackup, "PAGE_BYTES", 4096)
    _verifyRestore(native, build)
    assert sizes == [1, 1, 1, 2]


def test_verification_handles_empty_streams_across_pages(native: OpenSearchLexicalIndex) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    writer: GrepWriter = GrepWriter(native, indexUuid=native.getIndexUuid())
    _verifyRestore(native, _makeBuild())
    build: GrepBuild = _makeBuild(
        *(_makeRow(str(i)) for i in range(256)),
        GrepRow("empty", "chunk", None, 2, "text", ""),
        GrepRow("one", "chunk", None, 3, "text", "a"),
        GrepRow("pair", "chunk", None, 4, "text", "🐟中"),
        GrepRow("folded", "chunk", None, 5, "text", "ßa"),
        GrepRow("punctuation", "chunk", "section", 3, "page", "…\t!?𐌀 "),
    )
    assert build.records[-1].words == "" and build.records[-1].characters
    writer.writeBuild(build)
    _verifyRestore(native, build)
    record: GrepRecord = build.records[-1]
    changed: dict[str, object] = dict(build.getSource(record), words="unexpected", characters=record.characters)
    native._request("PUT", f"/{native.indexName}/_doc/{record.identity}?refresh=true", payload=changed)
    with pytest.raises(LexicalIndexError):
        writer.verifyBuild(build)
    with pytest.raises(LexicalIndexError):
        _verifyRestore(native, build)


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
async def test_async_grep_uses_identical_verification_and_cleanup(
    native: OpenSearchLexicalIndex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    native._request("PUT", f"/{native.indexName}", payload=GrepMapping.buildIndexPayload())
    asynchronous: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(
        endpoint=native._endpoint, scope=LexicalScope(ownerId="test", namespace="test"), indexPrefix=_PREFIX)
    asynchronous.indexName = native.indexName
    try:
        writer: AsyncGrepWriter = AsyncGrepWriter(asynchronous, indexUuid=native.getIndexUuid())
        build: GrepBuild = _makeBuild(_makeRow("1"))
        await writer.writeBuild(build)
        loopThread: int = get_ident()
        with SpooledTemporaryFile(max_size=1) as stream, monkeypatch.context() as proof:
            staged = build.records[0].stage(stream)
            originalRead = stream.read

            def read(size: int = -1) -> bytes:
                assert get_ident() != loopThread
                return originalRead(size)

            originalJson = httpx.Response.json

            def decode(response: httpx.Response) -> object:
                if response.request.url.path.endswith("/_search"):
                    assert get_ident() != loopThread
                return originalJson(response)

            proof.setattr(httpx.Response, "json", decode)
            proof.setattr(stream, "read", read)
            await writer.verifyBuild(replace(build, records=(staged,)))
        GrepWriter(native, indexUuid=native.getIndexUuid()).verifyBuild(build)
        record: GrepRecord = build.records[0]
        native._request("PUT", f"/{native.indexName}/_doc/{record.identity}?refresh=true", payload=build.getSource(record))
        with pytest.raises(LexicalIndexError):
            await writer.verifyBuild(build)
        assert await writer.deleteBuild("build")
        with pytest.raises(LexicalIndexError):
            await writer.verifyBuild(build)
    finally:
        await AsyncOpenSearchRuntime.closeCurrent()
