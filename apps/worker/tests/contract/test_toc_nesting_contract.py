"""Contract tests for nesting TOCs before calibration. No PDF, no VLM."""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    deserialize_skeleton_anchor,
    serialize_skeleton_anchor,
    serialize_title_node,
)
from app.services.document_agent.structure.hierarchy_locator import TitleMatch, TitleNode
from app.services.document_agent.structure.toc_anchoring import _place_pending_records
from app.services.document_agent.structure.toc_pairing import (
    NestingAnswer,
    check_toc_nesting,
)
from app.services.document_agent.structure.toc_nesting import (
    PendingTocNesting,
    nest_pending_tocs,
)

_NO_ANSWER = None


def _toc(start: int, end: int | None = None) -> dict[str, Any]:
    return {"toc_range": [start, end or start], "toc_range_unit": "page"}


def _ctx(tmp_path=None) -> ToolContext:
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-nesting",
        blackboard=ProfileBlackboard(page_count=100),
        trace=None,
        output_dir=str(tmp_path) if tmp_path else None,
        settings={"vlm_model": "fake-vlm"},
    )


def _fake_checks(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[tuple[int, int], bool | None],
    *,
    copies: frozenset[tuple[int, int]] = frozenset(),
) -> list[tuple[int, int]]:
    """Answer each (TOC A start, TOC B start) pair; unlisted pairs are ``False``.

    A TOC inside another hangs under the entry named after its own start page.
    """
    asked: list[tuple[int, int]] = []

    def nesting(toc_a, toc_b, **_kwargs) -> NestingAnswer:
        key = (toc_a["toc_range"][0], toc_b["toc_range"][0])
        asked.append(key)
        if key in copies:
            return NestingAnswer(inside=False, is_copy=True, reason="same entries")
        inside = answers.get(key, False)
        return NestingAnswer(inside=inside, host_path=(f"entry {key[1]}",) if inside else ())

    module = "app.services.document_agent.structure.toc_pairing"
    monkeypatch.setattr(f"{module}.check_toc_nesting", nesting)
    return asked


def test_nesting_uses_a_stack_and_pops_to_the_containing_toc(monkeypatch) -> None:
    primary = _toc(1)
    pending = [_toc(10), _toc(20), _toc(30), _toc(40)]
    asked = _fake_checks(
        monkeypatch,
        {(1, 10): True, (1, 20): True, (20, 30): True},
    )

    nesting = nest_pending_tocs(primary_toc=primary, pending=pending, ctx=_ctx())

    assert nesting.parents == {0: "root", 1: "root", 2: 1, 3: None}
    assert nesting.host_paths == {0: ("entry 10",), 1: ("entry 20",), 2: ("entry 30",)}
    assert nesting.paired == {}
    # 20 is not inside 10, so 10 closes and 20 is asked against the primary;
    # 40 closes 30, 20 and the primary in turn.
    assert asked == [
        (1, 10),
        (10, 20),
        (1, 20),
        (20, 30),
        (30, 40),
        (20, 40),
        (1, 40),
    ]


def test_unanswered_check_leaves_the_toc_out_and_the_stack_as_it_was(
    monkeypatch,
) -> None:
    primary = _toc(1)
    pending = [_toc(10), _toc(20), _toc(30)]
    # 20: not inside 10, then no answer against the primary.
    asked = _fake_checks(
        monkeypatch,
        {(1, 10): True, (10, 20): False, (1, 20): _NO_ANSWER, (10, 30): True},
    )

    nesting = nest_pending_tocs(primary_toc=primary, pending=pending, ctx=_ctx())

    assert nesting.parents == {0: "root", 2: 0}
    assert nesting.calibrated_indices() == [0, 2]
    # The pop of 10 was not applied, so 30 is asked against 10 first.
    assert asked == [(1, 10), (10, 20), (1, 20), (10, 30)]


