"""Contract tests for the chapter tree and Fine units of a tree located on request."""

from __future__ import annotations

import os
from dataclasses import replace
from collections.abc import Collection
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

_PAGES = 60
_FILE = "doc.pdf"


def _anatomy(titles: list[str], located: dict[str, int]) -> Any:
    from app.services.document_agent.manifest import TocResult
    from app.services.document_agent.structure.anchoring_primitives import (
        SkeletonAnchor,
        serialize_skeleton_anchor,
        serialize_title_node,
    )
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch, extract_toc_nodes
    from app.services.document_agent.structure.toc_on_request import ON_REQUEST_ANCHOR_SOURCE

    hierarchies = [
        {
            "toc_range": [2, 2],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": 1, "page_number": 10 * index + 1}
                for index, title in enumerate(titles)
            ],
        }
    ]
    nodes = extract_toc_nodes(hierarchies)
    overrides = {
        (node.path_segment,): TitleMatch(
            page=located[key], source="bulk_offset", matched_line="", candidates=[located[key]]
        )
        for key, node in zip([f"{index}:{title}" for index, title in enumerate(titles)], nodes, strict=True)
        if key in located
    }
    return SimpleNamespace(
        page_count=_PAGES,
        toc_hierarchies=hierarchies,
        toc_result=TocResult(toc_pages=[2], method="vlm_batch"),
        skeleton_nodes=[serialize_title_node(node) for node in nodes],
        skeleton_anchor=serialize_skeleton_anchor(
            SkeletonAnchor(
                offset=None, offset_status="skipped", match_overrides=overrides,
                null_page_report=[], bulk_count=0, source=ON_REQUEST_ANCHOR_SOURCE,
            )
        ),
        pending_skeleton_anchors=[],
    )


def _built(anatomy: Any) -> tuple[list[Any], dict[str, tuple[int, int]]]:
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.directory_tree import directory_sections, settled_scopes
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    skeletons = extract_section_skeletons(anatomy=anatomy, filename=_FILE, page_texts={})
    scopes = build_hierarchy_scopes(skeletons=skeletons, filename=_FILE, page_count=_PAGES)
    return (
        directory_sections(anatomy=anatomy, skeletons=skeletons, filename=_FILE, page_count=_PAGES),
        settled_scopes(anatomy=anatomy, coarse_scopes=scopes),
    )


def test_an_unlocated_tree_lists_every_title_and_has_no_fine_unit() -> None:
    sections, scopes = _built(_anatomy(["Intro", "Methods", "Results"], {}))

    assert [(item.path, item.title, item.page_start, item.page_end) for item in sections] == [
        ("doc.pdf/Intro", "Intro", None, None),
        ("doc.pdf/Methods", "Methods", None, None),
        ("doc.pdf/Results", "Results", None, None),
    ]
    assert scopes == {}


def test_a_title_is_a_fine_unit_once_the_next_title_is_located_too() -> None:
    sections, scopes = _built(
        _anatomy(["Intro", "Methods", "Results", "Discussion"], {"1:Methods": 15, "2:Results": 25})
    )

    assert [(item.title, item.page_start, item.page_end) for item in sections] == [
        ("Intro", None, None),
        ("Methods", 15, 25),
        ("Results", 25, None),
        ("Discussion", None, None),
    ]
    # Results ends where Discussion starts, which nobody has located yet.
    assert scopes == {"p15-25": (15, 25)}


def test_every_scope_is_a_fine_unit_once_every_title_is_located() -> None:
    sections, scopes = _built(
        _anatomy(["Intro", "Methods"], {"0:Intro": 5, "1:Methods": 15})
    )

    assert [(item.title, item.page_start, item.page_end) for item in sections] == [
        ("Intro", 5, 15),
        ("Methods", 15, _PAGES),
    ]
    assert {"p5-15", f"p15-{_PAGES}"} <= set(scopes)
    # The pages before the first chapter are a unit too once the tree is complete.
    assert any(start == 1 for start, _ in scopes.values())


def test_repeated_sibling_titles_keep_a_path_that_ignores_their_page() -> None:
    before, _ = _built(_anatomy(["Notes", "Body", "Notes"], {}))
    after, _ = _built(_anatomy(["Notes", "Body", "Notes"], {"0:Notes": 5, "1:Body": 15, "2:Notes": 40}))

    assert [item.path for item in before] == [item.path for item in after]
    assert len({item.path for item in before}) == 3
    assert [item.title for item in before] == ["Notes", "Body", "Notes"]


