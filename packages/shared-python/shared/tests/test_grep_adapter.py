"""Exercise publication and snapshot reads through the same grep contracts."""

from dataclasses import replace
from tempfile import SpooledTemporaryFile

import pytest

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.bulk import GrepBulk
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.filter import GrepFilter
from shared.services.retrieval.lexical.grepindex.groups import GrepGroups
from shared.services.retrieval.lexical.grepindex.literal import GrepLiteral
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.predicates import GrepPredicates
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.row import GrepRow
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


def _answer(request: dict[str, object], builds: dict[str, dict[str, int]]) -> SearchResponse:
    """Group rows like OpenSearch: the largest builds first, cut at the requested size."""
    mentions = request["aggs"]["mentions"]  # type: ignore[index]
    terms = mentions["aggs"]["builds"]["terms"]
    assert terms["shard_size"] == terms["size"] + 1
    partition = terms.get("include", {"partition": 0, "num_partitions": 1})
    buckets: dict[str, object] = {}
    returned: int = 0
    for label in mentions["filters"]["filters"]:
        rows = sorted(builds[label].items(), key=lambda item: (-item[1], item[0]))
        rows = [item for item in rows if int(item[0]) % partition["num_partitions"] == partition["partition"]]
        shown = rows[:terms["size"]]
        returned += len(shown)
        buckets[label] = {"doc_count": sum(builds[label].values()), "builds": {
            "doc_count_error_upper_bound": 0, "sum_other_doc_count": sum(count for _, count in rows[len(shown):]),
            "buckets": [{"key": key, "doc_count": count} for key, count in shown],
        }}
    assert returned + len(buckets) <= 65_535
    return SearchResponse.model_validate({
        "hits": {"total": {"relation": "eq", "value": 1_000_000}, "hits": []}, "timed_out": False,
        "aggregations": {"mentions": {"buckets": buckets}},
    })


@pytest.mark.parametrize(("sizes", "requests"), [
    # Sparse terms need one request, dense terms a second one sized by their rows.
    ([0, 1, 700], 1), ([3, 5000, 5000], 2), ([5673] * 12, 3), ([130_000, 2], 6),
])
def test_build_groups_are_complete_and_stay_below_the_bucket_limit(sizes: list[int], requests: int) -> None:
    builds: dict[str, dict[str, int]] = {
        str(label): {str(i): 1 + (i == 0) for i in range(size)} for label, size in enumerate(sizes)
    }
    groups: GrepGroups = GrepGroups([], {label: {"match_all": {}} for label in builds})
    count: int = 0
    for request in groups.getRequests():
        groups.accept(_answer(request, builds))
        count += 1
    assert groups.getCounts() == builds
    assert count == requests


def test_long_scopes_split_without_losing_a_member() -> None:
    documents: frozenset[str] = frozenset(f"doc{i}" for i in range(5000))
    scope: GrepFilter = GrepFilter(documents, frozenset({"section"}))
    clauses: list[dict[str, object]] = list(scope.getClauses())
    assert len(clauses) == 2
    members: list[str] = []
    for clause in clauses:
        for part in clause["bool"]["should"] if "bool" in clause else [clause]:  # type: ignore[index]
            members.extend(value for values in part["terms"].values() for value in values)
    assert sorted(members) == sorted({*documents, "section"})
    assert scope.allows("doc1", None) and scope.allows("other", "section") and not scope.allows("other", "x")
    assert not list(GrepFilter(frozenset()).getClauses())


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