def test_a_copy_is_found_against_open_tocs_only(monkeypatch) -> None:
    primary = _toc(1, 6)
    pending = [_toc(7, 12), _toc(20), _toc(21)]
    asked = _fake_checks(
        monkeypatch,
        {(1, 20): _NO_ANSWER},
        copies=frozenset({(1, 7), (20, 21)}),
    )

    nesting = nest_pending_tocs(primary_toc=primary, pending=pending, ctx=_ctx())

    assert nesting.paired[0]["host"] == "root"
    assert nesting.paired[0]["paired_with_range"] == [1, 6]
    # 20 got no answer and was never opened, so 21 is asked against the primary alone.
    assert nesting.parents == {2: None}
    assert set(nesting.paired) == {0}
    assert asked == [(1, 7), (1, 20), (1, 21)]


def test_scope_ends_before_the_next_toc_that_is_not_a_sub_toc() -> None:
    pending = [_toc(10), _toc(20), _toc(30), _toc(40)]
    nesting = PendingTocNesting(parents={0: "root", 1: "root", 2: 1, 3: None})

    assert nesting.scope_end(0, pending=pending, page_count=100) == 19
    # 30 is a sub-TOC of 20, so it does not end 20's scope.
    assert nesting.scope_end(1, pending=pending, page_count=100) == 39
    assert nesting.scope_end(2, pending=pending, page_count=100) == 39
    assert nesting.scope_end(3, pending=pending, page_count=100) == 100


def test_left_out_and_paired_tocs_do_not_end_a_scope() -> None:
    pending = [_toc(10), _toc(20), _toc(30), _toc(40)]
    # 20 is a copy and 30 was left out; 40 is the next TOC that is kept.
    nesting = PendingTocNesting(parents={0: "root", 3: "root"}, paired={1: {}})

    assert nesting.scope_end(0, pending=pending, page_count=100) == 39


def _anchor(pages: dict[tuple[str, ...], int]) -> SkeletonAnchor:
    return SkeletonAnchor(
        offset=0,
        offset_status="ok",
        match_overrides={
            path: TitleMatch(page=page, source="anchored", matched_line="", candidates=[page])
            for path, page in pages.items()
        },
        null_page_report=[],
        bulk_count=len(pages),
    )


def _calibrated(toc: dict[str, Any], pages: dict[tuple[str, ...], int]) -> dict[str, Any]:
    """A pending record whose forest is one top-level title per located path."""
    return {
        "toc": toc,
        "nodes": [
            serialize_title_node(TitleNode(title=path[0], level=1)) for path in pages if len(path) == 1
        ],
        "skeleton_anchor": serialize_skeleton_anchor(_anchor(pages)),
    }


_PRIMARY = [
    TitleNode(title="Part 1", level=1),
    TitleNode(title="Appendices", level=1, children=[TitleNode(title="C", level=2)]),
]


def _place(nesting, pending, records, primary_pages=None):
    nodes, anchor = _place_pending_records(
        nesting=nesting,
        pending=pending,
        pending_records=records,
        resolve_nodes=_PRIMARY,
        skeleton_anchor=_anchor(primary_pages or {("Part 1",): 5}),
    )
    return nodes, {path: match.page for path, match in anchor.match_overrides.items()}


def test_a_contained_toc_hangs_under_the_entry_its_check_named() -> None:
    pending = [_toc(10), _toc(20)]
    nesting = PendingTocNesting(
        parents={0: "root", 1: 0},
        host_paths={0: ("Appendices", "C"), 1: ("C.1",)},
    )
    records = [
        _calibrated(pending[0], {("C.1",): 12, ("C.2",): 18}),
        _calibrated(pending[1], {("C.1.a",): 22}),
    ]

    nodes, pages = _place(nesting, pending, records)

    host = nodes[1].children[0]
    assert [(child.title, child.level) for child in host.children] == [("C.1", 3), ("C.2", 3)]
    # The sub-TOC of the contained TOC went into the primary tree with it.
    assert [(child.title, child.level) for child in host.children[0].children] == [("C.1.a", 4)]
    assert pages[("Appendices", "C", "C.2")] == 18
    assert pages[("Appendices", "C", "C.1", "C.1.a")] == 22
    assert [(r["relationship"], r["host"], r["mount_path"], r["grafted"]) for r in records] == [
        ("contained", "root", ["Appendices", "C"], True),
        ("contained", 0, ["Appendices", "C", "C.1"], True),
    ]