def test_located_skeletons_publish_their_paths_when_the_tree_is_not_on_request() -> None:
    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )

    anatomy = _anatomy(["Intro", "Methods"], {"0:Intro": 5, "1:Methods": 15})
    anchor = deserialize_skeleton_anchor(anatomy.skeleton_anchor)
    anatomy.skeleton_anchor = serialize_skeleton_anchor(replace(anchor, source="slide_structure"))

    sections, scopes = _built(anatomy)

    assert [(item.path, item.page_start, item.page_end) for item in sections] == [
        ("doc.pdf/Intro", 5, 15),
        ("doc.pdf/Methods", 15, _PAGES),
    ]
    assert {"p5-15", f"p15-{_PAGES}"} <= set(scopes)


def _nested(
    located: dict[str, int],
    *,
    every_title_searched: bool = False,
    searched_out: Collection[str] = (),
) -> Any:
    """Ch1 with three subsections, Ch2 with one, then Ch3; ``located`` is title to page.

    ``searched_out`` are the titles searched without a page as often as a title is searched.
    """
    from app.services.document_agent.manifest import TocResult
    from app.services.document_agent.structure.anchoring_primitives import (
        SkeletonAnchor,
        serialize_skeleton_anchor,
        serialize_title_node,
    )
    from app.services.document_agent.structure.hierarchy_locator import (
        TitleMatch,
        extract_toc_nodes,
        iter_title_nodes,
    )
    from app.services.document_agent.structure.toc_on_request import (
        ON_REQUEST_ANCHOR_SOURCE,
        TITLE_SEARCH_ATTEMPTS,
    )

    titles = [("Ch1", 1), ("1.1", 2), ("1.2", 2), ("1.3", 2), ("Ch2", 1), ("2.1", 2), ("Ch3", 1)]
    hierarchies = [
        {
            "toc_range": [2, 2],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": level, "page_number": 5 * index + 1}
                for index, (title, level) in enumerate(titles)
            ],
        }
    ]
    nodes = extract_toc_nodes(hierarchies)
    overrides = {
        path: TitleMatch(
            page=located[node.title], source="bulk_offset", matched_line="", candidates=[located[node.title]]
        )
        for path, node in iter_title_nodes(nodes)
        if node.title in located
    }
    return SimpleNamespace(
        page_count=_PAGES,
        toc_hierarchies=hierarchies,
        toc_result=TocResult(toc_pages=[2], method="vlm_batch"),
        skeleton_nodes=[serialize_title_node(node) for node in nodes],
        skeleton_anchor=serialize_skeleton_anchor(
            SkeletonAnchor(
                offset=None, offset_status="skipped", match_overrides=overrides,
                null_page_report=[], bulk_count=0, source=ON_REQUEST_ANCHOR_SOURCE,
                every_title_searched=every_title_searched,
                failed_searches={
                    path: TITLE_SEARCH_ATTEMPTS
                    for path, node in iter_title_nodes(nodes)
                    if node.title in searched_out
                },
            )
        ),
        pending_skeleton_anchors=[],
    )


def _units(anatomy: Any) -> tuple[dict[str, tuple[int, int]], dict[str, str], int]:
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.directory_tree import (
        section_scope_ids,
        settled_scopes,
        unlocated_titles,
    )
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    skeletons = extract_section_skeletons(anatomy=anatomy, filename=_FILE, page_texts={})
    scopes = build_hierarchy_scopes(skeletons=skeletons, filename=_FILE, page_count=_PAGES)
    settled = settled_scopes(anatomy=anatomy, coarse_scopes=scopes)
    return (
        settled,
        section_scope_ids(coarse_scopes=scopes, settled=settled, filename=_FILE),
        unlocated_titles(anatomy),
    )


def test_a_chapter_is_one_unit_once_the_next_title_of_its_level_is_located() -> None:
    settled, section_scopes, unlocated = _units(_nested({"Ch1": 10, "Ch2": 40}))

    # Its subsections have no page; they are inside the chapter's range.
    assert settled == {"p10-40": (10, 40)}
    assert section_scopes == {
        f"{_FILE}/Ch1": "p10-40",
        f"{_FILE}/Ch1/1.1": "p10-40",
        f"{_FILE}/Ch1/1.2": "p10-40",
        f"{_FILE}/Ch1/1.3": "p10-40",
    }
    # Ch2's range is open, so 2.1 and Ch3 still wait; Ch1's subsections do not.
    assert unlocated == 2


