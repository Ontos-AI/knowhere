"""Nest the TOCs of one PDF before calibration.

TOCs are walked in page order with a stack of open TOCs. Each later TOC is
asked how it relates to the stack top: inside it, and it is pushed under the
entry of it the answer names; a copy of it (the same contents again or in
another language), and it is kept as its paired duplicate, never opened;
outside it, and the top is closed (popped) and the next one down is asked. A
TOC that no open TOC contains sits at document level.

A TOC whose check gives no answer is left out: its titles are not used, and
the stack stays as it was.

Parents use the host keys of pending records: ``"root"`` is the primary
(earliest) TOC, an int is an index into ``pending``, ``None`` is document level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger

from app.services.document_agent.manifest import ToolContext
from shared.services.ai.model_call import default_model
from app.services.document_agent.structure.anchoring_primitives import (
    toc_range_start,
)

_LOG_PREFIX = "[profile.toc_nesting]"

TocParent = Literal["root"] | int | None


@dataclass
class PendingTocNesting:
    parents: dict[int, TocParent] = field(default_factory=dict)
    """Parent of every pending TOC that is kept."""
    host_paths: dict[int, tuple[str, ...]] = field(default_factory=dict)
    """For a TOC inside another: the path, in the parent's own title tree, of the entry it hangs under."""
    paired: dict[int, dict[str, Any]] = field(default_factory=dict)
    """Paired pending record per pending index; these skip calibration."""

    def calibrated_indices(self) -> list[int]:
        """Pending TOCs that calibrate: the kept ones."""
        return sorted(self.parents)

    def is_descendant(self, index: int, ancestor: int) -> bool:
        parent = self.parents.get(index)
        while isinstance(parent, int):
            if parent == ancestor:
                return True
            parent = self.parents.get(parent)
        return False

    def scope_end(
        self,
        index: int,
        *,
        pending: list[dict[str, Any]],
        page_count: int,
    ) -> int:
        """Last page of a pending TOC's content: before the next TOC it does not contain.

        Its own sub-TOCs lie inside it and do not end it; paired duplicates
        and TOCs that were left out never end a scope.
        """
        for later in self.calibrated_indices():
            if later <= index or self.is_descendant(later, index):
                continue
            start = toc_range_start(pending[later])
            if start is not None:
                return start - 1
        return page_count


def nest_pending_tocs(
    *,
    primary_toc: dict[str, Any],
    pending: list[dict[str, Any]],
    ctx: ToolContext,
) -> PendingTocNesting:
    """Nest ``pending`` (sorted by TOC start page) under ``primary_toc`` and each other."""
    from app.services.document_agent.structure.toc_pairing import check_toc_nesting

    model = ctx.settings.get("vlm_model") or default_model("vision")
    nesting = PendingTocNesting()
    # Open TOCs, innermost last; the document level is below the bottom.
    stack: list[Literal["root"] | int] = ["root"]

    def toc_of(key: Literal["root"] | int) -> dict[str, Any]:
        return primary_toc if key == "root" else pending[key]

    for index, pending_toc in enumerate(pending):
        # Ask open TOCs from the innermost out; pops apply only once answered.
        # Every TOC placed so far was pushed, so the stack is never empty here.
        depth = len(stack)
        while depth:
            answer = check_toc_nesting(
                toc_of(stack[depth - 1]), pending_toc, ctx=ctx, model=model
            )
            # Only "outside" moves on to the next open TOC.
            if answer.is_copy or answer.inside is not False:
                break
            depth -= 1

        if answer.is_copy:
            nesting.paired[index] = _paired_record(
                pending_toc,
                host=stack[depth - 1],
                host_toc=toc_of(stack[depth - 1]),
                reason=answer.reason,
            )
            continue
        if answer.inside is None:
            logger.info(
                "{} pending TOC toc_range={} left out: no answer on where it belongs",
                _LOG_PREFIX,
                pending_toc.get("toc_range"),
            )
            continue
        del stack[depth:]
        parent: TocParent = stack[-1] if stack else None
        nesting.parents[index] = parent
        if parent is not None:
            nesting.host_paths[index] = answer.host_path
        stack.append(index)
        logger.info(
            "{} pending TOC toc_range={} parent={}",
            _LOG_PREFIX,
            pending_toc.get("toc_range"),
            parent,
        )
    return nesting


def _paired_record(
    pending_toc: dict[str, Any],
    *,
    host: Literal["root"] | int,
    host_toc: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    host_range = list(host_toc.get("toc_range") or [])
    pending_toc["paired_with_range"] = host_range
    logger.info(
        "{} pending TOC toc_range={} is a copy of {}",
        _LOG_PREFIX,
        pending_toc.get("toc_range"),
        host_range,
    )
    return {
        "toc": pending_toc,
        "relationship": "paired",
        "host": host,
        "paired_with_range": host_range,
        "paired_reason": reason,
    }
