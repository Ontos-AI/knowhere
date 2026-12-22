"""``corpus.grep`` matching: same answers as the rule applied term by term,
off the event loop, one batch at a time per process, and logged without any
caller text."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest
from shared.core.config import settings
from sqlalchemy.exc import ProgrammingError

from shared.services.retrieval.agent_tools.registry import REGISTRY, ToolContext, ToolResult
from shared.services.retrieval.agent_tools.snippet import build_snippet
from shared.services.retrieval.agent_tools.tools import grep as grep_module
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.word_tokens import word_tokens

@pytest.fixture(autouse=True)
def usePostgreSQL(monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy test double serves trigram candidates and selected SQL texts."""
    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")


class _Rows:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[object, ...]]:
        return self._rows

    def scalars(self) -> "_Rows":
        return self


class _ChunkDatabase:
    """Answers grep's rows query and its text reads from ``chunks``:
    ``(document_id, section_path, text)`` in document / sort order."""

    def __init__(self, chunks: list[tuple[str, str, str]]) -> None:
        self.chunks = chunks
        self.is_in_transaction = False
        self.text_reads: list[int] = []

    async def execute(self, statement: Any) -> _Rows:
        self.is_in_transaction = True
        columns = statement.selected_columns.keys()
        if columns == ["id", "term_search_text"]:
            row_ids = statement.whereclause.right.value
            self.text_reads.append(len(row_ids))
            return _Rows([(row_id, self.chunks[int(row_id)][2]) for row_id in row_ids])
        if "text_bytes" in columns:
            return _Rows(
                [
                    (str(index), f"chunk_{index}", document_id, "text",
                     len(text.encode()), section_path, f"{document_id}.pdf")
                    for index, (document_id, section_path, text) in enumerate(self.chunks)
                ]
            )
        return _Rows([])

    async def commit(self) -> None:
        self.is_in_transaction = False


@asynccontextmanager
async def _no_second_connection():
    raise AssertionError("grep must not open a second database connection")
    yield  # pragma: no cover


def _context(database: object) -> ToolContext:
    return ToolContext(
        db=database,  # type: ignore[arg-type]
        user_id="user_grep",
        namespace="default",
        db_factory=_no_second_connection,
    )


async def _grep(database: object, arguments: dict[str, Any]) -> ToolResult:
    with CorpusRevisionContext.bind({"doc_0": "revision"}):
        return await REGISTRY.dispatch("corpus.grep", _context(database), arguments)


def _span_term_by_term(text: str, term: str, whole_word: bool) -> tuple[int, int] | None:
    """The rule written out for one term, as grep applied it before one pass."""
    if not whole_word:
        match = re.search(re.escape(term), text, flags=re.IGNORECASE)
        return match.span() if match else None
    wanted = [token for token, _start, _end in word_tokens(term)]
    found = word_tokens(text)
    for first in range(len(found) - len(wanted) + 1) if wanted else ():
        run = found[first : first + len(wanted)]
        if [token for token, _start, _end in run] == wanted:
            return run[0][1], run[-1][2]
    return None


_PIECES = {
    "english": ["claude", "Claude", "code", "coder", "coherent", "Cohere", "a", "b", "B2B"],
    "chinese": ["英伟达", "英", "伟达股", "芯片", "股票", "达", "𠀀"],
    "mixed": ["GPU芯片", "英伟达A100", "a股", "C++", "C#", "$NVDA", "AT&T", "100%", "é", "ſ", "K", "İ"],
}
_SEPARATORS = [" ", "-", "_", ". ", "", "\n", "，", "/", " a b a b "]
_TERMS = [
    "claude", "Claude Code", "claude-code", "code", "cohere", "a b", "a b a", "b a b c",
    "英伟达", "伟达", "英", "达芯片", "GPU芯片", "a股", "C", "C+", "c++", "NVDA", "$nvda", "at&t",
    "100%", "a100", "é", "s", "k", "i", "--", "𠀀", ". ", "不存在", "missing",
]


