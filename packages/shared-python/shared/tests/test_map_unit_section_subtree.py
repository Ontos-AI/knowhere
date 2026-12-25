"""The section restriction every content search receives (recall scope)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.lexical import discovery
from shared.services.retrieval.section_target import SectionTarget, section_targets_sql


def _clause(targets: list[SectionTarget] | None) -> tuple[str, dict[str, Any]]:
    return section_targets_sql(targets, document_column="dmu.document_id")


def test_section_subtree_clause_empty_when_no_named_path() -> None:
    assert _clause(None) == ("", {})
    assert _clause([]) == ("", {})
    assert _clause([SectionTarget("doc_a", None)]) == ("", {})


def test_section_subtree_clause_is_exact_path_or_children() -> None:
    clause, params = _clause(
        [SectionTarget("doc_a", "guide.pdf / 1 Overview"), SectionTarget("doc_b", None)]
    )
    assert clause.startswith("AND (")
    assert "ds.section_path = :_sec_path_0" in clause
    assert "ds.section_path LIKE :_sec_pathlike_0" in clause
    assert params["_sec_doc_0"] == "doc_a"
    assert params["_sec_path_0"] == "guide.pdf / 1 Overview"
    assert params["_sec_pathlike_0"] == "guide.pdf / 1 Overview / %"
    assert "(dmu.document_id = :_sec_doc_1)" in clause
    assert params["_sec_doc_1"] == "doc_b"
    assert "%" not in params["_sec_path_0"]


@pytest.mark.asyncio
async def test_a_long_chapter_adds_no_condition_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search backend bounds its conditions, so a chapter's pages are one list."""
    sent: list[tuple[dict[str, Any], ...]] = []

    class _Reader:
        async def searchAdditiveAsync(self, **kwargs: Any) -> tuple[()]:
            sent.append(kwargs["filters"])
            return ()

    async def search(pages: int) -> tuple[str, dict[str, Any]]:
        target = SectionTarget("doc", "Long", frozenset(f"p{page}" for page in range(pages)))
        await discovery._discoverAdditive(
            cast(Any, None), reader=cast(Any, _Reader()), scope=DocumentScope(), queryTokens=("x",),
            topK=5, chunkTypes=None, excludeSections=[], sectionTargets=[target], signalPaths=[],
            filterMode="delete", revisionPins=None, started=0.0,
        )
        return _clause([target])

    short_clause, short_params = await search(2)
    long_clause, long_params = await search(3000)
    assert short_clause == long_clause and short_params.keys() == long_params.keys()
    assert len(long_params["_sec_pages_0"]) == 3000

    paths = sent[1][-1]["bool"]["should"][0]["bool"]["filter"][1]["bool"]["should"]
    assert [next(iter(condition)) for condition in paths] == ["terms", "prefix"]
    assert len(paths[0]["terms"]["sectionPath"]) == 3001
