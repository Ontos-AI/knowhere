"""Compile a revision in short reads, retaining only its row inventory in memory."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from functools import partial
from tempfile import SpooledTemporaryFile
from uuid import uuid4

from loguru import logger
from sqlalchemy.orm import Session

from shared.core.config import settings
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.grepindex.bm25digest import Bm25Digest
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.bulk import MAXIMUM_RECORD_BYTES
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.version import GrepRowVersion
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.unit import LexicalUnit

_MAXIMUM_ROWS: int = 256
_Batch = dict[str, tuple[GrepSource, GrepRowVersion]]
_Rows = tuple[tuple[GrepSource, GrepRow], ...]
_Transaction = Callable[[], AbstractContextManager[Session]]


class GrepStaging:
    """Every record needs the whole contribution's digest before the first bulk write.

    Stage only the two positional fields, sharing a single buffer across attempts.
    The temporary file lives until the last write, including retries within the context.
    """

    def __init__(self, versions: dict[GrepSource, tuple[GrepRowVersion, ...]],
                 inputs: dict[GrepSource, tuple[LexicalUnit, ...]]) -> None:
        self._versions: dict[GrepSource, tuple[GrepRowVersion, ...]] = versions
        self._inputs: dict[GrepSource, tuple[LexicalUnit, ...]] = inputs
        self._buildIds: dict[GrepSource, str] = {source: str(uuid4()) for source in versions}
        self._records: dict[GrepSource, list[GrepRecord]] = {source: [] for source in versions}
        self._bufferBytes: int = settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES
        self._batchCount: int = 0

    @contextmanager
    def prepare(self, transaction: _Transaction) -> Iterator[tuple[GrepCandidate, ...]]:
        with SpooledTemporaryFile(max_size=self._bufferBytes) as stream:
            for batch in self._batches():
                self._stage(stream, self._load(transaction, batch))
            yield self._finish(stream.tell())

    @asynccontextmanager
    async def prepareAsync(
        self, database: AsyncLexicalDatabase, transaction: _Transaction,
    ) -> AsyncIterator[tuple[GrepCandidate, ...]]:
        with SpooledTemporaryFile(max_size=self._bufferBytes) as stream:
            for batch in self._batches():
                rows: _Rows = await database.run(partial(self._load, transaction, batch))
                await asyncio.to_thread(self._stage, stream, rows)
                del rows
            yield await asyncio.to_thread(self._finish, stream.tell())

    def _batches(self) -> Iterator[_Batch]:
        batch: _Batch = {}
        size: int = 0
        for source, versions in self._versions.items():
            for version in versions:
                # Even if case folding shrinks every four-byte code point to one
                # byte, this row alone cannot fit the largest native request.
                if version.textBytes > 4 * MAXIMUM_RECORD_BYTES:
                    raise LexicalIndexError("Grep record exceeds its byte limit", isSizeLimit=True)
                # SQL returns only the original text. An unusually large row
                # gets its own batch, subject to the native request limit.
                if batch and (len(batch) >= _MAXIMUM_ROWS or size + version.textBytes > self._bufferBytes):
                    yield batch
                    batch, size = {}, 0
                batch[version.rowId] = (source, version)
                size += version.textBytes
        if batch:
            yield batch

    @staticmethod
    def _load(transaction: _Transaction, batch: _Batch) -> _Rows:
        with transaction() as db:
            return GrepSource.readBatch(db, batch)

    def _stage(self, stream: SpooledTemporaryFile[bytes], rows: _Rows) -> None:
        for source, row in rows:
            record: GrepRecord = GrepCompiler.compileRecord(self._buildIds[source], row)
            self._records[source].append(record.stage(stream))
        self._batchCount += 1

    def _finish(self, stagedBytes: int) -> tuple[GrepCandidate, ...]:
        if self._batchCount > 1 or stagedBytes > self._bufferBytes:
            logger.info("Prepared grep input in {} batches, {} positional bytes, spilled={}",
                        self._batchCount, stagedBytes, stagedBytes > self._bufferBytes)
        return tuple(self._candidate(source) for source in self._versions)

    def _candidate(self, source: GrepSource) -> GrepCandidate:
        build: GrepBuild = GrepCompiler.finishBuild(
            scope=source.scope, documentId=source.documentId, revisionId=source.revisionId,
            buildId=self._buildIds[source], records=self._records[source],
        )
        units: tuple[LexicalUnit, ...] = self._inputs[source]
        return GrepCandidate(source, self._versions[source], build, Bm25Digest.hashUnits(units), len(units))