def test_a_title_located_inside_a_chapter_divides_its_pages() -> None:
    settled, section_scopes, unlocated = _units(_nested({"Ch1": 10, "1.2": 20, "Ch2": 40}))

    # 1.1 has no page and shares the chapter's first pages; 1.3 shares 1.2's.
    assert settled == {"p10-20": (10, 20), "p20-40": (20, 40)}
    assert section_scopes == {
        f"{_FILE}/Ch1": "p10-20",
        f"{_FILE}/Ch1/1.1": "p10-20",
        f"{_FILE}/Ch1/1.2": "p20-40",
        f"{_FILE}/Ch1/1.3": "p20-40",
    }
    assert unlocated == 2


def test_a_subsection_has_its_unit_before_its_chapter_has_a_range() -> None:
    settled, section_scopes, unlocated = _units(_nested({"1.3": 33, "Ch2": 40}))

    assert settled == {"p33-40": (33, 40)}
    assert section_scopes == {f"{_FILE}/Ch1/1.3": "p33-40"}
    # Ch1, 1.1, 1.2, then 2.1 and Ch3.
    assert unlocated == 5


def test_a_refined_chapter_keeps_its_sections_when_a_title_inside_is_located() -> None:
    from app.services.page_memory.directory_tree import units_left_to_refine

    whole, whole_sections, _ = _units(_nested({"Ch1": 10, "Ch2": 40}))
    divided, divided_sections, _ = _units(_nested({"Ch1": 10, "1.2": 20, "Ch2": 40, "Ch3": 50}))
    assert {"p10-20", "p20-40", "p40-50"} <= set(divided)

    # Not refined: the units follow the tree.
    assert units_left_to_refine(
        scopes=divided, section_scopes=divided_sections, refined_sections={}
    ) == (divided, divided_sections)

    # Ch1 was refined as one unit before 1.2 was located.
    units, sections = units_left_to_refine(
        scopes=divided, section_scopes=divided_sections, refined_sections=whole_sections
    )
    assert "p10-20" not in units and "p20-40" not in units
    assert set(divided) - set(units) == {"p10-20", "p20-40"}
    assert {sections[path] for path in whole_sections} == {"p10-40"}
    assert sections[f"{_FILE}/Ch2"] == divided_sections[f"{_FILE}/Ch2"]


def test_no_title_left_to_locate_settles_every_unit() -> None:
    settled, _, unlocated = _units(_nested({"Ch1": 10, "Ch2": 40, "2.1": 45, "Ch3": 50}))

    assert unlocated == 0
    assert {"p10-40", "p40-45", "p45-50", f"p50-{_PAGES}"} <= set(settled)
    # The pages before the first chapter are a unit too once nothing waits.
    assert any(start == 1 for start, _ in settled.values())


def test_a_title_not_found_in_a_pass_over_every_title_lies_in_the_range_before_it() -> None:
    from app.services.page_memory.directory_tree import directory_sections
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    located = {"Ch1": 10, "1.3": 33, "Ch3": 50}
    # Ch2 is asked for by name and not found: 1.3 and Ch1 wait for it.
    settled, _, unlocated = _units(_nested(located))
    assert settled == {f"p50-{_PAGES}": (50, _PAGES)} and unlocated == 4

    # Not found in a pass over every title either: it is given up.
    anatomy = _nested(located, every_title_searched=True)
    settled, section_scopes, unlocated = _units(anatomy)
    assert unlocated == 0
    assert {"p10-33": (10, 33), "p33-50": (33, 50), f"p50-{_PAGES}": (50, _PAGES)}.items() <= (
        settled.items()
    )
    assert section_scopes[f"{_FILE}/Ch2"] == "p33-50"
    assert section_scopes[f"{_FILE}/Ch2/2.1"] == "p33-50"
    sections = {
        section.title: (section.page_start, section.page_end)
        for section in directory_sections(
            anatomy=anatomy,
            skeletons=extract_section_skeletons(anatomy=anatomy, filename=_FILE, page_texts={}),
            filename=_FILE,
            page_count=_PAGES,
        )
    }
    # The ranges run on to the next located title.
    assert sections["Ch1"] == (10, 50)
    assert sections["1.3"] == (33, 50)
    assert sections["Ch2"] == (None, None)