def test_a_parallel_toc_keeps_its_forest_and_takes_its_sub_toc() -> None:
    pending = [_toc(10), _toc(20)]
    nesting = PendingTocNesting(parents={0: None, 1: 0}, host_paths={1: ("Annex",)})
    records = [
        _calibrated(pending[0], {("Annex",): 12}),
        _calibrated(pending[1], {("Annex item",): 22}),
    ]

    nodes, pages = _place(nesting, pending, records)

    assert nodes == _PRIMARY
    assert pages == {("Part 1",): 5}
    assert records[0]["relationship"] == "parallel"
    assert "grafted" not in records[0]
    assert records[0]["nodes"][0]["children"][0]["title"] == "Annex item"
    assert ("Annex", "Annex item") in deserialize_skeleton_anchor(
        records[0]["skeleton_anchor"]
    ).match_overrides
    assert (records[1]["relationship"], records[1]["host"]) == ("contained", 0)


@pytest.mark.parametrize(
    ("host_path", "why"),
    [
        (("Appendices", "D"), "the entry is not in the located tree"),
        (("Appendices",), "the entry has entries of its own"),
    ],
)
def test_a_toc_that_cannot_be_hung_is_left_out_with_its_sub_tocs(host_path, why) -> None:
    pending = [_toc(10), _toc(20)]
    nesting = PendingTocNesting(
        parents={0: "root", 1: 0}, host_paths={0: host_path, 1: ("C.1",)}
    )
    records = [
        _calibrated(pending[0], {("C.1",): 12}),
        _calibrated(pending[1], {("C.1.a",): 22}),
    ]

    nodes, pages = _place(nesting, pending, records)

    assert nodes == _PRIMARY, why
    assert pages == {("Part 1",): 5}
    assert records == [
        {"toc": pending[0], "relationship": "unresolvable"},
        {"toc": pending[1], "relationship": "unresolvable"},
    ]


def test_a_forest_with_no_located_title_or_no_record_has_no_place() -> None:
    pending = [_toc(10), _toc(20), _toc(30)]
    nesting = PendingTocNesting(
        parents={0: "root", 1: "root", 2: 1},
        host_paths={0: ("Appendices", "C"), 1: ("Part 1",), 2: ("X",)},
    )
    # 10 located nothing; 20 failed calibration and has no record, so its sub-TOC 30 has no host.
    records = [_calibrated(pending[0], {}), _calibrated(pending[2], {("X.1",): 32})]

    nodes, _pages = _place(nesting, pending, records)

    assert nodes == _PRIMARY
    assert [record["relationship"] for record in records] == ["unresolvable", "unresolvable"]


def test_nesting_check_without_model_gives_no_answer() -> None:
    nesting = check_toc_nesting(_toc(1), _toc(10), ctx=_ctx(), model=None)
    assert nesting.inside is None


def _toc_with_entries(start: int) -> dict[str, Any]:
    return {
        **_toc(start),
        "toc_with_level": [
            {"heading": "Appendices", "level": 1, "page_number": 261},
            {"heading": "B State Classified Roads", "level": 2, "page_number": 270},
            {"heading": "C Street furniture placement guidelines", "level": 2, "page_number": 281},
            {"heading": "Glossary", "level": 1, "page_number": 300},
        ],
    }


_HOST_C = ("Appendices", "C Street furniture placement guidelines")