def _random_chunks(kind: str, seed: int) -> list[tuple[str, str, str]]:
    generator = random.Random(seed)
    pieces = _PIECES[kind] if kind != "mixed" else [p for group in _PIECES.values() for p in group]
    return [
        (
            f"doc_{index // 8}",
            f"section {generator.randint(0, 4)}",
            "".join(
                generator.choice(pieces) + generator.choice(_SEPARATORS)
                for _ in range(generator.randint(0, 60))
            ),
        )
        for index in range(48)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_chunks", [1, 5, 1_000])
@pytest.mark.parametrize("whole_word", [True, False])
@pytest.mark.parametrize("kind", ["english", "chinese", "mixed"])
async def test_grep_rows_equal_the_rule_applied_term_by_term(
    monkeypatch: pytest.MonkeyPatch, kind: str, whole_word: bool, batch_chunks: int
) -> None:
    monkeypatch.setattr(grep_module, "_BATCH_CHUNKS", batch_chunks)
    chunks = _random_chunks(kind, seed=batch_chunks)
    limit = 40
    result = await _grep(
        _ChunkDatabase(chunks),
        {"patterns": _TERMS, "whole_word": whole_word, "limit": limit, "context_chars": 12},
    )

    blocks: list[tuple[int, int, list[tuple[str, str, str, str]]]] = []
    for order, term in enumerate([term.strip() for term in _TERMS]):
        sections: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        for index, (document_id, section_path, text) in enumerate(chunks):
            span = _span_term_by_term(text, term, whole_word)
            if span is not None and (document_id, section_path) not in sections:
                snippet = build_snippet(text, span, hit_context=12)
                sections[document_id, section_path] = (
                    f"chunk_{index}", document_id, section_path, snippet
                )
        if sections:
            blocks.append((len(sections), order, list(sections.values())))
    expected = [row for _count, _order, rows in sorted(blocks) for row in rows][:limit]

    assert result.error is None
    assert [
        (ref["chunk_id"], row["document_id"], row["section_path"], row["snippet"])
        for ref, row in zip(result.refs, result.payload["rows"], strict=True)
    ] == expected
    # Every section is either a row or counted in a fold line.
    folded = sum(int(count) for count in re.findall(r"还有 (\d+) 节命中", result.text))
    assert len(expected) + folded == sum(count for count, _order, _rows in blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize("whole_word", [True, False])
@pytest.mark.parametrize("kind", ["english", "chinese", "mixed"])
async def test_document_counts_equal_the_rule_applied_term_by_term(
    monkeypatch: pytest.MonkeyPatch, kind: str, whole_word: bool
) -> None:
    monkeypatch.setattr(grep_module, "_BATCH_CHUNKS", 5)
    chunks = _random_chunks(kind, seed=11)
    result = await _grep(
        _ChunkDatabase(chunks),
        {"patterns": _TERMS, "whole_word": whole_word, "document_counts": True},
    )

    def mentions(text: str, term: str) -> bool:
        if whole_word:
            return _span_term_by_term(text.lower(), term, True) is not None
        return term.lower() in text.lower()

    terms = list(dict.fromkeys(term.strip() for term in _TERMS))
    assert result.payload["details"]["document_counts"] == [
        {
            "term": term,
            "documents": [
                {"document_id": document_id}
                for document_id in dict.fromkeys(
                    document_id for document_id, _section, text in chunks if mentions(text, term)
                )
            ],
        }
        for term in terms
    ]


def _large_chunks() -> list[tuple[str, str, str]]:
    generator = random.Random(3)
    words = [f"word{index}" for index in range(2_000)]
    return [
        (f"doc_{index // 50}", f"section {index}", " ".join(generator.choices(words, k=1_500)))
        for index in range(400)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("document_counts", [True, False])
async def test_the_event_loop_answers_during_a_large_match(document_counts: bool) -> None:
    database = _ChunkDatabase(_large_chunks())
    arguments = {
        "patterns": [f"word{index} word{index + 1}" for index in range(150)],
        "whole_word": True,
        "document_counts": document_counts,
    }
    longest_pause = 0.0
    started_at = time.perf_counter()
    search = asyncio.create_task(_grep(database, arguments))
    while not search.done():
        before = time.perf_counter()
        await asyncio.sleep(0.001)
        longest_pause = max(longest_pause, time.perf_counter() - before)
    duration = time.perf_counter() - started_at

    assert (await search).error is None
    assert duration > 0.2, "the match is too short to prove anything"
    assert longest_pause < duration / 4


class _RecordedMatches:
    """Replaces matching with a wait, and records what overlaps."""

    def __init__(self, databases: list[_ChunkDatabase]) -> None:
        self.databases = databases
        self.finish = threading.Event()
        self.running = 0
        self.most_running = 0
        self.started = 0
        self.open_transactions = 0

    def add(self, _mentions: object, _chunks: object) -> None:
        self.started += 1
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        self.open_transactions += sum(database.is_in_transaction for database in self.databases)
        self.finish.wait(timeout=10)
        self.running -= 1


async def _wait_until(condition: Any) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


def _record_matches(
    monkeypatch: pytest.MonkeyPatch, calls: int
) -> tuple[list[_ChunkDatabase], _RecordedMatches]:
    databases = [_ChunkDatabase([("doc_0", "section", "alpha")]) for _ in range(calls)]
    matches = _RecordedMatches(databases)
    monkeypatch.setattr(
        grep_module.DocumentMentions, "add", lambda self, chunks: matches.add(self, chunks)
    )
    return databases, matches


_COUNT_ALPHA = {"pattern": "alpha", "document_counts": True}


@pytest.mark.asyncio
async def test_one_match_runs_at_a_time_and_waiting_calls_hold_no_text_or_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    databases, matches = _record_matches(monkeypatch, calls=3)
    searches = [asyncio.create_task(_grep(database, _COUNT_ALPHA)) for database in databases]
    await _wait_until(lambda: matches.started == 1)
    await asyncio.sleep(0.05)

    assert [len(database.text_reads) for database in databases] == [1, 0, 0]
    assert not any(database.is_in_transaction for database in databases)

    matches.finish.set()
    assert [result.error for result in await asyncio.gather(*searches)] == [None] * 3
    assert matches.started == 3
    assert matches.most_running == 1
    assert matches.open_transactions == 0


@pytest.mark.asyncio
async def test_a_cancelled_call_keeps_the_slot_until_its_thread_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    databases, matches = _record_matches(monkeypatch, calls=3)
    cancelled, waiting, following = (
        asyncio.create_task(_grep(database, _COUNT_ALPHA)) for database in databases
    )
    await _wait_until(lambda: matches.started == 1)
    cancelled.cancel()
    # A call cancelled while it waits must not block the next one either.
    waiting.cancel()
    await asyncio.wait([cancelled, waiting])
    await asyncio.sleep(0.05)

    assert cancelled.cancelled() and waiting.cancelled()
    assert matches.started == 1
    assert databases[2].text_reads == []

    matches.finish.set()
    assert (await following).error is None
    assert matches.most_running == 1


@pytest.mark.asyncio
async def test_a_failed_match_frees_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_self: object, _chunks: object) -> None:
        raise ValueError("broken match")

    with monkeypatch.context() as patch:
        patch.setattr(grep_module.DocumentMentions, "add", fail)
        failed = await _grep(_ChunkDatabase([("doc_0", "section", "alpha")]), _COUNT_ALPHA)
    assert failed.error is not None and "broken match" in failed.error

    async with asyncio.timeout(10):
        result = await _grep(_ChunkDatabase([("doc_0", "section", "alpha")]), _COUNT_ALPHA)
    assert result.text == "alpha: 1 documents"


@pytest.mark.asyncio
async def test_a_small_search_waits_for_one_batch_of_a_large_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(grep_module, "_BATCH_CHUNKS", 1)
    large = _ChunkDatabase([("doc_0", f"section {index}", "alpha") for index in range(20)])
    small = _ChunkDatabase([("doc_0", "section", "alpha")])
    matches = _RecordedMatches([large, small])
    monkeypatch.setattr(
        grep_module.DocumentMentions, "add", lambda self, chunks: matches.add(self, chunks)
    )
    large_search = asyncio.create_task(_grep(large, _COUNT_ALPHA))
    await _wait_until(lambda: matches.started == 1)
    small_search = asyncio.create_task(_grep(small, _COUNT_ALPHA))
    await asyncio.sleep(0.05)
    matches.finish.set()
    await small_search

    assert len(large.text_reads) <= 3
    await large_search
    assert large.text_reads == [1] * 20


def test_batches_keep_order_and_a_large_text_is_read_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(grep_module, "_BATCH_TEXT_BYTES", 10)
    matched = [(str(index), size, {}) for index, size in enumerate([4, 6, 1, 50, 3])]
    batches = [[row_id for row_id, _hit in batch] for batch in grep_module._iterate_batches(matched)]
    assert batches == [["0", "1"], ["2"], ["3"], ["4"]]


@pytest.mark.asyncio
async def test_a_chunk_removed_before_its_text_is_read_does_not_match() -> None:
    class _ShrinkingDatabase(_ChunkDatabase):
        async def execute(self, statement: Any) -> _Rows:
            rows = await super().execute(statement)
            is_text_read = statement.selected_columns.keys() == ["id", "term_search_text"]
            return _Rows(rows.all()[1:]) if is_text_read else rows

    result = await _grep(
        _ShrinkingDatabase([("doc_0", "gone", "alpha"), ("doc_0", "kept", "alpha")]),
        {"pattern": "alpha"},
    )
    assert [row["section_path"] for row in result.payload["rows"]] == ["kept"]


_REGISTRY_LOGGER = "shared.services.retrieval.agent_tools.registry"


@pytest.mark.asyncio
async def test_each_call_logs_one_line_without_caller_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_REGISTRY_LOGGER)
    database = _ChunkDatabase([("doc_secretname", "secretsection", "secretbody secretterm")])
    await _grep(database, {"patterns": ["secretterm", "secretbody"]})
    await _grep(database, {"pattern": "secretterm", "secretargument": 1})
    await REGISTRY.dispatch("secrettool", _context(database), {})

    messages = [record.getMessage() for record in caplog.records]
    assert re.fullmatch(
        r"corpus tool call: tool=corpus\.grep outcome=ok duration_ms=\d+"
        r" whole_word=0 document_counts=0 scoped=0 subtree=0 typed=0 terms=2 indexed=0"
        r" chunks=1 text_bytes=21 wait_ms=\d+ match_ms=\d+",
        messages[0],
    )
    assert re.fullmatch(
        r"corpus tool call: tool=corpus\.grep outcome=error duration_ms=\d+", messages[1]
    )
    assert re.fullmatch(
        r"corpus tool call: tool=unknown outcome=error duration_ms=\d+", messages[2]
    )
    assert len(messages) == 3
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_a_database_error_is_logged_without_its_parameters(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Built here: a traceback prints the source line that raises.
    error = ProgrammingError("SELECT 1", {"term": "%secretterm%"}, Exception("broken"))

    class _FailingDatabase(_ChunkDatabase):
        async def execute(self, statement: Any) -> _Rows:
            raise error

    caplog.set_level(logging.INFO, logger=_REGISTRY_LOGGER)
    result = await _grep(_FailingDatabase([]), {"pattern": "secretterm"})

    assert result.error is not None
    assert "outcome=error" in caplog.text
    assert "secretterm" not in caplog.text
