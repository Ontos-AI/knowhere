"""Exercise publication and snapshot reads through the same grep contracts."""

from dataclasses import replace
from tempfile import SpooledTemporaryFile

import pytest

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.bulk import GrepBulk
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.literal import GrepLiteral
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.predicates import GrepPredicates
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.window import GrepWindow
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.word_tokens import word_tokens

_SCOPE: LexicalScope = LexicalScope(ownerId="adapter", namespace="scope")
_LONG: str = "A" * 270


def _makeRow(rowId: str, text: str) -> GrepRow:
    return GrepRow(rowId, "chunk", "section", 1, "page", text)


def _compile(*rows: GrepRow, build: str = "first", document: str = "doc") -> GrepBuild:
    return GrepCompiler.compileBuild(scope=_SCOPE, documentId=document, revisionId="revision",
                                     buildId=build, rows=rows)


def test_spilled_fields_preserve_bulk_bytes_and_detect_damage() -> None:
    text: str = "C++ 北方 ￥9, test! mixed-Case İ 𐌀 " * 20
    original: GrepBuild = _compile(_makeRow("z", text), _makeRow("a", ""), _makeRow("b", "middle"))
    assert original.records[-1].words == " ".join(token for token, _, _ in word_tokens(text))
    bulk: GrepBulk = GrepBulk("test", "uuid", 8192)
    with SpooledTemporaryFile(max_size=32) as stream:
        staged: GrepBuild = GrepCompiler.finishBuild(
            scope=_SCOPE, documentId="doc", revisionId="revision", buildId="first",
            records=(record.stage(stream) for record in reversed(original.records)),
        )
        assert staged.sourceHash == original.sourceHash
        assert list(bulk.createRequests(staged)) == list(bulk.createRequests(original))
        stream.seek(0)
        stream.write(b"X")
        with pytest.raises(LexicalIndexError, match="staging data changed"):
            list(bulk.createRequests(staged))


def test_binding_aggregation_leaves_space_for_an_exact_segment_count() -> None:
    build: GrepBuild = _compile(_makeRow("first", "hit"), _makeRow("second", "hit"))
    window: GrepWindow = GrepWindow.select(_SCOPE.fingerprint, (build.selection,))
    # With shard_size=1 OpenSearch 3.9 reports an error bound of 2 for
    # this fully populated bucket when other builds share the same index.
    assert window.getAggregation() == {"terms": {"field": "binding", "size": 1, "shard_size": 2}}


@pytest.mark.parametrize("named", [False, True])
def test_mixed_literals_select_positions_after_folding_without_splitting_labels(named: bool) -> None:
    batch, = GrepPredicates.getWindows(("文", "ab", "ßa", "SSA", "a b!", "😀🐟"), wholeWord=False)
    expected: dict[str, dict[str, object]] = {}
    for label, field, phrase in (
        ("0", "characters", "文"), ("1", "characters", "ab"),
        ("2", "characters.trigrams", "ssa"), ("3", "characters.trigrams", "a b!"),
        ("4", "characters", "😀🐟"),
    ):
        options: dict[str, object] = {"query": phrase, "slop": 0}
        if named:
            options["_name"] = label
        expected[label] = {"match_phrase": {field: options}}
    assert batch.getQueries(named=named) == expected
    assert batch.getLabels()["2"] == ("ßa", "SSA")
    words, = GrepPredicates.getWindows(("phone",), wholeWord=True)
    assert words.getQueries(named=False) == {"0": {"match_phrase": {"words": {"query": "phone", "slop": 0}}}}


def test_build_fingerprint_tracks_only_source_and_rule_changes() -> None:
    row: GrepRow = _makeRow("a", "中 文 %_ Space")
    empty: GrepRow = _makeRow("b", "")
    baseline: GrepBuild = _compile(row, empty)
    replay: GrepBuild = _compile(empty, row, build="second")
    assert baseline.sourceHash == replay.sourceHash
    assert baseline.records[0].identity != replay.records[0].identity
    assert len(baseline.records) == 2
    assert baseline.records[1].words == ""
    for changed in (
        replace(row, sectionId=None), replace(row, sortOrder=2),
        replace(row, chunkType="text"), replace(row, chunkId="other"),
        replace(row, rowId="new"),
        replace(row, text=row.text.lower()),
    ):
        assert _compile(changed, empty).sourceHash != baseline.sourceHash
    assert _compile(row).sourceHash != baseline.sourceHash
    with pytest.raises(LexicalIndexError):
        _compile(row, row)


def test_compiler_indexes_all_characters_and_keeps_long_words_intact() -> None:
    build: GrepBuild = _compile(
        _makeRow("a", f"İ-{_LONG}"), _makeRow("b", "a%\t中_あ한\\b"),
        _makeRow("c", "IıßΣς，"),
    )
    assert [record.characters for record in build.records] == [
        "i\u0307-" + _LONG.lower(), "a%\t中_あ한\\b", "iıssσσ，",
    ]
    assert build.records[0].words == GrepCompiler.encodeWords(_LONG)
    assert len(build.records[0].words) < 255
    assert GrepMapping.buildMetadata()["compatibilityVersion"] == "unicode-default-casefold-v1"


@pytest.mark.parametrize(("text", "term", "span"), [
    ("Üß Straße!", "STRASSE", (3, 9)),
    ("İstanbul", "i\u0307s", (0, 2)),
    ("İstanbul", "istanbul", None),
    ("fıle", "file", None),
    ("café", "cafe", None),
    ("€Ａ_％", "ａ_％", (1, 4)),
    ("€Ａ_％", "a_%", None),
    ("İßa", "a", (2, 3)),
    ("aßb", "ss", (1, 2)),
])
def test_literal_returns_original_span(text: str, term: str, span: tuple[int, int] | None) -> None:
    assert GrepLiteral.locate(text, GrepLiteral.normalize(text), term) == span