@pytest.mark.parametrize(
    ("raw", "inside", "host_path"),
    [
        # The copied line names the entry: its number and its text agree.
        (
            '{"reason": "appendix C", "relation": "inside", '
            '"host_line": "3.   C Street furniture placement guidelines"}',
            True,
            _HOST_C,
        ),
        # The text without its numbering prefix is still that entry's.
        (
            '{"reason": "appendix C", "relation": "inside", '
            '"host_line": "3. Street furniture placement guidelines"}',
            True,
            _HOST_C,
        ),
        # A neighbouring entry's text under the right number names no entry.
        (
            '{"reason": "appendix C", "relation": "inside", "host_line": "3. B State Classified Roads"}',
            None,
            (),
        ),
        # An entry that has entries of its own cannot take TOC B's.
        ('{"reason": "appendices", "relation": "inside", "host_line": "1. Appendices"}', None, ()),
        ('{"reason": "appendix", "relation": "inside", "host_line": null}', None, ()),
        ('{"reason": "appendix", "relation": "inside", "host_line": "9. Nothing"}', None, ()),
        ('{"reason": "separate document", "relation": "outside", "host_line": null}', False, ()),
        ('{"reason": "TOC A in English", "relation": "copy", "host_line": null}', False, ()),
        ('{"reason": "no cover page", "relation": "unsure", "host_line": null}', None, ()),
        ('{"reason": "old reply", "relation": true, "host_line": null}', None, ()),
        ("not json", None, ()),
    ],
)
def test_nesting_check_reads_the_named_entry(
    tmp_path, monkeypatch, raw, inside, host_path
) -> None:
    toc_dir = tmp_path / "toc_pages"
    toc_dir.mkdir()
    # TOC B's first page and the three pages before it; TOC A's own pages are not shown.
    for page in (7, 8, 9, 10):
        (toc_dir / f"toc_a1_p{page}.png").write_bytes(b"png")
    sent: list[list[str]] = []

    class _Client:
        def chat_completion_with_usage(self, **kwargs):
            assert kwargs["usage_task"] == "document_agent.toc_nesting_check"
            assert kwargs["temperature"] == 0.0
            sent.append(
                [
                    part["text"]
                    for message in kwargs["messages"]
                    for part in message["content"]
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
            )
            return raw, {}

    monkeypatch.setattr(
        "shared.services.ai.openai_compatible_client_sync.get_openai_client",
        lambda **_kwargs: _Client(),
    )

    nesting = check_toc_nesting(
        _toc_with_entries(1), _toc(10), ctx=_ctx(tmp_path), model="fake-vlm"
    )

    assert nesting.inside is inside
    assert nesting.host_path == host_path
    assert nesting.is_copy is ("copy" in raw)
    labels = [text.strip() for text in sent[0] if text.startswith("\n---")]
    assert labels == [
        "--- Reference page 7 ---",
        "--- Reference page 8 ---",
        "--- Reference page 9 ---",
        "--- TOC B page 10 ---",
    ]
    assert "3.   C Street furniture placement guidelines" in sent[0][0]


def test_nesting_check_without_entries_gives_no_answer() -> None:
    nesting = check_toc_nesting(_toc(1), _toc(10), ctx=_ctx(), model="fake-vlm")
    assert nesting.inside is None


def test_a_copy_of_an_open_toc_is_kept_as_its_duplicate(monkeypatch) -> None:
    """The nesting check finds the copy the pair check missed: no parent, and later TOCs skip it."""
    primary = _toc(1)
    pending = [_toc(10), _toc(20), _toc(30)]
    asked = _fake_checks(
        monkeypatch,
        {(1, 10): True, (10, 30): True},
        copies=frozenset({(10, 20)}),
    )

    nesting = nest_pending_tocs(primary_toc=primary, pending=pending, ctx=_ctx())

    assert nesting.paired[1]["host"] == 0
    assert nesting.paired[1]["paired_with_range"] == [10, 10]
    assert nesting.parents == {0: "root", 2: 0}
    # TOC 30 asks TOC 10, the innermost open one; the copy at 20 was never opened.
    assert asked == [(1, 10), (10, 20), (10, 30)]

