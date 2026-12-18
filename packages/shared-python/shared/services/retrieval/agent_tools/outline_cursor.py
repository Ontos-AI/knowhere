"""Continuation addresses the first section that has not yet been emitted."""

import base64
import hashlib
import json
from typing import NamedTuple

from pydantic import TypeAdapter

from shared.services.retrieval.agent_tools.outline_scope import OutlineScope
from shared.services.retrieval.agent_tools.registry import ToolContext

_POSITION = TypeAdapter(tuple[int, int, str, str])


class OutlinePosition(NamedTuple):
    targetIndex: int
    sortOrder: int
    sectionId: str


class OutlineCursor:
    def __init__(self, ctx: ToolContext, scope: OutlineScope, depth: int | None) -> None:
        # A fingerprint detects changed inputs. Authorization is always checked
        # separately by resolve_scope, never derived from a continuation.
        targets: list[tuple[str, str, str | None]] = [
            (target.document_id, target.job_result_id, target.section_path)
            for target in scope.targets
        ]
        binding: list[object] = ["outline-v1", ctx.user_id, ctx.namespace, targets, depth]
        # A revision can finish without changing its ID. Positions index ready targets only.
        if scope.pending:
            binding.append([target.job_result_id for target in scope.pending])
        self._count: int = len(scope.ready)
        self._binding: bytes = hashlib.sha256(json.dumps(binding).encode()).digest()

    def encode(self, position: OutlinePosition) -> str:
        signature: str = hashlib.sha256(
            self._binding + json.dumps(position).encode()
        ).hexdigest()[:32]
        raw: bytes = _POSITION.dump_json((
            position.targetIndex, position.sortOrder, position.sectionId, signature,
        ))
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def decode(self, cursor: str) -> OutlinePosition | None:
        try:
            raw: bytes = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            index, order, sectionId, _ = _POSITION.validate_json(raw, strict=True)
        except ValueError:
            return None
        if not 0 <= index < self._count or not -(2**31) <= order < 2**31:
            return None
        position: OutlinePosition = OutlinePosition(index, order, sectionId)
        return position if self.encode(position) == cursor else None