def test_a_title_no_longer_searched_lies_in_the_range_before_it() -> None:
    from app.services.page_memory.directory_tree import directory_sections
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    located = {"Ch1": 10, "1.3": 33, "2.1": 45}
    # Ch2 is not found: 1.3 and Ch1 wait for it, and Ch3 waits too.
    settled, _, unlocated = _units(_nested(located))
    assert settled == {} and unlocated == 4

    # Ch2 was searched as often as a title is searched: nothing waits for it any more.
    anatomy = _nested(located, searched_out={"Ch2"})
    settled, section_scopes, unlocated = _units(anatomy)
    # Only Ch3 still waits, and 2.1 with it.
    assert unlocated == 1
    assert settled == {"p10-33": (10, 33), "p33-45": (33, 45)}
    assert section_scopes[f"{_FILE}/Ch1/1.3"] == "p33-45"
    assert section_scopes[f"{_FILE}/Ch2"] == "p33-45"
    assert f"{_FILE}/Ch2/2.1" not in section_scopes
    listed = directory_sections(
        anatomy=anatomy,
        skeletons=extract_section_skeletons(anatomy=anatomy, filename=_FILE, page_texts={}),
        filename=_FILE,
        page_count=_PAGES,
    )
    sections = {section.title: (section.page_start, section.page_end) for section in listed}
    # The ranges run on to the next title that is still searched or located.
    assert sections["Ch1"] == (10, 45)
    assert sections["1.3"] == (33, 45)
    assert sections["Ch2"] == (None, None)
    assert sections["2.1"] == (45, None)
    # Ch3 has no page either, and is still searched.
    assert {section.title for section in listed if section.searched_out} == {"Ch2"}


def test_a_title_no_longer_searched_is_not_named_as_the_end_of_a_range() -> None:
    from app.services.page_memory.directory_tree import range_paths

    def named(anatomy: Any, title: str) -> set[str]:
        return {
            path[-1]
            for path in range_paths(anatomy, section_paths={f"{_FILE}/{title}"}, filename=_FILE)
        }

    assert named(_nested({}), "Ch1") == {"Ch1", "Ch2"}
    # The next title that is still searched ends the range, at whatever level.
    assert named(_nested({}, searched_out={"Ch2"}), "Ch1") == {"Ch1", "2.1"}
    assert named(_nested({}, searched_out={"Ch2", "2.1"}), "Ch1") == {"Ch1", "Ch3"}
    # A pass over every title gives titles up, but a named one is still searched.
    assert named(_nested({}, every_title_searched=True), "Ch1") == {"Ch1", "Ch2"}


def test_a_named_section_is_located_with_the_next_title_of_its_level() -> None:
    from app.services.page_memory.directory_tree import range_paths

    def named(anatomy: Any, *paths: str) -> set[str]:
        return {
            path[-1]
            for path in range_paths(
                anatomy, section_paths={f"{_FILE}/{path}" for path in paths}, filename=_FILE
            )
        }

    flat = _anatomy(["One", "Two", "Three"], {})
    assert named(flat, "One") == {"One", "Two"}
    # The last title's range ends with the document.
    assert named(flat, "Three") == {"Three"}
    assert named(flat, "No such title") == set()

    nested = _nested({})
    # A chapter ends at the next chapter, not at its first subsection.
    assert named(nested, "Ch1") == {"Ch1", "Ch2"}
    assert named(nested, "Ch1/1.2") == {"1.2", "1.3"}
    # The last subsection ends where the next chapter starts.
    assert named(nested, "Ch1/1.3") == {"1.3", "Ch2"}


def test_a_settled_unit_is_named_on_the_section_it_refines() -> None:
    settled, section_scopes, _ = _units(_anatomy(["One", "Two", "Three"], {"0:One": 5, "1:Two": 9}))

    # "Two" has its page, but its range is open until "Three" is located.
    assert settled == {"p5-9": (5, 9)}
    assert section_scopes == {f"{_FILE}/One": "p5-9"}


