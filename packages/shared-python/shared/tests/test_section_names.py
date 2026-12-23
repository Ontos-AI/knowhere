from __future__ import annotations

import pytest

from shared.services.chunks.section_names import chapter_names, page_of_node


@pytest.mark.parametrize(
    ("parts", "chapters"),
    [
        (["Root"], []),
        (["Root", "Overview"], ["Overview"]),
        (["1 Intro", "Root"], ["1 Intro", "Root"]),
        (["TOC"], []),
        (["p12"], []),
        (["p12a", "p"], ["p12a", "p"]),
        ([], []),
    ],
)
def test_only_chapters_are_named(parts: list[str], chapters: list[str]) -> None:
    assert chapter_names(parts) == chapters


def test_a_page_node_holds_one_page() -> None:
    assert page_of_node("p12") == 12
    assert page_of_node("p12-13") is None
