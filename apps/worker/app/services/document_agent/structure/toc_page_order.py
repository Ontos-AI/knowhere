"""Titles whose page breaks the order of the TOC are treated as not found.

A TOC lists its titles in reading order, so their pages never fall. Where
they do, one of the pages is wrong and nothing says which. The fewest titles
are given up: the pages kept are the longest run that never falls, and of
several such runs the one that keeps the earlier titles.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import replace

from loguru import logger

from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    _filter_overrides_to_tree,
    prune_unanchored_toc_leaves,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleNode,
    iter_leaf_title_nodes,
)

_LOG_PREFIX = "[profile.toc_page_order]"


def out_of_page_order(pages: Sequence[int]) -> set[int]:
    """Positions to give up so that the pages left never fall.

    As few as possible; with a choice, the later positions.
    """
    # run[i]: how many pages a never-falling run starting at i can hold.
    run = [0] * len(pages)
    tails: list[int] = []
    for index in range(len(pages) - 1, -1, -1):
        slot = bisect_right(tails, -pages[index])
        if slot == len(tails):
            tails.append(-pages[index])
        else:
            tails[slot] = -pages[index]
        run[index] = slot + 1

    given_up: set[int] = set()
    left = len(tails)
    last: int | None = None
    for index, page in enumerate(pages):
        if run[index] == left and (last is None or page >= last):
            last = page
            left -= 1
        else:
            given_up.add(index)
    return given_up


def drop_leaves_out_of_page_order(
    nodes: list[TitleNode], anchor: SkeletonAnchor
) -> tuple[list[TitleNode], SkeletonAnchor]:
    """Remove the located leaves whose page breaks the TOC order, as leaves without a page are removed.

    A chapter that loses every title below it becomes a leaf with its own
    page, so the check repeats until the leaves left are in order.
    """
    leaves = [path for path, _ in iter_leaf_title_nodes(nodes) if path in anchor.match_overrides]
    dropped = {
        leaves[index]
        for index in out_of_page_order(
            [int(anchor.match_overrides[path].page) for path in leaves]
        )
    }
    if not dropped:
        return nodes, anchor
    logger.info(
        "{} dropped {} of {} located leaves: {}",
        _LOG_PREFIX,
        len(dropped),
        len(leaves),
        [(path, int(anchor.match_overrides[path].page)) for path in leaves if path in dropped],
    )
    located = {
        path: match for path, match in anchor.match_overrides.items() if path not in dropped
    }
    kept, removed = prune_unanchored_toc_leaves(nodes, match_overrides=located)
    return drop_leaves_out_of_page_order(
        kept,
        replace(
            anchor,
            match_overrides=_filter_overrides_to_tree(kept, located),
            pruned_count=anchor.pruned_count + removed,
        ),
    )