def _ranges(titles: list[tuple[str, int]], located: dict[str, int]) -> list[tuple[str, int, int]]:
    from app.services.document_agent.structure.hierarchy_locator import (
        TitleMatch,
        extract_toc_nodes,
        iter_title_nodes,
        resolve_reading_order_page_ranges,
    )

    nodes = extract_toc_nodes(
        [{"toc_with_level": [{"heading": title, "level": level} for title, level in titles]}]
    )
    overrides = {
        path: TitleMatch(page=located[node.title], source="bulk_offset", matched_line="", candidates=[])
        for path, node in iter_title_nodes(nodes)
        if node.title in located
    }
    return [
        (item.title, item.start_page, item.end_page)
        for item in resolve_reading_order_page_ranges(
            nodes, page_count=_PAGES, match_overrides=overrides
        )
    ]


_THREE_LEVELS = [
    ("Ch1", 1), ("1.1", 2), ("1.1.1", 3), ("1.1.2", 3), ("1.2", 2), ("Ch2", 1),
]


def test_located_titles_divide_the_document_in_reading_order_at_any_level() -> None:
    # A chapter and its first subsection, no title below either: the chapter keeps its own pages.
    assert _ranges(_THREE_LEVELS, {"Ch1": 10, "1.1": 12, "Ch2": 40}) == [
        ("Ch1", 10, 12),
        ("1.1", 12, 40),
        ("1.1.1", 12, 40),
        ("1.1.2", 12, 40),
        ("1.2", 12, 40),
        ("Ch2", 40, _PAGES),
    ]
    # A subsection located under a chapter without a page keeps its page.
    assert _ranges(_THREE_LEVELS, {"1.1": 12, "1.2": 20}) == [
        ("Ch1", 1, 12),
        ("1.1", 12, 20),
        ("1.1.1", 12, 20),
        ("1.1.2", 12, 20),
        ("1.2", 20, _PAGES),
        ("Ch2", 20, _PAGES),
    ]
    # Each located title ends at the next one, whatever its level.
    assert _ranges(_THREE_LEVELS, {"Ch1": 10, "1.1": 12, "1.1.2": 15, "1.2": 20}) == [
        ("Ch1", 10, 12),
        ("1.1", 12, 15),
        ("1.1.1", 12, 15),
        ("1.1.2", 15, 20),
        ("1.2", 20, _PAGES),
        ("Ch2", 20, _PAGES),
    ]


def test_a_title_whose_subsection_starts_on_its_page_has_no_range() -> None:
    # Ch1 and 1.1 start where 1.1.1 does: neither has pages of its own.
    assert _ranges(_THREE_LEVELS, {"Ch1": 10, "1.1.1": 10, "1.1.2": 15}) == [
        ("1.1.1", 10, 15),
        ("1.1.2", 15, _PAGES),
        ("1.2", 15, _PAGES),
        ("Ch2", 15, _PAGES),
    ]
    # Two sections on one page: the first is a one-page range.
    assert _ranges(_THREE_LEVELS, {"1.1.1": 12, "1.1.2": 12, "1.2": 20})[2:4] == [
        ("1.1.1", 12, 12),
        ("1.1.2", 12, 20),
    ]


def test_no_located_title_leaves_every_title_the_whole_document() -> None:
    assert _ranges([("One", 1), ("Two", 1)], {}) == [("One", 1, _PAGES), ("Two", 1, _PAGES)]


def test_units_never_overlap_and_only_divide_as_more_titles_are_located() -> None:
    """Every combination of located titles of a three-level tree."""
    from itertools import combinations

    from app.services.document_agent.manifest import TocResult
    from app.services.document_agent.structure.anchoring_primitives import (
        SkeletonAnchor,
        serialize_skeleton_anchor,
        serialize_title_node,
    )
    from app.services.document_agent.structure.hierarchy_locator import (
        TitleMatch,
        extract_toc_nodes,
        iter_title_nodes,
    )
    from app.services.document_agent.structure.toc_on_request import ON_REQUEST_ANCHOR_SOURCE
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.directory_tree import settled_scopes
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    pages = {"Ch1": 10, "1.1": 12, "1.1.1": 12, "1.1.2": 15, "1.2": 20, "Ch2": 40, "2.1": 44}
    levels = {"Ch1": 1, "1.1": 2, "1.1.1": 3, "1.1.2": 3, "1.2": 2, "Ch2": 1, "2.1": 2}
    hierarchies = [
        {
            "toc_range": [2, 2],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": level, "page_number": pages[title]}
                for title, level in levels.items()
            ],
        }
    ]
    nodes = extract_toc_nodes(hierarchies)

    def units(located: frozenset[str]) -> set[tuple[int, int]]:
        anatomy = SimpleNamespace(
            page_count=_PAGES,
            toc_hierarchies=hierarchies,
            toc_result=TocResult(toc_pages=[2], method="vlm_batch"),
            skeleton_nodes=[serialize_title_node(node) for node in nodes],
            skeleton_anchor=serialize_skeleton_anchor(
                SkeletonAnchor(
                    offset=None, offset_status="skipped", null_page_report=[], bulk_count=0,
                    source=ON_REQUEST_ANCHOR_SOURCE,
                    match_overrides={
                        path: TitleMatch(
                            page=pages[node.title], source="bulk_offset", matched_line="", candidates=[]
                        )
                        for path, node in iter_title_nodes(nodes)
                        if node.title in located
                    },
                )
            ),
            pending_skeleton_anchors=[],
        )
        skeletons = extract_section_skeletons(anatomy=anatomy, filename=_FILE, page_texts={})
        scopes = build_hierarchy_scopes(skeletons=skeletons, filename=_FILE, page_count=_PAGES)
        chapters = {scope.scope_id for scope in scopes if scope.skeletons[0].level > 0}
        settled = settled_scopes(anatomy=anatomy, coarse_scopes=scopes)
        return {pages_of for scope_id, pages_of in settled.items() if scope_id in chapters}

    states = {
        frozenset(chosen): units(frozenset(chosen))
        for size in range(len(pages) + 1)
        for chosen in combinations(pages, size)
    }
    assert states[frozenset({"Ch1"})] == set()
    # Ch2 is the last chapter: its range ends with the document.
    assert {(10, 40), (40, _PAGES)} <= states[frozenset({"Ch1", "Ch2"})]
    assert {(10, 12), (12, 40)} <= states[frozenset({"Ch1", "1.1", "Ch2"})]
    assert states[frozenset({"1.1", "1.2"})] == {(12, 20)}
    for located, found in states.items():
        for start, end in found:
            # Two units share at most the page where one ends and the next starts.
            assert not [
                other for other in found if other != (start, end) and max(start, other[0]) < min(end, other[1])
            ], (sorted(located), start, end)
            for title in pages.keys() - located:
                later = states[located | {title}]
                inside = [unit for unit in later if start <= unit[0] and unit[1] <= end]
                assert {page for a, b in inside for page in range(a, b + 1)} == set(
                    range(start, end + 1)
                ), (sorted(located), title, start, end)


def test_a_chapter_s_own_pages_end_at_its_first_located_child_in_both_resolvers() -> None:
    from app.services.document_agent.structure.hierarchy_locator import (
        TitleMatch,
        extract_toc_nodes,
        iter_title_nodes,
        resolve_hierarchy_page_ranges,
        resolve_reading_order_page_ranges,
    )

    # 1.1 opens with three pages of its own before 1.1.1.
    pages = {"Ch1": 10, "1.1": 12, "1.1.1": 15, "1.1.2": 20, "1.2": 30, "Ch2": 40}
    nodes = extract_toc_nodes(
        [{"toc_with_level": [{"heading": title, "level": level} for title, level in _THREE_LEVELS]}]
    )
    overrides = {
        path: TitleMatch(page=pages[node.title], source="bulk_offset", matched_line="", candidates=[])
        for path, node in iter_title_nodes(nodes)
    }

    def ranges(resolve: Any) -> list[tuple[str, int, int]]:
        return [
            (item.title, item.start_page, item.end_page)
            for item in resolve(nodes, page_count=_PAGES, match_overrides=overrides)
        ]

    full_parse = ranges(resolve_hierarchy_page_ranges)
    assert full_parse == [
        ("Ch1", 10, 12),
        ("1.1", 12, 15),
        ("1.1.1", 15, 20),
        ("1.1.2", 20, 30),
        ("1.2", 30, 40),
        ("Ch2", 40, _PAGES),
    ]
    assert ranges(resolve_reading_order_page_ranges) == full_parse
